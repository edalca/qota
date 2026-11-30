# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Configurable service catalog with versioned billing-policy effective intervals."""

import datetime
import json
from datetime import date
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, getdate, now_datetime, today

from qota.common.money import get_currency_quantum, to_decimal
from qota.service_management.service_policy_weekdays import (
	WEEKDAY_POLICY_FIELDS,
	attach_policy_weekdays,
	sort_weekday_children,
	weekday_names,
	weekday_rows,
)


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

SUSPENSION_REASON_MAP = {
	"Arrears": ("allow_suspension_for_arrears", "allow_suspension_for_refinancing_arrears"),
	"Subscriber Request": ("allow_suspension_on_request",),
	"Infraction": ("allow_suspension_for_infraction",),
	"By Fine": ("allow_suspension_for_infraction",),
}

SERVICE_OPERATION_POLICY_FIELDS = (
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
)

LATE_PAYMENT_CALCULATION_METHODS = ("Daily Fixed Amount", "Daily Percentage")

LATE_PAYMENT_POLICY_FIELDS = (
	"enable_late_payment_charges",
	"late_payment_grace_days",
	"late_payment_max_days",
	"late_payment_calculation_method",
	"late_payment_charge_type",
)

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
			"allow_suspension_for_arrears": 0,
			"allow_suspension_for_refinancing_arrears": 0,
			"allow_suspension_on_request": 0,
			"allow_suspension_for_infraction": 0,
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
	on_req = cint(values.get("allow_suspension_on_request"))
	on_inf = cint(values.get("allow_suspension_for_infraction"))
	if not any((m_arr, r_arr, on_req, on_inf)):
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
		"allow_suspension_for_arrears": m_arr,
		"allow_suspension_for_refinancing_arrears": r_arr,
		"allow_suspension_on_request": on_req,
		"allow_suspension_for_infraction": on_inf,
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


def resolve_revision_plan(
	active_revisions: list[dict],
	new_from: datetime.date,
	*,
	allow_historical: bool = False,
) -> dict:
	"""Pure interval-resolution plan for adding an effective-dated policy revision.

	Ordinary revisions (allow_historical=False) must be strictly ascending relative to the
	latest confirmed revision (including future-scheduled revisions) and cannot reuse an
	existing Effective From date. Controlled historical corrections pass allow_historical=True.
	"""
	ordered = sorted(active_revisions, key=lambda r: (getdate(r["effective_from"]), cint(r["revision_number"])))
	if not allow_historical and ordered:
		for rev in ordered:
			if getdate(rev["effective_from"]) == new_from:
				frappe.throw(
					_("Ordinary policy revisions cannot replace an existing revision with Effective From {0}.").format(
						new_from
					)
				)
		latest = ordered[-1]
		latest_from = getdate(latest["effective_from"])
		if new_from <= latest_from:
			frappe.throw(
				_(
					"Ordinary policy revisions must start strictly after the latest confirmed revision ({0})."
				).format(latest_from)
			)

	for rev in ordered:
		rev_from = getdate(rev["effective_from"])
		rev_to = getdate(rev["effective_to"]) if rev.get("effective_to") else None
		if rev_from == new_from:
			return {
				"action": "supersede_same_start",
				"target": rev,
				"new_from": new_from,
				"new_to": rev_to,
			}
		if rev_from < new_from and (rev_to is None or new_from <= rev_to):
			return {
				"action": "split_interval",
				"target": rev,
				"target_new_to": add_days(new_from, -1),
				"new_from": new_from,
				"new_to": rev_to,
			}

	later = [rev for rev in ordered if getdate(rev["effective_from"]) > new_from]
	next_rev = later[0] if later else None
	return {
		"action": "insert_before_or_gap",
		"target": None,
		"new_from": new_from,
		"new_to": add_days(getdate(next_rev["effective_from"]), -1) if next_rev else None,
	}


