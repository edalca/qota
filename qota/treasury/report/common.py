# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Permission-filtered read queries and columns for Treasury reports and the monitor."""

from collections import defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, cint, fmt_money, getdate

from qota.common.money import to_decimal
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import get_container_balances

ACCOUNT = "Treasury Account"
POINT = "Collection Point"
CYCLE = "Treasury Enablement Cycle"
LEDGER = "Treasury Ledger Entry"
SESSION = "Cash Session"
ADVANCE = "Fund Advance"
ITEM = "Treasury Reconciliation Item"
TRANSFER = "Treasury Transfer"
RECONCILIATION = "Treasury Reconciliation Operation"
ACCOUNT_RECONCILIATION = "Treasury Account Reconciliation"
ZERO = Decimal("0")
MULTI_CONTAINER_REFERENCES = {
	"Payment Receipt", "Payment Verification", ADVANCE, "Fund Settlement", TRANSFER,
}


def read_rows(doctype, fields, filters=None, order_by="name asc", **query_options):
	if not frappe.has_permission(doctype, "read"):
		return []
	return frappe.get_list(
		doctype, fields=fields, filters=filters, order_by=order_by, limit_page_length=0, **query_options
	)


def require_report(doctype):
	frappe.has_permission(doctype, "read", throw=True)
	frappe.has_permission(doctype, "report", throw=True)


def visible_containers(filters=None):
	filters = filters or {}
	point = filters.get("collection_point")
	account = filters.get("treasury_account")
	if point:
		require_container(POINT, point)
	if account:
		require_container(ACCOUNT, account)
	return {
		POINT: {row.name: POINT for row in read_rows(POINT, ["name"], {"name": point} if point else {})}
		if point or not account
		else {},
		ACCOUNT: {
			row.name: row.account_type
			for row in read_rows(ACCOUNT, ["name", "account_type"], {"name": account} if account else {})
		}
		if account or not point
		else {},
	}


def can_see_container(containers, container_type, name):
	return name in containers.get(container_type, {})


def container_rows(rows, containers, type_field="container_type", name_field="container_name"):
	return [row for row in rows if can_see_container(containers, row.get(type_field), row.get(name_field))]


def require_container(container_type, name):
	frappe.has_permission(container_type, "read", doc=name, throw=True)


def date_filters(filters, fieldname="posting_date", *, datetime=False):
	filters = filters or {}
	start = getdate(filters["from_date"]) if filters.get("from_date") else None
	end = getdate(filters["to_date"]) if filters.get("to_date") else None
	if start and end and start > end:
		frappe.throw(_("From Date cannot be after To Date."))
	conditions = []
	if start:
		conditions.append([fieldname, ">=", start])
	if end:
		conditions.append([fieldname, "<", add_days(end, 1)] if datetime else [fieldname, "<=", end])
	return conditions


def get_report_cycle(cycle=None):
	filters = {"name": cycle} if cycle else {"status": "Active"}
	if cycle:
		frappe.has_permission(CYCLE, "read", doc=cycle, throw=True)
	rows = read_rows(CYCLE, ["name", "status", "currency", "currency_precision"], filters)
	return rows[0] if rows else None


def cycle_quantum(cycle):
	return Decimal(1).scaleb(-cint(cycle.currency_precision))


def read_container_balances(cycle, containers):
	if not frappe.has_permission(LEDGER, "read"):
		return []
	balances = []
	for container_type, names in containers.items():
		if not names:
			continue
		rows = read_rows(
			LEDGER,
			["container_name", {"COUNT": "name", "as": "entry_count"}],
			{
				"enablement_cycle": cycle,
				"container_type": container_type,
				"container_name": ["in", list(names)],
			},
			order_by="container_name asc",
			group_by="container_name",
		)
		for row in rows:
			balance = get_container_balances(container_type, row.container_name, cycle)
			# A limited ledger selection cannot authorize the entire running balance.
			if balance["has_opening_balance"] and balance["entry_count"] == row.entry_count:
				balances.append(frappe._dict(balance, account_type=names[row.container_name]))
	return balances


def read_cash_sessions(filters, fields, containers):
	if not containers[POINT]:
		return []
	return [
		row
		for row in read_rows(
			SESSION,
			fields,
			[*filters, ["collection_point", "in", list(containers[POINT])]],
			"opened_at asc, name asc",
		)
		if can_see_container(containers, POINT, row.get("collection_point"))
	]


def read_pending_advances(filters, fields, containers):
	return container_rows(
		read_rows(
			ADVANCE,
			fields,
			{"docstatus": 1, "pending_amount": [">", 0], **filters},
			"due_date asc, name asc",
		),
		containers,
		"origin_type",
		"origin_name",
	)


def read_transfers(filters, fields, containers, *, order_by="emitted_at desc, name desc"):
	rows = read_rows(TRANSFER, fields, filters, order_by)
	visible = []
	for row in rows:
		origin_visible = can_see_container(containers, row.get("origin_type"), row.get("origin_name"))
		destination_visible = can_see_container(
			containers, row.get("destination_type"), row.get("destination_name")
		)
		if origin_visible or destination_visible:
			visible.append((row, origin_visible, destination_visible))
	return visible


