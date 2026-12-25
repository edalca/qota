# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Real partial or total bank refund of an unapplied Confirmed Bank Deposit balance."""

from __future__ import annotations

import json
from collections.abc import Iterable
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.collections.doctype.bank_account.bank_account import (
	clean_bank_statement_reference,
	get_authorized_bank_account,
	lock_bank_accounts,
	normalize_bank_statement_reference,
)
from qota.collections.doctype.bank_deposit.bank_deposit import (
	issue_deposit_mutation_claim,
	lock_bank_deposits,
	record_refund_deduction,
	restore_erroneous_refund,
)
from qota.common.dates import local_now, local_today
from qota.common.files import validate_private_supporting_attachment
from qota.common.money import to_decimal
from qota.common.naming import next_document_name
from qota.common.transactions import (
	assert_execution_capability,
	authorized_execution_plan,
	block_document_rename,
	canonical_payload_digest,
	get_active_capability,
	reject_direct_submitted_insert,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	lock_active_enablement_cycle,
	lock_enablement_transition,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	get_container_balances,
	record_bank_deposit_refund_movement,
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

REGISTRATION_ERROR_CORRECTION = "Registration Error \u2014 No Bank Outflow Occurred"
_BDR_INTERNAL_WRITE_AUTH = object()
_PROTECTED_FIELDS: frozenset[str] = frozenset(
	{
		"status",
		"active_refund_reference_key",
		"refund_execution_key",
		"refund_reversal_key",
		"refund_execution_state",
		"treasury_mode",
		"enablement_cycle",
		"treasury_ledger_entry",
		"reversal_ledger_entry",
		"executed_by",
		"executed_at",
		"error_correction_type",
		"cancelled_by",
		"cancelled_at",
		"cancellation_reason",
		"create_request_id",
		"create_payload_hash",
		"create_result_json",
		"submit_request_id",
		"submit_payload_hash",
		"submit_result_json",
		"cancel_request_id",
		"cancel_payload_hash",
		"cancel_result_json",
	}
)


def lock_bank_deposit_refunds(names: Iterable[str]) -> list[str]:
	"""Lock Bank Deposit Refund header rows in ascending name order (`L12b`)."""
	unique_names = sorted({str(name).strip() for name in names if name and str(name).strip()})
	if not unique_names:
		return []
	return list(
		frappe.db.get_values(
			"Bank Deposit Refund",
			filters={"name": ("in", unique_names)},
			fieldname="name",
			order_by="name asc",
			for_update=True,
			pluck=True,
		)
		or ()
	)


def _require_request_id(request_id: str | None, action_label: str) -> str:
	clean = (request_id or "").strip()
	if not clean or len(clean) > 120:
		frappe.throw(_("A valid request_id is required for {0}.").format(action_label))
	return clean


def _check_replay_access(doc, result):
	from qota.common.home import can_read_fields

	doc.check_permission("read")
	frappe.has_permission("Bank Account", "read", doc=doc.bank_account, throw=True)
	frappe.has_permission("Bank Deposit", "read", doc=doc.bank_deposit, throw=True)
	fields = [key for key in result if doc.meta.has_field(key)]
	if not can_read_fields(doc.doctype, [*fields, "status", "bank_account", "bank_deposit"]):
		raise frappe.PermissionError


def _check_action_idempotency(
	doc: Document,
	action: str,
	request_id: str,
	payload_hash: str,
) -> dict | None:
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
			_("Action '{0}' was already executed on Bank Deposit Refund {1}.").format(action, doc.name)
		)

	other = frappe.db.sql(
		f"SELECT name, `{hash_field}`, `{res_field}`, status FROM `tabBank Deposit Refund` WHERE `{req_field}` = %s LIMIT 1",
		(request_id,),
		as_dict=True,
	)
	if other:
		row = other[0]
		_check_replay_access(frappe.get_doc("Bank Deposit Refund", row.name), json.loads(row.get(res_field) or "{}"))
		frappe.has_permission("Bank Deposit Refund", "read", doc=row["name"], throw=True)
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


