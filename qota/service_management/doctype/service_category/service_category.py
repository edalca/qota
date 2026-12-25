# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Contractual categories and their configurable service composition."""

import frappe
from frappe import _
from frappe.utils import cint
from qota.common.transactions import DocumentWithProtectedChildren, validate_child_row_provenance


class ServiceCategory(DocumentWithProtectedChildren):
	def validate(self):
		validate_child_row_provenance(self, 'members', 'Service Category Member', frozen=False)
		self.service_name = " ".join((self.service_name or "").split())
		if not self.service_name:
			frappe.throw(_("Category Name is required."))
		if not self.members:
			frappe.throw(_("Include at least one Service Type in the category."))

		before = self.get_doc_before_save()
		previous = {(row.service_type, row.billing_basis) for row in before.members} if before else set()
		seen = set()
		for row in self.members:
			if row.service_type in seen:
				frappe.throw(_("Service Type {0} is repeated in the category.").format(row.service_type))
			seen.add(row.service_type)
			if (row.service_type, row.billing_basis) in previous:
				continue
			service_type = frappe.get_doc("Service Type", row.service_type)
			service_type.check_permission("read")
			if not cint(service_type.is_active) or not service_type.allows_modality(row.billing_basis):
				frappe.throw(
					_("Service {0} must be active and allow {1}.").format(
						service_type.service_name, _(row.billing_basis)
					)
				)


def require_category_member(service_category: str, service_type: str):
	"""Validate new catalog configuration without checking historical lookups."""
	category = frappe.get_doc("Service Category", service_category, for_update=True)
	category.check_permission("read")
	if not any(row.service_type == service_type for row in category.members):
		frappe.throw(_("Service Type {0} is not included in category {1}.").format(service_type, service_category))


@frappe.whitelist(methods=["GET", "POST"])
def get_category_services(service_category: str):
	category = frappe.get_doc("Service Category", service_category)
	category.check_permission("read")
	type_names = [row.service_type for row in category.members]
	if not type_names:
		return []
	permitted = {
		row.name: row.service_name for row in frappe.get_list(
			"Service Type", filters={"name": ["in", type_names]}, fields=["name", "service_name"], limit_page_length=0
		)
	}
	return [
		{"service_type": row.service_type, "service_type_name": permitted[row.service_type], "billing_basis": row.billing_basis}
		for row in category.members if row.service_type in permitted
	]


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def category_service_type_query(doctype, txt, searchfield, start, page_len, filters):
	"""Filter native Link results to the allowed members of the selected category."""
	if doctype != "Service Type" or not filters.get("service_category"):
		return []
	types = [row["service_type"] for row in get_category_services(filters["service_category"])]
	if not types:
		return []
	rows = frappe.get_list(
		"Service Type",
		filters={"name": ["in", types]},
		or_filters={"name": ["like", f"%{txt}%"], "service_name": ["like", f"%{txt}%"]},
		fields=["name", "service_name"],
		order_by="service_name asc, name asc",
		limit_start=start,
		limit_page_length=page_len,
	)
	return [(row.name, row.service_name) for row in rows]