def read_ledger(fields, filters, containers, order_by="posting_datetime asc, name asc"):
	rows = []
	for container_type, names in containers.items():
		if not names:
			continue
		rows.extend(
			read_rows(
				LEDGER,
				fields,
				[*filters, ["container_type", "=", container_type], ["container_name", "in", list(names)]],
				order_by,
			)
		)
	return rows


def authorized_references(records):
	"""Return source links only when the document and its custody context are visible."""
	names_by_type = defaultdict(set)
	for row in records:
		if row.get("reference_doctype") and row.get("reference_name"):
			names_by_type[row.reference_doctype].add(row.reference_name)
	containers = visible_containers() if MULTI_CONTAINER_REFERENCES.intersection(names_by_type) else {}
	allowed = set()
	for doctype, names in names_by_type.items():
		for row in read_rows(doctype, ["name"], {"name": ["in", list(names)]}):
			if doctype in MULTI_CONTAINER_REFERENCES and not _reference_context_visible(doctype, row.name, containers):
				continue
			allowed.add((doctype, row.name))
	return allowed


def _reference_context_visible(doctype, name, containers):
	if doctype == "Fund Settlement":
		return _fund_settlement_context_visible(name, containers)
	doc = frappe.get_doc(doctype, name)
	if doctype == TRANSFER:
		return all(
			can_see_container(containers, doc.get(f"{side}_type"), doc.get(f"{side}_name"))
			for side in ("origin", "destination")
		)
	if doctype == "Payment Verification":
		return (
			not doc.treasury_account or can_see_container(containers, ACCOUNT, doc.treasury_account)
		) and _can_read_reference("Payment Receipt", doc.payment_receipt, containers)
	if doctype == "Payment Receipt":
		endpoints = [
			(POINT, doc.collection_point), (ACCOUNT, doc.destination_account), (POINT, doc.refund_collection_point),
			(ACCOUNT, doc.refund_treasury_account), (doc.custodial_container_type, doc.custodial_container_name),
			*((ACCOUNT, row.destination_account) for row in doc.payment_methods),
		]
		for row in doc.payment_methods:
			if row.custodial_source_receipt:
				if not frappe.has_permission("Payment Receipt", "read", doc=row.custodial_source_receipt):
					return False
				source = frappe.db.get_value(
					"Payment Receipt", row.custodial_source_receipt,
					["custodial_container_type", "custodial_container_name"],
				)
				if not source:
					return False
				endpoints.append(source)
		return all(not endpoint or can_see_container(containers, kind, endpoint) for kind, endpoint in endpoints)
	return can_see_container(containers, doc.origin_type, doc.origin_name) and (
		not doc.complement_for or _fund_settlement_context_visible(doc.complement_for, containers)
	)


def _can_read_reference(doctype, name, containers):
	return bool(name and frappe.has_permission(doctype, "read", doc=name)) and _reference_context_visible(
		doctype, name, containers
	)


def _fund_settlement_context_visible(name, containers):
	if not frappe.has_permission("Fund Settlement", "read", doc=name):
		return False
	settlement = frappe.get_doc("Fund Settlement", name)
	if settlement.return_destination_name and not can_see_container(
		containers, settlement.return_destination_type, settlement.return_destination_name
	):
		return False
	for advance in (settlement.fund_advance, settlement.complementary_advance):
		if advance:
			if not frappe.has_permission(ADVANCE, "read", doc=advance):
				return False
			origin = frappe.db.get_value(ADVANCE, advance, ["origin_type", "origin_name"])
			if not origin or not can_see_container(containers, *origin):
				return False
	return True


def operation_amounts(operations, quantum):
	"""Read child allocations only for parents whose document and containers were authorized."""
	types = {row.name: row.operation_type for row in operations}
	if not types:
		return {}
	allocations = frappe.get_all(
		"Treasury Reconciliation Allocation",
		fields=["parent", "reconciliation_item", "amount"],
		filters={"parent": ["in", list(types)], "parenttype": RECONCILIATION, "parentfield": "allocations"},
	)
	compensation_items = [
		row.reconciliation_item for row in allocations if types[row.parent] == "Compensation"
	]
	surplus_items = set()
	if compensation_items:
		surplus_items = set(
			frappe.get_all(
				ITEM, pluck="name", filters={"name": ["in", compensation_items], "item_type": "Cash Surplus"}
			)
		)
	amounts = defaultdict(lambda: ZERO)
	for row in allocations:
		if types[row.parent] != "Compensation" or row.reconciliation_item in surplus_items:
			amounts[row.parent] += to_decimal(row.amount, quantum)
	return amounts


def column(fieldname, label, fieldtype="Data", options=None, width=130):
	result = {"fieldname": fieldname, "label": label, "fieldtype": fieldtype, "width": width}
	if options:
		result["options"] = options
	return result


def money_column(fieldname, label, width=135):
	return column(fieldname, label, "Currency", "currency", width)


def with_currency_precision(columns, cycle):
	for field in columns:
		if field["fieldtype"] == "Currency" and cycle:
			field["precision"] = cint(cycle.currency_precision)
	return columns


def summary_value(label, value, cycle=None):
	result = {"label": label, "value": value, "datatype": "Int"}
	if cycle:
		# Frappe's summary formatter does not accept per-value precision.
		result.update(
			datatype="Data",
			value=fmt_money(value, precision=cint(cycle.currency_precision), currency=cycle.currency),
		)
	return result
