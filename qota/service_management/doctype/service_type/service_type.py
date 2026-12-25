# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Configurable service catalog with versioned billing-policy effective intervals."""

import datetime
import json
from datetime import date
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, now_datetime, today

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.billing.doctype.billing_year.billing_year import lock_calendar, validate_open_service_interval
from qota.common.money import to_decimal
from qota.common.transactions import DocumentWithProtectedChildren, validate_child_row_provenance
from qota.service_management.doctype.service_type_policy_revision.service_type_policy_revision import (
	LATE_PAYMENT_POLICY_FIELDS,
	reason_rows,
	MissingPolicyRevision,
	SERVICE_OPERATION_POLICY_FIELDS,
	create_initial_revision,
	find_effective_policy_revision,
	get_effective_policy_revision,
	list_policy_revisions,
	publish_policy_revision,
	resolve_revision_plan,
)
from qota.service_management.doctype.suspension_reason.suspension_reason import available_reason
from qota.service_management.service_policy_weekdays import (
	WEEKDAY_POLICY_FIELDS,
	sort_weekday_children,
	weekday_names,
	weekday_rows,
)


_POLICY_SYNC = object()

THRESHOLD_POLICIES = (
	"Minimum Days Threshold",
	"Proportional With Full Threshold",
)

ALL_POLICIES = (
	"Full Charge",
	"Proportional",
	*THRESHOLD_POLICIES,
)

MODALITY_OPTIONS = {
	"Flat Rate Only": ("Flat Rate",),
	"Metered Only": ("Metered",),
	"Both": ("Flat Rate", "Metered"),
}

LATE_PAYMENT_CALCULATION_METHODS = ("Daily Fixed Amount", "Daily Percentage")

_REVISION_CONTROLLED_FIELDS = (
	"policy_effective_from",
	"allow_discounts",
	"incomplete_period_policy",
	"incomplete_period_threshold_days",
	*SERVICE_OPERATION_POLICY_FIELDS,
	*LATE_PAYMENT_POLICY_FIELDS,
)


def validate_late_payment_policy_values(values: dict) -> dict:
	"""Validate late payment surcharge policy fields without clearing stored values when disabled."""
	enabled = cint(values.get("enable_late_payment_charges"))
	grace = cint(values.get("late_payment_grace_days") or 0)
	max_days = cint(values.get("late_payment_max_days") or 0)
	method = (values.get("late_payment_calculation_method") or "").strip()
	charge_type = (values.get("late_payment_charge_type") or "").strip() or None

	if grace < 0:
		frappe.throw(_("Late Payment Grace Days cannot be negative."))
	if max_days < 0:
		frappe.throw(_("Late Payment Max Days cannot be negative."))
	if method and method not in LATE_PAYMENT_CALCULATION_METHODS:
		frappe.throw(
			_("Late Payment Calculation Method must be one of: {0}.").format(
				", ".join(LATE_PAYMENT_CALCULATION_METHODS)
			)
		)

	if enabled:
		if max_days <= 0:
			frappe.throw(_("Late Payment Max Days must be greater than 0 when Late Payment Charges are enabled."))
		if method not in LATE_PAYMENT_CALCULATION_METHODS:
			frappe.throw(_("Late Payment Calculation Method is required when Late Payment Charges are enabled."))
		if not charge_type:
			frappe.throw(_("Late Payment Charge Type is required when Late Payment Charges are enabled."))
		ct = frappe.db.get_value(
			"Service Charge Type",
			charge_type,
			["charge_category", "surcharge_mode", "is_active"],
			as_dict=True,
		)
		if not ct:
			frappe.throw(_("Service Charge Type '{0}' does not exist.").format(charge_type))
		if not cint(ct.is_active):
			frappe.throw(_("Service Charge Type '{0}' is inactive.").format(charge_type))
		if ct.charge_category != "Surcharge" or ct.surcharge_mode != "Automatic Late Payment":
			frappe.throw(
				_(
					"Late Payment Charge Type must be a Surcharge with Surcharge Mode 'Automatic Late Payment'."
				)
			)

	return {
		"enable_late_payment_charges": enabled,
		"late_payment_grace_days": grace,
		"late_payment_max_days": max_days,
		"late_payment_calculation_method": method,
		"late_payment_charge_type": charge_type,
	}


