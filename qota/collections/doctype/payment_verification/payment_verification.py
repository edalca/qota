# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Operational verification for non-cash and combined Payment Receipts."""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_datetime

from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
	get_eligible_credit_lots,
	record_available_credit,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	release_dles_verification_reservation,
)
from qota.collections.doctype.debt_refinancing.debt_refinancing import expire_overdue_proposals
from qota.collections.doctype.payment_receipt.payment_receipt import NON_CASH_PAYMENT_METHODS
from qota.collections.naming import next_collections_document_name
from qota.common.dates import local_now
from qota.common.events import queue_domain_event
from qota.common.money import get_currency_quantum, to_decimal
from qota.treasury.doctype.collection_point.collection_point import lock_collection_points
from qota.treasury.doctype.treasury_account.treasury_account import (
	get_authorized_treasury_account,
	lock_treasury_accounts,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import record_treasury_movement
from qota.treasury.doctype.treasury_settings.treasury_settings import is_treasury_enabled

_VERIFICATION_CREATE_AUTH = "_authorized_payment_verification_create"
_VERIFICATION_WRITE_AUTH = "_authorized_payment_verification_write"

_IMMUTABLE_IDENTITY_FIELDS: tuple[str, ...] = (
	"payment_receipt",
	"service_contract",
	"subscriber",
	"effective_payment_date",
	"registered_at",
	"mode_of_payment",
	"collection_point",
	"cash_session",
	"total_receipt_amount",
	"non_cash_amount",
	"cash_amount",
	"custodial_amount",
	"available_credit_applied",
)


def _normalize_reference(reference_no: str | None) -> str:
	return re.sub(r"\s+", " ", (reference_no or "").strip()).upper()


class PaymentVerification(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		available_credit_applied: DF.Currency
		cash_amount: DF.Currency
		cash_session: DF.Link | None
		collection_point: DF.Link | None
		custodial_amount: DF.Currency
		decided_at: DF.Datetime | None
		decided_by: DF.Link | None
		effective_payment_date: DF.Datetime
		full_name: DF.Data | None
		generated_credit_entry: DF.Link | None
		mode_of_payment: DF.Data | None
		non_cash_amount: DF.Currency
		non_cash_breakdown_json: DF.LongText | None
		payment_receipt: DF.Link
		reference_summary: DF.SmallText | None
		registered_at: DF.Datetime
		rejection_reason: DF.SmallText | None
		service_contract: DF.Link
		status: DF.Literal["Pending", "Approved", "Rejected"]
		subscriber: DF.Link | None
		total_receipt_amount: DF.Currency
		treasury_account: DF.Link | None
		verification_notes: DF.SmallText | None
	# end: auto-generated types

	def autoname(self) -> None:
		self.name = next_collections_document_name(self)

	def db_insert(self, *args, **kwargs) -> None:
		if not self.flags.get(_VERIFICATION_CREATE_AUTH):
			frappe.throw(
				_("Payment Verification records are created automatically from submitted Payment Receipts.")
			)
		super().db_insert(*args, **kwargs)

	def validate(self) -> None:
		if self.is_new():
			if not self.flags.get(_VERIFICATION_CREATE_AUTH):
				frappe.throw(
					_("Payment Verification records are created automatically from submitted Payment Receipts.")
				)
			if self.status != "Pending":
				frappe.throw(_("New Payment Verification records must start in Pending status."))
			return

		if not self.flags.get(_VERIFICATION_WRITE_AUTH):
			frappe.throw(
				_("Use the authorized Approve or Reject operation to resolve a Payment Verification.")
			)

		previous = frappe.get_doc("Payment Verification", self.name)
		if previous.status != "Pending":
			frappe.throw(
				_("Payment Verification {0} is already '{1}' and cannot be modified.").format(
					self.name, _(previous.status)
				)
			)

		quantum, _prec = get_currency_quantum()
		for field in _IMMUTABLE_IDENTITY_FIELDS:
			prev_val = previous.get(field)
			curr_val = self.get(field)
			if field in (
				"total_receipt_amount",
				"non_cash_amount",
				"cash_amount",
				"custodial_amount",
				"available_credit_applied",
			):
				if to_decimal(prev_val, quantum) != to_decimal(curr_val, quantum):
					frappe.throw(_("Payment Verification field '{0}' is immutable.").format(field))
			elif field in ("effective_payment_date", "registered_at"):
				if get_datetime(prev_val) != get_datetime(curr_val):
					frappe.throw(_("Payment Verification field '{0}' is immutable.").format(field))
			elif (prev_val or "") != (curr_val or ""):
				frappe.throw(_("Payment Verification field '{0}' is immutable.").format(field))

	def on_trash(self) -> None:
		frappe.throw(_("Payment Verification records are permanent audit documents and cannot be deleted."))

	def before_rename(self, olddn, newdn, merge=False) -> None:
		frappe.throw(_("Payment Verification records cannot be renamed."))


def _summarize_non_cash_lines(receipt_doc, quantum: Decimal) -> tuple[list[dict], str, str | None]:
	lines: list[dict] = []
	summary_parts: list[str] = []
	distinct_accounts: list[str] = []

	for row in receipt_doc.payment_methods or []:
		if row.payment_method not in NON_CASH_PAYMENT_METHODS:
			continue
		amt = to_decimal(row.amount, quantum)
		dest_acc = (row.destination_account or "").strip() or None
		if dest_acc and dest_acc not in distinct_accounts:
			distinct_accounts.append(dest_acc)
		line = {
			"row_name": row.name,
			"idx": cint(row.idx),
			"payment_method": row.payment_method,
			"amount": str(amt),
			"reference_no": row.reference_no or "",
			"destination_account": dest_acc or "",
			"check_bank": row.check_bank or "",
			"check_date": str(row.check_date) if row.check_date else "",
			"supporting_attachment": row.supporting_attachment or "",
		}
		lines.append(line)
		acct_suffix = f" -> {dest_acc}" if dest_acc else ""
		summary_parts.append(f"{_(row.payment_method)}: {row.reference_no or '-'} ({amt}){acct_suffix}")

	primary_account = distinct_accounts[0] if len(distinct_accounts) == 1 else None
	return lines, "; ".join(summary_parts), primary_account


def on_payment_receipt_submit(doc, method=None) -> None:
	"""Create the pending Payment Verification record atomically when a submitted receipt requires verification."""
	if cint(doc.docstatus) != 1 or doc.status != "Pending Verification":
		return
	if frappe.db.exists("Payment Verification", {"payment_receipt": doc.name}):
		return

	quantum, _prec = get_currency_quantum()
	lines, ref_summary, primary_account = _summarize_non_cash_lines(doc, quantum)
	reg_at = doc.registered_at or local_now()

	pv = frappe.get_doc(
		{
			"doctype": "Payment Verification",
			"payment_receipt": doc.name,
			"service_contract": doc.service_contract,
			"subscriber": doc.subscriber,
			"full_name": doc.full_name,
			"status": "Pending",
			"effective_payment_date": doc.payment_date,
			"registered_at": reg_at,
			"mode_of_payment": doc.mode_of_payment,
			"collection_point": doc.collection_point,
			"cash_session": doc.cash_session,
			"treasury_account": primary_account,
			"total_receipt_amount": float(to_decimal(doc.total_to_pay, quantum)),
			"non_cash_amount": float(to_decimal(doc.non_cash_portion_total, quantum)),
			"cash_amount": float(to_decimal(doc.cash_portion_total, quantum)),
			"custodial_amount": float(to_decimal(doc.custodial_portion_total, quantum)),
			"available_credit_applied": float(to_decimal(doc.available_credit_applied, quantum)),
			"reference_summary": ref_summary,
			"non_cash_breakdown_json": json.dumps(lines, sort_keys=True),
		}
	)
	pv.flags[_VERIFICATION_CREATE_AUTH] = True
	pv.insert(ignore_permissions=True)
	doc.db_set("payment_verification", pv.name, update_modified=False)


def _lock_receipt_dependencies_in_canonical_order(service_contract: str, receipt_name: str) -> bool:
	"""Acquire L2 -> L4 -> L5 -> L6 locks before locking L7 Payment Receipt and L8 Payment Verification."""
	frappe.db.get_value("Service Contract", service_contract, "name", for_update=True)
	treasury_active = is_treasury_enabled(for_financial_operation=True)

	dle_names = frappe.get_all(
		"Payment Receipt Item",
		filters={"parent": receipt_name, "parenttype": "Payment Receipt"},
		pluck="debt_ledger_entry",
	)
	ordered_dles = sorted({n for n in dle_names if n})
	if ordered_dles:
		frappe.db.sql(
			"SELECT name FROM `tabDebt Ledger Entry` WHERE name IN %s ORDER BY name ASC FOR UPDATE",
			(tuple(ordered_dles),),
		)

	get_eligible_credit_lots(service_contract, balance_type=None, lock=True)

	ref_name = frappe.db.get_value("Payment Receipt", receipt_name, "debt_refinancing")
	if ref_name:
		frappe.db.get_value("Debt Refinancing", ref_name, "name", for_update=True)
	return treasury_active


def _parse_account_assignments(account_assignments) -> tuple[str | None, dict[str, str]]:
	if not account_assignments:
		return None, {}
	parsed = frappe.parse_json(account_assignments) if isinstance(account_assignments, str) else account_assignments
	if isinstance(parsed, str):
		clean = parsed.strip()
		return (clean or None), {}
	if isinstance(parsed, dict):
		mapped = {str(k): str(v).strip() for k, v in parsed.items() if v and str(v).strip()}
		return None, mapped
	frappe.throw(_("Invalid account_assignments format."))
	return None, {}


def _assert_contextual_reference_uniqueness(receipt_doc) -> None:
	seen_in_receipt: set[tuple[str, str, str]] = set()
	claims = []
	for row in receipt_doc.payment_methods or []:
		if row.payment_method not in NON_CASH_PAYMENT_METHODS:
			continue
		norm_ref = _normalize_reference(row.reference_no)
		if not norm_ref:
			frappe.throw(_("Reference / Check No. is required for {0}.").format(_(row.payment_method)))
		acc_key = (row.destination_account or "").strip()
		ctx_key = (acc_key, row.payment_method, norm_ref)
		if ctx_key in seen_in_receipt:
			frappe.throw(
				_("Duplicate payment reference '{0}' for {1} on the same receipt.").format(
					row.reference_no, _(row.payment_method)
				)
			)
		seen_in_receipt.add(ctx_key)
		claims.append((row, ctx_key))

		params: list[object] = [receipt_doc.name, row.payment_method]
		acc_clause = ""
		if acc_key:
			acc_clause = " AND COALESCE(prp.destination_account, '') = %s"
			params.append(acc_key)
		candidates = frappe.db.sql(
			f"""
			SELECT pr.name AS receipt_name, prp.reference_no, prp.destination_account
			FROM `tabPayment Receipt Payment` prp
			INNER JOIN `tabPayment Receipt` pr ON pr.name = prp.parent
			WHERE pr.docstatus = 1
			  AND pr.status = 'Paid'
			  AND pr.name != %s
			  AND prp.payment_method = %s{acc_clause}
			""",
			tuple(params),
			as_dict=True,
		)
		for existing in candidates:
			if _normalize_reference(existing.reference_no) == norm_ref:
				if acc_key:
					frappe.throw(
						_(
							"Reference '{0}' ({1}) on account {2} is already registered on Paid Payment Receipt {3}."
						).format(row.reference_no, _(row.payment_method), acc_key, existing.receipt_name)
					)
				frappe.throw(
					_(
						"Reference '{0}' ({1}) is already registered on Paid Payment Receipt {2}."
					).format(row.reference_no, _(row.payment_method), existing.receipt_name)
				)

	# A unique key arbitrates concurrent approvals, including transactions
	# whose repeatable-read snapshot predates another approved payment.
	for row, ctx_key in sorted(claims, key=lambda claim: claim[1]):
		key = hashlib.sha256(json.dumps(ctx_key).encode()).hexdigest()
		try:
			row.db_set("verified_reference_key", key, update_modified=False)
		except Exception as exc:
			if not frappe.db.is_unique_key_violation(exc):
				raise
			frappe.throw(
				_("Reference '{0}' ({1}) is already registered on a Paid Payment Receipt.").format(
					row.reference_no, _(row.payment_method)
				)
			)


def _check_related_read_permissions(pv, receipt, *, lock: bool = False) -> tuple[set[str], set[str]]:
	"""Check native access to the receipt and each of its financial records."""
	receipt.check_permission("read")
	points, custody_accounts = receipt.get_custodial_containers(lock=lock)
	accounts = custody_accounts | {row.destination_account for row in receipt.payment_methods or []}
	accounts.update((pv.treasury_account, receipt.destination_account))
	points.update(point for point in (pv.collection_point, receipt.collection_point) if point)
	for point in sorted(points):
		frappe.has_permission("Collection Point", "read", doc=point, throw=True)
	for account in sorted(accounts - {None, ""}):
		frappe.has_permission("Treasury Account", "read", doc=account, throw=True)
	return points, custody_accounts


@frappe.whitelist(methods=["GET"])
def get_payment_verification_details(verification_name: str) -> dict:
	"""Return non-cash lines and Treasury status for Desk verification dialogs."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	pv = frappe.get_doc("Payment Verification", verification_name)
	pv.check_permission("read")
	receipt = frappe.get_doc("Payment Receipt", pv.payment_receipt)
	_check_related_read_permissions(pv, receipt)
	lines = [
		{
			"row_name": row.name,
			"idx": cint(row.idx),
			"payment_method": row.payment_method,
			"amount": float(row.amount or 0),
			"reference_no": row.reference_no or "",
			"destination_account": row.destination_account or "",
			"check_bank": row.check_bank or "",
			"check_date": str(row.check_date) if row.check_date else "",
			"supporting_attachment": row.supporting_attachment or "",
		}
		for row in (receipt.payment_methods or [])
		if row.payment_method in NON_CASH_PAYMENT_METHODS
	]
	return {
		"verification_name": pv.name,
		"status": pv.status,
		"treasury_enabled": is_treasury_enabled(),
		"non_cash_lines": lines,
	}


@frappe.whitelist(methods=["POST"])
def approve_payment_verification(
	verification_name: str,
	destination_account: str | None = None,
	account_assignments: str | dict | None = None,
	verification_notes: str | None = None,
) -> dict:
	"""Approve a pending Payment Verification, recording Treasury non-cash inflows and settling Collections obligations."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	pv_preview = frappe.get_doc("Payment Verification", verification_name)
	pv_preview.check_permission("write")

	treasury_active = _lock_receipt_dependencies_in_canonical_order(
		pv_preview.service_contract, pv_preview.payment_receipt
	)
	receipt = frappe.get_doc("Payment Receipt", pv_preview.payment_receipt, for_update=True)
	pv = frappe.get_doc("Payment Verification", verification_name, for_update=True)
	pv.check_permission("write")

	if pv.status != "Pending" or receipt.status != "Pending Verification" or cint(receipt.docstatus) != 1:
		frappe.throw(
			_("Payment Verification {0} has already been processed ({1}).").format(pv.name, _(pv.status))
		)

	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	points, custody_accounts = _check_related_read_permissions(pv, receipt, lock=True)
	default_acc, row_acc_map = _parse_account_assignments(account_assignments)
	if destination_account and not default_acc:
		default_acc = destination_account.strip() or None

	non_cash_rows = [r for r in (receipt.payment_methods or []) if r.payment_method in NON_CASH_PAYMENT_METHODS]
	if not non_cash_rows:
		frappe.throw(_("Payment Receipt {0} has no non-cash lines to verify.").format(receipt.name))

	target_accounts: list[str] = []
	assignments = []
	for row in non_cash_rows:
		assigned = (
			row_acc_map.get(row.name)
			or row_acc_map.get(str(row.idx))
			or (default_acc if len(non_cash_rows) == 1 else None)
			or row.destination_account
		)
		assigned = (assigned or "").strip() or None
		if treasury_active:
			if not assigned:
				frappe.throw(
					_(
						"Destination Account is required to verify {0} on row {1} while Treasury is enabled."
					).format(_(row.payment_method), row.idx)
				)
			acc = get_authorized_treasury_account(assigned, ptype="read", require_enabled=True, for_update=False)
			allowed_types = ("Bank", "Main Cash") if row.payment_method == "Check" else ("Bank",)
			if acc.get("account_type") not in allowed_types:
				frappe.throw(
					_("Destination Account {0} must be of type {1} for {2}.").format(
						assigned, " / ".join(allowed_types), _(row.payment_method)
					)
				)
			if assigned not in target_accounts:
				target_accounts.append(assigned)
		elif assigned:
			acc = get_authorized_treasury_account(assigned, ptype="read", require_enabled=False, for_update=False)
			if assigned not in target_accounts:
				target_accounts.append(assigned)

		assignments.append((row, assigned))

	for row, assigned in assignments:
		if assigned and assigned != row.destination_account:
			row.db_set("destination_account", assigned, update_modified=False)

	if len(non_cash_rows) == 1 and non_cash_rows[0].destination_account:
		receipt.destination_account = non_cash_rows[0].destination_account
		receipt.db_set("destination_account", receipt.destination_account, update_modified=False)

	cash_amount = to_decimal(receipt.cash_portion_total, quantum)
	if treasury_active:
		lock_collection_points(points)
		lock_treasury_accounts(custody_accounts.union(target_accounts))

	_assert_contextual_reference_uniqueness(receipt)
	now_ts = local_now()
	receipt.execute_verified_settlement(verified_at=now_ts, treasury_active=treasury_active)

	if treasury_active:
		for row in non_cash_rows:
			row_amt = to_decimal(row.amount, quantum)
			record_treasury_movement(
				container_type="Treasury Account",
				container_name=row.destination_account,
				movement_category="Collection",
				movement_type="Payment Verification Non-Cash",
				amount=row_amt,
				physical_delta=row_amt,
				reference_doctype="Payment Verification",
				reference_name=pv.name,
				line_key=f"LINE-{row.idx}",
				idempotency_key=f"PVER-APPROVE:{pv.name}:{row.name or row.idx}",
				remarks=_("Verified {0} ({1}) for {2}").format(
					_(row.payment_method), row.reference_no or "-", receipt.name
				),
			)
		if cash_amount >= quantum and receipt.collection_point:
			record_treasury_movement(
				container_type="Collection Point",
				container_name=receipt.collection_point,
				movement_category="Collection",
				movement_type="Combined Payment Reserve Release",
				amount=cash_amount,
				physical_delta=zero,
				verification_reserve_delta=-cash_amount,
				reference_doctype="Payment Verification",
				reference_name=pv.name,
				line_key="CASH_RESERVE_RELEASE",
				idempotency_key=f"PVER-CASH-REL:{pv.name}",
				remarks=_("Release reserved cash upon approval of {0}").format(receipt.name),
			)

	lines, ref_summary, primary_account = _summarize_non_cash_lines(receipt, quantum)
	pv.status = "Approved"
	pv.decided_by = frappe.session.user
	pv.decided_at = now_ts
	pv.verification_notes = (verification_notes or "").strip() or None
	pv.treasury_account = primary_account or (target_accounts[0] if target_accounts else pv.treasury_account)
	pv.reference_summary = ref_summary
	pv.non_cash_breakdown_json = json.dumps(lines, sort_keys=True)
	pv.flags[_VERIFICATION_WRITE_AUTH] = True
	pv.save(ignore_permissions=True)

	return {
		"name": pv.name,
		"status": pv.status,
		"payment_receipt": receipt.name,
		"receipt_status": receipt.status,
	}


@frappe.whitelist(methods=["POST"])
def reject_payment_verification(verification_name: str, rejection_reason: str) -> dict:
	"""Reject a pending Payment Verification, cancelling the receipt and converting retained combined cash into Available Credit."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	clean_reason = (rejection_reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Rejection Reason is required to reject a Payment Verification."))

	pv_preview = frappe.get_doc("Payment Verification", verification_name)
	pv_preview.check_permission("write")

	treasury_active = _lock_receipt_dependencies_in_canonical_order(
		pv_preview.service_contract, pv_preview.payment_receipt
	)
	receipt = frappe.get_doc("Payment Receipt", pv_preview.payment_receipt, for_update=True)
	pv = frappe.get_doc("Payment Verification", verification_name, for_update=True)
	pv.check_permission("write")

	if pv.status != "Pending" or receipt.status != "Pending Verification" or cint(receipt.docstatus) != 1:
		frappe.throw(
			_("Payment Verification {0} has already been processed ({1}).").format(pv.name, _(pv.status))
		)

	quantum, _prec = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)
	_check_related_read_permissions(pv, receipt, lock=True)
	receipt.update_custodial_commitments(quantum, reserve=False)

	cash_amount = to_decimal(receipt.cash_portion_total, quantum)
	if treasury_active and cash_amount >= quantum and receipt.collection_point:
		lock_collection_points([receipt.collection_point])

	release_dles_verification_reservation("Payment Receipt", receipt.name)
	release_dles_verification_reservation("Payment Verification", pv.name)

	receipt.cancellation_reason = _("Rejected in Payment Verification {0}: {1}").format(pv.name, clean_reason)
	receipt.flags._verification_rejection_cancel = True
	# Authorized server transition: verifier permission was verified via pv.check_permission('write').
	receipt.flags.ignore_permissions = True
	receipt.cancel()

	now_ts = local_now()
	credit_entry_name = None
	if cash_amount >= quantum:
		if treasury_active and receipt.collection_point:
			record_treasury_movement(
				container_type="Collection Point",
				container_name=receipt.collection_point,
				movement_category="Collection",
				movement_type="Combined Rejection Reserve Release",
				amount=cash_amount,
				physical_delta=zero,
				verification_reserve_delta=-cash_amount,
				reference_doctype="Payment Verification",
				reference_name=pv.name,
				line_key="CASH_REJECT_RELEASE",
				idempotency_key=f"PVER-REJECT-REL:{pv.name}",
				remarks=clean_reason,
			)
		ale = record_available_credit(
			receipt.service_contract,
			cash_amount,
			"Combined Payment Rejection Credit",
			"Payment Verification",
			pv.name,
			origin_payment_receipt=receipt.name,
			posting_datetime=now_ts,
			actor_user=frappe.session.user,
			reason=_("Net cash retained from rejected combined Payment Receipt {0} ({1}): {2}").format(
				receipt.name, pv.name, clean_reason
			),
		)
		credit_entry_name = ale.name

	pv.status = "Rejected"
	pv.decided_by = frappe.session.user
	pv.decided_at = now_ts
	pv.rejection_reason = clean_reason
	pv.generated_credit_entry = credit_entry_name
	pv.flags[_VERIFICATION_WRITE_AUTH] = True
	pv.save(ignore_permissions=True)

	expire_overdue_proposals(receipt.service_contract)

	queue_domain_event(
		"payment_verification_rejected",
		{
			"payment_verification": pv.name,
			"payment_receipt": receipt.name,
			"service_contract": receipt.service_contract,
			"cash_converted_to_credit": float(cash_amount),
			"generated_credit_entry": credit_entry_name,
		},
		source_doctype="Payment Verification",
		source_name=pv.name,
		verify_state={"status": "Rejected"},
	)

	return {
		"name": pv.name,
		"status": pv.status,
		"payment_receipt": receipt.name,
		"receipt_status": receipt.status,
		"generated_credit_entry": credit_entry_name,
	}
