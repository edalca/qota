# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Operational cash custody sessions generated exclusively by authorized opening and closing processes."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import validate_movement_time
from qota.common.dates import local_now, local_today
from qota.common.money import to_decimal
from qota.treasury.doctype.cash_count_denomination.cash_count_denomination import (
	CASH_COUNT_WRITE_AUTH,
)
from qota.collections.doctype.bank_account.bank_account import lock_bank_accounts
from qota.collections.doctype.collection_point.collection_point import (
	get_operator_accessible_points,
	lock_and_validate_point_access,
	lock_collection_points,
)
from qota.collections.doctype.collection_user.collection_user import (
	get_collection_user_for_user,
	lock_collection_users,
	set_open_collection_point,
)
from qota.treasury.doctype.currency_denomination.currency_denomination import (
	get_active_denominations,
	lock_cash_count_denominations,
	validate_and_compute_denomination_rows,
)
from qota.treasury.doctype.treasury_account.treasury_account import lock_treasury_accounts
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import lock_enablement_transition
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	record_treasury_movement,
	summarize_session_cash_movements,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open
from qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item import (
	create_reconciliation_item,
	get_reconciliation_items_summary,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import (
	assert_active_cycle_currency,
	assert_treasury_enabled,
	get_cash_count_mode,
	is_treasury_enabled,
)
from qota.common.naming import next_document_name
from qota.common.transactions import DocumentWithProtectedChildren, block_document_rename, block_finalized_document_trash, validate_child_row_provenance

_SESSION_OPENING_AUTH = object()
EXCEPTIONAL_CLOSURE_EXEC_AUTH = object()


def lock_cash_sessions(names: Iterable[str]) -> list[str]:
	"""Lock Cash Session header rows in ascending name order (`L11`)."""
	unique_names = sorted({str(name).strip() for name in names if name and str(name).strip()})
	if not unique_names:
		return []
	return list(
		frappe.db.get_values(
			"Cash Session",
			filters={"name": ("in", unique_names)},
			fieldname="name",
			order_by="name asc",
			for_update=True,
			pluck=True,
		)
		or ()
	)


def on_doctype_update() -> None:
	frappe.db.add_index(
		"Cash Session",
		["collection_point", "status", "docstatus"],
		"cses_point_status_docstatus",
	)
	frappe.db.add_index(
		"Cash Session",
		["collection_user", "status", "docstatus"],
		"cses_user_status_docstatus",
	)


def is_session_valid_for_current_day(opened_at) -> bool:
	"""Return True when the session's institutional opening date matches today's institutional date."""
	if not opened_at:
		return False
	return getdate(opened_at) == local_today()


def assert_cash_session_not_closed(cash_session: str | None) -> None:
	"""Owner immutability guard blocking financial adjustments affecting a Closed Cash Session."""
	sname = (cash_session or "").strip()
	if not sname:
		return
	cs_status = frappe.db.get_value("Cash Session", sname, "status")
	if cs_status == "Closed":
		frappe.throw(
			_(
				"Cash Session {0} is Closed. Financial adjustments affecting closed cash sessions are prohibited."
			).format(sname)
		)


def _parse_nonnegative_decimal(value, quantum: Decimal, field_label: str) -> Decimal:
	if value is None or value == "":
		return Decimal("0").quantize(quantum)
	try:
		raw = Decimal(str(value).strip())
	except (InvalidOperation, ValueError):
		frappe.throw(_("{0} must be a valid decimal number.").format(field_label))
	if not raw.is_finite():
		frappe.throw(_("{0} must be a valid decimal number.").format(field_label))
	if raw < Decimal("0"):
		frappe.throw(_("{0} cannot be negative.").format(field_label))
	if (raw % quantum) != Decimal("0"):
		frappe.throw(
			_("{0} must be an exact multiple of the currency minimum unit ({1}).").format(
				field_label, quantum
			)
		)
	return raw.quantize(quantum)


def _serialize_denomination_rows(rows, quantum: Decimal) -> list[dict]:
	serialized: list[dict] = []
	for row in rows or []:
		denom = row.get("denomination") if hasattr(row, "get") else getattr(row, "denomination", None)
		dtype = row.get("denomination_type") if hasattr(row, "get") else getattr(row, "denomination_type", None)
		dval = row.get("denomination_value") if hasattr(row, "get") else getattr(row, "denomination_value", 0)
		qty = row.get("quantity") if hasattr(row, "get") else getattr(row, "quantity", 0)
		sub = row.get("subtotal") if hasattr(row, "get") else getattr(row, "subtotal", 0)
		serialized.append(
			{
				"denomination": denom,
				"denomination_type": dtype,
				"denomination_value": str(to_decimal(dval, quantum)),
				"quantity": cint(qty),
				"subtotal": str(to_decimal(sub, quantum)),
			}
		)
	return serialized


def _serialize_balances(balances: dict) -> dict:
	return {
		"physical_balance": str(balances["physical_balance"]),
		"verification_reserved": str(balances["verification_reserved"]),
		"custodial_reserved": str(balances["custodial_reserved"]),
		"surplus_reserved": str(balances["surplus_reserved"]),
		"expense_held": str(balances["expense_held"]),
		"transfer_reserved": str(balances["transfer_reserved"]),
		"encumbered_balance": str(balances["encumbered_balance"]),
		"effective_reserved": str(balances["effective_reserved"]),
		"impaired_reserve": str(balances["impaired_reserve"]),
		"available_balance": str(balances["available_balance"]),
	}


def assert_no_pending_session_transfers(session_name: str) -> None:
	"""Delegate transfer session-closure validation to owning participants via doc_events."""
	sname = (session_name or "").strip()
	if not sname:
		return
	probe = frappe.get_doc({"doctype": "Cash Session", "name": sname})
	probe.run_method("validate_session_closure", session_name=sname)


def _assert_no_other_open_session(
	collection_point: str,
	collection_user: str,
	exclude_name: str | None = None,
	for_update: bool = False,
) -> None:
	lock_clause = " FOR UPDATE" if for_update else ""
	exclude_clause = "AND name != %s" if exclude_name else ""

	cp_params = [collection_point] + ([exclude_name] if exclude_name else [])
	point_open = frappe.db.sql(
		f"""
		SELECT name, opened_at
		FROM `tabCash Session`
		WHERE collection_point = %s
			AND docstatus = 1
			AND status = 'Open'
			{exclude_clause}
		ORDER BY name ASC
		LIMIT 1{lock_clause}
		""",
		tuple(cp_params),
		as_dict=True,
	)
	if point_open:
		sess = point_open[0]
		if sess["opened_at"] and not is_session_valid_for_current_day(sess["opened_at"]):
			frappe.throw(
				_(
					"Collection Point {0} still has an unclosed Cash Session ({1}) from {2}. Close that session first before opening a new session."
				).format(collection_point, sess["name"], getdate(sess["opened_at"]))
			)
		frappe.throw(
			_("Collection Point {0} already has an Open Cash Session ({1}).").format(
				collection_point, sess["name"]
			)
		)

	cu_params = [collection_user] + ([exclude_name] if exclude_name else [])
	user_open = frappe.db.sql(
		f"""
		SELECT name, opened_at
		FROM `tabCash Session`
		WHERE collection_user = %s
			AND docstatus = 1
			AND status = 'Open'
			{exclude_clause}
		ORDER BY name ASC
		LIMIT 1{lock_clause}
		""",
		tuple(cu_params),
		as_dict=True,
	)
	if user_open:
		sess = user_open[0]
		if sess["opened_at"] and not is_session_valid_for_current_day(sess["opened_at"]):
			frappe.throw(
				_(
					"Collection User {0} still has an unclosed Cash Session ({1}) from {2}. Close that session first before opening a new session."
				).format(collection_user, sess["name"], getdate(sess["opened_at"]))
			)
		frappe.throw(
			_("Collection User {0} already has an Open Cash Session ({1}).").format(
				collection_user, sess["name"]
			)
		)


class CashSession(DocumentWithProtectedChildren):
	def autoname(self) -> None:
		self.name = next_document_name(self)

	def db_insert(self, *args, **kwargs):
		if self.flags.get("session_opening_auth") is not _SESSION_OPENING_AUTH:
			frappe.throw(
				_(
					"Cash Session records can only be created through the authorized cash session opening procedure."
				),
				frappe.PermissionError,
			)
		return super().db_insert(*args, **kwargs)

	def check_if_latest(self):
		lock_enablement_transition(shared=True)
		if not self.is_new() and cint(frappe.db.get_value(self.doctype, self.name, "docstatus")) == 0:
			lock_and_validate_point_access(
				self.collection_point,
				user=frappe.session.user,
				expected_collection_user=self.collection_user,
			)
			lock_cash_sessions([self.name])
			if self.opening_denominations:
				assert_treasury_enabled(lock_mode="SHARE")
				lock_cash_count_denominations(self.opening_denominations)
		return super().check_if_latest()

	def load_from_db(self):
		if self.flags.for_update:
			lock_enablement_transition(shared=True)
		return super().load_from_db()

	def validate(self) -> None:
		validate_child_row_provenance(self, 'opening_denominations', 'Cash Count Denomination', frozen=self.docstatus in (1, 2))
		validate_child_row_provenance(self, 'closing_denominations', 'Cash Count Denomination', frozen=self.status == 'Closed')
		if self.amended_from:
			frappe.throw(_("Cash Session records cannot be amended."))

		if self.is_new() and self.flags.get("session_opening_auth") is not _SESSION_OPENING_AUTH:
			frappe.throw(
				_(
					"Cash Session records can only be created through the authorized cash session opening procedure."
				),
				frappe.PermissionError,
			)

		if not self.is_new():
			prev = frappe.db.get_value(
				"Cash Session",
				self.name,
				["docstatus", "status"],
				as_dict=True,
			)
			if prev and (cint(prev["docstatus"]) == 1 or prev["status"] in ("Open", "Closed")):
				frappe.throw(
					_("Submitted Cash Session records cannot be edited directly."),
					frappe.PermissionError,
				)

		self._validate_and_prepare_opening(for_update=cint(self.docstatus) == 1)
		self.status = "Draft"
		self.non_cash_summary_json = self.closing_snapshot_json = None
		self.opening_ledger_entry = None
		self.opening_reconciliation_item = None
		self.closing_difference = None
		self.closing_ledger_entry = None
		self.closing_reconciliation_item = None

	def on_submit(self) -> None:
		ctx = self._validate_and_prepare_opening(for_update=True)
		opened_at = self.flags.session_effective_opening
		actor = (frappe.session.user or "").strip() or "Administrator"

		quantum = ctx["quantum"]
		zero = ctx["zero"]
		expected_dec = ctx["expected_opening"]
		counted_dec = ctx["counted_opening"]
		diff_dec = ctx["opening_difference"]
		reason = (self.opening_difference_reason or "").strip() or None

		opening_tle_name = None
		opening_tri_name = None

		if diff_dec < zero:
			shortage = abs(diff_dec).quantize(quantum)
			tle = record_treasury_movement(
				enablement_cycle=self.enablement_cycle,
				container_type="Collection Point",
				container_name=self.collection_point,
				movement_category="Session Difference",
				movement_type="Opening Cash Shortage",
				amount=shortage,
				physical_delta=-shortage,
				posting_date=getdate(opened_at),
				posting_datetime=opened_at,
				cash_session=self.name,
				reference_doctype="Cash Session",
				reference_name=self.name,
				line_key="OPENING_DIFFERENCE",
				idempotency_key=f"CSES-OPEN:{self.name}",
				actor_user=actor,
				remarks=reason,
			)
			tri = create_reconciliation_item(
				enablement_cycle=self.enablement_cycle,
				item_type="Cash Shortage",
				origin_stage="Opening",
				container_type="Collection Point",
				container_name=self.collection_point,
				original_amount=shortage,
				reference_doctype="Cash Session",
				reference_name=self.name,
				treasury_ledger_entry=tle.name,
				reason=reason,
				idempotency_key=f"TRI:CSES-OPEN:{self.name}",
				collection_point=self.collection_point,
				collection_user=self.collection_user,
				cash_session=self.name,
				detected_at=opened_at,
				detected_by=actor,
			)
			opening_tle_name = tle.name
			opening_tri_name = tri.name
		elif diff_dec > zero:
			surplus = diff_dec.quantize(quantum)
			tle = record_treasury_movement(
				enablement_cycle=self.enablement_cycle,
				container_type="Collection Point",
				container_name=self.collection_point,
				movement_category="Session Difference",
				movement_type="Opening Cash Surplus",
				amount=surplus,
				physical_delta=surplus,
				surplus_reserve_delta=surplus,
				posting_date=getdate(opened_at),
				posting_datetime=opened_at,
				cash_session=self.name,
				reference_doctype="Cash Session",
				reference_name=self.name,
				line_key="OPENING_DIFFERENCE",
				idempotency_key=f"CSES-OPEN:{self.name}",
				actor_user=actor,
				remarks=reason,
			)
			tri = create_reconciliation_item(
				enablement_cycle=self.enablement_cycle,
				item_type="Cash Surplus",
				origin_stage="Opening",
				container_type="Collection Point",
				container_name=self.collection_point,
				original_amount=surplus,
				reference_doctype="Cash Session",
				reference_name=self.name,
				treasury_ledger_entry=tle.name,
				reason=reason,
				idempotency_key=f"TRI:CSES-OPEN:{self.name}",
				collection_point=self.collection_point,
				collection_user=self.collection_user,
				cash_session=self.name,
				detected_at=opened_at,
				detected_by=actor,
			)
			opening_tle_name = tle.name
			opening_tri_name = tri.name

		post_balances = get_container_balances(
			container_type="Collection Point",
			container_name=self.collection_point,
			enablement_cycle=self.enablement_cycle,
			for_update=True,
		)

		snapshot = {
			"session_name": self.name,
			"enablement_cycle": self.enablement_cycle,
			"collection_point": self.collection_point,
			"collection_point_name": ctx["cp_row"]["point_name"],
			"collection_user": self.collection_user,
			"operator_user": ctx["cu_row"]["user"],
			"currency": self.currency,
			"currency_precision": self.currency_precision,
			"opened_at": str(opened_at),
			"opened_by_user": actor,
			"opening_count_mode": self.opening_count_mode,
			"expected_opening_cash": str(expected_dec),
			"counted_opening_cash": str(counted_dec),
			"opening_difference": str(diff_dec),
			"opening_difference_reason": reason or "",
			"opening_denominations": _serialize_denomination_rows(self.opening_denominations, quantum),
			"opening_ledger_entry": opening_tle_name,
			"opening_reconciliation_item": opening_tri_name,
			"balances_after_opening": _serialize_balances(post_balances),
		}
		snapshot_str = json.dumps(snapshot, sort_keys=True)

		self.status = "Open"
		self.opened_at = opened_at
		self.opening_ledger_entry = opening_tle_name
		self.opening_reconciliation_item = opening_tri_name
		self.opening_snapshot_json = snapshot_str
		# The native submit already persisted the document and children. Publish
		# the movement links and snapshot from this validated on_submit transition.
		self.db_set(
			{
				"enablement_cycle": self.enablement_cycle,
				"collection_user": self.collection_user,
				"currency": self.currency,
				"currency_precision": self.currency_precision,
				"opening_count_mode": self.opening_count_mode,
				"expected_opening_cash": float(expected_dec),
				"counted_opening_cash": float(counted_dec),
				"opening_difference": float(diff_dec),
				"opening_difference_reason": reason,
				"status": "Open",
				"opened_at": opened_at,
				"opening_ledger_entry": opening_tle_name,
				"opening_reconciliation_item": opening_tri_name,
				"opening_snapshot_json": snapshot_str,
			},
			update_modified=True,
		)
		set_open_collection_point(self.collection_user, self.collection_point)

	def db_update(self):
		if not self.is_new():
			prev = frappe.db.get_value(
				"Cash Session",
				self.name,
				["docstatus", "status"],
				as_dict=True,
				for_update=True,
			)
			if prev and (cint(prev["docstatus"]) == 1 or prev["status"] in ("Open", "Closed")):
				if prev["status"] == "Closed":
					frappe.throw(
						_("Closed Cash Session records are immutable."),
						frappe.PermissionError,
					)
				frappe.throw(
					_("Open Cash Session records can only be updated through session closure."),
					frappe.PermissionError,
				)
		return super().db_update()

	def before_cancel(self) -> None:
		frappe.throw(_("Submitted Cash Session records cannot be cancelled."), frappe.PermissionError)

	def on_trash(self) -> None:
		block_finalized_document_trash(self)
		prev = frappe.db.get_value(
			"Cash Session",
			self.name,
			["docstatus", "status"],
			as_dict=True,
		)
		if prev and (cint(prev["docstatus"]) == 1 or prev["status"] in ("Open", "Closed")):
			frappe.throw(_("Submitted Cash Session records cannot be deleted."), frappe.PermissionError)

	def _validate_and_prepare_opening(self, for_update: bool) -> dict:
		self.collection_point = (self.collection_point or "").strip()
		if not self.collection_point:
			frappe.throw(_("Collection Point is required."))

		# Acquire the operator and point before checking the period and cycle.
		expected_cu = (self.collection_user or "").strip() or None
		cu_row, cp_row = lock_and_validate_point_access(
			self.collection_point,
			user=frappe.session.user,
			expected_collection_user=expected_cu,
		)
		self.collection_user = cu_row["name"]

		if (for_update or self.flags.session_opening_auth is _SESSION_OPENING_AUTH) and not (
			self.flags.session_effective_opening
		):
			opened_at = local_now()
			assert_period_open(getdate(opened_at))
			self.flags.session_effective_opening = opened_at

		active_cycle = assert_treasury_enabled(lock_mode="SHARE")
		assert_active_cycle_currency(active_cycle)
		if self.flags.session_effective_opening:
			opened = self.flags.session_effective_opening
			validate_movement_time(active_cycle, "Collection Point", self.collection_point, getdate(opened), effective_at=opened)
		if self.enablement_cycle and self.enablement_cycle != active_cycle["name"]:
			frappe.throw(
				_(
					"This Cash Session draft belongs to cycle {0}, which is no longer active. Active cycle is {1}."
				).format(self.enablement_cycle, active_cycle["name"])
			)
		self.enablement_cycle = active_cycle["name"]
		self.currency = active_cycle["currency"]
		self.currency_precision = cint(active_cycle["currency_precision"])
		self.opening_count_mode = get_cash_count_mode(current=True)

		_assert_no_other_open_session(
			collection_point=self.collection_point,
			collection_user=self.collection_user,
			exclude_name=self.name if not self.is_new() else None,
			for_update=for_update,
		)

		balances = get_container_balances(
			container_type="Collection Point",
			container_name=self.collection_point,
			enablement_cycle=self.enablement_cycle,
			for_update=for_update,
		)
		if not balances["has_opening_balance"]:
			frappe.throw(
				_(
					"A confirmed Treasury Opening Balance is required for Collection Point {0} in cycle {1} before opening a Cash Session."
				).format(self.collection_point, self.enablement_cycle)
			)

		quantum = Decimal(1).scaleb(-self.currency_precision)
		zero = Decimal("0").quantize(quantum)
		expected_dec = balances["physical_balance"].quantize(quantum)

		raw_counted_dec = _parse_nonnegative_decimal(
			self.counted_opening_cash, quantum, _("Counted Opening Cash")
		)

		if self.opening_count_mode == "By Denomination":
			has_rows = bool(self.opening_denominations)
			if not has_rows:
				if raw_counted_dec > zero:
					frappe.throw(
						_("Opening denomination rows are required in By Denomination mode.")
					)
				counted_dec = zero
			else:
				denom_total = validate_and_compute_denomination_rows(
					self.opening_denominations,
					currency=self.currency,
					count_stage="Opening",
					quantum=quantum,
					allow_empty_zero=True,
				)
				if raw_counted_dec != zero and raw_counted_dec != denom_total:
					frappe.throw(
						_(
							"Counted Opening Cash ({0}) must equal the sum of opening denominations ({1})."
						).format(raw_counted_dec, denom_total)
					)
				counted_dec = denom_total
		else:
			if self.opening_denominations:
				frappe.throw(
					_("Opening denomination rows are only permitted in By Denomination mode.")
				)
			counted_dec = raw_counted_dec

		diff_dec = (counted_dec - expected_dec).quantize(quantum)
		reason = (self.opening_difference_reason or "").strip()
		if diff_dec != zero and len(reason) < 3:
			frappe.throw(
				_(
					"Opening Difference Reason (at least 3 characters) is required when counted opening cash differs from expected cash."
				)
			)

		self.expected_opening_cash = float(expected_dec)
		self.counted_opening_cash = float(counted_dec)
		self.opening_difference = float(diff_dec)
		self.opening_difference_reason = reason or None

		return {
			"cu_row": cu_row,
			"cp_row": cp_row,
			"active_cycle": active_cycle,
			"quantum": quantum,
			"zero": zero,
			"expected_opening": expected_dec,
			"counted_opening": counted_dec,
			"opening_difference": diff_dec,
		}

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		validate_child_row_provenance(self, 'opening_denominations', 'Cash Count Denomination', frozen=self.docstatus in (1, 2))
		validate_child_row_provenance(self, 'closing_denominations', 'Cash Count Denomination', frozen=self.status == 'Closed')


def parse_denominations_payload(raw_payload, label: str = "Denominations") -> list[dict]:
	if raw_payload is None or raw_payload == "":
		return []
	if isinstance(raw_payload, str):
		try:
			parsed = json.loads(raw_payload)
		except ValueError:
			frappe.throw(_("{0} must be valid JSON.").format(label))
	else:
		parsed = raw_payload
	if not isinstance(parsed, list):
		frappe.throw(_("{0} must be a list of denomination rows.").format(label))
	normalized: list[dict] = []
	for item in parsed:
		if not isinstance(item, dict):
			frappe.throw(_("Each denomination entry must be an object."))
		normalized.append(dict(item))
	return normalized


def sync_open_session_non_cash_summary(session_name: str, summary=None, *, receipt=None) -> None:
	"""Owner projection update for informational non-cash receipts on an Open Cash Session.

	Physical cash custody and reconciliation counts are strictly unaffected by non-cash payments;
	closed sessions are immutable and ignore any post-closure informational refresh.
	"""
	sname = (session_name or "").strip()
	from qota.common.transactions import assert_execution_capability

	if not receipt or receipt.doctype != "Payment Receipt" or receipt.cash_session != sname:
		raise frappe.PermissionError
	action = "submit" if cint(receipt.docstatus) == 1 else "cancel"
	cap = assert_execution_capability(receipt, action=action, operation=f"{action}_payment_receipt")
	cap.consume_effect("Cash Session", (sname, summary))
	row = frappe.db.get_value(
		"Cash Session",
		sname,
		["docstatus", "status"],
		as_dict=True, for_update=True,
	)
	if not row or cint(row.docstatus) != 1 or row.status != "Open":
		return
	payload = {
		"total_amount": str(summary.get("total_amount", "0")),
		"by_method": [
			{
				"payment_method": str(entry.get("payment_method") or ""),
				"amount": str(entry.get("amount") or "0"),
			}
			for entry in (summary.get("by_method") or [])
			if isinstance(entry, dict) and entry.get("payment_method")
		],
	}
	# Derived state only. Never invalidate a concurrent closing snapshot.
	frappe.db.sql(
		"""UPDATE `tabCash Session` SET non_cash_summary_json = %s
		   WHERE name = %s AND docstatus = 1 AND status = 'Open'""",
		(json.dumps(payload, sort_keys=True), sname),
	)
	frappe.clear_document_cache("Cash Session", sname)


def _read_session_non_cash_summary(raw_json: str | None, quantum: Decimal, zero: Decimal) -> dict:
	if raw_json:
		try:
			parsed = json.loads(raw_json)
			if isinstance(parsed, dict):
				total_dec = to_decimal(parsed.get("total_amount"), quantum)
				methods: list[dict] = []
				for entry in parsed.get("by_method") or []:
					if isinstance(entry, dict) and entry.get("payment_method"):
						amt = to_decimal(entry.get("amount"), quantum)
						if amt > zero:
							methods.append(
								{
									"payment_method": str(entry["payment_method"]),
									"amount": str(amt),
								}
							)
				return {"total_amount": str(total_dec), "by_method": methods}
		except (TypeError, ValueError):
			pass
	return {"total_amount": str(zero), "by_method": []}


def _summarize_session_movements_and_receipts(doc, quantum: Decimal, zero: Decimal) -> tuple[dict, dict, dict]:
	"""Summarize physical cash movements (from Treasury Ledger Entry) and informational non-cash summary."""
	cash_flows = summarize_session_cash_movements(doc.name, quantum)
	info_non_cash = _read_session_non_cash_summary(doc.get("non_cash_summary_json"), quantum, zero)
	return (
		cash_flows,
		info_non_cash,
		{"count": 0, "total_amount": str(zero)},
	)


@frappe.whitelist(methods=["POST"])
def open_cash_session(
	collection_point: str,
	counted_opening_cash=None,
	opening_denominations=None,
	opening_difference_reason: str | None = None,
	notes: str | None = None,
) -> dict:
	"""Authorized server process creating and opening a Cash Session with native permission checks."""
	actor = (getattr(frappe.session, "user", None) or "").strip()
	if not actor or actor == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	frappe.has_permission("Cash Session", "create", throw=True)

	point_name = (collection_point or "").strip()
	if not point_name:
		frappe.throw(_("Collection Point is required."))
	frappe.has_permission("Collection Point", "read", doc=point_name, throw=True)

	denom_rows = parse_denominations_payload(opening_denominations, _("Opening Denominations"))

	doc = frappe.new_doc("Cash Session")
	doc.owner = actor
	doc.collection_point = point_name
	frappe.has_permission("Cash Session", "submit", doc=doc, throw=True)
	doc.counted_opening_cash = counted_opening_cash if counted_opening_cash not in (None, "") else 0
	doc.opening_difference_reason = (opening_difference_reason or "").strip() or None
	doc.notes = (notes or "").strip() or None
	for item in denom_rows:
		doc.append(
			"opening_denominations",
			{
				"count_stage": "Opening",
				"denomination": item.get("denomination"),
				"quantity": cint(item.get("quantity")),
			},
		)

	doc.flags.session_opening_auth = _SESSION_OPENING_AUTH
	try:
		doc.insert()
		doc.submit()
	finally:
		doc.flags.pop("session_opening_auth", None)

	return {
		"name": doc.name,
		"status": doc.status,
		"opened_at": str(doc.opened_at),
		"collection_point": doc.collection_point,
		"collection_user": doc.collection_user,
		"currency": doc.currency,
		"currency_precision": cint(doc.currency_precision),
		"opening_count_mode": doc.opening_count_mode,
		"expected_opening_cash": float(doc.expected_opening_cash or 0),
		"counted_opening_cash": float(doc.counted_opening_cash or 0),
		"opening_difference": float(doc.opening_difference or 0),
		"opening_ledger_entry": doc.opening_ledger_entry,
		"opening_reconciliation_item": doc.opening_reconciliation_item,
	}


def execute_authorized_session_closure(
	*,
	session_name: str,
	counted_closing_cash=None,
	closing_denominations=None,
	closing_difference_reason: str | None = None,
	notes: str | None = None,
	is_exceptional: bool = False,
	exceptional_closure_reason: str | None = None,
	exceptional_closure_doc: str | None = None,
	exceptional_auth_token=None,
) -> dict:
	"""Shared business logic for both ordinary custodian closure and exceptional supervisory closure."""
	actor = (getattr(frappe.session, "user", None) or "").strip()
	if not actor or actor == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	session_name = (session_name or "").strip()
	if not session_name:
		frappe.throw(_("Cash Session name is required."))
	lock_enablement_transition(shared=True)

	if is_exceptional:
		if exceptional_auth_token is not EXCEPTIONAL_CLOSURE_EXEC_AUTH:
			frappe.throw(
				_(
					"Exceptional Cash Session closures must be executed through Cash Session Exceptional Closure."
				),
				frappe.PermissionError,
			)
		exceptional_reason = (exceptional_closure_reason or "").strip()
		if len(exceptional_reason) < 5:
			frappe.throw(
				_("Exceptional Closure Reason of at least 5 characters is required.")
			)
	else:
		exceptional_reason = None

	meta_row = frappe.db.get_value(
		"Cash Session",
		session_name,
		["name", "collection_point", "collection_user"],
		as_dict=True,
	)
	if not meta_row:
		frappe.throw(_("Cash Session {0} does not exist.").format(session_name))

	# Check the transfer links after the container/session locks, before the cycle.
	if is_exceptional:
		frappe.has_permission("Collection Point", "read", doc=meta_row["collection_point"], throw=True)
		lock_collection_users([meta_row["collection_user"]])
		lock_collection_points([meta_row["collection_point"]])
	else:
		lock_and_validate_point_access(
			meta_row["collection_point"],
			user=actor,
			expected_collection_user=meta_row["collection_user"],
		)
	lock_cash_sessions([session_name])

	# Read the locked, current header. Loading the child table FOR UPDATE
	# would lock empty denomination ranges before inserting the closing count.
	header = frappe.db.get_value("Cash Session", session_name, "*", as_dict=True, for_update=True)
	if not header:
		frappe.throw(_("Cash Session {0} does not exist.").format(session_name))
	doc = frappe.get_doc({"doctype": "Cash Session", **header})
	if cint(doc.docstatus) != 1 or doc.status != "Open":
		frappe.throw(
			_("Cash Session {0} is not Open (current status: {1}).").format(doc.name, doc.status)
		)

	custodian_user = frappe.db.get_value(
		"Collection User", doc.collection_user, "user", for_update=True
	)
	if not is_exceptional:
		if custodian_user != actor:
			frappe.throw(
				_("Only the responsible operator ({0}) can close Cash Session {1}.").format(
					custodian_user or doc.collection_user, doc.name
				),
				frappe.PermissionError,
			)
		doc.check_permission("write")

	assert_no_pending_session_transfers(doc.name)
	closed_at = local_now()
	assert_period_open(getdate(closed_at))
	active_cycle = assert_treasury_enabled(lock_mode="SHARE")
	if doc.enablement_cycle != active_cycle["name"]:
		frappe.throw(
			_(
				"Cash Session {0} belongs to cycle {1}, which does not match active cycle {2}."
			).format(doc.name, doc.enablement_cycle, active_cycle["name"])
		)

	closing_mode = get_cash_count_mode(current=True)
	precision = cint(doc.currency_precision)
	quantum = Decimal(1).scaleb(-precision)
	zero = Decimal("0").quantize(quantum)

	denom_rows = parse_denominations_payload(closing_denominations, _("Closing Denominations"))
	if closing_mode == "By Denomination":
		if denom_rows:
			denom_total = validate_and_compute_denomination_rows(
				denom_rows,
				currency=doc.currency,
				count_stage="Closing",
				quantum=quantum,
				allow_empty_zero=True,
			)
			if counted_closing_cash is not None and str(counted_closing_cash).strip() != "":
				explicit_dec = _parse_nonnegative_decimal(
					counted_closing_cash, quantum, _("Counted Closing Cash")
				)
				if explicit_dec != denom_total:
					frappe.throw(
						_(
							"Counted Closing Cash ({0}) must equal the sum of closing denominations ({1})."
						).format(explicit_dec, denom_total)
					)
			counted_dec = denom_total
		else:
			explicit_dec = _parse_nonnegative_decimal(
				counted_closing_cash, quantum, _("Counted Closing Cash")
			)
			if explicit_dec > zero:
				frappe.throw(_("Closing denomination rows are required in By Denomination mode."))
			counted_dec = zero
	else:
		if denom_rows:
			frappe.throw(_("Closing denomination rows are only permitted in By Denomination mode."))
		if counted_closing_cash is None or str(counted_closing_cash).strip() == "":
			frappe.throw(_("Counted Closing Cash is required."))
		counted_dec = _parse_nonnegative_decimal(
			counted_closing_cash, quantum, _("Counted Closing Cash")
		)

	pre_balances = get_container_balances(
		container_type="Collection Point",
		container_name=doc.collection_point,
		enablement_cycle=doc.enablement_cycle,
		for_update=True,
	)
	expected_dec = pre_balances["physical_balance"].quantize(quantum)
	diff_dec = (counted_dec - expected_dec).quantize(quantum)

	diff_reason = (closing_difference_reason or "").strip() or None
	if diff_dec != zero and (not diff_reason or len(diff_reason) < 3):
		frappe.throw(
			_(
				"Closing Difference Reason (at least 3 characters) is required when counted closing cash differs from expected cash."
			)
		)

	closing_tle_name = None
	closing_tri_name = None

	doc.closing_difference = diff_dec
	if diff_dec != zero:
		# The ledger validates this signed amount against the locked source.
		# Keep the change hooks and their previous header without db_set's
		# child-table reload before taking the ledger series lock.
		doc._doc_before_save = frappe.get_doc({"doctype": doc.doctype, **header})
		doc.run_method("before_change")
		frappe.db.set_value(
			"Cash Session", doc.name, "closing_difference", diff_dec, update_modified=False
		)
		doc.run_method("on_change")

	if diff_dec < zero:
		shortage = abs(diff_dec).quantize(quantum)
		tle = record_treasury_movement(
			enablement_cycle=doc.enablement_cycle,
			container_type="Collection Point",
			container_name=doc.collection_point,
			movement_category="Session Difference",
			movement_type="Closing Cash Shortage",
			amount=shortage,
			physical_delta=-shortage,
			posting_date=getdate(closed_at),
			posting_datetime=closed_at,
			cash_session=doc.name,
			reference_doctype="Cash Session",
			reference_name=doc.name,
			line_key="CLOSING_DIFFERENCE",
			idempotency_key=f"CSES-CLOSE:{doc.name}",
			actor_user=actor,
			remarks=diff_reason,
		)
		tri = create_reconciliation_item(
			enablement_cycle=doc.enablement_cycle,
			item_type="Cash Shortage",
			origin_stage="Closing",
			container_type="Collection Point",
			container_name=doc.collection_point,
			original_amount=shortage,
			reference_doctype="Cash Session",
			reference_name=doc.name,
			treasury_ledger_entry=tle.name,
			reason=diff_reason,
			idempotency_key=f"TRI:CSES-CLOSE:{doc.name}",
			collection_point=doc.collection_point,
			collection_user=doc.collection_user,
			cash_session=doc.name,
			detected_at=closed_at,
			detected_by=actor,
		)
		closing_tle_name = tle.name
		closing_tri_name = tri.name
	elif diff_dec > zero:
		surplus = diff_dec.quantize(quantum)
		tle = record_treasury_movement(
			enablement_cycle=doc.enablement_cycle,
			container_type="Collection Point",
			container_name=doc.collection_point,
			movement_category="Session Difference",
			movement_type="Closing Cash Surplus",
			amount=surplus,
			physical_delta=surplus,
			surplus_reserve_delta=surplus,
			posting_date=getdate(closed_at),
			posting_datetime=closed_at,
			cash_session=doc.name,
			reference_doctype="Cash Session",
			reference_name=doc.name,
			line_key="CLOSING_DIFFERENCE",
			idempotency_key=f"CSES-CLOSE:{doc.name}",
			actor_user=actor,
			remarks=diff_reason,
		)
		tri = create_reconciliation_item(
			enablement_cycle=doc.enablement_cycle,
			item_type="Cash Surplus",
			origin_stage="Closing",
			container_type="Collection Point",
			container_name=doc.collection_point,
			original_amount=surplus,
			reference_doctype="Cash Session",
			reference_name=doc.name,
			treasury_ledger_entry=tle.name,
			reason=diff_reason,
			idempotency_key=f"TRI:CSES-CLOSE:{doc.name}",
			collection_point=doc.collection_point,
			collection_user=doc.collection_user,
			cash_session=doc.name,
			detected_at=closed_at,
			detected_by=actor,
		)
		closing_tle_name = tle.name
		closing_tri_name = tri.name

	post_balances = get_container_balances(
		container_type="Collection Point",
		container_name=doc.collection_point,
		enablement_cycle=doc.enablement_cycle,
		for_update=True,
	)

	serialized_items = get_reconciliation_items_summary(
		[doc.opening_reconciliation_item, closing_tri_name],
		quantum,
	)

	point_name = (
		frappe.db.get_value("Collection Point", doc.collection_point, "point_name")
		or doc.collection_point
	)
	opening_diff_dec = to_decimal(doc.opening_difference, quantum)
	cash_flows, info_non_cash, pending_verif = _summarize_session_movements_and_receipts(
		doc, quantum, zero
	)

	closing_snapshot = {
		"session_metadata": {
			"session_name": doc.name,
			"enablement_cycle": doc.enablement_cycle,
			"collection_point": doc.collection_point,
			"collection_point_name": point_name,
			"collection_user": doc.collection_user,
			"operator_user": custodian_user,
			"currency": doc.currency,
			"currency_precision": precision,
			"opened_at": str(doc.opened_at) if doc.opened_at else "",
			"closed_at": str(closed_at),
		},
		"opening_summary": {
			"opening_count_mode": doc.opening_count_mode,
			"expected_opening_cash": str(to_decimal(doc.expected_opening_cash, quantum)),
			"counted_opening_cash": str(to_decimal(doc.counted_opening_cash, quantum)),
			"opening_difference": str(opening_diff_dec),
			"opening_difference_reason": doc.opening_difference_reason or "",
			"opening_ledger_entry": doc.opening_ledger_entry,
			"opening_reconciliation_item": doc.opening_reconciliation_item,
		},
		"cash_movements_summary": {
			**cash_flows,
			"session_differences": {
				"opening_difference": str(opening_diff_dec),
				"closing_difference": str(diff_dec),
			},
		},
		"informational_non_cash_summary": info_non_cash,
		"pending_verifications_summary": pending_verif,
		"reconciliation_items": serialized_items,
		"closing_count": {
			"closing_count_mode": closing_mode,
			"expected_closing_cash": str(expected_dec),
			"counted_closing_cash": str(counted_dec),
			"closing_difference": str(diff_dec),
			"closing_difference_reason": diff_reason or "",
			"closing_ledger_entry": closing_tle_name,
			"closing_reconciliation_item": closing_tri_name,
		},
		"closing_denominations": _serialize_denomination_rows(denom_rows, quantum),
		"balances_after_closing": _serialize_balances(post_balances),
		"closure_audit": {
			"closed_at": str(closed_at),
			"closed_by_user": actor,
			"is_exceptional_closure": 1 if is_exceptional else 0,
			"exceptional_closure": exceptional_closure_doc or "",
			"exceptional_closure_reason": exceptional_reason or "",
			"notes": (notes if notes is not None else doc.notes) or "",
		},
	}
	closing_snapshot_str = json.dumps(closing_snapshot, sort_keys=True)

	# Persist closing denomination rows while session is still Open using private child auth token.
	for idx, row_data in enumerate(denom_rows, start=1):
		child = doc.append("closing_denominations", {})
		child.parent = doc.name
		child.parenttype = "Cash Session"
		child.parentfield = "closing_denominations"
		child.idx = idx
		child.docstatus = 1
		child.count_stage = "Closing"
		child.denomination = row_data["denomination"]
		child.denomination_type = row_data["denomination_type"]
		child.denomination_value = row_data["denomination_value"]
		child.quantity = row_data["quantity"]
		child.subtotal = row_data["subtotal"]
		child.flags.cash_count_write_auth = CASH_COUNT_WRITE_AUTH
		try:
			with doc._child_writes():
				child.db_insert()
		finally:
			child.flags.pop("cash_count_write_auth", None)

	closing_fields = {
		"status": "Closed",
		"closed_at": closed_at,
		"closed_by_user": actor,
		"is_exceptional_closure": 1 if is_exceptional else 0,
		"exceptional_closure": exceptional_closure_doc,
		"exceptional_closure_reason": exceptional_reason,
		"closing_count_mode": closing_mode,
		"expected_closing_cash": expected_dec,
		"counted_closing_cash": counted_dec,
		"closing_difference_reason": diff_reason,
		"closing_ledger_entry": closing_tle_name,
		"closing_reconciliation_item": closing_tri_name,
		"closing_snapshot_json": closing_snapshot_str,
	}
	if diff_dec == zero:
		closing_fields["closing_difference"] = diff_dec
	if notes is not None:
		closing_fields["notes"] = (notes or "").strip() or None

	# Complete the authorized transition on the locked header. A document save
	# would revisit submitted state and children and coerce currency to floats.
	doc.update(closing_fields)
	frappe.db.set_value("Cash Session", doc.name, closing_fields, update_modified=False)
	set_open_collection_point(doc.collection_user, None, expected_current=doc.collection_point)

	return {
		"name": doc.name,
		"status": doc.status,
		"enablement_cycle": doc.enablement_cycle,
		"collection_point": doc.collection_point,
		"collection_user": doc.collection_user,
		"custodian_user": custodian_user,
		"currency": doc.currency,
		"currency_precision": precision,
		"closed_at": closed_at,
		"closed_by_user": actor,
		"is_exceptional_closure": doc.is_exceptional_closure,
		"exceptional_closure": exceptional_closure_doc,
		"closing_count_mode": closing_mode,
		"expected_closing_cash": expected_dec,
		"counted_closing_cash": counted_dec,
		"closing_difference": diff_dec,
		"closing_ledger_entry": closing_tle_name,
		"closing_reconciliation_item": closing_tri_name,
		"denom_rows": denom_rows,
	}


def bind_exceptional_closure_document(
	session_name: str,
	exceptional_closure_name: str,
	*,
	auth_token,
) -> None:
	"""Attach the submitted Cash Session Exceptional Closure identity to its already-locked closed session."""
	if auth_token is not EXCEPTIONAL_CLOSURE_EXEC_AUTH:
		frappe.throw(
			_("Unauthorized binding of Cash Session Exceptional Closure."),
			frappe.PermissionError,
		)
	row = frappe.db.get_value(
		"Cash Session",
		session_name,
		["name", "status", "is_exceptional_closure", "exceptional_closure", "closing_snapshot_json"],
		as_dict=True,
		for_update=True,
	)
	if not row or row["status"] != "Closed" or not cint(row["is_exceptional_closure"]):
		frappe.throw(_("Cash Session {0} is not closed exceptionally.").format(session_name))
	if row["exceptional_closure"] and row["exceptional_closure"] != exceptional_closure_name:
		frappe.throw(
			_("Cash Session {0} is already linked to exceptional closure {1}.").format(
				session_name, row["exceptional_closure"]
			)
		)
	updates = {"exceptional_closure": exceptional_closure_name}
	if row.get("closing_snapshot_json"):
		try:
			snap = json.loads(row["closing_snapshot_json"])
			if isinstance(snap, dict) and isinstance(snap.get("closure_audit"), dict):
				snap["closure_audit"]["exceptional_closure"] = exceptional_closure_name
				updates["closing_snapshot_json"] = json.dumps(snap, sort_keys=True)
		except (TypeError, ValueError):
			pass
	frappe.db.set_value("Cash Session", session_name, updates, update_modified=False)


@frappe.whitelist(methods=["POST"])
def close_session(
	session_name: str,
	counted_closing_cash=None,
	closing_denominations=None,
	closing_difference_reason: str | None = None,
	notes: str | None = None,
) -> dict:
	"""Close an Open Cash Session directly by its responsible Collection User."""
	res = execute_authorized_session_closure(
		session_name=session_name,
		counted_closing_cash=counted_closing_cash,
		closing_denominations=closing_denominations,
		closing_difference_reason=closing_difference_reason,
		notes=notes,
		is_exceptional=False,
	)
	return {
		"name": res["name"],
		"status": res["status"],
		"closed_at": str(res["closed_at"]),
		"closed_by_user": res["closed_by_user"],
		"collection_user": res["collection_user"],
		"is_exceptional_closure": res["is_exceptional_closure"],
		"closing_count_mode": res["closing_count_mode"],
		"expected_closing_cash": float(res["expected_closing_cash"]),
		"counted_closing_cash": float(res["counted_closing_cash"]),
		"closing_difference": float(res["closing_difference"]),
		"closing_ledger_entry": res["closing_ledger_entry"],
		"closing_reconciliation_item": res["closing_reconciliation_item"],
	}


def get_and_lock_active_cash_session(
	collection_point: str | None = None,
	user: str | None = None,
	*,
	require_current_day: bool = True,
	additional_points: Iterable[str] = (),
	bank_accounts: Iterable[str] = (),
	treasury_accounts: Iterable[str] = (),
	current: bool = False,
) -> Document:
	"""Lock the operator, involved points, session, accounts and active cycle in order."""
	lock_enablement_transition(shared=True)
	cu_row = get_collection_user_for_user(user=user, require_enabled=True, for_update=True)

	if collection_point:
		point_name = collection_point.strip()
	else:
		# Read the point from the locked operator row before locking any session.
		# The fallback serves sessions already open when the point field was added.
		point_name = cu_row.get("open_collection_point") or frappe.db.get_value(
			"Cash Session",
			{"collection_user": cu_row["name"], "docstatus": 1, "status": "Open"},
			"collection_point",
		)
		if not point_name:
			frappe.throw(
				_("No Open Cash Session was found for Collection User {0}.").format(cu_row["name"])
			)

	if additional_points:
		lock_collection_points({point_name, *additional_points})
	lock_and_validate_point_access(
		point_name,
		user=user or frappe.session.user,
		expected_collection_user=cu_row["name"],
	)

	sessions = frappe.db.sql(
		f"""
		SELECT name
		FROM `tabCash Session`
		WHERE collection_point = %s
			AND collection_user = %s
			AND docstatus = 1
			AND status = 'Open'
		ORDER BY name ASC
		LIMIT 1
		{"FOR UPDATE" if current else ""}
		""",
		(point_name, cu_row["name"]),
	)
	if not sessions:
		frappe.throw(
			_("No Open Cash Session was found for Collection User {0} at Collection Point {1}.").format(
				cu_row["name"], point_name
			)
		)
	session_name = sessions[0][0]
	lock_cash_sessions([session_name])
	if bank_accounts:
		lock_bank_accounts(bank_accounts)
	if treasury_accounts:
		lock_treasury_accounts(treasury_accounts)
	active_cycle = assert_treasury_enabled(lock_mode="SHARE")

	doc = frappe.get_doc("Cash Session", session_name, for_update=True)
	if cint(doc.docstatus) != 1 or doc.status != "Open":
		frappe.throw(_("Cash Session {0} is no longer Open.").format(session_name))
	if doc.enablement_cycle != active_cycle["name"]:
		frappe.throw(
			_("Cash Session {0} does not belong to the active enablement cycle {1}.").format(
				session_name, active_cycle["name"]
			)
		)
	if require_current_day and not is_session_valid_for_current_day(doc.opened_at):
		frappe.throw(
			_(
				"Cash Session {0} at Collection Point {1} was opened on {2}, before the current institutional date ({3}). Close that session with a real cash count and open a new session for today before recording payments."
			).format(doc.name, doc.collection_point, getdate(doc.opened_at), local_today())
		)
	if current:
		# These immutable link names were validated by current, locked reads.
		# Make them visible to native link validation even with an older snapshot.
		for doctype, name in (
			("Cash Session", doc.name),
			("Collection Point", doc.collection_point),
			("Treasury Enablement Cycle", doc.enablement_cycle),
		):
			frappe.db.value_cache[doctype][name][("name",)] = [frappe._dict(name=name)]
	return doc


@frappe.whitelist(methods=["GET"])
def get_operator_cash_session_status() -> dict:
	"""Return the authenticated operator's Treasury Cash Session readiness state for Collections Desk."""
	user = (getattr(frappe.session, "user", None) or "").strip()
	if not user or user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	if not is_treasury_enabled():
		return {
			"treasury_enabled": False,
			"state": "disabled",
			"session": None,
			"available_points": [],
		}

	active_cycle = assert_treasury_enabled(lock_mode="SHARE")
	cu_row = frappe.db.get_value(
		"Collection User", {"user": user}, ["name", "enabled"], as_dict=True
	)
	if not cu_row or not cint(cu_row["enabled"]):
		return {
			"treasury_enabled": True,
			"state": "not_authorized",
			"reason": _("User {0} is not enrolled as an enabled Collection User.").format(user),
			"session": None,
			"available_points": [],
		}

	open_row = frappe.db.get_value(
		"Cash Session",
		{"collection_user": cu_row["name"], "docstatus": 1, "status": "Open"},
		["name", "collection_point", "opened_at", "currency", "currency_precision"],
		as_dict=True,
	)
	if open_row:
		point_title = (
			frappe.db.get_value("Collection Point", open_row["collection_point"], "point_name")
			or open_row["collection_point"]
		)
		valid_today = is_session_valid_for_current_day(open_row["opened_at"])
		return {
			"treasury_enabled": True,
			"state": "open_valid" if valid_today else "open_stale",
			"collection_user": cu_row["name"],
			"institutional_today": str(local_today()),
			"session": {
				"name": open_row["name"],
				"collection_point": open_row["collection_point"],
				"collection_point_name": point_title,
				"opened_at": str(open_row["opened_at"]),
				"opened_date": str(getdate(open_row["opened_at"])),
				"currency": open_row["currency"],
				"currency_precision": cint(open_row["currency_precision"]),
			},
			"available_points": [],
		}

	# List enabled Collection Points accessible to this operator that do not currently have an Open session.
	points = get_operator_accessible_points(cu_row["name"], user=user)
	available_points: list[dict] = []
	for pt in points:
		other_open = frappe.db.get_value(
			"Cash Session",
			{"collection_point": pt["name"], "docstatus": 1, "status": "Open"},
			"name",
		)
		balances = get_container_balances(
			container_type="Collection Point",
			container_name=pt["name"],
			enablement_cycle=active_cycle["name"],
			for_update=False,
		)
		available_points.append(
			{
				"name": pt["name"],
				"point_name": pt["point_name"],
				"location": pt["location"] or "",
				"has_opening_balance": bool(balances["has_opening_balance"]),
				"occupied_by_session": other_open or None,
			}
		)

	probe_session = frappe.new_doc("Cash Session")
	probe_session.owner = user
	can_open = frappe.has_permission("Cash Session", "create", user=user) and frappe.has_permission(
		"Cash Session", "submit", doc=probe_session, user=user
	)
	ready_points = [
		p for p in available_points if p["has_opening_balance"] and not p["occupied_by_session"]
	]
	if not can_open or not ready_points:
		reason = _("No authorized Collection Point is currently ready to open a Cash Session.")
		if not can_open:
			reason = _("User {0} does not have permission to open Cash Sessions.").format(user)
		return {
			"treasury_enabled": True,
			"state": "not_authorized",
			"reason": reason,
			"collection_user": cu_row["name"],
			"session": None,
			"available_points": available_points,
		}

	return {
		"treasury_enabled": True,
		"state": "none",
		"collection_user": cu_row["name"],
		"institutional_today": str(local_today()),
		"session": None,
		"available_points": ready_points,
	}


@frappe.whitelist(methods=["GET"])
def get_cash_session_opening_context(collection_point: str) -> dict:
	"""Return validated opening context for the Cash Session opening procedure."""
	user = (getattr(frappe.session, "user", None) or "").strip()
	if not user or user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Cash Session", "create", throw=True)

	active_cycle = assert_treasury_enabled(lock_mode="SHARE")
	cu_row, cp_row = lock_and_validate_point_access(collection_point, user=user)
	balances = get_container_balances(
		container_type="Collection Point",
		container_name=cp_row["name"],
		enablement_cycle=active_cycle["name"],
		for_update=False,
	)
	mode = get_cash_count_mode()
	denominations = (
		get_active_denominations(active_cycle["currency"], active_cycle["currency_precision"])
		if mode == "By Denomination"
		else []
	)
	return {
		"enablement_cycle": active_cycle["name"],
		"collection_point": cp_row["name"],
		"collection_point_name": cp_row["point_name"],
		"collection_user": cu_row["name"],
		"currency": active_cycle["currency"],
		"currency_precision": cint(active_cycle["currency_precision"]),
		"opening_count_mode": mode,
		"expected_opening_cash": float(balances["physical_balance"]),
		"has_opening_balance": balances["has_opening_balance"],
		"denominations": denominations,
	}


@frappe.whitelist(methods=["GET"])
def get_cash_session_closing_context(session_name: str) -> dict:
	"""Return validated closing context for an Open Cash Session or Cash Session Exceptional Closure."""
	user = (getattr(frappe.session, "user", None) or "").strip()
	if not user or user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	doc = frappe.get_doc("Cash Session", session_name)
	doc.check_permission("read")
	custodian_user = frappe.db.get_value("Collection User", doc.collection_user, "user")
	can_close_ordinary = (
		custodian_user == user
		and doc.has_permission("write")
		and cint(doc.docstatus) == 1
		and doc.status == "Open"
	)
	can_close_exceptional = (
		cint(doc.docstatus) == 1
		and doc.status == "Open"
		and frappe.db.exists("DocType", "Cash Session Exceptional Closure")
		and frappe.has_permission("Cash Session Exceptional Closure", "create", user=user)
		and frappe.has_permission("Cash Session Exceptional Closure", "submit", user=user)
		and frappe.has_permission("Collection Point", "read", doc=doc.collection_point, user=user)
	)
	if not (can_close_ordinary or can_close_exceptional):
		return {
			"session_name": doc.name,
			"can_close_ordinary": False,
			"can_close_exceptional": False,
		}

	balances = get_container_balances(
		container_type="Collection Point",
		container_name=doc.collection_point,
		enablement_cycle=doc.enablement_cycle,
		for_update=False,
	)
	mode = get_cash_count_mode()
	denominations = (
		get_active_denominations(doc.currency, doc.currency_precision)
		if mode == "By Denomination"
		else []
	)
	return {
		"session_name": doc.name,
		"enablement_cycle": doc.enablement_cycle,
		"collection_point": doc.collection_point,
		"collection_user": doc.collection_user,
		"custodian_user": custodian_user,
		"currency": doc.currency,
		"currency_precision": cint(doc.currency_precision),
		"closing_count_mode": mode,
		"expected_closing_cash": float(balances["physical_balance"]),
		"can_close_ordinary": bool(can_close_ordinary),
		"can_close_exceptional": bool(can_close_exceptional),
		"denominations": denominations,
	}


def on_before_treasury_disable_account_locks(doc, method=None) -> None:
	"""Lock any Open Cash Sessions at canonical level L10 before Bank/Treasury Account locks."""
	frappe.db.get_values(
		"Cash Session",
		filters={"docstatus": 1, "status": "Open"},
		fieldname="name",
		order_by="name asc",
		for_update=True,
		pluck=True,
	)


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	count = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabCash Session`
		WHERE docstatus = 1 AND status = 'Open'
		LOCK IN SHARE MODE""",
	)[0][0]
	reason = _("Open cash sessions ({0})").format(count)
	seal.record("Cash Session", ok=not count, reason=reason)


def on_collection_point_state_validation(
	doc, method=None, *, new_assigned: list[str] | None = None
) -> None:
	"""Owner gate protecting Open Cash Sessions when a Collection Point is disabled or unassigned."""
	open_sessions = frappe.db.sql(
		"""
		SELECT name, collection_user
		FROM `tabCash Session`
		WHERE collection_point = %s
			AND docstatus = 1
			AND status = 'Open'
		ORDER BY name ASC
		LIMIT 1
		FOR UPDATE
		""",
		(doc.name,),
		as_dict=True,
	)
	if not open_sessions:
		return
	session = open_sessions[0]
	if not cint(doc.enabled):
		frappe.throw(
			_("Cannot disable Collection Point {0} while Cash Session {1} is Open.").format(
				doc.name, session["name"]
			)
		)
	assigned_set = set(new_assigned or ())
	if doc.access_mode == "Restricted Access" and session["collection_user"] not in assigned_set:
		frappe.throw(
			_(
				"Cannot remove access for Collection User {0} while Cash Session {1} is Open on Collection Point {2}."
			).format(session["collection_user"], session["name"], doc.name)
		)


def on_collection_point_trash(doc, method=None) -> None:
	"""Veto deleting a Collection Point referenced by any Cash Session."""
	rows = frappe.db.sql(
		"SELECT name FROM `tabCash Session` WHERE collection_point = %s LIMIT 1 LOCK IN SHARE MODE",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Collection Point {0} because it is referenced by Cash Session {1}.").format(
				doc.name, rows[0][0]
			)
		)


def on_collection_user_disable_validation(doc, method=None) -> None:
	"""Veto disabling a Collection User while an Open Cash Session exists for that operator."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabCash Session`
		WHERE collection_user = %s
			AND docstatus = 1
			AND status = 'Open'
		ORDER BY name ASC
		LIMIT 1
		FOR UPDATE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot disable Collection User {0} while Cash Session {1} is Open.").format(
				doc.name, rows[0][0]
			)
		)


def on_collection_user_trash(doc, method=None) -> None:
	"""Veto deleting a Collection User referenced by any Cash Session."""
	rows = frappe.db.sql(
		"SELECT name FROM `tabCash Session` WHERE collection_user = %s LIMIT 1 LOCK IN SHARE MODE",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Collection User {0} because it is referenced by Cash Session {1}.").format(
				doc.name, rows[0][0]
			)
		)
