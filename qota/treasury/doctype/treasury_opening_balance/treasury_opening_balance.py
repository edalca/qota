# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Unique per-container, per-enablement-cycle opening balance initialization."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.utils import cint, getdate

from qota.common.dates import local_now, local_today
from qota.billing.doctype.billing_settings.billing_settings import (
	get_currency_quantum,
	validate_institutional_currency_coherence,
)
from qota.collections.doctype.bank_account.bank_account import (
	get_authorized_bank_account,
	lock_bank_accounts,
)
from qota.collections.doctype.collection_point.collection_point import lock_collection_points
from qota.treasury.doctype.currency_denomination.currency_denomination import (
	lock_cash_count_denominations,
	validate_and_compute_denomination_rows,
)
from qota.treasury.doctype.treasury_account.treasury_account import (
	get_authorized_treasury_account,
	lock_treasury_accounts,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	get_active_enablement_cycle,
	lock_enablement_transition,
	validate_effective_time,
	lock_active_enablement_cycle,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	record_treasury_movement,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import (
	assert_active_cycle_currency,
	assert_treasury_enabled,
	get_cash_count_mode,
)
from qota.common.naming import next_document_name
from qota.common.transactions import DocumentWithProtectedChildren, block_document_rename, block_finalized_document_trash, validate_child_row_provenance

ALLOWED_TARGET_TYPES: tuple[str, ...] = ("Treasury Account", "Collection Point", "Bank Account")
_CYCLE_ASSIGNMENT_AUTH = object()


def _parse_nonnegative_opening_decimal(value, quantum: Decimal) -> Decimal:
	if value is None or value == "":
		return Decimal("0").quantize(quantum)
	try:
		raw_dec = Decimal(str(value).strip())
	except (InvalidOperation, ValueError):
		frappe.throw(_("Opening Amount must be a valid decimal number."))
	if not raw_dec.is_finite():
		frappe.throw(_("Opening Amount must be a valid decimal number."))
	if raw_dec < Decimal("0"):
		frappe.throw(_("Opening Amount cannot be negative."))
	if (raw_dec % quantum) != Decimal("0"):
		frappe.throw(
			_("Opening Amount must be an exact multiple of the currency minimum unit ({0}).").format(quantum)
		)
	return raw_dec.quantize(quantum)


class TreasuryOpeningBalance(DocumentWithProtectedChildren):
	def autoname(self) -> None:
		self.name = next_document_name(self)

	def check_if_latest(self):
		lock_enablement_transition(shared=True)
		if not self.is_new() and self.target_type in ALLOWED_TARGET_TYPES:
			# A native save locks the old document and its children here.
			if self.target_type == "Treasury Account":
				lock_treasury_accounts([self.target_name])
			elif self.target_type == "Bank Account":
				lock_bank_accounts([self.target_name])
			else:
				lock_collection_points([self.target_name])
			if self.denominations:
				self._get_persisted_state()
				lock_active_enablement_cycle("SHARE")
				lock_cash_count_denominations(self.denominations)
		return super().check_if_latest()

	def _get_persisted_state(self):
		return frappe.db.get_value(
			self.doctype,
			self.name,
			["docstatus", "status", "enablement_cycle"],
			as_dict=True,
			for_update=True,
		)

	def _assert_mutable(self, previous):
		if previous and (cint(previous.docstatus) == 1 or previous.status == "Confirmed"):
			frappe.throw(
				_("Confirmed Treasury Opening Balance records are immutable."),
				frappe.PermissionError,
			)

	def _assert_cycle_unchanged(self, supplied, persisted):
		if (supplied or None) != (persisted or None):
			frappe.throw(
				_("The Treasury Opening Balance cycle is assigned by the server and cannot be changed.")
			)

	def validate(self) -> None:
		validate_child_row_provenance(self, 'denominations', 'Cash Count Denomination', frozen=self.docstatus in (1, 2))
		if self.amended_from:
			frappe.throw(_("Treasury Opening Balance records cannot be amended."))

		previous = None if self.is_new() else self._get_persisted_state()
		self._assert_mutable(previous)
		persisted_cycle = previous.enablement_cycle if previous else None
		self._assert_cycle_unchanged(self.enablement_cycle, persisted_cycle)
		self._validate_and_prepare(confirming=cint(self.docstatus) == 1, persisted_cycle=persisted_cycle)
		self.flags.prepared_cycle = (_CYCLE_ASSIGNMENT_AUTH, self.enablement_cycle)
		self.status = "Draft"
		self.treasury_ledger_entry = None

	def on_submit(self) -> None:
		opening_dec = _parse_nonnegative_opening_decimal(
			self.opening_amount, Decimal(1).scaleb(-self.currency_precision)
		)
		confirmed_at = local_now()
		actor = (frappe.session.user or "").strip() or "Administrator"

		tle = record_treasury_movement(
			enablement_cycle=self.enablement_cycle,
			container_type=self.target_type,
			container_name=self.target_name,
			movement_category="Opening Balance",
			movement_type="Opening Balance",
			amount=opening_dec,
			physical_delta=opening_dec,
			posting_date=self.posting_date,
			posting_datetime=confirmed_at,
			reference_doctype="Treasury Opening Balance",
			reference_name=self.name,
			idempotency_key=f"TOB:{self.enablement_cycle}:{self.target_type}:{self.target_name}",
			actor_user=actor,
			remarks=self.justification,
		)

		self.status = "Confirmed"
		self.confirmed_by = actor
		self.confirmed_at = confirmed_at
		self.treasury_ledger_entry = tle.name
		# Complete the native submit after the ledger has validated its submitted
		# source. Saving again would fail the immutability guard.
		frappe.db.set_value(
			self.doctype,
			self.name,
			{
				"status": "Confirmed",
				"confirmed_by": actor,
				"confirmed_at": confirmed_at,
				"treasury_ledger_entry": tle.name,
			},
			update_modified=False,
		)

	def _assert_authorized_cycle_assignment(self, previous_cycle):
		if not previous_cycle and self.flags.get("prepared_cycle") == (
			_CYCLE_ASSIGNMENT_AUTH,
			self.enablement_cycle,
		):
			return
		self._assert_cycle_unchanged(self.enablement_cycle, previous_cycle)

	def db_insert(self, *args, **kwargs):
		self._assert_authorized_cycle_assignment(None)
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		previous = self._get_persisted_state()
		if not previous:
			frappe.throw(_("Treasury Opening Balance {0} does not exist.").format(self.name))
		self._assert_mutable(previous)
		self._assert_authorized_cycle_assignment(previous.enablement_cycle)
		return super().db_update()

	def db_set(self, fieldname, value=None, *args, **kwargs):
		values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
		previous = self._get_persisted_state()
		self._assert_mutable(previous)
		if "enablement_cycle" in values:
			self._assert_cycle_unchanged(
				values["enablement_cycle"], previous.enablement_cycle if previous else None
			)
		return super().db_set(fieldname, value, *args, **kwargs)

	def before_cancel(self) -> None:
		frappe.throw(
			_("Confirmed Treasury Opening Balance records cannot be cancelled."),
			frappe.PermissionError,
		)

	def on_trash(self) -> None:
		block_finalized_document_trash(self)
		prev = frappe.db.get_value(
			"Treasury Opening Balance",
			self.name,
			["docstatus", "status"],
			as_dict=True,
			for_update=True,
		)
		if prev and (cint(prev["docstatus"]) == 1 or prev["status"] == "Confirmed"):
			frappe.throw(
				_("Confirmed Treasury Opening Balance records cannot be deleted."),
				frappe.PermissionError,
			)

	def _validate_and_prepare(self, *, confirming: bool, persisted_cycle: str | None) -> None:
		self.target_type = (self.target_type or "").strip()
		self.target_name = (self.target_name or "").strip()
		if self.target_type not in ALLOWED_TARGET_TYPES:
			frappe.throw(_("Target Type must be Treasury Account, Collection Point, or Bank Account."))
		if not self.target_name:
			frappe.throw(_("Target Container is required."))

		self.treasury_account = self.target_name if self.target_type == "Treasury Account" else None
		self.collection_point = self.target_name if self.target_type == "Collection Point" else None
		self.bank_account = self.target_name if self.target_type == "Bank Account" else None

		if not self.posting_date:
			self.posting_date = local_today()
		self.posting_date = getdate(self.posting_date)

		if self.target_type == "Bank Account":
			if not self.cutoff_date:
				frappe.throw(_("Bank Statement Cutoff Date is required for a Bank Account opening balance."))
			self.cutoff_date = getdate(self.cutoff_date)
			if self.cutoff_date > getdate(local_today()):
				frappe.throw(_("Bank Statement Cutoff Date cannot be in the future."))
			self.cutoff_reference = " ".join((self.cutoff_reference or "").split())
			if not self.cutoff_reference:
				frappe.throw(_("Bank Statement Cutoff Reference is required for a Bank Account opening balance."))
		else:
			self.cutoff_date = None
			self.cutoff_reference = None

		self.justification = (self.justification or "").strip()
		if len(self.justification) < 3:
			frappe.throw(_("A justification of at least 3 characters is required."))

		# Drafts also create protected references to the target container.
		is_bank = _validate_opening_target(self.target_type, self.target_name, for_update=True)
		active_cycle = (
			assert_treasury_enabled(lock_mode="SHARE")
			if confirming
			else lock_active_enablement_cycle(mode="SHARE")
		)
		if active_cycle:
			validate_effective_time(active_cycle, self.posting_date)
		if self.posting_date > local_today():
			frappe.throw(_("Posting Date cannot be in the future."))
		active_name = active_cycle["name"] if active_cycle else None
		if persisted_cycle and persisted_cycle != active_name:
			frappe.throw(
				_(
					"This Treasury Opening Balance belongs to cycle {0}, which is no longer active. Active cycle is {1}."
				).format(persisted_cycle, active_name or "")
			)

		self.enablement_cycle = active_name
		context = _get_opening_count_context(is_bank, active_cycle, current=True)
		self.count_mode = context["count_mode"]
		self.currency = context["currency"]
		self.currency_precision = context["currency_precision"]
		if active_cycle:
			if confirming:
				assert_active_cycle_currency(active_cycle)
			self._assert_unique_opening_in_cycle()

		quantum = Decimal(1).scaleb(-self.currency_precision)
		zero = Decimal("0").quantize(quantum)
		opening_dec = _parse_nonnegative_opening_decimal(self.opening_amount, quantum)

		if self.count_mode == "By Denomination":
			has_rows = bool(self.denominations)
			if not has_rows:
				if opening_dec > zero:
					frappe.throw(
						_(
							"Denomination counts are required when Opening Amount is greater than zero in By Denomination mode."
						)
					)
			else:
				denom_total = validate_and_compute_denomination_rows(
					self.denominations,
					currency=self.currency,
					count_stage="Opening Balance",
					quantum=quantum,
					allow_empty_zero=True,
				)
				if opening_dec != denom_total:
					frappe.throw(
						_("Opening Amount ({0}) must equal the sum of denomination counts ({1}).").format(
							opening_dec, denom_total
						)
					)
		else:
			if self.denominations:
				frappe.throw(_("Denomination rows are only permitted in By Denomination mode."))

		self.opening_amount = float(opening_dec)

	def _assert_unique_opening_in_cycle(self) -> None:
		balances = get_container_balances(
			container_type=self.target_type,
			container_name=self.target_name,
			enablement_cycle=self.enablement_cycle,
			for_update=True,
		)
		if balances["has_opening_balance"] or balances["entry_count"] > 0:
			frappe.throw(
				_(
					"Cannot confirm Treasury Opening Balance for {0} {1} in cycle {2} because ledger movements already exist."
				).format(self.target_type, self.target_name, self.enablement_cycle)
			)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		validate_child_row_provenance(self, 'denominations', 'Cash Count Denomination', frozen=self.docstatus in (1, 2))


def _validate_opening_target(target_type: str, target_name: str, *, for_update: bool) -> bool:
	if target_type == "Bank Account":
		get_authorized_bank_account(
			target_name,
			ptype="read",
			for_update=for_update,
			require_enabled=True,
		)
		return True
	if target_type == "Treasury Account":
		account = get_authorized_treasury_account(
			target_name,
			ptype="read",
			for_update=for_update,
			require_enabled=True,
		)
		return account["account_type"] == "Bank"
	if target_type != "Collection Point":
		frappe.throw(_("Target Type must be Treasury Account, Collection Point, or Bank Account."))
	if for_update:
		lock_collection_points([target_name])
	point = frappe.db.get_value(
		"Collection Point",
		target_name,
		["enabled"],
		as_dict=True,
		for_update=for_update,
	)
	if not point:
		frappe.throw(_("Collection Point {0} does not exist.").format(target_name))
	frappe.has_permission("Collection Point", "write", doc=target_name, throw=True)
	if not cint(point.enabled):
		frappe.throw(_("Collection Point {0} is disabled.").format(target_name))
	return False


def _get_opening_count_context(is_bank: bool, active_cycle, *, current: bool = False) -> dict:
	if active_cycle:
		currency = active_cycle["currency"]
		precision = cint(active_cycle["currency_precision"])
	else:
		currency = validate_institutional_currency_coherence(current=current)
		precision = get_currency_quantum(currency, current=current)[1]
	return {
		"enablement_cycle": active_cycle["name"] if active_cycle else None,
		"currency": currency,
		"currency_precision": precision,
		"count_mode": "Total Amount" if is_bank else get_cash_count_mode(current=current),
	}


@frappe.whitelist(methods=["GET"])
def get_opening_balance_context(target_type: str, target_name: str) -> dict:
	frappe.has_permission("Treasury Opening Balance", "create", throw=True)
	is_bank = _validate_opening_target(target_type, target_name, for_update=False)
	return _get_opening_count_context(is_bank, get_active_enablement_cycle())


def get_confirmed_bank_opening_balance(
	bank_account: str,
	enablement_cycle: str,
	*,
	lock_mode: str | None = "SHARE",
) -> dict | None:
	"""Return the confirmed Treasury Opening Balance for `(bank_account, enablement_cycle)`."""
	ba = (bank_account or "").strip()
	cyc = (enablement_cycle or "").strip()
	if not ba or not cyc:
		return None
	lock_sql = ""
	if lock_mode == "SHARE":
		lock_sql = " LOCK IN SHARE MODE"
	elif lock_mode == "UPDATE":
		lock_sql = " FOR UPDATE"
	rows = frappe.db.sql(
		f"""
		SELECT name, enablement_cycle, target_type, target_name, bank_account,
		       posting_date, cutoff_date, cutoff_reference, opening_amount,
		       currency, currency_precision, treasury_ledger_entry, confirmed_at
		FROM `tabTreasury Opening Balance`
		WHERE enablement_cycle = %s
		  AND target_type = 'Bank Account'
		  AND target_name = %s
		  AND docstatus = 1
		  AND status = 'Confirmed'
		LIMIT 1{lock_sql}
		""",
		(cyc, ba),
		as_dict=True,
	)
	return rows[0] if rows else None


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any Treasury Opening Balance (including cancelled)."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabTreasury Opening Balance`
		WHERE target_type = 'Bank Account' AND target_name = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by Treasury Opening Balance {1}.").format(
				doc.name, rows[0][0]
			)
		)


def on_collection_point_trash(doc, method=None) -> None:
	"""Veto deleting a Collection Point referenced by any Treasury Opening Balance."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabTreasury Opening Balance`
		WHERE target_type = 'Collection Point' AND target_name = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Collection Point {0} because it is referenced by Treasury Opening Balance {1}.").format(
				doc.name, rows[0][0]
			)
		)