class BankDepositRefund(Document):
	_execution_issuer = object()

	"""Real outgoing bank refund against a Confirmed Bank Deposit's available balance."""

	def check_if_latest(self):
		lock_enablement_transition(shared=True)
		return super().check_if_latest()

	def autoname(self) -> None:
		self.name = next_document_name(self)

	def _save(self, *args, **kwargs):
		target = cint(self.docstatus)
		if target:
			actions = ("submit",) if cint(self.docstatus) == 1 else ("cancel",)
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
			frappe.throw(_("Bank Deposit Refund records cannot be amended."))

		previous = self.get_doc_before_save()
		# Defeat pre-locked REST PUT / direct save transitions locally at L12b without requesting L11a/L12a!
		if (previous and cint(previous.docstatus) != 0) or cint(self.docstatus) != 0:
			cap = get_active_capability(self)
			if cap is None:
				frappe.throw(
					_(
						"Direct state transition or post-submit edit on Bank Deposit Refund is not permitted. Use the authorized server operation."
					),
					frappe.PermissionError,
				)
			return

		# Draft validation (0 -> 0)
		self.status = "Draft"
		self.active_refund_reference_key = None
		self.refund_execution_key = None
		self.refund_reversal_key = None
		self.refund_execution_state = ""
		self.treasury_mode = ""
		self.enablement_cycle = None
		self.treasury_ledger_entry = None
		self.reversal_ledger_entry = None
		self.executed_by = None
		self.executed_at = None
		self.error_correction_type = ""
		self.cancelled_by = None
		self.cancelled_at = None
		self.cancellation_reason = None

		if not self.bank_deposit:
			frappe.throw(_("Bank Deposit is required."))
		dep = frappe.db.get_value(
			"Bank Deposit",
			self.bank_deposit,
			[
				"name",
				"docstatus",
				"status",
				"bank_account",
				"deposit_date",
				"currency",
				"currency_precision",
				"available_balance",
			],
			as_dict=True,
		)
		if not dep or cint(dep["docstatus"]) != 1 or dep["status"] != "Confirmed":
			frappe.throw(_("Bank Deposit {0} must be Confirmed before recording a refund.").format(self.bank_deposit))

		frappe.has_permission("Bank Deposit", "read", doc=self.bank_deposit, throw=True)
		get_authorized_bank_account(dep["bank_account"], ptype="read", require_enabled=True, for_update=False)

		self.bank_account = dep["bank_account"]
		self.currency = dep["currency"]
		self.currency_precision = cint(dep["currency_precision"] or 2)
		quantum = Decimal(1).scaleb(-self.currency_precision)

		if not self.refund_date:
			frappe.throw(_("Refund Date is required."))
		self.refund_date = getdate(self.refund_date)
		if self.refund_date > getdate(local_today()):
			frappe.throw(_("Refund Date cannot be in the future."))
		if self.refund_date < getdate(dep["deposit_date"]):
			frappe.throw(
				_("Refund Date ({0}) cannot precede the Bank Deposit effective date ({1}).").format(
					self.refund_date, getdate(dep["deposit_date"])
				)
			)

		self.refund_reference = clean_bank_statement_reference(self.refund_reference)
		amt_dec = to_decimal(self.amount, quantum)
		if amt_dec < quantum:
			frappe.throw(_("Refund Amount must be greater than zero."))
		avail_dec = to_decimal(dep["available_balance"], quantum)
		if amt_dec > avail_dec:
			frappe.throw(
				_("Refund Amount ({0}) exceeds Bank Deposit {1} available balance ({2}).").format(
					amt_dec, self.bank_deposit, avail_dec
				)
			)
		self.amount = float(amt_dec)

		self.reason = (self.reason or "").strip()
		if not self.reason:
			frappe.throw(_("Reason is required for Bank Deposit Refund."))

		if not self.supporting_attachment:
			frappe.throw(_("Supporting Attachment is required for Bank Deposit Refund."))
		self.supporting_attachment = validate_private_supporting_attachment(
			self.supporting_attachment, field_label=_("Supporting Attachment")
		)

		cls_val = (self.same_day_cutoff_classification or "").strip()
		if cls_val not in ("", "After Cutoff"):
			frappe.throw(_("Invalid Same-Day Opening Cutoff Classification."))
		self.same_day_cutoff_classification = cls_val
		self.cutoff_determination_note = (self.cutoff_determination_note or "").strip() or None

	def before_submit(self) -> None:
		assert_execution_capability(self, action="submit", expected_to_docstatus=1)

	def before_update_after_submit(self) -> None:
		frappe.throw(
			_("Submitted Bank Deposit Refund records are immutable."),
			frappe.PermissionError,
		)

	def before_cancel(self) -> None:
		assert_execution_capability(self, action="cancel", expected_to_docstatus=2)
		self.ignore_linked_doctypes = ("Treasury Ledger Entry",)

	def db_set(self, fieldname, value=None, *args, **kwargs):
		values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
		if (
			any(k in _PROTECTED_FIELDS for k in values)
			and self.flags.get("_bdr_internal_write_auth") is not _BDR_INTERNAL_WRITE_AUTH
		):
			frappe.throw(
				_("Protected Bank Deposit Refund fields cannot be modified directly."),
				frappe.PermissionError,
			)
		return super().db_set(fieldname, value, *args, **kwargs)

	def on_trash(self) -> None:
		row = frappe.db.get_value(
			"Bank Deposit Refund",
			self.name,
			["docstatus", "status", "refund_execution_state"],
			as_dict=True,
			for_update=True,
		)
		if not row or cint(row["docstatus"]) != 0 or row["status"] != "Draft" or row["refund_execution_state"]:
			frappe.throw(
				_("Only unsubmitted Draft Bank Deposit Refunds can be deleted."),
				frappe.PermissionError,
			)


