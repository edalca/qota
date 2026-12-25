# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Reusable institutional Bank Deposit independent of Subscriber, Service Contract, and Cash Session."""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import Coalesce, Count, Sum
from frappe.utils import cint, getdate

from qota.billing.doctype.billing_settings.billing_settings import (
	get_currency_quantum,
	get_institutional_currency,
)
from qota.collections.doctype.bank_account.bank_account import (
	clean_bank_statement_reference,
	get_authorized_bank_account,
	lock_bank_accounts,
	normalize_bank_statement_reference,
)
from qota.common.dates import local_now, local_today
from qota.common.files import validate_private_supporting_attachment
from qota.common.home import can_read_fields
from qota.common.money import to_decimal
from qota.common.naming import next_document_name
from qota.common.transactions import (
	assert_execution_capability,
	authorized_execution_plan,
	block_document_rename,
	canonical_payload_digest,
	get_active_capability,
	get_tx_generation,
	isolated_savepoint,
	pop_transaction_authorization,
	register_transaction_authorization,
	reject_direct_submitted_insert,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	lock_active_enablement_cycle,
	lock_enablement_transition,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	record_bank_deposit_movement,
	validate_movement_time,
)
from qota.treasury.doctype.treasury_opening_balance.treasury_opening_balance import (
	get_confirmed_bank_opening_balance,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import (
	assert_period_open,
	lock_period_sentinel_shared,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import is_treasury_enabled

ALLOWED_CUTOFF_CLASSIFICATIONS: tuple[str, ...] = ("", "Before Cutoff", "After Cutoff")
_BD_INTERNAL_WRITE_AUTH = object()
_PROTECTED_FIELDS: frozenset[str] = frozenset(
	{
		"status",
		"applied_amount",
		"refunded_amount",
		"available_balance",
		"active_reference_key",
		"confirmed_treasury_mode",
		"enablement_cycle",
		"opening_balance_reference",
		"treasury_ledger_entry",
		"reversal_ledger_entry",
		"submitted_by",
		"submitted_at",
		"confirmed_by",
		"confirmed_at",
		"rejected_by",
		"rejected_at",
		"rejection_reason",
		"cancelled_by",
		"cancelled_at",
		"cancellation_reason",
		"create_request_id",
		"create_payload_hash",
		"create_result_json",
		"submit_request_id",
		"submit_payload_hash",
		"submit_result_json",
		"confirm_request_id",
		"confirm_payload_hash",
		"confirm_result_json",
		"reject_request_id",
		"reject_payload_hash",
		"reject_result_json",
		"cancel_request_id",
		"cancel_payload_hash",
		"cancel_result_json",
	}
)


def lock_bank_deposits(names: Iterable[str]) -> list[str]:
	"""Lock Bank Deposit header rows in ascending name order (`L12a`)."""
	unique_names = sorted({str(name).strip() for name in names if name and str(name).strip()})
	if not unique_names:
		return []
	return list(
		frappe.db.get_values(
			"Bank Deposit",
			filters={"name": ("in", unique_names)},
			fieldname="name",
			order_by="name asc",
			for_update=True,
			pluck=True,
		)
		or ()
	)


def assert_bank_reference_available(
	bank_account: str,
	raw_ref: str | None,
	*,
	exclude_deposit: str | None = None,
) -> str:
	"""Verify under L11a lock that no Pending Verification or Confirmed Bank Deposit holds this reference."""
	canonical_ref = normalize_bank_statement_reference(bank_account, raw_ref)
	rows = frappe.db.sql(
		"""
		SELECT name, status
		FROM `tabBank Deposit`
		WHERE active_reference_key = %s
		  AND name != %s
		LIMIT 1 FOR UPDATE
		""",
		(canonical_ref, exclude_deposit or ""),
		as_dict=True,
	)
	if rows:
		frappe.throw(
			_("Bank reference is already registered on Bank Deposit {0} ({1}).").format(
				rows[0]["name"], _(rows[0]["status"])
			)
		)
	return canonical_ref


def _require_request_id(request_id: str | None, action_label: str) -> str:
	clean = (request_id or "").strip()
	if not clean or len(clean) > 120:
		frappe.throw(_("A valid request_id is required for {0}.").format(action_label))
	return clean


def _check_replay_access(doc, result):
	from qota.common.home import can_read_fields

	doc.check_permission("read")
	frappe.has_permission("Bank Account", "read", doc=doc.bank_account, throw=True)
	fields = [key for key in result if doc.meta.has_field(key)]
	if not can_read_fields(doc.doctype, [*fields, "status", "bank_account"]):
		raise frappe.PermissionError


def _check_action_idempotency(
	doc: Document,
	action: str,
	request_id: str,
	payload_hash: str,
) -> dict | None:
	"""Check immutable per-action request slot BEFORE expected_modified checks."""
	req_field = f"{action}_request_id"
	hash_field = f"{action}_payload_hash"
	res_field = f"{action}_result_json"

	stored_req = (doc.get(req_field) or "").strip()
	if stored_req:
		_check_replay_access(doc, json.loads(doc.get(res_field) or "{}"))
		if stored_req == request_id:
			if (doc.get(hash_field) or "") != payload_hash:
				frappe.throw(
					_("Request ID '{0}' for {1} was already used with a different payload.").format(
						request_id, action
					)
				)
			result = json.loads(doc.get(res_field) or "{}")
			result["current_status"] = doc.status
			result["idempotent_replay"] = True
			return result
		frappe.throw(
			_("Action '{0}' was already executed on Bank Deposit {1}.").format(action, doc.name)
		)

	# Also check global uniqueness for this action's request_id across other deposits
	other = frappe.db.sql(
		f"SELECT name, `{hash_field}`, `{res_field}`, status FROM `tabBank Deposit` WHERE `{req_field}` = %s LIMIT 1",
		(request_id,),
		as_dict=True,
	)
	if other:
		row = other[0]
		_check_replay_access(frappe.get_doc("Bank Deposit", row.name), json.loads(row.get(res_field) or "{}"))
		frappe.has_permission("Bank Deposit", "read", doc=row["name"], throw=True)
		if row["name"] != doc.name or (row.get(hash_field) or "") != payload_hash:
			frappe.throw(
				_("Request ID '{0}' for {1} was already used on another request.").format(
					request_id, action
				)
			)
		result = json.loads(row.get(res_field) or "{}")
		result["current_status"] = row["status"]
		result["idempotent_replay"] = True
		return result
	return None


def _has_direct_confirm_permission(doc: Document) -> bool:
	"""Verify native permlevel 1 write access on `confirm_directly` for the current acting user."""
	return bool(doc.has_permlevel_access_to("confirm_directly", permission_type="write"))


def _classify_confirmation_treasury_mode(
	doc: Document,
) -> tuple[str, str | None, str | None]:
	"""Apply deterministic Treasury cutoff classification under L0/L11a/L12a locks."""
	if not is_treasury_enabled(for_financial_operation=True):
		return "Treasury Disabled", None, None

	active_cycle = lock_active_enablement_cycle("SHARE")
	if not active_cycle:
		return "Treasury Disabled", None, None
	cycle_name = active_cycle["name"]

	tob = get_confirmed_bank_opening_balance(doc.bank_account, cycle_name, lock_mode="SHARE")
	if not tob:
		frappe.throw(
			_(
				"Bank Account {0} requires a confirmed Treasury Opening Balance in active cycle {1} before confirming deposits."
			).format(doc.bank_account, cycle_name)
		)

	cutoff_date = getdate(tob["cutoff_date"])
	dep_date = getdate(doc.deposit_date)

	if dep_date < cutoff_date:
		doc.same_day_cutoff_classification = ""
		doc.cutoff_determination_note = None
		return "Included in Opening Balance", cycle_name, tob["name"]

	if dep_date == cutoff_date:
		cls_val = (doc.same_day_cutoff_classification or "").strip()
		note_val = (doc.cutoff_determination_note or "").strip()
		if cls_val not in ("Before Cutoff", "After Cutoff") or not note_val:
			frappe.throw(
				_(
					"Bank Deposit dated on the Bank Account opening cutoff date ({0}) requires an explicit Same-Day Opening Cutoff Classification ('Before Cutoff' or 'After Cutoff') and a Cutoff Determination Note."
				).format(cutoff_date)
			)
		doc.same_day_cutoff_classification = cls_val
		doc.cutoff_determination_note = note_val
		if cls_val == "Before Cutoff":
			return "Included in Opening Balance", cycle_name, tob["name"]

	if dep_date > cutoff_date:
		doc.same_day_cutoff_classification = ""
		doc.cutoff_determination_note = None

	validate_movement_time(active_cycle, "Bank Account", doc.bank_account, dep_date, label=_("Effective Bank Credit Date"))
	assert_period_open(dep_date)
	return "Posted to Cycle", cycle_name, None


class BankDeposit(Document):
	_execution_issuer = object()

	"""Institutional Bank Deposit confirmed prior to consumption by Payment Receipt."""

	def autoname(self) -> None:
		self.name = next_document_name(self)

	def _save(self, *args, **kwargs):
		target = cint(self.docstatus)
		if target:
			actions = ("submit", "confirm") if cint(self.docstatus) == 1 else ("reject", "cancel")
			capability = get_active_capability(self)
			action = capability.action if capability and capability.action in actions else actions[0]
			assert_execution_capability(self, action=action, expected_to_docstatus=target, start=True)
		return super()._save(*args, **kwargs)

	def before_insert(self) -> None:
		reject_direct_submitted_insert(self)

	def before_rename(self, *args, **kwargs):
		block_document_rename(self)

	def validate(self) -> None:
		if self.amended_from:
			frappe.throw(_("Bank Deposit records cannot be amended."))

		previous = self.get_doc_before_save()
		# Defeat pre-locked REST PUT / direct save transitions locally at L12a WITHOUT requesting L11a!
		if (previous and cint(previous.docstatus) != 0) or cint(self.docstatus) != 0:
			cap = get_active_capability(self)
			if cap is None:
				frappe.throw(
					_(
						"Direct state transition or post-submit edit on Bank Deposit is not permitted. Use the authorized server operation."
					),
					frappe.PermissionError,
				)
			return

		# Draft validation (0 -> 0)
		self.status = "Draft"
		self.applied_amount = 0
		self.refunded_amount = 0
		self.available_balance = 0
		self.active_reference_key = None
		self.confirmed_treasury_mode = ""
		self.enablement_cycle = None
		self.opening_balance_reference = None
		self.treasury_ledger_entry = None
		self.reversal_ledger_entry = None
		self.submitted_by = None
		self.submitted_at = None
		self.confirmed_by = None
		self.confirmed_at = None
		self.rejected_by = None
		self.rejected_at = None
		self.rejection_reason = None
		self.cancelled_by = None
		self.cancelled_at = None
		self.cancellation_reason = None

		if not self.bank_account:
			frappe.throw(_("Bank Account is required."))
		ba = get_authorized_bank_account(
			self.bank_account,
			ptype="read",
			require_enabled=True,
			for_update=False,
		)
		self.currency = ba["currency"] or get_institutional_currency()
		quantum, precision = get_currency_quantum(self.currency)
		self.currency_precision = precision

		if not self.deposit_date:
			frappe.throw(_("Effective Bank Credit Date is required."))
		self.deposit_date = getdate(self.deposit_date)
		if self.deposit_date > getdate(local_today()):
			frappe.throw(_("Effective Bank Credit Date cannot be in the future."))

		self.reference_no = clean_bank_statement_reference(self.reference_no)
		self.depositor_name = " ".join((self.depositor_name or "").split()) or None
		self.remarks = (self.remarks or "").strip() or None

		amt_dec = to_decimal(self.amount, quantum)
		if amt_dec < quantum:
			frappe.throw(_("Bank Deposit amount must be greater than zero."))
		self.amount = float(amt_dec)

		cls_val = (self.same_day_cutoff_classification or "").strip()
		if cls_val not in ALLOWED_CUTOFF_CLASSIFICATIONS:
			frappe.throw(_("Invalid Same-Day Opening Cutoff Classification."))
		self.same_day_cutoff_classification = cls_val
		self.cutoff_determination_note = (self.cutoff_determination_note or "").strip() or None

		if cint(self.confirm_directly) and not _has_direct_confirm_permission(self):
			frappe.throw(
				_("You do not have permission to set Confirm Directly on a Bank Deposit."),
				frappe.PermissionError,
			)

		if self.supporting_attachment:
			self.supporting_attachment = validate_private_supporting_attachment(
				self.supporting_attachment,
				field_label=_("Supporting Attachment"),
			)

	def before_submit(self) -> None:
		assert_execution_capability(self, action="submit", expected_to_docstatus=1, consume=True)

	def before_update_after_submit(self) -> None:
		assert_execution_capability(self, action="confirm", expected_to_docstatus=1, consume=True)

	def before_cancel(self) -> None:
		cap = get_active_capability(self)
		if cap is None or cap.action not in ("reject", "cancel"):
			frappe.throw(
				_("Direct cancellation of Bank Deposit is not permitted. Use the authorized server operation."),
				frappe.PermissionError,
			)
		assert_execution_capability(self, action=cap.action, expected_to_docstatus=2, consume=True)
		self.ignore_linked_doctypes = ("Treasury Ledger Entry",)

	def db_set(self, fieldname, value=None, *args, **kwargs):
		values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
		if (
			any(k in _PROTECTED_FIELDS for k in values)
			and self.flags.get("_bd_internal_write_auth") is not _BD_INTERNAL_WRITE_AUTH
		):
			frappe.throw(
				_("Protected Bank Deposit fields cannot be modified directly."),
				frappe.PermissionError,
			)
		return super().db_set(fieldname, value, *args, **kwargs)

	def on_trash(self) -> None:
		row = frappe.db.get_value(
			"Bank Deposit",
			self.name,
			["docstatus", "status", "applied_amount", "refunded_amount", "treasury_ledger_entry"],
			as_dict=True,
			for_update=True,
		)
		if (
			not row
			or cint(row["docstatus"]) != 0
			or row["status"] != "Draft"
			or Decimal(str(row["applied_amount"] or 0)) != 0
			or Decimal(str(row["refunded_amount"] or 0)) != 0
			or row["treasury_ledger_entry"]
		):
			frappe.throw(
				_("Only unsubmitted Draft Bank Deposits without financial effects can be deleted."),
				frappe.PermissionError,
			)


def _persist_internal_fields(doc: Document, fields: dict) -> None:
	doc.update(fields)
	doc.flags._bd_internal_write_auth = _BD_INTERNAL_WRITE_AUTH
	try:
		doc.db_set(fields, update_modified=False)
	finally:
		doc.flags.pop("_bd_internal_write_auth", None)


def _check_expected_modified(doc: Document, expected_modified: str | None) -> None:
	if expected_modified and str(expected_modified) != str(doc.modified):
		frappe.throw(
			_("Bank Deposit {0} was modified concurrently. Please reload and retry.").format(doc.name),
			frappe.TimestampMismatchError,
		)


@frappe.whitelist(methods=["POST"])
def create_bank_deposit(
	bank_account: str,
	deposit_date: str,
	reference_no: str,
	amount,
	depositor_name: str | None = None,
	supporting_attachment: str | None = None,
	remarks: str | None = None,
	confirm_directly: int | bool = False,
	same_day_cutoff_classification: str = "",
	cutoff_determination_note: str | None = None,
	request_id: str | None = None,
) -> dict:
	"""Create a Draft Bank Deposit idempotently using an immutable create_request_id slot."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Bank Deposit", "create", throw=True)
	req_id = _require_request_id(request_id, _("creating a Bank Deposit"))

	clean_ba = (bank_account or "").strip()
	clean_ref = clean_bank_statement_reference(reference_no)
	dep_date = getdate(deposit_date)
	ba_info = get_authorized_bank_account(clean_ba, ptype="read", require_enabled=True, for_update=False)
	quantum, _prec = get_currency_quantum(ba_info["currency"])
	amt_dec = to_decimal(amount, quantum)

	payload = {
		"actor": frappe.session.user,
		"action": "create",
		"bank_account": clean_ba,
		"deposit_date": str(dep_date),
		"reference_no": clean_ref,
		"amount": str(amt_dec),
		"depositor_name": " ".join((depositor_name or "").split()),
		"supporting_attachment": (supporting_attachment or "").strip(),
		"remarks": (remarks or "").strip(),
		"confirm_directly": cint(confirm_directly),
		"same_day_cutoff_classification": (same_day_cutoff_classification or "").strip(),
		"cutoff_determination_note": (cutoff_determination_note or "").strip(),
	}
	payload_hash = canonical_payload_digest(payload)

	existing = frappe.db.sql(
		"""
		SELECT name, create_payload_hash, create_result_json, status
		FROM `tabBank Deposit`
		WHERE create_request_id = %s
		LIMIT 1
		""",
		(req_id,),
		as_dict=True,
	)
	if existing:
		row = existing[0]
		_check_replay_access(frappe.get_doc("Bank Deposit", row.name), json.loads(row.create_result_json or "{}"))
		if (row["create_payload_hash"] or "") != payload_hash:
			frappe.throw(_("Request ID '{0}' was already used with a different payload.").format(req_id))
		result = json.loads(row["create_result_json"] or "{}")
		result["current_status"] = row["status"]
		result["idempotent_replay"] = True
		return result

	doc = frappe.get_doc(
		{
			"doctype": "Bank Deposit",
			"bank_account": clean_ba,
			"deposit_date": dep_date,
			"reference_no": clean_ref,
			"amount": float(amt_dec),
			"depositor_name": depositor_name,
			"supporting_attachment": supporting_attachment,
			"remarks": remarks,
			"confirm_directly": cint(confirm_directly),
			"same_day_cutoff_classification": (same_day_cutoff_classification or "").strip(),
			"cutoff_determination_note": cutoff_determination_note,
		}
	)
	from qota.common.transactions import isolated_savepoint

	try:
		with isolated_savepoint("bd_create_req_id"):
			doc.insert()
			result = {
				"name": doc.name,
				"status": doc.status,
				"bank_account": doc.bank_account,
				"amount": float(amt_dec),
				"modified": str(doc.modified),
			}
			_persist_internal_fields(
				doc,
				{
					"create_request_id": req_id,
					"create_payload_hash": payload_hash,
					"create_result_json": json.dumps(result, sort_keys=True),
				},
			)
	except Exception as exc:
		if not (exc.args and exc.args[0] == 1062 and "create_request_id" in str(exc)):
			raise
		existing = frappe.db.sql(
			"SELECT name, create_payload_hash, create_result_json, status FROM `tabBank Deposit` WHERE create_request_id = %s LIMIT 1 FOR UPDATE",
			(req_id,),
			as_dict=True,
		)
		if existing:
			row = existing[0]
			_check_replay_access(frappe.get_doc("Bank Deposit", row.name, for_update=True), json.loads(row.create_result_json or "{}"))
			if (row["create_payload_hash"] or "") != payload_hash:
				frappe.throw(_("Request ID '{0}' was already used with a different payload.").format(req_id))
			result = json.loads(row["create_result_json"] or "{}")
			result["current_status"] = row["status"]
			result["idempotent_replay"] = True
			return result
		raise
	return result


@frappe.whitelist(methods=["POST"])
def submit_bank_deposit(
	deposit_name: str,
	confirm_directly: int | bool | None = None,
	same_day_cutoff_classification: str | None = None,
	cutoff_determination_note: str | None = None,
	supporting_attachment: str | None = None,
	expected_modified: str | None = None,
	request_id: str | None = None,
) -> dict:
	"""Submit a Draft Bank Deposit under canonical locks L0 -> L0b -> L0c -> L11a -> L12a -> L14b.

	Supports Procedure A (direct confirmation when actor has permlevel 1 write access on confirm_directly)
	and Procedure B (Pending Verification awaiting later confirmation).
	"""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	req_id = _require_request_id(request_id, _("submitting a Bank Deposit"))

	probe = frappe.db.get_value(
		"Bank Deposit",
		deposit_name,
		["name", "bank_account", "deposit_date"],
		as_dict=True,
	)
	if not probe:
		frappe.throw(_("Bank Deposit {0} does not exist.").format(deposit_name), frappe.DoesNotExistError)

	# Acquire canonical locks: L0 (SHARE) -> L0b -> L0c -> L11a (Bank Account) -> L12a (Bank Deposit)
	lock_enablement_transition(shared=True)
	lock_period_sentinel_shared()
	lock_active_enablement_cycle("SHARE")
	lock_bank_accounts([probe["bank_account"]])
	lock_bank_deposits([deposit_name])

	doc = frappe.get_doc("Bank Deposit", deposit_name, for_update=True)
	doc.check_permission("submit")
	if doc.bank_account != probe["bank_account"]:
		frappe.throw(_("Bank Deposit {0} changed concurrently. Please reload and retry.").format(deposit_name))

	get_authorized_bank_account(doc.bank_account, ptype="read", require_enabled=True, for_update=True)
	quantum = Decimal(1).scaleb(-cint(doc.currency_precision or 2))
	amt_dec = to_decimal(doc.amount, quantum)

	effective_confirm_directly = (
		cint(confirm_directly) if confirm_directly is not None else cint(doc.confirm_directly)
	)
	effective_cutoff_cls = (
		same_day_cutoff_classification.strip()
		if same_day_cutoff_classification is not None
		else (doc.same_day_cutoff_classification or "").strip()
	)
	effective_cutoff_note = (
		cutoff_determination_note.strip()
		if cutoff_determination_note is not None
		else (doc.cutoff_determination_note or "").strip()
	)
	effective_attachment = (
		supporting_attachment.strip()
		if supporting_attachment is not None
		else (doc.supporting_attachment or "").strip()
	)

	payload = {
		"actor": frappe.session.user,
		"action": "submit",
		"name": doc.name,
		"expected_modified": str(expected_modified or ""),
		"bank_account": doc.bank_account,
		"deposit_date": str(getdate(doc.deposit_date)),
		"reference_no": clean_bank_statement_reference(doc.reference_no),
		"amount": str(amt_dec),
		"confirm_directly": effective_confirm_directly,
		"same_day_cutoff_classification": effective_cutoff_cls,
		"cutoff_determination_note": effective_cutoff_note,
		"supporting_attachment": effective_attachment,
	}
	payload_hash = canonical_payload_digest(payload)

	# Idempotency check BEFORE expected_modified
	replay = _check_action_idempotency(doc, "submit", req_id, payload_hash)
	if replay is not None:
		return replay

	_check_expected_modified(doc, expected_modified)

	if cint(doc.docstatus) != 0 or doc.status != "Draft":
		frappe.throw(_("Only Draft Bank Deposits can be submitted."))

	# Enforce permlevel 1 write access on confirm_directly for the CURRENT actor (defeats stale draft flag!)
	if effective_confirm_directly and not _has_direct_confirm_permission(doc):
		frappe.throw(
			_("You do not have permission to directly confirm a Bank Deposit."),
			frappe.PermissionError,
		)

	if effective_attachment:
		effective_attachment = validate_private_supporting_attachment(
			effective_attachment, field_label=_("Supporting Attachment")
		)

	canonical_ref = assert_bank_reference_available(
		doc.bank_account, doc.reference_no, exclude_deposit=doc.name
	)
	# Mutual veto with Income Receipt under already-held L11a lock
	doc.run_method("validate_bank_reference", canonical_ref=canonical_ref)

	doc.confirm_directly = effective_confirm_directly
	doc.same_day_cutoff_classification = effective_cutoff_cls
	doc.cutoff_determination_note = effective_cutoff_note or None
	doc.supporting_attachment = effective_attachment or None
	doc.active_reference_key = canonical_ref

	now_dt = local_now()
	doc.submitted_by = frappe.session.user
	doc.submitted_at = now_dt

	if effective_confirm_directly:
		mode, cyc, tob_ref = _classify_confirmation_treasury_mode(doc)
		doc.status = "Confirmed"
		doc.confirmed_by = frappe.session.user
		doc.confirmed_at = now_dt
		doc.confirmed_treasury_mode = mode
		doc.enablement_cycle = cyc
		doc.opening_balance_reference = tob_ref
		doc.treasury_ledger_entry = None
		doc.applied_amount = 0
		doc.refunded_amount = 0
		doc.available_balance = float(amt_dec)
	else:
		mode = ""
		doc.status = "Pending Verification"
		doc.applied_amount = 0
		doc.refunded_amount = 0
		doc.available_balance = 0

	with authorized_execution_plan(
		doc,
		issuer=BankDeposit._execution_issuer,
		operation="submit_bank_deposit",
		action="submit",
		from_docstatus=0,
		to_docstatus=1,
		from_status="Draft",
		to_status=doc.status,
		expected_modified=str(doc.modified),
		payload=payload,
	):
		doc.submit()

	tle_name = None
	if effective_confirm_directly and mode == "Posted to Cycle":
		tle = record_bank_deposit_movement(doc.name, canonical_ref=canonical_ref, reversing=False)
		tle_name = tle.name
		_persist_internal_fields(doc, {"treasury_ledger_entry": tle_name})

	result = {
		"name": doc.name,
		"status": doc.status,
		"confirmed_treasury_mode": doc.confirmed_treasury_mode or "",
		"treasury_ledger_entry": doc.treasury_ledger_entry,
		"opening_balance_reference": doc.opening_balance_reference,
		"available_balance": float(doc.available_balance),
		"modified": str(doc.modified),
	}
	_persist_internal_fields(
		doc,
		{
			"submit_request_id": req_id,
			"submit_payload_hash": payload_hash,
			"submit_result_json": json.dumps(result, sort_keys=True),
		},
	)
	return result


@frappe.whitelist(methods=["POST"])
def confirm_bank_deposit(
	deposit_name: str,
	same_day_cutoff_classification: str | None = None,
	cutoff_determination_note: str | None = None,
	supporting_attachment: str | None = None,
	expected_modified: str | None = None,
	request_id: str | None = None,
) -> dict:
	"""Confirm a Pending Verification Bank Deposit (Procedure B) under L0 -> L11a -> L12a -> L14b."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	req_id = _require_request_id(request_id, _("confirming a Bank Deposit"))

	probe = frappe.db.get_value("Bank Deposit", deposit_name, ["name", "bank_account"], as_dict=True)
	if not probe:
		frappe.throw(_("Bank Deposit {0} does not exist.").format(deposit_name), frappe.DoesNotExistError)

	lock_enablement_transition(shared=True)
	lock_period_sentinel_shared()
	lock_active_enablement_cycle("SHARE")
	lock_bank_accounts([probe["bank_account"]])
	lock_bank_deposits([deposit_name])

	doc = frappe.get_doc("Bank Deposit", deposit_name, for_update=True)
	doc.check_permission("write")
	if not _has_direct_confirm_permission(doc):
		frappe.throw(
			_("You do not have permission to confirm a Bank Deposit."),
			frappe.PermissionError,
		)
	get_authorized_bank_account(doc.bank_account, ptype="read", require_enabled=True, for_update=True)

	quantum = Decimal(1).scaleb(-cint(doc.currency_precision or 2))
	amt_dec = to_decimal(doc.amount, quantum)

	effective_cutoff_cls = (
		same_day_cutoff_classification.strip()
		if same_day_cutoff_classification is not None
		else (doc.same_day_cutoff_classification or "").strip()
	)
	effective_cutoff_note = (
		cutoff_determination_note.strip()
		if cutoff_determination_note is not None
		else (doc.cutoff_determination_note or "").strip()
	)
	effective_attachment = (
		supporting_attachment.strip()
		if supporting_attachment is not None
		else (doc.supporting_attachment or "").strip()
	)

	payload = {
		"actor": frappe.session.user,
		"action": "confirm",
		"name": doc.name,
		"expected_modified": str(expected_modified or ""),
		"bank_account": doc.bank_account,
		"amount": str(amt_dec),
		"same_day_cutoff_classification": effective_cutoff_cls,
		"cutoff_determination_note": effective_cutoff_note,
		"supporting_attachment": effective_attachment,
	}
	payload_hash = canonical_payload_digest(payload)

	replay = _check_action_idempotency(doc, "confirm", req_id, payload_hash)
	if replay is not None:
		return replay

	_check_expected_modified(doc, expected_modified)

	if cint(doc.docstatus) != 1 or doc.status != "Pending Verification":
		frappe.throw(_("Only Bank Deposits in Pending Verification can be confirmed."))

	if effective_attachment:
		effective_attachment = validate_private_supporting_attachment(
			effective_attachment, field_label=_("Supporting Attachment")
		)

	canonical_ref = assert_bank_reference_available(
		doc.bank_account, doc.reference_no, exclude_deposit=doc.name
	)
	doc.run_method("validate_bank_reference", canonical_ref=canonical_ref)

	doc.same_day_cutoff_classification = effective_cutoff_cls
	doc.cutoff_determination_note = effective_cutoff_note or None
	doc.supporting_attachment = effective_attachment or None

	mode, cyc, tob_ref = _classify_confirmation_treasury_mode(doc)
	now_dt = local_now()
	doc.status = "Confirmed"
	doc.confirmed_by = frappe.session.user
	doc.confirmed_at = now_dt
	doc.confirmed_treasury_mode = mode
	doc.enablement_cycle = cyc
	doc.opening_balance_reference = tob_ref
	doc.treasury_ledger_entry = None
	doc.applied_amount = 0
	doc.refunded_amount = 0
	doc.available_balance = float(amt_dec)
	doc.active_reference_key = canonical_ref

	with authorized_execution_plan(
		doc,
		issuer=BankDeposit._execution_issuer,
		operation="confirm_bank_deposit",
		action="confirm",
		from_docstatus=1,
		to_docstatus=1,
		from_status="Pending Verification",
		to_status="Confirmed",
		expected_modified=str(doc.modified),
		payload=payload,
	):
		doc.save()

	if mode == "Posted to Cycle":
		tle = record_bank_deposit_movement(doc.name, canonical_ref=canonical_ref, reversing=False)
		_persist_internal_fields(doc, {"treasury_ledger_entry": tle.name})

	result = {
		"name": doc.name,
		"status": doc.status,
		"confirmed_treasury_mode": doc.confirmed_treasury_mode or "",
		"treasury_ledger_entry": doc.treasury_ledger_entry,
		"opening_balance_reference": doc.opening_balance_reference,
		"available_balance": float(doc.available_balance),
		"modified": str(doc.modified),
	}
	_persist_internal_fields(
		doc,
		{
			"confirm_request_id": req_id,
			"confirm_payload_hash": payload_hash,
			"confirm_result_json": json.dumps(result, sort_keys=True),
		},
	)
	return result


@frappe.whitelist(methods=["POST"])
def reject_bank_deposit(
	deposit_name: str,
	reason: str,
	expected_modified: str | None = None,
	request_id: str | None = None,
) -> dict:
	"""Reject a Pending Verification Bank Deposit, releasing its active_reference_key."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	req_id = _require_request_id(request_id, _("rejecting a Bank Deposit"))
	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Rejection Reason is required."))

	probe = frappe.db.get_value("Bank Deposit", deposit_name, ["name", "bank_account"], as_dict=True)
	if not probe:
		frappe.throw(_("Bank Deposit {0} does not exist.").format(deposit_name), frappe.DoesNotExistError)

	lock_enablement_transition(shared=True)
	lock_period_sentinel_shared()
	lock_active_enablement_cycle("SHARE")
	lock_bank_accounts([probe["bank_account"]])
	lock_bank_deposits([deposit_name])

	doc = frappe.get_doc("Bank Deposit", deposit_name, for_update=True)
	doc.check_permission("cancel")
	if not _has_direct_confirm_permission(doc):
		frappe.throw(
			_("You do not have permission to reject a Bank Deposit."),
			frappe.PermissionError,
		)
	get_authorized_bank_account(doc.bank_account, ptype="read", require_enabled=False, for_update=True)

	payload = {
		"actor": frappe.session.user,
		"action": "reject",
		"name": doc.name,
		"expected_modified": str(expected_modified or ""),
		"reason": clean_reason,
	}
	payload_hash = canonical_payload_digest(payload)

	replay = _check_action_idempotency(doc, "reject", req_id, payload_hash)
	if replay is not None:
		return replay

	_check_expected_modified(doc, expected_modified)

	if cint(doc.docstatus) != 1 or doc.status != "Pending Verification":
		frappe.throw(_("Only Bank Deposits in Pending Verification can be rejected."))

	with isolated_savepoint("reject_bank_deposit"):
		now_dt = local_now()
		doc.update(
			{
				"status": "Rejected",
				"active_reference_key": None,
				"available_balance": 0,
				"rejected_by": frappe.session.user,
				"rejected_at": now_dt,
				"rejection_reason": clean_reason,
			}
		)
		with authorized_execution_plan(
			doc,
			issuer=BankDeposit._execution_issuer,
			operation="reject_bank_deposit",
			action="reject",
			from_docstatus=1,
			to_docstatus=2,
			from_status="Pending Verification",
			to_status="Rejected",
			expected_modified=str(doc.modified),
			payload=payload,
		):
			doc.cancel()

		result = {
			"name": doc.name,
			"status": "Rejected",
			"rejection_reason": clean_reason,
			"modified": str(doc.modified),
		}
		_persist_internal_fields(
			doc,
			{
				"reject_request_id": req_id,
				"reject_payload_hash": payload_hash,
				"reject_result_json": json.dumps(result, sort_keys=True),
			},
		)
	return result


@frappe.whitelist(methods=["POST"])
def cancel_bank_deposit(
	deposit_name: str,
	reason: str,
	expected_modified: str | None = None,
	request_id: str | None = None,
) -> dict:
	"""Cancel an unused Confirmed Bank Deposit, reversing TLE only if posted in the active cycle."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	req_id = _require_request_id(request_id, _("cancelling a Bank Deposit"))
	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Cancellation Reason is required."))

	probe = frappe.db.get_value("Bank Deposit", deposit_name, ["name", "bank_account"], as_dict=True)
	if not probe:
		frappe.throw(_("Bank Deposit {0} does not exist.").format(deposit_name), frappe.DoesNotExistError)

	lock_enablement_transition(shared=True)
	lock_period_sentinel_shared()
	lock_active_enablement_cycle("SHARE")
	lock_bank_accounts([probe["bank_account"]])
	lock_bank_deposits([deposit_name])

	doc = frappe.get_doc("Bank Deposit", deposit_name, for_update=True)
	doc.check_permission("cancel")
	if not _has_direct_confirm_permission(doc):
		frappe.throw(
			_("You do not have permission to cancel a Confirmed Bank Deposit."),
			frappe.PermissionError,
		)
	get_authorized_bank_account(doc.bank_account, ptype="read", require_enabled=False, for_update=True)

	payload = {
		"actor": frappe.session.user,
		"action": "cancel",
		"name": doc.name,
		"expected_modified": str(expected_modified or ""),
		"reason": clean_reason,
	}
	payload_hash = canonical_payload_digest(payload)

	replay = _check_action_idempotency(doc, "cancel", req_id, payload_hash)
	if replay is not None:
		return replay

	_check_expected_modified(doc, expected_modified)

	if cint(doc.docstatus) != 1 or doc.status != "Confirmed":
		frappe.throw(_("Only Confirmed Bank Deposits can be cancelled."))

	quantum = Decimal(1).scaleb(-cint(doc.currency_precision or 2))
	applied_dec = to_decimal(doc.applied_amount, quantum)
	refunded_dec = to_decimal(doc.refunded_amount, quantum)
	if applied_dec > 0 or refunded_dec > 0:
		frappe.throw(
			_(
				"Cannot cancel Bank Deposit {0} because it has active applications ({1}) or refunds ({2})."
			).format(doc.name, applied_dec, refunded_dec)
		)

	amt_dec = to_decimal(doc.amount, quantum)
	rev_tle_name = None

	# Reversal in TLE happens ONLY when this deposit actually posted a TLE in the CURRENT active cycle
	should_reverse_tle = False
	if (
		doc.confirmed_treasury_mode == "Posted to Cycle"
		and doc.treasury_ledger_entry
		and is_treasury_enabled(for_financial_operation=True)
	):
		active_cycle = lock_active_enablement_cycle("SHARE")
		if active_cycle and doc.enablement_cycle == active_cycle["name"]:
			assert_period_open(getdate(local_today()))
			balances = get_container_balances(
				"Bank Account", doc.bank_account, active_cycle["name"], for_update=True
			)
			if balances["available_balance"] < amt_dec:
				frappe.throw(
					_(
						"Insufficient available balance in Bank Account {0} ({1} < {2}) to reverse Bank Deposit {3}."
					).format(doc.bank_account, balances["available_balance"], amt_dec, doc.name)
				)
			should_reverse_tle = True

	with isolated_savepoint("cancel_bank_deposit"):
		now_dt = local_now()
		doc.update(
			{
				"status": "Cancelled",
				"active_reference_key": None,
				"available_balance": 0,
				"cancelled_by": frappe.session.user,
				"cancelled_at": now_dt,
				"cancellation_reason": clean_reason,
			}
		)
		with authorized_execution_plan(
			doc,
			issuer=BankDeposit._execution_issuer,
			operation="cancel_bank_deposit",
			action="cancel",
			from_docstatus=1,
			to_docstatus=2,
			from_status="Confirmed",
			to_status="Cancelled",
			expected_modified=str(doc.modified),
			payload=payload,
		):
			doc.cancel()

		if should_reverse_tle:
			rev_tle = record_bank_deposit_movement(doc.name, reversing=True, remarks=clean_reason)
			rev_tle_name = rev_tle.name

		result = {
			"name": doc.name,
			"status": "Cancelled",
			"reversal_ledger_entry": rev_tle_name,
			"cancellation_reason": clean_reason,
			"modified": str(doc.modified),
		}
		_persist_internal_fields(
			doc,
			{
				"reversal_ledger_entry": rev_tle_name,
				"cancel_request_id": req_id,
				"cancel_payload_hash": payload_hash,
				"cancel_result_json": json.dumps(result, sort_keys=True),
			},
		)
	return result


# ---------------------------------------------------------------------------
# Internal non-whitelisted CAS capacity mutation operations
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Single-use DepositMutationClaim (for Bank Deposit consumption/restoration)
# ---------------------------------------------------------------------------


@dataclass
class DepositMutationClaim:
	claim_id: str
	site: str | None
	db_id: int
	tx_generation: int
	actor: str
	source_doctype: str
	source_name: str
	action: str  # "APPLY" | "RESTORE" | "REFUND" | "REVERSE_REFUND"
	mutation_key: str
	bank_account: str
	bank_deposit: str
	amount: Decimal
	consumed: bool = False
	valid: bool = True


def _verify_deposit_transition(claim, *, completed):
	source_doctype, source_name, action = claim.source_doctype, claim.source_name, claim.action
	bank_account, bank_deposit, amount = claim.bank_account, claim.bank_deposit, claim.amount
	mutation_key = claim.mutation_key
	if action not in ("APPLY", "RESTORE", "REFUND", "REVERSE_REFUND"):
		raise ValueError(f"Invalid DepositMutationClaim action: {action!r}")
	source_type, key_field, state_field, amount_field, docstatus, state = {
		"APPLY": ("Payment Receipt", "deposit_application_key", "deposit_application_state",
				  "bank_deposit_amount", 1, "Applied"),
		"RESTORE": ("Payment Receipt", "deposit_reversal_key", "deposit_application_state",
					"bank_deposit_amount", 2, "Restored"),
		"REFUND": ("Bank Deposit Refund", "refund_execution_key", "refund_execution_state",
				   "amount", 1, "Executed"),
		"REVERSE_REFUND": ("Bank Deposit Refund", "refund_reversal_key", "refund_execution_state",
						   "amount", 2, "Reversed"),
	}[action]
	if source_doctype != source_type:
		frappe.throw(_("Invalid deposit mutation authorization."), frappe.PermissionError)
	source = frappe.db.get_value(
		source_type, source_name,
		["docstatus", "bank_account", "bank_deposit", key_field, state_field, amount_field],
		as_dict=True, for_update=True,
	)
	if not source or (
		cint(source.docstatus) != docstatus
		or source.bank_account != bank_account
		or source.bank_deposit != bank_deposit
		or (source[key_field] or None) != (mutation_key if completed else None)
		or (source[state_field] or None) != (state if completed else {"RESTORE": "Applied", "REVERSE_REFUND": "Executed"}.get(action))
		or Decimal(str(source[amount_field])) != amount
	):
		frappe.throw(_("Invalid deposit mutation authorization."), frappe.PermissionError)


def issue_deposit_mutation_claim(
	*, source_doctype, source_name, action, mutation_key, bank_account, bank_deposit, amount, owner=None,
) -> DepositMutationClaim:
	"""Witness the locked pre-CAS state. A historical terminal marker cannot mint a claim."""
	from qota.common.transactions import assert_execution_capability

	if not owner or owner.name != source_name or owner.doctype != source_doctype:
		raise frappe.PermissionError
	assert_execution_capability(owner, action="submit" if action in ("APPLY", "REFUND") else "cancel")
	claim = DepositMutationClaim(
		claim_id=secrets.token_hex(16),
		site=getattr(frappe.local, "site", None),
		db_id=id(frappe.local.db),
		tx_generation=get_tx_generation(),
		actor=frappe.session.user,
		source_doctype=source_doctype,
		source_name=source_name,
		action=action,
		mutation_key=mutation_key,
		bank_account=bank_account,
		bank_deposit=bank_deposit,
		amount=amount,
	)
	_verify_deposit_transition(claim, completed=False)
	register_transaction_authorization(_claim_identity(claim), claim)
	return claim


def _claim_identity(claim):
	return ("deposit", claim.source_doctype, claim.source_name, claim.action, claim.mutation_key,
		claim.bank_account, claim.bank_deposit, claim.amount, claim.actor)


def get_deposit_application_totals(deposit_name: str) -> dict:
	"""Reconcile balances with the active applications and refunds from one read snapshot."""
	parts = frappe.db.sql(
		"""
		SELECT d.amount, d.available_balance, d.applied_amount, d.refunded_amount,
		       (SELECT COALESCE(SUM(r.bank_deposit_amount), 0)
		          FROM `tabPayment Receipt` r
		         WHERE r.bank_deposit = d.name AND r.docstatus = 1
		           AND r.deposit_application_state = 'Applied') AS active_applications,
		       (SELECT COALESCE(SUM(r.amount), 0)
		          FROM `tabBank Deposit Refund` r
		         WHERE r.bank_deposit = d.name AND r.docstatus = 1
		           AND r.refund_execution_state = 'Executed') AS active_refunds
		FROM `tabBank Deposit` d WHERE d.name = %s AND d.status = 'Confirmed'
		""",
		(deposit_name,), as_dict=True,
	)
	return parts[0] if parts else {}


def _consume_deposit_mutation_claim(
	claim: DepositMutationClaim,
	*,
	expected_deposit: str,
	expected_action: str,
) -> DepositMutationClaim:
	"""Verify and consume a single-use DepositMutationClaim inside Bank Deposit."""
	if not isinstance(claim, DepositMutationClaim):
		frappe.throw(_("Invalid deposit mutation authorization."), frappe.PermissionError)
	stored = pop_transaction_authorization(_claim_identity(claim))
	if stored is not claim or not claim.valid or claim.consumed:
		frappe.throw(_("Deposit mutation authorization is invalid or already consumed."), frappe.PermissionError)
	if (
		claim.site != getattr(frappe.local, "site", None)
		or claim.db_id != id(frappe.local.db)
		or claim.tx_generation != get_tx_generation()
		or claim.actor != frappe.session.user
		or claim.bank_deposit != expected_deposit
		or claim.action != expected_action
	):
		claim.valid = False
		frappe.throw(_("Deposit mutation authorization context mismatch."), frappe.PermissionError)
	_verify_deposit_transition(claim, completed=True)
	claim.consumed = True
	claim.valid = False
	return claim


def _apply_capacity_mutation(
	claim: DepositMutationClaim,
	*,
	expected_action: str,
	applied_delta_sign: int,
	refunded_delta_sign: int,
	available_delta_sign: int,
) -> dict:
	"""Atomically update Bank Deposit aggregates under L12a lock after consuming DepositMutationClaim."""
	deposit_name = claim.bank_deposit
	consumed = _consume_deposit_mutation_claim(
		claim, expected_deposit=deposit_name, expected_action=expected_action
	)

	row = frappe.db.get_value(
		"Bank Deposit",
		deposit_name,
		[
			"name",
			"docstatus",
			"status",
			"bank_account",
			"currency",
			"currency_precision",
			"amount",
			"applied_amount",
			"refunded_amount",
			"available_balance",
		],
		as_dict=True,
		for_update=True,
	)
	if not row or cint(row["docstatus"]) != 1 or row["status"] != "Confirmed":
		frappe.throw(_("Bank Deposit {0} must be Confirmed to adjust its capacity.").format(deposit_name))
	if row["bank_account"] != consumed.bank_account:
		frappe.throw(_("Bank Deposit {0} does not belong to Bank Account {1}.").format(deposit_name, consumed.bank_account))

	precision = cint(row["currency_precision"] or 2)
	quantum = Decimal(1).scaleb(-precision)
	zero = Decimal("0").quantize(quantum)

	delta = to_decimal(consumed.amount, quantum)
	if delta < quantum:
		frappe.throw(_("Bank Deposit mutation amount must be positive."))

	confirmed_amt = to_decimal(row["amount"], quantum)
	cur_applied = to_decimal(row["applied_amount"], quantum)
	cur_refunded = to_decimal(row["refunded_amount"], quantum)
	cur_avail = to_decimal(row["available_balance"], quantum)

	if cur_avail + cur_applied + cur_refunded != confirmed_amt:
		frappe.throw(
			_("Bank Deposit {0} balance conservation invariant violated.").format(deposit_name)
		)

	new_applied = (cur_applied + delta * applied_delta_sign).quantize(quantum)
	new_refunded = (cur_refunded + delta * refunded_delta_sign).quantize(quantum)
	new_avail = (cur_avail + delta * available_delta_sign).quantize(quantum)

	if new_avail < zero or new_applied < zero or new_refunded < zero:
		frappe.throw(
			_(
				"Insufficient Bank Deposit balance on {0}: available {1}, requested {2}."
			).format(deposit_name, cur_avail, delta)
		)
	if new_avail + new_applied + new_refunded != confirmed_amt:
		frappe.throw(
			_("Bank Deposit {0} balance conservation check failed after mutation.").format(deposit_name)
		)

	frappe.db.sql(
		"""
		UPDATE `tabBank Deposit`
		SET applied_amount = %s,
		    refunded_amount = %s,
		    available_balance = %s
		WHERE name = %s
		  AND docstatus = 1
		  AND status = 'Confirmed'
		  AND applied_amount = %s
		  AND refunded_amount = %s
		  AND available_balance = %s
		""",
		(
			new_applied,
			new_refunded,
			new_avail,
			deposit_name,
			cur_applied,
			cur_refunded,
			cur_avail,
		),
	)
	if cint(frappe.db.sql("SELECT ROW_COUNT()")[0][0]) != 1:
		frappe.throw(
			_("Concurrent Bank Deposit balance modification detected on {0}.").format(deposit_name)
		)
	return {
		"bank_deposit": deposit_name,
		"amount": confirmed_amt,
		"applied_amount": new_applied,
		"refunded_amount": new_refunded,
		"available_balance": new_avail,
	}


def consume_confirmed_balance(claim: DepositMutationClaim) -> dict:
	"""Decrease available_balance and increase applied_amount on a Confirmed Bank Deposit."""
	return _apply_capacity_mutation(
		claim,
		expected_action="APPLY",
		applied_delta_sign=1,
		refunded_delta_sign=0,
		available_delta_sign=-1,
	)


def restore_confirmed_balance(claim: DepositMutationClaim) -> dict:
	"""Restore available_balance and decrease applied_amount upon Payment Receipt cancellation."""
	return _apply_capacity_mutation(
		claim,
		expected_action="RESTORE",
		applied_delta_sign=-1,
		refunded_delta_sign=0,
		available_delta_sign=1,
	)


def record_refund_deduction(claim: DepositMutationClaim) -> dict:
	"""Decrease available_balance and increase refunded_amount upon Bank Deposit Refund."""
	return _apply_capacity_mutation(
		claim,
		expected_action="REFUND",
		applied_delta_sign=0,
		refunded_delta_sign=1,
		available_delta_sign=-1,
	)


def restore_erroneous_refund(claim: DepositMutationClaim) -> dict:
	"""Restore available_balance and decrease refunded_amount upon erroneous BDR correction."""
	return _apply_capacity_mutation(
		claim,
		expected_action="REVERSE_REFUND",
		applied_delta_sign=0,
		refunded_delta_sign=-1,
		available_delta_sign=1,
	)


# ---------------------------------------------------------------------------
# Desk routing & Bank Account veto hooks
# ---------------------------------------------------------------------------


def desk_savedocs_submit(parsed: dict, action: str):
	"""Route Desk Submit on Bank Deposit to pre-locked submit_bank_deposit."""
	name = parsed.get("name")
	if not name:
		frappe.throw(_("Save the Bank Deposit draft before submitting."))
	submit_bank_deposit(
		deposit_name=name,
		confirm_directly=parsed.get("confirm_directly"),
		same_day_cutoff_classification=parsed.get("same_day_cutoff_classification"),
		cutoff_determination_note=parsed.get("cutoff_determination_note"),
		supporting_attachment=parsed.get("supporting_attachment"),
		expected_modified=parsed.get("modified"),
		request_id=parsed.get("_request_id") or f"DESK-SUBMIT:{name}:{parsed.get('modified') or ''}",
	)
	doc = frappe.get_doc("Bank Deposit", name)
	frappe.response["docs"] = [doc]
	return doc


def on_bank_account_disable_validation(doc, method=None) -> None:
	"""Veto disabling a Bank Account while Pending Verification or available Confirmed deposits exist."""
	rows = frappe.db.sql(
		"""
		SELECT name, status
		FROM `tabBank Deposit`
		WHERE bank_account = %s
		  AND docstatus = 1
		  AND (status = 'Pending Verification' OR (status = 'Confirmed' AND available_balance > 0))
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
		as_dict=True,
	)
	if rows:
		frappe.throw(
			_("Cannot disable Bank Account {0} while Bank Deposit {1} ({2}) has active balance or pending verification.").format(
				doc.name, rows[0]["name"], _(rows[0]["status"])
			)
		)


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any Bank Deposit."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabBank Deposit`
		WHERE bank_account = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by Bank Deposit {1}.").format(
				doc.name, rows[0][0]
			)
		)

def get_pending_deposit_totals() -> dict:
	deposits = "Bank Deposit"
	if can_read_fields(deposits, ("status", "docstatus")):
		fields = ["name"]
		has_amount = can_read_fields(deposits, ("amount",))
		if has_amount:
			fields.append("amount")
		scope = frappe.get_list(
			deposits,
			fields=fields,
			order_by=None,
			run=False,
			filters={"docstatus": 1, "status": "Pending Verification"},
		).as_("pending_bd")
		query = frappe.qb.from_(scope).select(Count(scope.name).as_("pending_bank_deposits"))
		if has_amount:
			query = query.select(Coalesce(Sum(scope.amount), 0).as_("pending_bank_deposit_amount"))
		return query.run(as_dict=True)[0]
	return {}


def validate_receipt_application(bd_name, bd_dec, quantum, *, submitting):
	"""Lock and check the account, deposit, and capacity at the requested instant."""
	probe = frappe.db.get_value("Bank Deposit", bd_name, ["name", "bank_account"], as_dict=True)
	if not probe:
		frappe.throw(_("Bank Deposit {0} does not exist.").format(bd_name))
	if submitting and probe.bank_account:
		lock_bank_accounts([probe.bank_account])
		lock_bank_deposits([bd_name])
	bd = frappe.db.get_value(
		"Bank Deposit",
		bd_name,
		["name", "docstatus", "status", "bank_account", "available_balance", "amount"],
		as_dict=True,
		for_update=submitting,
	)
	if not bd:
		frappe.throw(_("Bank Deposit {0} does not exist.").format(bd_name))
	frappe.has_permission("Bank Deposit", "read", doc=bd_name, throw=True)
	get_authorized_bank_account(
		bd.bank_account,
		ptype="read",
		require_enabled=True,
		for_update=submitting,
	)
	if cint(bd.docstatus) != 1 or bd.status != "Confirmed":
		frappe.throw(
			_("Bank Deposit {0} must be Confirmed before it can be applied to a Payment Receipt.").format(
				bd_name
			)
		)
	avail_bd = to_decimal(bd.available_balance, quantum)
	if bd_dec > avail_bd:
		frappe.throw(
			_(
				"Requested Bank Deposit amount ({0}) exceeds available balance ({1}) on Bank Deposit {2}."
			).format(bd_dec, avail_bd, bd_name)
		)
	if probe.bank_account != bd.bank_account:
		raise frappe.TimestampMismatchError
	return bd.bank_account


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	count = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabBank Deposit`
		WHERE docstatus = 1 AND status = 'Pending Verification'
		LOCK IN SHARE MODE""",
	)[0][0]
	reason = _("Deposits pending verification ({0})").format(count)
	seal.record("Bank Deposit", ok=not count, reason=reason)