class ServiceType(Document):
	"""Configurable service type catalog governing billing and operational policies."""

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
		reconnection_charge_on_arrears: DF.Check
		reconnection_charge_on_infraction: DF.Check
		reconnection_charge_on_request: DF.Check
		requires_connection_charge: DF.Check
		requires_technical_cut: DF.Check
		requires_technical_reconnection: DF.Check
		service_name: DF.Data
	# end: auto-generated types

	def validate(self):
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
			if field not in WEEKDAY_POLICY_FIELDS:
				self.set(field, val)
		sort_weekday_children(self)

		late_cfg = validate_late_payment_policy_values(
			{field: self.get(field) for field in LATE_PAYMENT_POLICY_FIELDS}
		)
		for field, val in late_cfg.items():
			self.set(field, val)

		if not cint(self.is_suspendable):
			self.reconnection_charge_on_arrears = 0
			self.reconnection_charge_on_infraction = 0
			self.reconnection_charge_on_request = 0
			return

		if not cint(self.allow_suspension_for_arrears) and not cint(self.allow_suspension_for_refinancing_arrears):
			self.reconnection_charge_on_arrears = 0
		if not cint(self.allow_suspension_for_infraction):
			self.reconnection_charge_on_infraction = 0
		if not cint(self.allow_suspension_on_request):
			self.reconnection_charge_on_request = 0

	def guard_existing_document(self):
		if self.is_new():
			return

		previous = frappe.get_doc("Service Type", self.name)
		if not self.flags.get("_recording_policy_revision"):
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
					prev_val = flt(prev_val)
					curr_val = flt(curr_val)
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
		if frappe.db.exists("Service Type Policy Revision", {"service_type": self.name}):
			return

		reason = (
			self.flags.get("_initial_policy_reason")
			or _("Initial service type policy")
		)
		rev = frappe.get_doc(
			{
				"doctype": "Service Type Policy Revision",
				"service_type": self.name,
				"revision_number": 1,
				"status": "Active",
				"effective_from": self.policy_effective_from,
				"effective_to": None,
				"allow_discounts": cint(self.allow_discounts),
				"incomplete_period_policy": self.incomplete_period_policy,
				"incomplete_period_threshold_days": cint(self.incomplete_period_threshold_days),
				**{
					field: weekday_rows(self.get(field)) if field in WEEKDAY_POLICY_FIELDS else self.get(field)
					for field in SERVICE_OPERATION_POLICY_FIELDS
				},
				**{field: self.get(field) for field in LATE_PAYMENT_POLICY_FIELDS},
				"recorded_by": frappe.session.user,
				"recorded_at": now_datetime(),
				"change_reason": reason,
			}
		)
		rev.flags._authorized_policy_revision = True
		rev.insert(ignore_permissions=True)

	def on_trash(self):
		for doctype in ("Service Category", "Contract Service", "Service Type Policy Revision"):
			if frappe.db.exists(doctype, {"service_type": self.name}):
				frappe.throw(
					_("Cannot delete Service Type {0} because linked {1} records exist.").format(
						self.service_name, _(doctype)
					)
				)

	def allows_modality(self, billing_basis: str) -> bool:
		return billing_basis in MODALITY_OPTIONS.get(self.allowed_billing_modalities, ())

	def allows_suspension_reason(self, reason: str) -> bool:
		if not cint(self.is_suspendable):
			return False
		fieldnames = SUSPENSION_REASON_MAP.get(reason, ())
		return any(cint(self.get(fn)) for fn in fieldnames)


class MissingPolicyRevision(frappe.ValidationError):
	pass


def get_effective_policy_revision(service_type: str, target_date: str | datetime.date) -> dict:
	"""Resolve a policy for use, reporting an explicit incident when its date is uncovered."""
	if not service_type or not target_date:
		frappe.throw(_("A service type and effective date are required to resolve a policy revision."))
	revision = _find_effective_policy_revision(service_type, target_date)
	if not revision:
		frappe.throw(
			_("No effective policy revision for Service Type {0} on {1}.").format(service_type, target_date),
			MissingPolicyRevision,
		)
	return revision


def _find_effective_policy_revision(service_type: str, target_date: str | datetime.date) -> dict | None:
	d = getdate(target_date)
	rows = frappe.db.sql(
		"""
		SELECT
			name, service_type, revision_number, status,
			effective_from, effective_to,
			allow_discounts, incomplete_period_policy, incomplete_period_threshold_days,
			is_suspendable, allow_suspension_for_arrears, allow_suspension_for_refinancing_arrears,
			allow_suspension_on_request, allow_suspension_for_infraction,
			requires_technical_cut, requires_technical_reconnection,
			min_overdue_monthly_count, min_overdue_monthly_amount,
			min_overdue_refinancing_count, min_overdue_refinancing_amount,
			grace_period_days, min_suspension_notice_days,
			enable_late_payment_charges, late_payment_grace_days, late_payment_max_days,
			late_payment_calculation_method, late_payment_charge_type,
			supersedes_revision, superseded_by, recorded_by, recorded_at, change_reason
		FROM `tabService Type Policy Revision`
		WHERE service_type = %s
		  AND status = 'Active'
		  AND effective_from <= %s
		  AND (effective_to IS NULL OR effective_to >= %s)
		ORDER BY effective_from DESC, revision_number DESC
		""",
		(service_type, d, d),
		as_dict=True,
	)
	if len(rows) > 1:
		frappe.throw(
			_("Ambiguous overlapping policy revisions found for Service Type {0} on {1}.").format(
				service_type, d
			)
		)
	attach_policy_weekdays(rows)
	return rows[0] if rows else None