def _persist_internal_fields(doc: Document, fields: dict) -> None:
	doc.update(fields)
	doc.flags._bdr_internal_write_auth = _BDR_INTERNAL_WRITE_AUTH
	try:
		doc.db_set(fields, update_modified=False)
	finally:
		doc.flags.pop("_bdr_internal_write_auth", None)


@frappe.whitelist(methods=["POST"])
def create_bank_deposit_refund(
	bank_deposit: str,
	refund_date: str,
	amount,
	refund_reference: str,
	supporting_attachment: str,
	reason: str,
	same_day_cutoff_classification: str = "",
	cutoff_determination_note: str | None = None,
	request_id: str | None = None,
) -> dict:
	"""Create a Draft Bank Deposit Refund idempotently."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Bank Deposit Refund", "create", throw=True)
	req_id = _require_request_id(request_id, _("creating a Bank Deposit Refund"))

	dep = frappe.db.get_value("Bank Deposit", bank_deposit, ["currency_precision"], as_dict=True)
	precision = cint(dep["currency_precision"]) if dep else 2
	quantum = Decimal(1).scaleb(-precision)
	amt_dec = to_decimal(amount, quantum)

	payload = {
		"actor": frappe.session.user,
		"action": "create",
		"bank_deposit": (bank_deposit or "").strip(),
		"refund_date": str(getdate(refund_date)),
		"amount": str(amt_dec),
		"refund_reference": clean_bank_statement_reference(refund_reference),
		"supporting_attachment": (supporting_attachment or "").strip(),
		"reason": (reason or "").strip(),
		"same_day_cutoff_classification": (same_day_cutoff_classification or "").strip(),
		"cutoff_determination_note": (cutoff_determination_note or "").strip(),
	}
	payload_hash = canonical_payload_digest(payload)

	existing = frappe.db.sql(
		"""
		SELECT name, create_payload_hash, create_result_json, status
		FROM `tabBank Deposit Refund`
		WHERE create_request_id = %s
		LIMIT 1
		""",
		(req_id,),
		as_dict=True,
	)
	if existing:
		row = existing[0]
		_check_replay_access(frappe.get_doc("Bank Deposit Refund", row.name), json.loads(row.create_result_json or "{}"))
		if (row["create_payload_hash"] or "") != payload_hash:
			frappe.throw(_("Request ID '{0}' was already used with a different payload.").format(req_id))
		result = json.loads(row["create_result_json"] or "{}")
		result["current_status"] = row["status"]
		result["idempotent_replay"] = True
		return result

	doc = frappe.get_doc(
		{
			"doctype": "Bank Deposit Refund",
			"bank_deposit": bank_deposit,
			"refund_date": getdate(refund_date),
			"amount": float(amt_dec),
			"refund_reference": refund_reference,
			"supporting_attachment": supporting_attachment,
			"reason": reason,
			"same_day_cutoff_classification": (same_day_cutoff_classification or "").strip(),
			"cutoff_determination_note": cutoff_determination_note,
		}
	)
	from qota.common.transactions import isolated_savepoint

	try:
		with isolated_savepoint("bdr_create_req_id"):
			doc.insert()
			result = {
				"name": doc.name,
				"status": doc.status,
				"bank_deposit": doc.bank_deposit,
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
			"SELECT name, create_payload_hash, create_result_json, status FROM `tabBank Deposit Refund` WHERE create_request_id = %s LIMIT 1 FOR UPDATE",
			(req_id,),
			as_dict=True,
		)
		if existing:
			row = existing[0]
			_check_replay_access(frappe.get_doc("Bank Deposit Refund", row.name, for_update=True), json.loads(row.create_result_json or "{}"))
			if (row["create_payload_hash"] or "") != payload_hash:
				frappe.throw(_("Request ID '{0}' was already used with a different payload.").format(req_id))
			result = json.loads(row["create_result_json"] or "{}")
			result["current_status"] = row["status"]
			result["idempotent_replay"] = True
			return result
		raise
	return result


@frappe.whitelist(methods=["POST"])
def submit_bank_deposit_refund(
	refund_name: str,
	expected_modified: str | None = None,
	request_id: str | None = None,
) -> dict:
	"""Execute a Bank Deposit Refund under canonical locks L0 -> L11a -> L12a -> L12b -> L14b."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	req_id = _require_request_id(request_id, _("submitting a Bank Deposit Refund"))

	probe = frappe.db.get_value(
		"Bank Deposit Refund",
		refund_name,
		["name", "bank_deposit", "bank_account"],
		as_dict=True,
	)
	if not probe:
		frappe.throw(
			_("Bank Deposit Refund {0} does not exist.").format(refund_name),
			frappe.DoesNotExistError,
		)
	dep_ba = frappe.db.get_value("Bank Deposit", probe["bank_deposit"], "bank_account") or probe["bank_account"]

	# Canonical lock order: L0 (SHARE) -> L0b -> L0c -> L11a (BA) -> L12a (BD) -> L12b (BDR)
	lock_enablement_transition(shared=True)
	lock_period_sentinel_shared()
	lock_active_enablement_cycle("SHARE")
	if dep_ba:
		lock_bank_accounts([dep_ba])
	lock_bank_deposits([probe["bank_deposit"]])
	lock_bank_deposit_refunds([refund_name])

	doc = frappe.get_doc("Bank Deposit Refund", refund_name, for_update=True)
	doc.check_permission("submit")
	if doc.bank_deposit != probe["bank_deposit"]:
		frappe.throw(_("Bank Deposit Refund {0} changed concurrently. Please reload and retry.").format(refund_name))

	quantum = Decimal(1).scaleb(-cint(doc.currency_precision or 2))
	amt_dec = to_decimal(doc.amount, quantum)

	payload = {
		"actor": frappe.session.user,
		"action": "submit",
		"name": doc.name,
		"expected_modified": str(expected_modified or ""),
		"bank_deposit": doc.bank_deposit,
		"bank_account": doc.bank_account,
		"refund_date": str(getdate(doc.refund_date)),
		"amount": str(amt_dec),
		"refund_reference": clean_bank_statement_reference(doc.refund_reference),
		"supporting_attachment": (doc.supporting_attachment or "").strip(),
		"reason": (doc.reason or "").strip(),
		"same_day_cutoff_classification": doc.same_day_cutoff_classification or "",
		"cutoff_determination_note": doc.cutoff_determination_note or "",
	}
	payload_hash = canonical_payload_digest(payload)

	# Idempotency checked BEFORE expected_modified
	replay = _check_action_idempotency(doc, "submit", req_id, payload_hash)
	if replay is not None:
		return replay

	if expected_modified and str(expected_modified) != str(doc.modified):
		frappe.throw(
			_("Bank Deposit Refund {0} was modified concurrently. Please reload and retry.").format(doc.name),
			frappe.TimestampMismatchError,
		)

	if cint(doc.docstatus) != 0 or doc.status != "Draft":
		frappe.throw(_("Only Draft Bank Deposit Refunds can be executed."))

	dep = frappe.db.get_value(
		"Bank Deposit",
		doc.bank_deposit,
		["name", "docstatus", "status", "bank_account", "deposit_date", "available_balance"],
		as_dict=True,
		for_update=True,
	)
	if not dep or cint(dep["docstatus"]) != 1 or dep["status"] != "Confirmed":
		frappe.throw(_("Bank Deposit {0} must be Confirmed.").format(doc.bank_deposit))
	if dep["bank_account"] != dep_ba:
		frappe.throw(_("Bank Deposit {0} Bank Account changed concurrently.").format(doc.bank_deposit))

	get_authorized_bank_account(dep["bank_account"], ptype="read", require_enabled=True, for_update=True)
	doc.bank_account = dep["bank_account"]

	avail_dec = to_decimal(dep["available_balance"], quantum)
	if amt_dec > avail_dec:
		frappe.throw(
			_("Refund Amount ({0}) exceeds Bank Deposit {1} available balance ({2}).").format(
				amt_dec, doc.bank_deposit, avail_dec
			)
		)

	canonical_payout_ref = normalize_bank_statement_reference(doc.bank_account, doc.refund_reference)
	dup_ref = frappe.db.sql(
		"""
		SELECT name
		FROM `tabBank Deposit Refund`
		WHERE active_refund_reference_key = %s
		  AND name != %s
		LIMIT 1 FOR UPDATE
		""",
		(canonical_payout_ref, doc.name),
	)
	if dup_ref:
		frappe.throw(
			_("Outgoing bank refund reference is already used by Bank Deposit Refund {0}.").format(
				dup_ref[0][0]
			)
		)

	doc.supporting_attachment = validate_private_supporting_attachment(
		doc.supporting_attachment, field_label=_("Supporting Attachment")
	)

	# Treasury outflow (if Treasury enabled)
	treasury_mode = "Treasury Disabled"
	cycle_name = None
	tle_name = None
	if is_treasury_enabled(for_financial_operation=True):
		active_cycle = lock_active_enablement_cycle("SHARE")
		if active_cycle:
			cycle_name = active_cycle["name"]
			tob = get_confirmed_bank_opening_balance(doc.bank_account, cycle_name, lock_mode="SHARE")
			if not tob:
				frappe.throw(
					_(
						"Bank Account {0} requires a confirmed Treasury Opening Balance in active cycle {1} before executing refunds."
					).format(doc.bank_account, cycle_name)
				)
			cutoff_date = getdate(tob["cutoff_date"])
			rdate = getdate(doc.refund_date)
			if rdate < cutoff_date:
				frappe.throw(
					_(
						"Refund Date ({0}) precedes the confirmed opening cutoff date ({1}) for Bank Account {2}."
					).format(rdate, cutoff_date, doc.bank_account)
				)
			if rdate == cutoff_date:
				if (doc.same_day_cutoff_classification or "").strip() != "After Cutoff" or not (
					doc.cutoff_determination_note or ""
				).strip():
					frappe.throw(
						_(
							"Refund dated on the Bank Account opening cutoff date ({0}) requires Same-Day Opening Cutoff Classification 'After Cutoff' and a Cutoff Determination Note."
						).format(cutoff_date)
					)
			validate_movement_time(active_cycle, "Bank Account", doc.bank_account, rdate, label=_("Refund Date"))
			assert_period_open(rdate)
			balances = get_container_balances("Bank Account", doc.bank_account, cycle_name, for_update=True)
			if balances["available_balance"] < amt_dec:
				frappe.throw(
					_(
						"Insufficient available balance in Bank Account {0} ({1} < {2}) for Bank Deposit Refund {3}."
					).format(doc.bank_account, balances["available_balance"], amt_dec, doc.name)
				)

	doc.status = "Executed"
	with authorized_execution_plan(
		doc,
		issuer=BankDepositRefund._execution_issuer,
		operation="submit_bank_deposit_refund",
		action="submit",
		from_docstatus=0,
		to_docstatus=1,
		from_status="Draft",
		to_status="Executed",
		expected_modified=str(doc.modified),
		payload=payload,
	):
		doc.submit()
		# Conditional single-row CAS on persisted BDR before consuming DepositMutationClaim
		exec_key = f"BDR-EXEC:{doc.name}:{doc.bank_deposit}"
		claim = issue_deposit_mutation_claim(
			owner=doc,
			source_doctype="Bank Deposit Refund",
			source_name=doc.name,
			action="REFUND",
			mutation_key=exec_key,
			bank_account=doc.bank_account,
			bank_deposit=doc.bank_deposit,
			amount=amt_dec,
		)
		assert_execution_capability(doc, action="submit", consume=True)
	frappe.db.sql(
		"""
		UPDATE `tabBank Deposit Refund`
		SET refund_execution_key = %s,
		    refund_execution_state = 'Executed',
		    active_refund_reference_key = %s
		WHERE name = %s
		  AND docstatus = 1
		  AND COALESCE(refund_execution_state, '') = ''
		  AND refund_execution_key IS NULL
		  AND refund_reversal_key IS NULL
		""",
		(exec_key, canonical_payout_ref, doc.name),
	)
	if cint(frappe.db.sql("SELECT ROW_COUNT()")[0][0]) != 1:
		frappe.throw(_("Bank Deposit Refund {0} execution CAS failed.").format(doc.name))

	cap_after = record_refund_deduction(claim)

	if cycle_name:
		_persist_internal_fields(doc, {"enablement_cycle": cycle_name})
		tle = record_bank_deposit_refund_movement(doc.name, reversing=False, remarks=doc.reason)
		treasury_mode = "Posted to Cycle"
		tle_name = tle.name

	now_dt = local_now()
	result = {
		"name": doc.name,
		"status": "Executed",
		"bank_deposit": doc.bank_deposit,
		"deposit_available_balance": float(cap_after["available_balance"]),
		"treasury_mode": treasury_mode,
		"treasury_ledger_entry": tle_name,
		"modified": str(doc.modified),
	}
	_persist_internal_fields(
		doc,
		{
			"status": "Executed",
			"active_refund_reference_key": canonical_payout_ref,
			"refund_execution_key": exec_key,
			"refund_execution_state": "Executed",
			"treasury_mode": treasury_mode,
			"enablement_cycle": cycle_name,
			"treasury_ledger_entry": tle_name,
			"executed_by": frappe.session.user,
			"executed_at": now_dt,
			"submit_request_id": req_id,
			"submit_payload_hash": payload_hash,
			"submit_result_json": json.dumps(result, sort_keys=True),
		},
	)
	return result


