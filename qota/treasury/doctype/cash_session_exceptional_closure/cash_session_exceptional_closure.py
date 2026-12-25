# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Independent supervisory closure document for Open Cash Sessions when the original custodian is unavailable."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.utils import cint

from qota.treasury.doctype.cash_count_denomination.cash_count_denomination import (
	CASH_COUNT_WRITE_AUTH,
)
from qota.treasury.doctype.cash_session.cash_session import (
	EXCEPTIONAL_CLOSURE_EXEC_AUTH,
	assert_no_pending_session_transfers,
	bind_exceptional_closure_document,
	execute_authorized_session_closure,
	lock_cash_sessions,
)
from qota.collections.doctype.collection_point.collection_point import lock_collection_points
from qota.collections.doctype.collection_user.collection_user import lock_collection_users
from qota.treasury.doctype.currency_denomination.currency_denomination import (
	lock_cash_count_denominations,
	validate_and_compute_denomination_rows,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import get_container_balances
from qota.treasury.doctype.treasury_settings.treasury_settings import (
	assert_treasury_enabled,
	get_cash_count_mode,
)
from qota.common.naming import next_document_name
from qota.common.transactions import DocumentWithProtectedChildren, block_document_rename, block_finalized_document_trash, validate_child_row_provenance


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


class CashSessionExceptionalClosure(DocumentWithProtectedChildren):
	def autoname(self) -> None:
		self.name = next_document_name(self)

	def check_if_latest(self):
		preclosed = self.flags.get("_preclosed_session")
		if isinstance(preclosed, tuple) and len(preclosed) == 2 and preclosed[0] is EXCEPTIONAL_CLOSURE_EXEC_AUTH:
			return super().check_if_latest()
		submitting = cint(self.docstatus) == 1
		if submitting or (
			not self.is_new() and cint(frappe.db.get_value(self.doctype, self.name, "docstatus")) == 0
		):
			session_meta = frappe.db.get_value(
				"Cash Session",
				self.cash_session,
				["collection_point", "collection_user"],
				as_dict=True,
			)
			assert_treasury_enabled(lock_mode="SHARE")
			if session_meta:
				lock_collection_users([session_meta["collection_user"]])
				lock_collection_points([session_meta["collection_point"]])
				lock_cash_sessions([self.cash_session])
				if submitting:
					assert_no_pending_session_transfers(self.cash_session)
			if self.closing_denominations:
				assert_treasury_enabled(lock_mode="SHARE")
				lock_cash_count_denominations(self.closing_denominations)
		return super().check_if_latest()

	def validate(self) -> None:
		validate_child_row_provenance(self, 'closing_denominations', 'Cash Count Denomination', frozen=self.docstatus in (1, 2))
		if self.amended_from:
			frappe.throw(_("Cash Session Exceptional Closure records cannot be amended."))

		if not self.is_new():
			prev_docstatus = cint(frappe.db.get_value(self.doctype, self.name, "docstatus"))
			if prev_docstatus == 1:
				frappe.throw(
					_("Submitted Cash Session Exceptional Closure records are immutable."),
					frappe.PermissionError,
				)

		self.cash_session = (self.cash_session or "").strip()
		if not self.cash_session:
			frappe.throw(_("Cash Session is required."))

		self.reason = (self.reason or "").strip()
		if len(self.reason) < 5:
			frappe.throw(_("Exceptional Closure Reason of at least 5 characters is required."))

		preclosed = self.flags.get("_preclosed_session")
		if (
			isinstance(preclosed, tuple)
			and len(preclosed) == 2
			and preclosed[0] is EXCEPTIONAL_CLOSURE_EXEC_AUTH
		):
			res = preclosed[1]
			self.enablement_cycle = res["enablement_cycle"]
			self.collection_point = res["collection_point"]
			self.original_collection_user = res["collection_user"]
			self.custodian_user = res["custodian_user"]
			self.closed_by_user = res["closed_by_user"]
			self.effective_at = res["closed_at"]
			self.currency = res["currency"]
			self.currency_precision = cint(res["currency_precision"])
			self.closing_count_mode = res["closing_count_mode"]
			self.expected_closing_cash = res["expected_closing_cash"]
			self.counted_closing_cash = res["counted_closing_cash"]
			self.closing_difference = res["closing_difference"]
			self.closing_ledger_entry = res["closing_ledger_entry"]
			self.closing_reconciliation_item = res["closing_reconciliation_item"]
			quantum = Decimal(1).scaleb(-self.currency_precision)
			if self.closing_denominations:
				validate_and_compute_denomination_rows(
					self.closing_denominations,
					currency=self.currency,
					count_stage="Closing",
					quantum=quantum,
					allow_empty_zero=True,
				)
			for row in self.closing_denominations or []:
				row.flags.cash_count_write_auth = CASH_COUNT_WRITE_AUTH
			return

		session = frappe.db.get_value(
			"Cash Session",
			self.cash_session,
			[
				"name",
				"docstatus",
				"status",
				"enablement_cycle",
				"collection_point",
				"collection_user",
				"currency",
				"currency_precision",
			],
			as_dict=True,
			for_update=cint(self.docstatus) == 1,
		)
		if not session:
			frappe.throw(_("Cash Session {0} does not exist.").format(self.cash_session))
		if cint(session["docstatus"]) != 1 or session["status"] != "Open":
			frappe.throw(
				_("Cash Session {0} is not Open (current status: {1}).").format(
					self.cash_session, session["status"]
				)
			)

		frappe.has_permission("Collection Point", "read", doc=session["collection_point"], throw=True)
		active_cycle = assert_treasury_enabled(lock_mode="SHARE")
		if session["enablement_cycle"] != active_cycle["name"]:
			frappe.throw(
				_(
					"Cash Session {0} belongs to cycle {1}, which does not match active cycle {2}."
				).format(self.cash_session, session["enablement_cycle"], active_cycle["name"])
			)

		custodian_user = frappe.db.get_value(
			"Collection User", session["collection_user"], "user"
		)
		self.enablement_cycle = session["enablement_cycle"]
		self.collection_point = session["collection_point"]
		self.original_collection_user = session["collection_user"]
		self.custodian_user = custodian_user
		self.currency = session["currency"]
		self.currency_precision = cint(session["currency_precision"])
		self.closing_count_mode = get_cash_count_mode(current=True)

		precision = self.currency_precision
		quantum = Decimal(1).scaleb(-precision)
		zero = Decimal("0").quantize(quantum)

		balances = get_container_balances(
			container_type="Collection Point",
			container_name=self.collection_point,
			enablement_cycle=self.enablement_cycle,
			for_update=False,
		)
		expected_dec = balances["physical_balance"].quantize(quantum)

		if self.closing_count_mode == "By Denomination":
			if self.closing_denominations:
				denom_total = validate_and_compute_denomination_rows(
					self.closing_denominations,
					currency=self.currency,
					count_stage="Closing",
					quantum=quantum,
					allow_empty_zero=True,
				)
				raw_counted = _parse_nonnegative_decimal(
					self.counted_closing_cash, quantum, _("Counted Closing Cash")
				)
				if raw_counted != zero and raw_counted != denom_total:
					frappe.throw(
						_(
							"Counted Closing Cash ({0}) must equal the sum of closing denominations ({1})."
						).format(raw_counted, denom_total)
					)
				counted_dec = denom_total
			else:
				raw_counted = _parse_nonnegative_decimal(
					self.counted_closing_cash, quantum, _("Counted Closing Cash")
				)
				if raw_counted > zero:
					frappe.throw(_("Closing denomination rows are required in By Denomination mode."))
				counted_dec = zero
		else:
			if self.closing_denominations:
				frappe.throw(_("Closing denomination rows are only permitted in By Denomination mode."))
			counted_dec = _parse_nonnegative_decimal(
				self.counted_closing_cash, quantum, _("Counted Closing Cash")
			)

		diff_dec = (counted_dec - expected_dec).quantize(quantum)
		diff_reason = (self.closing_difference_reason or "").strip()
		if diff_dec != zero and len(diff_reason) < 3:
			frappe.throw(
				_(
					"Closing Difference Reason (at least 3 characters) is required when counted closing cash differs from expected cash."
				)
			)

		self.expected_closing_cash = expected_dec
		self.counted_closing_cash = counted_dec
		self.closing_difference = diff_dec
		self.closing_difference_reason = diff_reason or None
		if cint(self.docstatus) == 1:
			for row in self.closing_denominations or []:
				row.flags.cash_count_write_auth = CASH_COUNT_WRITE_AUTH

	def on_submit(self) -> None:
		frappe.has_permission("Cash Session Exceptional Closure", "submit", doc=self, throw=True)
		preclosed = self.flags.get("_preclosed_session")
		if (
			isinstance(preclosed, tuple)
			and len(preclosed) == 2
			and preclosed[0] is EXCEPTIONAL_CLOSURE_EXEC_AUTH
		):
			res = preclosed[1]
			bind_exceptional_closure_document(
				self.cash_session,
				self.name,
				auth_token=EXCEPTIONAL_CLOSURE_EXEC_AUTH,
			)
		else:
			denom_payload = [
				{"denomination": row.denomination, "quantity": cint(row.quantity)}
				for row in (self.closing_denominations or [])
			]
			res = execute_authorized_session_closure(
				session_name=self.cash_session,
				counted_closing_cash=None if self.closing_count_mode == "By Denomination" else self.counted_closing_cash,
				closing_denominations=denom_payload if self.closing_count_mode == "By Denomination" else None,
				closing_difference_reason=self.closing_difference_reason,
				notes=self.notes,
				is_exceptional=True,
				exceptional_closure_reason=self.reason,
				exceptional_closure_doc=self.name,
				exceptional_auth_token=EXCEPTIONAL_CLOSURE_EXEC_AUTH,
			)
		fields = {
			"closed_by_user": res["closed_by_user"],
			"effective_at": res["closed_at"],
			"closing_count_mode": res["closing_count_mode"],
			"expected_closing_cash": res["expected_closing_cash"],
			"counted_closing_cash": res["counted_closing_cash"],
			"closing_difference": res["closing_difference"],
			"closing_ledger_entry": res["closing_ledger_entry"],
			"closing_reconciliation_item": res["closing_reconciliation_item"],
		}
		self.update(fields)
		frappe.db.set_value(self.doctype, self.name, fields, update_modified=False)

	def db_update(self):
		if not self.is_new():
			prev = frappe.db.get_value(self.doctype, self.name, "docstatus", for_update=True)
			if cint(prev) == 1:
				frappe.throw(
					_("Submitted Cash Session Exceptional Closure records are immutable."),
					frappe.PermissionError,
				)
		return super().db_update()

	def db_set(self, fieldname, value=None, *args, **kwargs):
		prev = frappe.db.get_value(self.doctype, self.name, "docstatus", for_update=True)
		if cint(prev) == 1:
			frappe.throw(
				_("Submitted Cash Session Exceptional Closure records are immutable."),
				frappe.PermissionError,
			)
		return super().db_set(fieldname, value, *args, **kwargs)

	def before_cancel(self) -> None:
		frappe.throw(
			_("Submitted Cash Session Exceptional Closure records cannot be cancelled."),
			frappe.PermissionError,
		)

	def on_trash(self) -> None:
		block_finalized_document_trash(self)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		validate_child_row_provenance(self, 'closing_denominations', 'Cash Count Denomination', frozen=self.docstatus in (1, 2))


@frappe.whitelist(methods=["POST"])
def close_session_exceptionally(
	session_name: str,
	exceptional_closure_reason: str,
	counted_closing_cash=None,
	closing_denominations=None,
	closing_difference_reason: str | None = None,
	notes: str | None = None,
) -> dict:
	"""Native owner entrypoint executing an exceptional Cash Session closure via Cash Session Exceptional Closure."""
	actor = (getattr(frappe.session, "user", None) or "").strip()
	if not actor or actor == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	clean_session = (session_name or "").strip()
	if not clean_session:
		frappe.throw(_("Cash Session is required."))
	clean_reason = (exceptional_closure_reason or "").strip()
	if len(clean_reason) < 5:
		frappe.throw(_("Exceptional Closure Reason of at least 5 characters is required."))

	frappe.has_permission("Cash Session Exceptional Closure", "create", throw=True)
	session_meta = frappe.db.get_value(
		"Cash Session",
		clean_session,
		["collection_point", "collection_user"],
		as_dict=True,
	)
	if not session_meta:
		frappe.throw(_("Cash Session {0} does not exist.").format(clean_session))

	probe = frappe.new_doc("Cash Session Exceptional Closure")
	probe.owner = actor
	probe.collection_point = session_meta["collection_point"]
	frappe.has_permission("Cash Session Exceptional Closure", "submit", doc=probe, throw=True)

	assert_treasury_enabled(lock_mode="SHARE")
	# Acquire canonical locks L8 -> L9 -> L10 -> denominations BEFORE touching any tabSeries row.
	lock_collection_users([session_meta["collection_user"]])
	lock_collection_points([session_meta["collection_point"]])
	lock_cash_sessions([clean_session])
	assert_no_pending_session_transfers(clean_session)

	parsed_denoms = closing_denominations
	if isinstance(parsed_denoms, str):
		parsed_denoms = frappe.parse_json(parsed_denoms) if parsed_denoms.strip() else []
	denom_rows = []
	for row in parsed_denoms or []:
		if isinstance(row, dict):
			denom_rows.append(
				{
					"count_stage": "Closing",
					"denomination": row.get("denomination"),
					"quantity": cint(row.get("quantity")),
				}
			)
	if denom_rows:
		assert_treasury_enabled(lock_mode="SHARE")
		lock_cash_count_denominations(denom_rows)

	# Execute session closure first so TLE/TRI series precede CSEC series without serializing
	# independent sessions before closing-count validation.
	res = execute_authorized_session_closure(
		session_name=clean_session,
		counted_closing_cash=counted_closing_cash,
		closing_denominations=closing_denominations,
		closing_difference_reason=closing_difference_reason,
		notes=notes,
		is_exceptional=True,
		exceptional_closure_reason=clean_reason,
		exceptional_closure_doc=None,
		exceptional_auth_token=EXCEPTIONAL_CLOSURE_EXEC_AUTH,
	)

	csec = frappe.get_doc(
		{
			"doctype": "Cash Session Exceptional Closure",
			"cash_session": clean_session,
			"reason": clean_reason,
			"counted_closing_cash": res["counted_closing_cash"],
			"closing_denominations": denom_rows,
			"closing_difference_reason": (closing_difference_reason or "").strip() or None,
			"notes": (notes or "").strip() or None,
		}
	)
	csec.flags._preclosed_session = (EXCEPTIONAL_CLOSURE_EXEC_AUTH, res)
	try:
		csec.insert()
		csec.submit()
	finally:
		csec.flags.pop("_preclosed_session", None)

	return {
		"name": csec.cash_session,
		"exceptional_closure": csec.name,
		"status": "Closed",
		"closed_at": str(csec.effective_at),
		"closed_by_user": csec.closed_by_user,
		"collection_user": csec.original_collection_user,
		"is_exceptional_closure": 1,
		"closing_count_mode": csec.closing_count_mode,
		"expected_closing_cash": float(res["expected_closing_cash"]),
		"counted_closing_cash": float(res["counted_closing_cash"]),
		"closing_difference": float(res["closing_difference"]),
		"closing_ledger_entry": csec.closing_ledger_entry,
		"closing_reconciliation_item": csec.closing_reconciliation_item,
	}


def on_collection_point_trash(doc, method=None) -> None:
	"""Veto deleting a Collection Point referenced by any Cash Session Exceptional Closure."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabCash Session Exceptional Closure`
		WHERE collection_point = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Collection Point {0} because it is referenced by Cash Session Exceptional Closure {1}.").format(
				doc.name, rows[0][0]
			)
		)
