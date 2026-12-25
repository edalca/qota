# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Controlled Desk and Workflow routing overrides for Qota transactional DocTypes.

Routes sensitive Desk submit/cancel and Workflow actions to pre-locking owner
entrypoints while delegating all other DocTypes and simple Draft saves unchanged
to Frappe's native handlers.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import frappe
from frappe import client
from frappe.desk.form import save as native_form_save
from frappe.model.base_document import get_controller
from frappe.model import workflow as native_workflow

from qota.common.transactions import ProtectedChild, block_child_row_trash, block_direct_child_write

# Registry populated dynamically or via explicit dotted handler paths per DocType.
# Maps (doctype, action) -> dotted callable path accepting (doc_dict, action) -> doc
_DESK_SAVEDOCS_ROUTES: dict[tuple[str, str], str] = {
	("Bank Deposit", "Submit"): "qota.collections.doctype.bank_deposit.bank_deposit.desk_savedocs_submit",
	("Bank Deposit Refund", "Submit"): "qota.collections.doctype.bank_deposit_refund.bank_deposit_refund.desk_savedocs_submit",
	("Payment Receipt", "Submit"): "qota.collections.doctype.payment_receipt.payment_receipt.desk_savedocs_submit",
}
_DESK_CANCEL_ROUTES: dict[str, str] = {}
_WORKFLOW_ROUTES: dict[str, str] = {
	"Expense Receipt": "qota.treasury.doctype.expense_receipt.expense_receipt.apply_expense_receipt_workflow",
}


def register_desk_savedocs_route(doctype: str, action: str, handler_dotted_path: str) -> None:
	_DESK_SAVEDOCS_ROUTES[(doctype, action)] = handler_dotted_path


def register_desk_cancel_route(doctype: str, handler_dotted_path: str) -> None:
	_DESK_CANCEL_ROUTES[doctype] = handler_dotted_path


def register_workflow_route(doctype: str, handler_dotted_path: str) -> None:
	_WORKFLOW_ROUTES[doctype] = handler_dotted_path


def _reject_protected_child_operation(doctype, guard):
	if doctype and frappe.db.exists("DocType", doctype) and frappe.get_meta(doctype).istable:
		if issubclass(get_controller(doctype), ProtectedChild):
			guard(frappe.new_doc(doctype))


def before_request():
	request = frappe.local.request
	if request.method == "DELETE" and request.path.startswith("/api/v2/document/"):
		parts = request.path.split("/")
		if len(parts) == 6:
			_reject_protected_child_operation(parts[4], block_child_row_trash)


@frappe.whitelist(methods=["POST", "DELETE"])
def delete(doctype, name):
	_reject_protected_child_operation(doctype, block_child_row_trash)
	return client.delete(doctype, name)


@frappe.whitelist(methods=["POST", "PUT"])
def set_value(doctype, name, fieldname, value=None):
	_reject_protected_child_operation(doctype, block_direct_child_write)
	return client.set_value(doctype, name, fieldname, value)


@frappe.whitelist(methods=["POST", "PUT"])
def insert(doc=None):
	values = frappe.parse_json(doc) if isinstance(doc, str) else doc
	if isinstance(values, dict):
		_reject_protected_child_operation(values.get("doctype"), block_direct_child_write)
	return client.insert(values)


@frappe.whitelist(methods=["POST", "PUT"])
def insert_many(docs=None):
	values = frappe.parse_json(docs) if isinstance(docs, str) else docs
	for doc in values or ():
		if isinstance(doc, dict):
			_reject_protected_child_operation(doc.get("doctype"), block_direct_child_write)
	return client.insert_many(values)


@frappe.whitelist(methods=["POST", "PUT"])
def savedocs(doc, action):
	"""Override for frappe.desk.form.save.savedocs routing sensitive Qota transitions."""
	parsed = json.loads(doc) if isinstance(doc, str) else doc
	doctype = parsed.get("doctype") if isinstance(parsed, dict) else None
	route = _DESK_SAVEDOCS_ROUTES.get((doctype, action)) if doctype else None
	if route:
		handler: Callable = frappe.get_attr(route)
		return handler(parsed, action)
	return native_form_save.savedocs(doc, action)


@frappe.whitelist(methods=["POST", "PUT"])
def cancel(doctype=None, name=None, workflow_state_fieldname=None, workflow_state=None):
	"""Override for frappe.desk.form.save.cancel routing sensitive Qota cancellations."""
	route = _DESK_CANCEL_ROUTES.get(doctype) if doctype else None
	if route:
		handler: Callable = frappe.get_attr(route)
		return handler(
			doctype=doctype,
			name=name,
			workflow_state_fieldname=workflow_state_fieldname,
			workflow_state=workflow_state,
		)
	return native_form_save.cancel(
		doctype=doctype,
		name=name,
		workflow_state_fieldname=workflow_state_fieldname,
		workflow_state=workflow_state,
	)


@frappe.whitelist(methods=["POST"])
def apply_workflow(doc, action):
	"""Override for frappe.model.workflow.apply_workflow pre-locking before sync tasks."""
	parsed = json.loads(doc) if isinstance(doc, str) else doc
	doctype = parsed.get("doctype") if isinstance(parsed, dict) else getattr(doc, "doctype", None)
	route = _WORKFLOW_ROUTES.get(doctype) if doctype else None
	if route:
		handler: Callable = frappe.get_attr(route)
		return handler(doc, action)
	return native_workflow.apply_workflow(doc, action)


@frappe.whitelist(methods=["POST"])
def bulk_workflow_approval(docnames: str, doctype: str, action: str):
	"""Apply the same owner checks before native transition tasks in list actions."""
	if doctype not in _WORKFLOW_ROUTES:
		return native_workflow.bulk_workflow_approval(docnames, doctype, action)
	names = json.loads(docnames)
	if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
		raise frappe.ValidationError
	if len(names) > 500:
		return native_workflow.bulk_workflow_approval(docnames, doctype, action)
	if len(names) >= 20:
		frappe.enqueue(
			_run_workflow_batch, names=names, doctype=doctype, action=action,
			queue="short", timeout=1000, at_front_when_starved=True,
		)
	else:
		_run_workflow_batch(names, doctype, action)


def _run_workflow_batch(names, doctype, action):
	from frappe import _

	failed, completed = {}, {}
	for name in names:
		try:
			apply_workflow({"doctype": doctype, "name": name}, action)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="Workflow transition failed", reference_doctype=doctype, reference_name=name)
			failed[name] = []
		else:
			completed[name] = []
	indicator = "orange" if completed and failed else "red" if failed else "green"
	native_workflow.print_workflow_log(failed, _("Failed Transactions"), doctype, indicator)
	native_workflow.print_workflow_log(completed, _("Successful Transactions"), doctype, indicator)