@frappe.whitelist(methods=["POST"])
def cancel_erroneous_bank_deposit_refund(
	refund_name: str,
	error_correction_type: str,
	reason: str,
	expected_modified: str | None = None,
	request_id: str | None = None,
) -> dict:
	"""Reverse an erroneously registered Bank Deposit Refund (only when NO real bank outflow occurred)."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	req_id = _require_request_id(request_id, _("cancelling an erroneous Bank Deposit Refund"))

	clean_type = (error_correction_type or "").strip()
	if clean_type != REGISTRATION_ERROR_CORRECTION:
		frappe.throw(
			_(
				"Real executed bank refunds cannot be cancelled to restore deposit capacity. Only documented '{0}' corrections are permitted."
			).format(REGISTRATION_ERROR_CORRECTION)
		)
	clean_reason = (reason or "").strip()
	if len(clean_reason) < 5:
		frappe.throw(_("A detailed error correction reason (at least 5 characters) is required."))

	probe = frappe.db.get_value(
		"Bank Deposit Refund",
		refund_name,
		["name", "bank_deposit", "bank_account"],
		as_dict=True,
	)
	if not probe:
		frappe.throw(
			_("Bank Deposit Refund {0} does not exist.").format(refund_name),
			frappe.DoesNotExistError,
		)
	dep_ba = frappe.db.get_value("Bank Deposit", probe["bank_deposit"], "bank_account") or probe["bank_account"]

	lock_enablement_transition(shared=True)
	lock_period_sentinel_shared()
	lock_active_enablement_cycle("SHARE")
	if dep_ba:
		lock_bank_accounts([dep_ba])
	lock_bank_deposits([probe["bank_deposit"]])
	lock_bank_deposit_refunds([refund_name])

	doc = frappe.get_doc("Bank Deposit Refund", refund_name, for_update=True)
	doc.check_permission("cancel")
	get_authorized_bank_account(doc.bank_account, ptype="read", require_enabled=False, for_update=True)

	payload = {
		"actor": frappe.session.user,
		"action": "cancel",
		"name": doc.name,
		"expected_modified": str(expected_modified or ""),
		"error_correction_type": clean_type,
		"reason": clean_reason,
	}
	payload_hash = canonical_payload_digest(payload)

	replay = _check_action_idempotency(doc, "cancel", req_id, payload_hash)
	if replay is not None:
		return replay

	if expected_modified and str(expected_modified) != str(doc.modified):
		frappe.throw(
			_("Bank Deposit Refund {0} was modified concurrently. Please reload and retry.").format(doc.name),
			frappe.TimestampMismatchError,
		)

	if cint(doc.docstatus) != 1 or doc.status != "Executed" or doc.refund_execution_state != "Executed":
		frappe.throw(_("Only Executed Bank Deposit Refunds can be reversed as registration errors."))

	quantum = Decimal(1).scaleb(-cint(doc.currency_precision or 2))
	amt_dec = to_decimal(doc.amount, quantum)
	expected_exec_key = f"BDR-EXEC:{doc.name}:{doc.bank_deposit}"
	rev_key = f"BDR-REV:{doc.name}:{doc.bank_deposit}"

	# Reverse TLE ONLY if posted in the CURRENT active cycle (never fabricate in a later cycle)
	rev_tle_name = None
	should_reverse_tle = False
	if doc.treasury_ledger_entry and is_treasury_enabled(for_financial_operation=True):
		active_cycle = lock_active_enablement_cycle("SHARE")
		if active_cycle and doc.enablement_cycle == active_cycle["name"]:
			assert_period_open(getdate(local_today()))
			should_reverse_tle = True

	doc.status = "Cancelled"
	with authorized_execution_plan(
		doc,
		issuer=BankDepositRefund._execution_issuer,
		operation="cancel_erroneous_bank_deposit_refund",
		action="cancel",
		from_docstatus=1,
		to_docstatus=2,
		from_status="Executed",
		to_status="Cancelled",
		expected_modified=str(doc.modified),
		payload=payload,
	):
		doc.cancel()
		# Single-row conditional CAS before consuming DepositMutationClaim(REVERSE_REFUND)
		claim = issue_deposit_mutation_claim(
			owner=doc,
			source_doctype="Bank Deposit Refund",
			source_name=doc.name,
			action="REVERSE_REFUND",
			mutation_key=rev_key,
			bank_account=doc.bank_account,
			bank_deposit=doc.bank_deposit,
			amount=amt_dec,
		)
		assert_execution_capability(doc, action="cancel", consume=True)
	frappe.db.sql(
		"""
		UPDATE `tabBank Deposit Refund`
		SET refund_reversal_key = %s,
		    refund_execution_state = 'Reversed',
		    active_refund_reference_key = NULL
		WHERE name = %s
		  AND docstatus = 2
		  AND refund_execution_state = 'Executed'
		  AND refund_execution_key = %s
		  AND refund_reversal_key IS NULL
		""",
		(rev_key, doc.name, expected_exec_key),
	)
	if cint(frappe.db.sql("SELECT ROW_COUNT()")[0][0]) != 1:
		frappe.throw(_("Bank Deposit Refund {0} reversal CAS failed.").format(doc.name))

	if should_reverse_tle:
		rev_tle = record_bank_deposit_refund_movement(doc.name, reversing=True, remarks=clean_reason)
		rev_tle_name = rev_tle.name

	cap_after = restore_erroneous_refund(claim)

	now_dt = local_now()
	result = {
		"name": doc.name,
		"status": "Cancelled",
		"bank_deposit": doc.bank_deposit,
		"deposit_available_balance": float(cap_after["available_balance"]),
		"reversal_ledger_entry": rev_tle_name,
		"modified": str(doc.modified),
	}
	_persist_internal_fields(
		doc,
		{
			"status": "Cancelled",
			"active_refund_reference_key": None,
			"refund_reversal_key": rev_key,
			"refund_execution_state": "Reversed",
			"reversal_ledger_entry": rev_tle_name,
			"error_correction_type": clean_type,
			"cancelled_by": frappe.session.user,
			"cancelled_at": now_dt,
			"cancellation_reason": clean_reason,
			"cancel_request_id": req_id,
			"cancel_payload_hash": payload_hash,
			"cancel_result_json": json.dumps(result, sort_keys=True),
		},
	)
	return result


def desk_savedocs_submit(parsed: dict, action: str):
	"""Route Desk Submit on Bank Deposit Refund to pre-locked submit_bank_deposit_refund."""
	name = parsed.get("name")
	if not name:
		frappe.throw(_("Save the Bank Deposit Refund draft before submitting."))
	submit_bank_deposit_refund(
		refund_name=name,
		expected_modified=parsed.get("modified"),
		request_id=parsed.get("_request_id") or f"DESK-BDR-SUBMIT:{name}:{parsed.get('modified') or ''}",
	)
	doc = frappe.get_doc("Bank Deposit Refund", name)
	frappe.response["docs"] = [doc]
	return doc


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any Bank Deposit Refund."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabBank Deposit Refund`
		WHERE bank_account = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by Bank Deposit Refund {1}.").format(
				doc.name, rows[0][0]
			)
		)


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	count = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabBank Deposit Refund`
		WHERE docstatus = 0 AND status = 'Draft'
		LOCK IN SHARE MODE""",
	)[0][0]
	reason = _("Pending bank refunds ({0})").format(count)
	seal.record("Bank Deposit Refund", ok=not count, reason=reason)