@frappe.whitelist(methods=["GET"])
def get_policy_revisions(service_type: str) -> list[dict]:
	"""Return all recorded policy revisions for a Service Type after checking read permission."""
	doc = frappe.get_doc("Service Type", service_type)
	doc.check_permission("read")
	frappe.has_permission("Service Type Policy Revision", "read", throw=True)
	revisions = frappe.get_all(
		"Service Type Policy Revision",
		filters={"service_type": doc.name},
		fields=[
			"name",
			"revision_number",
			"status",
			"effective_from",
			"effective_to",
			"allow_discounts",
			"incomplete_period_policy",
			"incomplete_period_threshold_days",
			*(field for field in SERVICE_OPERATION_POLICY_FIELDS if field not in WEEKDAY_POLICY_FIELDS),
			*LATE_PAYMENT_POLICY_FIELDS,
			"supersedes_revision",
			"superseded_by",
			"recorded_by",
			"recorded_at",
			"change_reason",
		],
		order_by="revision_number desc",
	)
	attach_policy_weekdays(revisions)
	return revisions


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
	for field in WEEKDAY_POLICY_FIELDS:
		if isinstance(operation_policies.get(field), str):
			try:
				operation_policies[field] = json.loads(operation_policies[field])
			except json.JSONDecodeError:
				frappe.throw(_("Select weekdays from the weekday catalog."))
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
	# Acquire lock on parent Service Type and existing revisions in canonical order
	locked_st = frappe.db.sql(
		"SELECT name FROM `tabService Type` WHERE name = %s FOR UPDATE",
		(doc.name,),
	)
	if not locked_st:
		frappe.throw(_("Service Type {0} not found.").format(doc.name))

	doc = frappe.get_doc("Service Type", doc.name, for_update=True)
	merged_operation_policy = {
		field: (
			operation_policies[field]
			if operation_policies and field in operation_policies and operation_policies[field] is not None
			else doc.get(field)
		)
		for field in SERVICE_OPERATION_POLICY_FIELDS
	}
	normalized_operation_policy = validate_service_operation_policy_values(merged_operation_policy)
	merged_late = {
		field: (
			operation_policies[field]
			if operation_policies and field in operation_policies and operation_policies[field] is not None
			else doc.get(field)
		)
		for field in LATE_PAYMENT_POLICY_FIELDS
	}
	norm_late = validate_late_payment_policy_values(merged_late)

	all_revisions = frappe.db.sql(
		"""
		SELECT
			name, revision_number, status, effective_from, effective_to,
			allow_discounts, incomplete_period_policy, incomplete_period_threshold_days,
			is_suspendable, allow_suspension_for_arrears, allow_suspension_for_refinancing_arrears,
			allow_suspension_on_request, allow_suspension_for_infraction,
			requires_technical_cut, requires_technical_reconnection,
			min_overdue_monthly_count, min_overdue_monthly_amount,
			min_overdue_refinancing_count, min_overdue_refinancing_amount,
			grace_period_days, min_suspension_notice_days,
			enable_late_payment_charges, late_payment_grace_days, late_payment_max_days,
			late_payment_calculation_method, late_payment_charge_type
		FROM `tabService Type Policy Revision`
		WHERE service_type = %s
		ORDER BY revision_number ASC
		FOR UPDATE
		""",
		(doc.name,),
		as_dict=True,
	)

	active_revisions = [r for r in all_revisions if r.status == "Active"]
	plan = resolve_revision_plan(active_revisions, new_from, allow_historical=allow_historical)
	if not allow_historical:
		_assert_no_billed_periods_on_or_after(doc.name, new_from)

	if plan["action"] == "supersede_same_start":
		target = plan["target"]
		attach_policy_weekdays([target])
		same_billing = (
			cint(target.allow_discounts) == norm_discounts
			and target.incomplete_period_policy == norm_policy
			and cint(target.incomplete_period_threshold_days) == norm_threshold
		)
		same_operation_policy = all(
			(
				weekday_names(target[field]) == weekday_names(value)
				if field in WEEKDAY_POLICY_FIELDS
				else flt(target.get(field)) == flt(value)
			)
			for field, value in normalized_operation_policy.items()
		)
		same_late = all(
			(
				cint(target.get(field)) == cint(value)
				if field in ("enable_late_payment_charges", "late_payment_grace_days", "late_payment_max_days")
				else (target.get(field) or "") == (value or "")
			)
			for field, value in norm_late.items()
		)
		if same_billing and same_operation_policy and same_late:
			frappe.throw(
				_("Policy revision {0} already has identical policy values for effective date {1}.").format(
					target.name, new_from
				)
			)

	next_num = max((cint(r.revision_number) for r in all_revisions), default=0) + 1
	new_rev = frappe.get_doc(
		{
			"doctype": "Service Type Policy Revision",
			"service_type": doc.name,
			"revision_number": next_num,
			"status": "Active",
			"effective_from": new_from,
			"effective_to": plan["new_to"],
			"allow_discounts": norm_discounts,
			"incomplete_period_policy": norm_policy,
			"incomplete_period_threshold_days": norm_threshold,
			**normalized_operation_policy,
			**norm_late,
			"supersedes_revision": plan["target"]["name"]
			if plan["action"] == "supersede_same_start"
			else None,
			"recorded_by": frappe.session.user,
			"recorded_at": now_datetime(),
			"change_reason": reason,
		}
	)
	new_rev.flags._authorized_policy_revision = True
	new_rev.insert(ignore_permissions=True)

	if plan["action"] == "supersede_same_start":
		target_doc = frappe.get_doc("Service Type Policy Revision", plan["target"]["name"])
		target_doc.status = "Superseded"
		target_doc.superseded_by = new_rev.name
		target_doc.flags._authorized_policy_revision = True
		target_doc.save(ignore_permissions=True)
	elif plan["action"] == "split_interval":
		target_doc = frappe.get_doc("Service Type Policy Revision", plan["target"]["name"])
		target_doc.effective_to = plan["target_new_to"]
		target_doc.flags._authorized_policy_revision = True
		target_doc.save(ignore_permissions=True)

	_assert_no_active_overlaps(doc.name)
	_sync_service_type_current_policy_snapshot(doc.name)

	return new_rev.as_dict()