def validate_service_operation_policy_values(values: dict) -> dict:
	"""Validate and normalize suspension and reconnection policy fields."""
	selected_weekdays = {field: weekday_rows(values.get(field, [])) for field in WEEKDAY_POLICY_FIELDS}
	is_suspendable = cint(values.get("is_suspendable"))
	if not is_suspendable:
		return {
			"is_suspendable": 0,
			"allowed_reasons": [],
			"allow_suspension_for_arrears": 0,
			"allow_suspension_for_refinancing_arrears": 0,
			"requires_technical_cut": 0,
			"requires_technical_reconnection": 0,
			"min_overdue_monthly_count": 0,
			"min_overdue_monthly_amount": 0.0,
			"min_overdue_refinancing_count": 0,
			"min_overdue_refinancing_amount": 0.0,
			"grace_period_days": 0,
			"min_suspension_notice_days": 0,
			**selected_weekdays,
		}

	m_arr = cint(values.get("allow_suspension_for_arrears"))
	r_arr = cint(values.get("allow_suspension_for_refinancing_arrears"))
	reasons = reason_rows(values.get("allowed_reasons"))
	if not any((m_arr, r_arr, reasons)):
		frappe.throw(_("Suspendable services must allow at least one suspension reason."))

	quantum, _prec = get_currency_quantum()
	m_count = cint(values.get("min_overdue_monthly_count") or 0)
	r_count = cint(values.get("min_overdue_refinancing_count") or 0)
	m_amt_raw = Decimal(str(values.get("min_overdue_monthly_amount") or 0))
	r_amt_raw = Decimal(str(values.get("min_overdue_refinancing_amount") or 0))
	grace = cint(values.get("grace_period_days") or 0)
	notice = cint(values.get("min_suspension_notice_days") or 0)

	for label, val in (
		("Min Overdue Monthly Bills", m_count),
		("Min Overdue Refinancing Installments", r_count),
		("Grace Period (Days)", grace),
		("Min Suspension Notice (Days)", notice),
	):
		if val < 0:
			frappe.throw(_("{0} cannot be negative.").format(_(label)))
	if m_amt_raw < 0 or r_amt_raw < 0:
		frappe.throw(_("Minimum overdue amounts cannot be negative."))

	m_amt = float(to_decimal(m_amt_raw, quantum))
	r_amt = float(to_decimal(r_amt_raw, quantum))

	if m_arr and m_count == 0 and m_amt == 0:
		frappe.throw(
			_("Specify Min Overdue Monthly Bills (> 0) or Min Overdue Monthly Amount (> 0) when monthly arrears suspension is enabled.")
		)
	if r_arr and r_count == 0 and r_amt == 0:
		frappe.throw(
			_("Specify Min Overdue Refinancing Installments (> 0) or Min Overdue Refinancing Amount (> 0) when refinancing arrears suspension is enabled.")
		)

	return {
		"is_suspendable": 1,
		"allowed_reasons": reasons,
		"allow_suspension_for_arrears": m_arr,
		"allow_suspension_for_refinancing_arrears": r_arr,
		"requires_technical_cut": cint(values.get("requires_technical_cut")),
		"requires_technical_reconnection": cint(values.get("requires_technical_reconnection")),
		"min_overdue_monthly_count": m_count if m_arr else 0,
		"min_overdue_monthly_amount": m_amt if m_arr else 0.0,
		"min_overdue_refinancing_count": r_count if r_arr else 0,
		"min_overdue_refinancing_amount": r_amt if r_arr else 0.0,
		"grace_period_days": grace,
		"min_suspension_notice_days": notice,
		**selected_weekdays,
	}


