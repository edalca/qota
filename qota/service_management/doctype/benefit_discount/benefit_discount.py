# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import formatdate, getdate, now_datetime
from qota.common.transactions import block_document_rename, block_finalized_document_trash


@frappe.whitelist(methods=["POST"])
def deactivate_benefit_discount(benefit_name: str, effective_to: str, reason: str) -> dict:
	"""Controlled deactivation of an active Benefit Discount preserving historical validity."""
	if not any(r in frappe.get_roles() for r in ("System Manager", "Billing Manager", "Billing User")):
		frappe.throw(_("Insufficient permissions to deactivate a Benefit Discount."), frappe.PermissionError)

	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("A Reason is required to deactivate a Benefit Discount."))

	frappe.has_permission("Benefit Discount", "write", benefit_name, throw=True)
	frappe.db.sql("SELECT name FROM `tabBenefit Discount` WHERE name = %s FOR UPDATE", (benefit_name,))
	doc = frappe.get_doc("Benefit Discount", benefit_name)
	if doc.docstatus != 1:
		frappe.throw(_("Only submitted Benefit Discounts can be deactivated."))
	if doc.status == "Inactive":
		frappe.throw(_("Benefit Discount {0} is already Inactive.").format(doc.name))

	end_dt = getdate(effective_to)
	if end_dt < getdate(doc.effective_date):
		frappe.throw(
			_("Effective To ({0}) cannot precede Effective Date ({1}).").format(
				formatdate(end_dt), formatdate(doc.effective_date)
			)
		)

	frappe.flags.allow_controlled_benefit_deactivation = True
	try:
		doc.effective_to = str(end_dt)
		doc.status = "Inactive"
		doc.deactivated_by = frappe.session.user
		doc.deactivated_at = now_datetime()
		doc.deactivation_reason = clean_reason
		doc.save()
		doc.add_comment(
			"Info",
			_("Benefit deactivated on {0} by {1}. Reason: {2}").format(
				formatdate(end_dt), frappe.session.user, clean_reason
			),
		)
	finally:
		frappe.flags.allow_controlled_benefit_deactivation = False

	return {
		"name": doc.name,
		"status": doc.status,
		"effective_to": str(end_dt),
	}


class BenefitDiscount(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		deactivated_at: DF.Datetime | None
		deactivated_by: DF.Link | None
		deactivation_reason: DF.SmallText | None
		discount_percentage: DF.Percent
		discount_rule: DF.Link
		effective_date: DF.Date
		effective_to: DF.Date | None
		full_name: DF.Data | None
		premises: DF.Link | None
		service_contract: DF.Link
		status: DF.Literal["Active", "Inactive"]
	# end: auto-generated types

	def validate(self):
		rule = frappe.db.get_value(
			"Discount Rule",
			self.discount_rule,
			["condition_type", "is_active"],
			as_dict=True,
		)
		if not rule:
			frappe.throw(_("Discount Rule {0} does not exist.").format(self.discount_rule))
		if rule.condition_type != "Manual Tag":
			frappe.throw(_("Benefit Discount only supports Manual Tag Discount Rules."))
		if not rule.is_active and self.docstatus == 0:
			frappe.throw(_("Discount Rule {0} is inactive.").format(self.discount_rule))
		if self.effective_to and getdate(self.effective_to) < getdate(self.effective_date):
			frappe.throw(_("Effective To cannot precede Effective Date."))

		duplicate = frappe.db.exists(
			"Benefit Discount",
			{
				"service_contract": self.service_contract,
				"discount_rule": self.discount_rule,
				"status": "Active",
				"docstatus": 1,
				"name": ["!=", self.name or ""],
			},
		)
		if duplicate:
			frappe.throw(
				_("An active Benefit Discount ({0}) already exists for this contract and rule.").format(duplicate)
			)

	def before_update_after_submit(self):
		if frappe.flags.get("allow_controlled_benefit_deactivation"):
			return
		prev = frappe.db.get_value(
			"Benefit Discount",
			self.name,
			["status", "effective_to"],
			as_dict=True,
		)
		if prev and (prev.status != self.status or str(prev.effective_to or "") != str(self.effective_to or "")):
			frappe.throw(_("Use Deactivate Benefit Discount to modify status or Effective To after submit."))

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)
