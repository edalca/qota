# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Native authorization, queue coordination and reversal for billing regularizations."""

from __future__ import annotations

from collections import defaultdict

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.billing.regularization_history import (
	get_effective_bill_adjustments as get_effective_bill_adjustments,
)
from qota.billing.regularization_workflow import (
	BILL_REPLACEMENT,
	BILLING_ADJUSTMENT,
	CLOSED_CONTRACT,
	DEBT_WAIVER,
	DOCTYPE,
	HISTORICAL_INCONSISTENCY,
	ITEM,
	NO_DIFFERENCE,
	PERIOD_EXCLUSION,
	PROCESSED,
	RETRYABLE,
	RegularizationReviewRequired,
	STALE_PREVIEW,
	affected_sources,
	as_json,
	execute_contract,
	fingerprint,
	get_source_contract,
	prepare_contract,
	reverse_operation,
	sources_for_items,
	validate_receipt_reversal,
	UNWAIVABLE,
	_replacement_dependencies,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import get_monthly_bill_obligations
from qota.common.dates import local_now
from qota.common.money import get_currency_quantum, to_decimal


REQUEST_FIELDS = (
	"mode", "service_contract", "service_rate", "monthly_bill", "first_billing_cycle", "last_billing_cycle",
	"debt_ledger_entry", "waiver_amount", "recalculate_bill", "target_amount", "corrected_service_amounts",
	"independent_due_date", "reason", "evidence",
)


def _check_role(mode):
	roles = set(frappe.get_roles())
	if "System Manager" in roles or frappe.session.user == "Administrator":
		return
	required = "Collections Manager" if mode == DEBT_WAIVER else "Billing Manager"
	if required not in roles:
		frappe.throw(_("This regularization mode requires the {0} role.").format(_(required)), frappe.PermissionError)


def _request(operation):
	"""Use the same review inputs for a stored draft and a Desk JSON submission."""
	request = {field: operation.get(field) or None for field in REQUEST_FIELDS}
	request["recalculate_bill"] = cint(request["recalculate_bill"])
	if request["independent_due_date"]:
		request["independent_due_date"] = getdate(request["independent_due_date"]).isoformat()
	if request["target_amount"] is not None or request["waiver_amount"] is not None:
		quantum, _precision = get_currency_quantum()
		for field in ("target_amount", "waiver_amount"):
			if request[field] is not None:
				request[field] = str(to_decimal(request[field], quantum))
	return request


def _queue(name):
	frappe.enqueue(
		"qota.billing.doctype.billing_regularization.billing_regularization.execute_regularization",
		name=name, queue="long", timeout=3600, enqueue_after_commit=True,
	)


def _lock_exclusion_cycles(cycle_names):
	cycle_names = tuple(sorted({cycle for cycle in cycle_names if cycle}))
	if cycle_names:
		frappe.db.sql(
			"SELECT name FROM `tabBilling Cycle` WHERE name IN %s ORDER BY name FOR UPDATE",
			(cycle_names,),
		)


class BillingRegularization(Document):
	def load_doc_before_save(self, *, raise_exception: bool = False):
		if self.docstatus == 1 and self.service_contract and not self.service_rate:
			if self.mode == PERIOD_EXCLUSION:
				_lock_exclusion_cycles(frappe.get_all(ITEM, filters={"parent": self.name}, pluck="billing_cycle"))
			frappe.db.get_value("Service Contract", self.service_contract, "name", for_update=True)
		return super().load_doc_before_save(raise_exception=raise_exception)

	def validate(self):
		_check_role(self.mode)
		self.service_contract = get_source_contract(self)
		self.reason = (self.reason or "").strip()
		self.evidence = (self.evidence or "").strip()
		if not self.reason or not self.evidence:
			frappe.throw(_("A reason and supporting evidence are required for billing regularization."))
		if self.is_new():
			self.set("items", [])
			self.preview_fingerprint = None
			self.status = "Draft"
			self.authorized_by = self.authorized_at = self.executed_at = None
			self.reversal_reason = self.reversed_by = self.reversed_at = self.reversal_references = None
			return
		previous = self.get_doc_before_save()
		if not previous or previous.docstatus != 0:
			return
		if (previous.service_rate or None) != (self.service_rate or None):
			frappe.throw(_("The source rate cannot be changed after creating a tariff regularization."))
		if not self.flags.preparing_regularization:
			self.set("items", [row.as_dict() for row in previous.items])
			self.preview_fingerprint = previous.preview_fingerprint if _request(previous) == _request(self) else None
			if not self.preview_fingerprint:
				self.set("items", [])
		self.status = "Draft"
		self.authorized_by = self.authorized_at = self.executed_at = None
		self.reversal_reason = self.reversed_by = self.reversed_at = self.reversal_references = None

	@frappe.whitelist(methods=["POST"])
	def prepare_preview(self):
		doc = frappe.get_doc(DOCTYPE, self.name, for_update=True)
		doc.check_permission("write")
		_check_role(doc.mode)
		if doc.docstatus != 0:
			frappe.throw(_("Prepare the preview on a draft billing regularization."))
		sources = affected_sources(doc)
		if not sources:
			frappe.throw(_("No submitted monthly bills are affected by this tariff."))
		doc.set("items", [])
		for contract, names in sorted(sources.items()):
			for row in prepare_contract(doc, contract, names):
				doc.append("items", row)
		doc.preview_fingerprint = fingerprint(_request(doc))
		doc.flags.preparing_regularization = True
		doc.save()
		return dict(items=len(doc.items), ready=sum(row.result == "Ready" for row in doc.items))

	def before_submit(self):
		_check_role(self.mode)
		if not self.preview_fingerprint or self.preview_fingerprint != fingerprint(_request(self)) or not self.items:
			frappe.throw(_("Prepare and review a current preview before authorizing billing regularization."))
		if any(row.adjustment_kind == "Independent Charge" and not row.due_date for row in self.items):
			frappe.throw(_("Set a due date for independent regularization charges before authorizing."))
		if not self.service_rate:
			_apply_locked_plan(self, self.items)
		self.authorized_by = frappe.session.user
		self.authorized_at = local_now()
		self.status = "Queued" if self.service_rate else "Executed"

	def on_submit(self):
		if self.service_rate:
			_queue(self.name)
			return
		execute_contract(self, self.items)
		self.db_set("executed_at", local_now(), update_modified=False)

	def before_update_after_submit(self):
		frappe.throw(_("An authorized billing regularization is immutable. Create a new authorization for revised terms."))

	@frappe.whitelist(methods=["POST"])
	def retry_execution(self):
		doc = frappe.get_doc(DOCTYPE, self.name, for_update=True)
		doc.check_permission("submit")
		_check_role(doc.mode)
		if doc.docstatus != 1 or not doc.service_rate:
			frappe.throw(_("Only an authorized tariff regularization may be retried."))
		if not any(row.result in RETRYABLE for row in doc.items):
			frappe.throw(_("There are no pending or technically failed contracts to retry."))
		doc.db_set("status", "Queued", update_modified=False)
		_queue(doc.name)

	@frappe.whitelist(methods=["POST"])
	def reverse(self, reason):
		doc = frappe.get_doc(DOCTYPE, self.name)
		doc.check_permission("cancel")
		_check_role(doc.mode)
		if doc.docstatus == 2:
			return doc.name
		if doc.docstatus != 1 or not str(reason or "").strip():
			frappe.throw(_("A submitted regularization and a reversal reason are required."))
		for contract in sorted({row.service_contract for row in doc.items}):
			frappe.db.get_value("Service Contract", contract, "name", for_update=True)
		doc = frappe.get_doc(DOCTYPE, self.name, for_update=True)
		if doc.docstatus == 2:
			return doc.name
		doc.reversal_reason = str(reason).strip()
		doc.flags.authorized_reversal = True
		doc.cancel()
		return doc.name

	def before_cancel(self):
		_check_role(self.mode)
		if not self.flags.authorized_reversal:
			frappe.throw(_("Use Reverse Regularization and enter a reason."))
		if self.status == "Queued":
			frappe.throw(_("Wait for the background execution to finish before reversing the regularization."))
		self.reversal_references = as_json(reverse_operation(self, self.items))
		self.reversed_by = frappe.session.user
		self.reversed_at = local_now()
		self.status = "Reversed"
		for row in self.items:
			if row.result == PROCESSED:
				row.result = "Reversed"
		self.ignore_linked_doctypes = ("Debt Ledger Entry", "Advance Ledger Entry")

	def on_trash(self):
		if self.docstatus != 0:
			frappe.throw(_("Authorized billing regularizations must be retained for audit."))


def create_rate_regularization(service_rate):
	"""Open the draft requested by the confirmed retroactive rate, without financial effects."""
	existing = frappe.db.get_value(DOCTYPE, {"service_rate": service_rate, "docstatus": ["!=", 2]}, "name")
	if existing:
		return existing
	doc = frappe.get_doc({
		"doctype": DOCTYPE,
		"mode": BILLING_ADJUSTMENT,
		"service_rate": service_rate,
		"reason": _("Confirmed retroactive tariff"),
		"evidence": _("Service Rate {0}").format(service_rate),
	})
	doc.insert()
	return doc.name


def on_service_rate_submit(doc, method=None):
	if doc.retroactive_confirmed:
		create_rate_regularization(doc.name)


def _apply_locked_plan(operation, rows):
	"""Reject execution if persisted evidence and recalculation differ under the contract lock."""
	contract = rows[0].service_contract
	if operation.service_rate:
		frappe.has_permission("Service Rate", "read", operation.service_rate, throw=True)
	frappe.has_permission("Service Contract", "read", contract, throw=True)
	current = prepare_contract(operation, contract, sources_for_items(operation, rows), lock=True)
	if current and current[0]["result"] == CLOSED_CONTRACT:
		if operation.service_rate:
			return CLOSED_CONTRACT, current[0]["result_message"]
		frappe.throw(current[0]["result_message"])
	if current and current[0]["result"] == HISTORICAL_INCONSISTENCY:
		if operation.service_rate:
			return STALE_PREVIEW, current[0]["result_message"]
		frappe.throw(current[0]["result_message"])
	if [row.fingerprint for row in rows] != [row["fingerprint"] for row in current]:
		message = _("The financial or historical evidence changed after preview. Prepare a new authorization.")
		if operation.service_rate:
			return STALE_PREVIEW, message
		frappe.throw(message)
	return None


def execute_regularization_contract(name, contract):
	"""Apply one authorized contract without committing its caller's transaction."""
	frappe.db.get_value("Service Contract", contract, "name", for_update=True)
	operation = frappe.get_doc(DOCTYPE, name, for_update=True)
	operation.check_permission("submit")
	_check_role(operation.mode)
	if operation.docstatus != 1 or not operation.service_rate:
		return
	rows = [row for row in operation.items if row.service_contract == contract]
	if not any(row.result in RETRYABLE for row in rows):
		return [row.result for row in rows]
	rows = [row for row in rows if row.result in (*RETRYABLE, NO_DIFFERENCE)]
	stale = _apply_locked_plan(operation, rows)
	if stale:
		for row in rows:
			row.db_set({"result": stale[0], "result_message": stale[1]}, update_modified=False)
	else:
		execute_contract(operation, rows)
	return [row.result for row in rows]


def execute_regularization(name):
	"""Process authorized contracts independently and retain failures for safe retries."""
	operation = frappe.get_doc(DOCTYPE, name)
	operation.check_permission("submit")
	_check_role(operation.mode)
	if operation.docstatus != 1 or not operation.service_rate:
		return
	contracts = sorted({row.service_contract for row in operation.items if row.result in RETRYABLE})
	for contract in contracts:
		frappe.db.savepoint("billing_regularization_contract")
		try:
			execute_regularization_contract(name, contract)
		except Exception:
			frappe.logger("qota.billing").exception(
				"Billing regularization %s failed while processing contract %s", name, contract,
			)
			try:
				frappe.db.rollback(save_point="billing_regularization_contract")
			except Exception:
				frappe.db.rollback()
			for row in frappe.get_doc(DOCTYPE, name, for_update=True).items:
				if row.service_contract == contract and row.result in RETRYABLE:
					row.db_set({
						"result": "Technical Error",
						"result_message": _("Execution failed. Retry this contract after resolving the error."),
					}, update_modified=False)
		frappe.db.commit()
	operation = frappe.get_doc(DOCTYPE, name, for_update=True)
	if operation.docstatus != 1:
		return
	results = {row.result for row in operation.items}
	success = {PROCESSED, NO_DIFFERENCE}
	status = "Executed" if results <= success else ("Partially Executed" if results & success else "Requires Review")
	operation.db_set({"status": status, "executed_at": local_now()}, update_modified=False)


@frappe.whitelist(methods=["POST"])
def contextual_actions(doctype, name):
	"""Offer only the modes the current user may prepare on this source."""
	source = frappe.get_doc(doctype, name) if doctype in ("Monthly Bill", "Debt Ledger Entry") else None
	if not source or not source.has_permission("read") or not frappe.has_permission(DOCTYPE, "create"):
		return []
	contract_status = frappe.db.get_value("Service Contract", source.service_contract, "status")
	if contract_status in ("Closed", "Cancelled"):
		return []
	roles = set(frappe.get_roles())
	manager = "System Manager" in roles or frappe.session.user == "Administrator"
	if doctype == "Debt Ledger Entry":
		if manager or "Collections Manager" in roles:
			if source.docstatus != 2 and source.outstanding_amount > 0 and source.entry_type not in UNWAIVABLE:
				return [DEBT_WAIVER]
		return []
	if source.docstatus != 1 or not (manager or "Billing Manager" in roles):
		return []
	replacement = False
	try:
		quantum, _precision = get_currency_quantum()
		_replacement_dependencies(source, get_monthly_bill_obligations(name), quantum, lock=False)
		replacement = True
	except RegularizationReviewRequired:
		pass
	return [BILL_REPLACEMENT, BILLING_ADJUSTMENT] if replacement else [BILLING_ADJUSTMENT]