def _assert_no_active_overlaps(service_type: str) -> None:
	active = frappe.get_all(
		"Service Type Policy Revision",
		filters={"service_type": service_type, "status": "Active"},
		fields=["name", "effective_from", "effective_to"],
		order_by="effective_from asc, revision_number asc",
	)
	for i in range(len(active) - 1):
		curr_to = getdate(active[i].effective_to) if active[i].effective_to else None
		next_from = getdate(active[i + 1].effective_from)
		if curr_to is None or curr_to >= next_from:
			frappe.throw(
				_("Overlapping policy revision intervals detected between {0} and {1}.").format(
					active[i].name, active[i + 1].name
				)
			)


def _sync_service_type_current_policy_snapshot(service_type: str) -> None:
	"""Sync the current-date effective revision snapshot onto Service Type and legacy categories."""
	effective = _find_effective_policy_revision(service_type, today())
	if not effective:
		return

	st_doc = frappe.get_doc("Service Type", service_type)
	st_doc.allow_discounts = cint(effective["allow_discounts"])
	st_doc.incomplete_period_policy = effective["incomplete_period_policy"]
	st_doc.incomplete_period_threshold_days = cint(effective["incomplete_period_threshold_days"])
	for field in SERVICE_OPERATION_POLICY_FIELDS:
		value = effective[field]
		if field in WEEKDAY_POLICY_FIELDS and weekday_names(st_doc.get(field)) == weekday_names(value):
			continue
		st_doc.set(field, value)
	for field in LATE_PAYMENT_POLICY_FIELDS:
		st_doc.set(field, effective.get(field))
	st_doc.flags._recording_policy_revision = True
	st_doc.save(ignore_permissions=True)

	# Keep the deprecated hidden mirror in Service Category aligned with the current policy.
	frappe.db.sql(
		"""
		UPDATE `tabService Category`
		SET allow_discounts = %s
		WHERE service_type = %s
		""",
		(cint(effective["allow_discounts"]), service_type),
	)
