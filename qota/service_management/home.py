# Copyright (c) 2026, Edwin Carrillo and Contributors
# For license information, please see license.txt

"""Native permission-scoped Service Management Home counts."""

import frappe
from frappe.query_builder.functions import Count

from qota.billing.home import get_pending_readings
from qota.common.home import can_read_fields, count_rows, read_rows


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_home():
	metrics = {
		"subscribers": count_rows("Subscriber", {"docstatus": ["!=", 2]}),
		"premises": count_rows("Premises", {"docstatus": ["!=", 2], "status": "Active"}),
		"contracts": count_rows("Service Contract", {"docstatus": 1, "status": ["in", ["Active", "Suspended"]]}),
		"incidents": count_rows("Service Incident Report", {"status": "Pending", "docstatus": ["!=", 2]}),
	}
	distribution = None
	doctype = "Contract Service"
	if can_read_fields(doctype, ("status", "docstatus")):
		has_type = can_read_fields(doctype, ("service_type",))
		fields = ["name", "status"] + (["service_type"] if has_type else [])
		scope = frappe.get_list(doctype, fields=fields, filters={"docstatus": ["!=", 2],
			"status": ["in", ["Active", "Suspended", "Pending Activation"]]}, order_by=None, run=False).as_("services")
		query = frappe.qb.from_(scope).select(scope.status, Count(scope.name).as_("count")).groupby(scope.status)
		if has_type:
			query = query.select(scope.service_type).groupby(scope.service_type)
		groups = query.run(as_dict=True)
		for key, status in (("active", "Active"), ("suspended", "Suspended"), ("activation", "Pending Activation")):
			metrics[key] = sum(row.count for row in groups if row.status == status)
		if has_type:
			catalog = read_rows("Service Type", ("name", "service_name"), order_by=None, limit_page_length=0)
			if catalog is not None:
				types = {row.name: row.service_name or row.name for row in catalog}
				active = [row for row in groups if row.status == "Active"]
				if all(row.service_type in types for row in active):
					distribution = sorted([(types[row.service_type], row.count) for row in active])

	doctype = "Service Status Cycle"
	if can_read_fields(doctype, ("docstatus", "status")):
		scope = frappe.get_list(doctype, fields=["name", "status"], filters={"docstatus": 1,
			"status": ["in", ["Suspension Scheduled", "Pending Reconnection Payment", "Reconnection Scheduled"]]},
			run=False, order_by=None).as_("operations")
		rows = frappe.qb.from_(scope).select(scope.status, Count(scope.name)).groupby(scope.status).run()
		counts = dict(rows)
		metrics["suspensions"] = counts.get("Suspension Scheduled", 0)
		metrics["reconnections"] = counts.get("Pending Reconnection Payment", 0) + counts.get("Reconnection Scheduled", 0)

	return {"metrics": metrics, "distribution": distribution}


@frappe.whitelist(methods=["GET"])
@frappe.read_only()
def get_home_readings():
	return get_pending_readings()
