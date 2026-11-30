# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Immutable billing-policy revision snapshots for Service Type."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.service_management.service_policy_weekdays import sort_weekday_children, WEEKDAY_POLICY_FIELDS, weekday_names


_IMMUTABLE_CORE_FIELDS = (
	"service_type",
	"revision_number",
	"effective_from",
	"allow_discounts",
	"incomplete_period_policy",
	"incomplete_period_threshold_days",
	"is_suspendable",
	"allow_suspension_for_arrears",
	"allow_suspension_for_refinancing_arrears",
	"allow_suspension_on_request",
	"allow_suspension_for_infraction",
	"requires_technical_cut",
	"requires_technical_reconnection",
	"min_overdue_monthly_count",
	"min_overdue_monthly_amount",
	"min_overdue_refinancing_count",
	"min_overdue_refinancing_amount",
	"grace_period_days",
	"min_suspension_notice_days",
	*WEEKDAY_POLICY_FIELDS,
	"enable_late_payment_charges",
	"late_payment_grace_days",
	"late_payment_max_days",
	"late_payment_calculation_method",
	"late_payment_charge_type",
	"supersedes_revision",
	"recorded_by",
	"recorded_at",
	"change_reason",
)


class ServiceTypePolicyRevision(Document):
	"""Stores an immutable policy snapshot and effective date interval for a Service Type."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.service_management.doctype.service_policy_weekday.service_policy_weekday import ServicePolicyWeekday

		allow_discounts: DF.Check
		allow_suspension_for_arrears: DF.Check
		allow_suspension_for_infraction: DF.Check
		allow_suspension_for_refinancing_arrears: DF.Check
		allow_suspension_on_request: DF.Check
		allowed_reconnection_weekdays: DF.TableMultiSelect[ServicePolicyWeekday]
		allowed_suspension_weekdays: DF.TableMultiSelect[ServicePolicyWeekday]
		change_reason: DF.SmallText
		effective_from: DF.Date
		effective_to: DF.Date | None
		grace_period_days: DF.Int
		incomplete_period_policy: DF.Literal[
			"Full Charge",
			"Proportional",
			"Minimum Days Threshold",
			"Proportional With Full Threshold",
		]
		incomplete_period_threshold_days: DF.Int
		is_suspendable: DF.Check
		min_overdue_monthly_amount: DF.Currency
		min_overdue_monthly_count: DF.Int
		min_overdue_refinancing_amount: DF.Currency
		min_overdue_refinancing_count: DF.Int
		min_suspension_notice_days: DF.Int
		recorded_at: DF.Datetime
		recorded_by: DF.Link
		requires_technical_cut: DF.Check
		requires_technical_reconnection: DF.Check
		revision_number: DF.Int
		service_type: DF.Link
		status: DF.Literal["Active", "Superseded"]
		superseded_by: DF.Link | None
		supersedes_revision: DF.Link | None
	# end: auto-generated types

	def validate(self):
		if not self.flags.get("_authorized_policy_revision"):
			frappe.throw(
				_(
					"Service Type policy revisions can only be recorded through Service Type policy management."
				)
			)

		if self.effective_to and getdate(self.effective_to) < getdate(self.effective_from):
			frappe.throw(_("Effective To date cannot precede Effective From date."))

		if not (self.change_reason or "").strip():
			frappe.throw(_("A change reason is required for every policy revision."))

		sort_weekday_children(self)
		if self.is_new():
			return

		previous = frappe.get_doc("Service Type Policy Revision", self.name)
		for field in _IMMUTABLE_CORE_FIELDS:
			prev_val = previous.get(field)
			curr_val = self.get(field)
			if field in (
				"allow_discounts",
				"revision_number",
				"incomplete_period_threshold_days",
				"is_suspendable",
				"allow_suspension_for_arrears",
				"allow_suspension_for_refinancing_arrears",
				"allow_suspension_on_request",
				"allow_suspension_for_infraction",
				"requires_technical_cut",
				"requires_technical_reconnection",
				"min_overdue_monthly_count",
				"min_overdue_refinancing_count",
				"grace_period_days",
				"min_suspension_notice_days",
				"enable_late_payment_charges",
				"late_payment_grace_days",
				"late_payment_max_days",
			):
				prev_val = cint(prev_val)
				curr_val = cint(curr_val)
			elif field in ("late_payment_calculation_method", "late_payment_charge_type"):
				prev_val = prev_val or ""
				curr_val = curr_val or ""
			elif field in ("min_overdue_monthly_amount", "min_overdue_refinancing_amount"):
				prev_val = float(prev_val or 0)
				curr_val = float(curr_val or 0)
			elif field == "effective_from":
				prev_val = str(getdate(prev_val))
				curr_val = str(getdate(curr_val))
			elif field == "recorded_at":
				prev_val = str(prev_val)
				curr_val = str(curr_val)
			elif field in WEEKDAY_POLICY_FIELDS:
				prev_val = weekday_names(prev_val)
				curr_val = weekday_names(curr_val)
			if prev_val != curr_val:
				frappe.throw(
					_("Policy revision field '{0}' is immutable and cannot be modified.").format(
						self.meta.get_label(field)
					)
				)

		if previous.status == "Superseded" and self.status != "Superseded":
			frappe.throw(_("A superseded policy revision cannot be reactivated."))

	def on_trash(self):
		frappe.throw(
			_("Service Type policy revisions are immutable financial records and cannot be deleted.")
		)

	def before_rename(self, olddn, newdn, merge=False):
		frappe.throw(
			_("Service Type policy revisions are immutable financial records and cannot be renamed.")
		)