def validate_policy_values(
	allow_discounts: int | bool,
	incomplete_period_policy: str,
	incomplete_period_threshold_days: int | str | None,
) -> tuple[int, str, int]:
	"""Validate and normalize billing-policy values for Service Type and revisions."""
	if incomplete_period_policy not in ALL_POLICIES:
		frappe.throw(_("Select a valid incomplete period policy."))

	threshold = cint(incomplete_period_threshold_days or 0)
	if incomplete_period_policy in THRESHOLD_POLICIES:
		if threshold < 1 or threshold > 31:
			frappe.throw(_("Minimum threshold days must be between 1 and 31."))
	else:
		threshold = 0

	return cint(allow_discounts), incomplete_period_policy, threshold


class ServiceType(DocumentWithProtectedChildren):
	"""Configurable service type catalog governing billing and operational policies."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.service_management.doctype.service_policy_weekday.service_policy_weekday import ServicePolicyWeekday

		allow_discounts: DF.Check
		allow_suspension_for_arrears: DF.Check
		allow_suspension_for_refinancing_arrears: DF.Check
		allowed_billing_modalities: DF.Literal["Flat Rate Only", "Metered Only", "Both"]
		allowed_reconnection_weekdays: DF.TableMultiSelect[ServicePolicyWeekday]
		allowed_suspension_weekdays: DF.TableMultiSelect[ServicePolicyWeekday]
		allows_fines: DF.Check
		description: DF.SmallText | None
		grace_period_days: DF.Int
		incomplete_period_policy: DF.Literal["Full Charge", "Proportional", "Minimum Days Threshold", "Proportional With Full Threshold"]
		incomplete_period_threshold_days: DF.Int
		is_active: DF.Check
		is_suspendable: DF.Check
		min_overdue_monthly_amount: DF.Currency
		min_overdue_monthly_count: DF.Int
		min_overdue_refinancing_amount: DF.Currency
		min_overdue_refinancing_count: DF.Int
		min_suspension_notice_days: DF.Int
		policy_effective_from: DF.Date
		requires_connection_charge: DF.Check
		requires_technical_cut: DF.Check
		requires_technical_reconnection: DF.Check
		service_name: DF.Data
	# end: auto-generated types

	def validate(self):
		validate_child_row_provenance(self, 'allowed_reasons', 'Service Policy Reason', frozen=False)
		validate_child_row_provenance(self, 'allowed_suspension_weekdays', 'Service Policy Weekday', frozen=False)
		validate_child_row_provenance(self, 'allowed_reconnection_weekdays', 'Service Policy Weekday', frozen=False)
		for wf in WEEKDAY_POLICY_FIELDS:
			validate_child_row_provenance(self, wf, "Service Policy Weekday", frozen=False)
		self.normalize_and_validate_name()
		self.validate_policy_fields()
		self.validate_operational_policies()
		self.guard_existing_document()

	def normalize_and_validate_name(self):
		self.service_name = " ".join((self.service_name or "").split())
		if not self.service_name:
			frappe.throw(_("Service Name is required."))

		existing = frappe.db.sql(
			"""
			SELECT name
			FROM `tabService Type`
			WHERE LOWER(TRIM(service_name)) = LOWER(%s)
			  AND name != %s
			LIMIT 1
			""",
			(self.service_name, self.name or ""),
		)
		if existing:
			frappe.throw(_("A Service Type with name '{0}' already exists ({1}).").format(self.service_name, existing[0][0]))

	def validate_policy_fields(self):
		if not self.policy_effective_from:
			self.policy_effective_from = today()

		allow_discounts, policy, threshold = validate_policy_values(
			self.allow_discounts,
			self.incomplete_period_policy,
			self.incomplete_period_threshold_days,
		)
		self.allow_discounts = allow_discounts
		self.incomplete_period_policy = policy
		self.incomplete_period_threshold_days = threshold

	def validate_operational_policies(self):
		if self.allowed_billing_modalities not in MODALITY_OPTIONS:
			frappe.throw(_("Select valid allowed billing modalities."))

		operation_policy = validate_service_operation_policy_values(
			{field: self.get(field) for field in SERVICE_OPERATION_POLICY_FIELDS}
		)
		for field, val in operation_policy.items():
			if field == "allowed_reasons" and val:
				continue
			if field not in WEEKDAY_POLICY_FIELDS:
				self.set(field, val)
		sort_weekday_children(self)

		late_cfg = validate_late_payment_policy_values(
			{field: self.get(field) for field in LATE_PAYMENT_POLICY_FIELDS}
		)
		for field, val in late_cfg.items():
			self.set(field, val)

	def guard_existing_document(self):
		if self.is_new():
			return

		previous = frappe.get_doc("Service Type", self.name)
		if self.flags.get("_recording_policy_revision") is not _POLICY_SYNC:
			for field in _REVISION_CONTROLLED_FIELDS:
				prev_val = previous.get(field)
				curr_val = self.get(field)
				if field == "policy_effective_from":
					prev_val = str(getdate(prev_val))
					curr_val = str(getdate(curr_val))
				elif field in (
					"allow_discounts",
					"incomplete_period_threshold_days",
					"is_suspendable",
					"allow_suspension_for_arrears",
					"allow_suspension_for_refinancing_arrears",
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
					prev_val = flt(prev_val)
					curr_val = flt(curr_val)
				elif field == "allowed_reasons":
					prev_val = reason_rows(prev_val)
					curr_val = reason_rows(curr_val)
				elif field in WEEKDAY_POLICY_FIELDS:
					prev_val = weekday_names(prev_val)
					curr_val = weekday_names(curr_val)
				if prev_val != curr_val:
					frappe.throw(
						_(
							"Policy field '{0}' cannot be edited directly. "
							"Use 'Record Policy Revision' to register an effective-dated change."
						).format(self.meta.get_label(field))
					)

		if previous.allowed_billing_modalities != self.allowed_billing_modalities:
			allowed = MODALITY_OPTIONS[self.allowed_billing_modalities]
			incompatible = frappe.db.get_value(
				"Contract Service",
				{
					"service_type": self.name,
					"status": ["!=", "Terminated"],
					"billing_basis": ["not in", list(allowed)],
				},
				["name", "billing_basis"],
				as_dict=True,
			)
			if incompatible:
				frappe.throw(
					_(
						"Cannot restrict billing modalities because Contract Service {0} "
						"currently uses '{1}'."
					).format(incompatible.name, incompatible.billing_basis)
				)

	def after_insert(self):
		self._create_initial_revision()

	def _create_initial_revision(self):
		reason = self.flags.get("_initial_policy_reason") or _("Initial service type policy")
		create_initial_revision(
			service_type=self.name,
			effective_from=self.policy_effective_from,
			allow_discounts=cint(self.allow_discounts),
			incomplete_period_policy=self.incomplete_period_policy,
			incomplete_period_threshold_days=cint(self.incomplete_period_threshold_days),
			operation_values={field: self.get(field) for field in SERVICE_OPERATION_POLICY_FIELDS},
			late_values={field: self.get(field) for field in LATE_PAYMENT_POLICY_FIELDS},
			change_reason=reason,
		)

	def on_trash(self):
		for doctype in ("Service Category Member", "Contract Service", "Service Type Policy Revision"):
			if frappe.db.exists(doctype, {"service_type": self.name}):
				frappe.throw(
					_("Cannot delete Service Type {0} because linked {1} records exist.").format(
						self.service_name, _(doctype)
					)
				)

	def allows_modality(self, billing_basis: str) -> bool:
		return billing_basis in MODALITY_OPTIONS.get(self.allowed_billing_modalities, ())

	def allows_suspension_reason(self, reason: str, effective_date=None, administrative_reason=None) -> bool:
		policy = get_effective_policy_revision(self.name, effective_date or today())
		return permits_suspension(policy, reason, administrative_reason)


def permits_suspension(policy, reason, administrative_reason=None, *, lock=False):
	"""Check permission under a specific revision, independently of debt attribution."""
	if not cint(policy.get("is_suspendable")):
		return False
	if reason == "Arrears":
		return not administrative_reason and any(cint(policy.get(field)) for field in (
			"allow_suspension_for_arrears", "allow_suspension_for_refinancing_arrears"
		))
	return bool(
		reason == "Administrative" and administrative_reason
		and {"administrative_reason": administrative_reason} in policy.get("allowed_reasons", [])
		and available_reason(administrative_reason, lock=lock)
	)


@frappe.whitelist(methods=["GET"])
def get_policy_revisions(service_type: str) -> list[dict]:
	"""Return all recorded policy revisions for a Service Type after checking read permission."""
	doc = frappe.get_doc("Service Type", service_type)
	doc.check_permission("read")
	frappe.has_permission("Service Type Policy Revision", "read", throw=True)
	return list_policy_revisions(doc.name)


@frappe.whitelist(methods=["POST"])
def record_policy_revision(
	service_type: str,
	effective_from: str,
	allow_discounts: int | bool | str,
	incomplete_period_policy: str,
	incomplete_period_threshold_days: int | str | None = 0,
	change_reason: str = "",
	**operation_policies,
) -> dict:
	"""Atomically record a strictly ascending ordinary policy revision for a Service Type."""
	doc = frappe.get_doc("Service Type", service_type)
	doc.check_permission("write")
	for field in (*WEEKDAY_POLICY_FIELDS, "allowed_reasons"):
		if isinstance(operation_policies.get(field), str):
			try:
				operation_policies[field] = json.loads(operation_policies[field])
			except json.JSONDecodeError:
				frappe.throw(_("Select valid policy entries."))
	return _record_policy_revision_internal(
		doc,
		effective_from=effective_from,
		allow_discounts=allow_discounts,
		incomplete_period_policy=incomplete_period_policy,
		incomplete_period_threshold_days=incomplete_period_threshold_days,
		change_reason=change_reason,
		operation_policies=operation_policies or None,
		allow_historical=False,
	)


def record_controlled_historical_policy_revision(
	service_type: str,
	effective_from: str,
	allow_discounts: int | bool | str,
	incomplete_period_policy: str,
	incomplete_period_threshold_days: int | str | None = 0,
	change_reason: str = "",
	**operation_policies,
) -> dict:
	"""Internal controlled helper for historical policy revision corrections (not whitelisted)."""
	doc = frappe.get_doc("Service Type", service_type)
	doc.check_permission("write")
	return _record_policy_revision_internal(
		doc,
		effective_from=effective_from,
		allow_discounts=allow_discounts,
		incomplete_period_policy=incomplete_period_policy,
		incomplete_period_threshold_days=incomplete_period_threshold_days,
		change_reason=change_reason,
		operation_policies=operation_policies or None,
		allow_historical=True,
	)


def _assert_no_billed_periods_on_or_after(service_type: str, effective_from: datetime.date) -> None:
	"""Reject ordinary policy changes covering periods with confirmed Monthly Bills."""
	billed = frappe.db.sql(
		"""
		SELECT mb.name
		FROM `tabMonthly Bill` mb
		WHERE mb.docstatus = 1
		  AND mb.end_date >= %s
		  AND (
			EXISTS (
				SELECT 1
				FROM `tabMonthly Bill Item` mbi
				WHERE mbi.parent = mb.name
				  AND mbi.service_type = %s
			)
			OR EXISTS (
				SELECT 1
				FROM `tabContract Service` cs
				WHERE cs.service_contract = mb.service_contract
				  AND cs.service_type = %s
				  AND cs.start_date <= mb.end_date
				  AND cs.status != 'Pending Activation'
			)
		  )
		LIMIT 1
		""",
		(effective_from, service_type, service_type),
	)
	if billed:
		frappe.throw(
			_(
				"Cannot record an ordinary policy revision effective on {0} because Monthly Bill {1} already covers that period."
			).format(effective_from, billed[0][0])
		)


def _record_policy_revision_internal(
	doc: ServiceType,
	*,
	effective_from: str,
	allow_discounts: int | bool | str,
	incomplete_period_policy: str,
	incomplete_period_threshold_days: int | str | None = 0,
	change_reason: str = "",
	operation_policies: dict | None = None,
	allow_historical: bool = False,
) -> dict:
	reason = (change_reason or "").strip()
	if not reason:
		frappe.throw(_("A change reason is required to record a policy revision."))

	new_from = getdate(effective_from)
	norm_discounts, norm_policy, norm_threshold = validate_policy_values(
		allow_discounts, incomplete_period_policy, incomplete_period_threshold_days
	)
	lock_calendar()
	# Acquire lock on parent Service Type and existing revisions in canonical order
	locked_st = frappe.db.sql(
		"SELECT name FROM `tabService Type` WHERE name = %s FOR UPDATE",
		(doc.name,),
	)
	if not locked_st:
		frappe.throw(_("Service Type {0} not found.").format(doc.name))

	doc = frappe.get_doc("Service Type", doc.name, for_update=True)
	prior = find_effective_policy_revision(doc.name, new_from) or doc
	merged_operation_policy = {
		field: (
			operation_policies[field]
			if operation_policies and field in operation_policies and operation_policies[field] is not None
			else prior.get(field)
		)
		for field in SERVICE_OPERATION_POLICY_FIELDS
	}
	normalized_operation_policy = validate_service_operation_policy_values(merged_operation_policy)
	merged_late = {
		field: (
			operation_policies[field]
			if operation_policies and field in operation_policies and operation_policies[field] is not None
			else prior.get(field)
		)
		for field in LATE_PAYMENT_POLICY_FIELDS
	}
	norm_late = validate_late_payment_policy_values(merged_late)

	def _guard_billed(plan):
		billing_changed = (
			cint(prior.get("allow_discounts")) != norm_discounts
			or prior.get("incomplete_period_policy") != norm_policy
			or cint(prior.get("incomplete_period_threshold_days")) != norm_threshold
			or any((prior.get(k) or "") != (v or "") for k, v in norm_late.items())
		)
		if billing_changed or plan["target"] is None:
			validate_open_service_interval(new_from, plan["new_to"])
		if billing_changed and not allow_historical:
			_assert_no_billed_periods_on_or_after(doc.name, new_from)

	new_rev = publish_policy_revision(
		service_type=doc.name,
		effective_from=new_from,
		allow_discounts=norm_discounts,
		incomplete_period_policy=norm_policy,
		incomplete_period_threshold_days=norm_threshold,
		operation_values=normalized_operation_policy,
		late_values=norm_late,
		change_reason=reason,
		allow_historical=allow_historical,
		pre_insert_guard=_guard_billed,
	)
	_sync_service_type_current_policy_snapshot(doc.name)
	return new_rev


def _sync_service_type_current_policy_snapshot(service_type: str) -> None:
	"""Sync the current-date effective revision snapshot onto Service Type."""
	effective = find_effective_policy_revision(service_type, today())
	if not effective:
		return

	st_doc = frappe.get_doc("Service Type", service_type)
	st_doc.allow_discounts = cint(effective["allow_discounts"])
	st_doc.incomplete_period_policy = effective["incomplete_period_policy"]
	st_doc.incomplete_period_threshold_days = cint(effective["incomplete_period_threshold_days"])
	for field in SERVICE_OPERATION_POLICY_FIELDS:
		value = effective[field]
		if field == "allowed_reasons" and reason_rows(st_doc.get(field)) == value:
			continue
		if field in WEEKDAY_POLICY_FIELDS and weekday_names(st_doc.get(field)) == weekday_names(value):
			continue
		st_doc.set(field, value)
	for field in LATE_PAYMENT_POLICY_FIELDS:
		st_doc.set(field, effective.get(field))
	st_doc.flags._recording_policy_revision = _POLICY_SYNC
	st_doc.save(ignore_permissions=True)
