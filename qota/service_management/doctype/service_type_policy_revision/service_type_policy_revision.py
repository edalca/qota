# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Immutable billing-policy revision snapshots owned by Service Type Policy Revision."""

from __future__ import annotations

import datetime

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, getdate, now_datetime

from qota.common.transactions import DocumentWithProtectedChildren, validate_child_row_provenance
from qota.service_management.service_policy_weekdays import (
	WEEKDAY_POLICY_FIELDS,
	attach_policy_weekdays,
	sort_weekday_children,
	weekday_names,
	weekday_rows,
)

# Private in-memory authorization set bound by Python object identity (never doc.flags).
_AUTHORIZED_REVISION_DOC_IDS: set[int] = set()

SERVICE_OPERATION_POLICY_FIELDS = (
	"allowed_reasons",
	"is_suspendable",
	"allow_suspension_for_arrears",
	"allow_suspension_for_refinancing_arrears",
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

LATE_PAYMENT_POLICY_FIELDS = (
	"enable_late_payment_charges",
	"late_payment_grace_days",
	"late_payment_max_days",
	"late_payment_calculation_method",
	"late_payment_charge_type",
)

_IMMUTABLE_CORE_FIELDS = (
	"service_type",
	"revision_number",
	"effective_from",
	"allow_discounts",
	"incomplete_period_policy",
	"incomplete_period_threshold_days",
	*SERVICE_OPERATION_POLICY_FIELDS,
	*LATE_PAYMENT_POLICY_FIELDS,
	"supersedes_revision",
	"recorded_by",
	"recorded_at",
	"change_reason",
)


class MissingPolicyRevision(frappe.ValidationError):
	pass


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


def reason_rows(rows):
	"""Copy only link identities, never reuse another parent's child names."""
	result = []
	seen = set()
	for row in rows or ():
		name = row.get("administrative_reason") if hasattr(row, "get") else row
		link = {"administrative_reason": name}
		if not isinstance(name, str) or not name.strip() or name.strip().casefold() in seen:
			frappe.throw(_("Select distinct administrative reasons."))
		seen.add(name.strip().casefold())
		result.append(link)
	return result


def _attach_policy_tables(rows):
	attach_policy_weekdays(rows)
	if not rows:
		return
	index = {r.name: r for r in rows}
	for row in rows:
		row.allowed_reasons = []
	for child in frappe.get_all(
		"Service Policy Reason",
		filters={"parenttype": "Service Type Policy Revision", "parentfield": "allowed_reasons",
			"parent": ["in", list(index)]},
		fields=["parent", "administrative_reason"], order_by="idx",
	):
		index[child.parent].allowed_reasons.append({"administrative_reason": child.administrative_reason})


def find_effective_policy_revision(service_type: str, target_date: str | datetime.date) -> dict | None:
	d = getdate(target_date)
	rows = frappe.db.sql(
		"""
		SELECT
			name, service_type, revision_number, status,
			effective_from, effective_to,
			allow_discounts, incomplete_period_policy, incomplete_period_threshold_days,
			is_suspendable, allow_suspension_for_arrears, allow_suspension_for_refinancing_arrears,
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
	_attach_policy_tables(rows)
	return rows[0] if rows else None


def get_effective_policy_revision(service_type: str, target_date: str | datetime.date) -> dict:
	"""Resolve a policy for use, reporting an explicit incident when its date is uncovered."""
	if not service_type or not target_date:
		frappe.throw(_("A service type and effective date are required to resolve a policy revision."))
	revision = find_effective_policy_revision(service_type, target_date)
	if not revision:
		frappe.throw(
			_("No effective policy revision for Service Type {0} on {1}.").format(service_type, target_date),
			MissingPolicyRevision,
		)
	return revision


def load_late_payment_policy_revisions(service_types) -> dict:
	"""Load just the effective-date and surcharge fields for the requested service types."""
	if not service_types:
		return {}
	revisions = frappe.get_all(
		"Service Type Policy Revision",
		filters={"service_type": ["in", sorted(service_types)], "status": "Active"},
		fields=["service_type", "effective_from", "effective_to", *LATE_PAYMENT_POLICY_FIELDS],
	)
	grouped = {}
	for row in revisions:
		grouped.setdefault(row.service_type, []).append(row)
	return grouped


def select_late_payment_policy(revisions, service_type, due_date, bill_end_date):
	for dt in dict.fromkeys((due_date, bill_end_date)):
		if not dt:
			continue
		matches = [
			row for row in revisions.get(service_type, ())
			if row.effective_from <= dt and (not row.effective_to or dt <= row.effective_to)
		]
		if len(matches) > 1:
			frappe.throw(
				_("Ambiguous overlapping policy revisions found for Service Type {0} on {1}.").format(
					service_type, dt
				)
			)
		if matches:
			return matches[0]
	return None


def list_policy_revisions(service_type: str) -> list[dict]:
	"""Return all recorded policy revisions for a Service Type."""
	revisions = frappe.get_all(
		"Service Type Policy Revision",
		filters={"service_type": service_type},
		fields=[
			"name",
			"revision_number",
			"status",
			"effective_from",
			"effective_to",
			"allow_discounts",
			"incomplete_period_policy",
			"incomplete_period_threshold_days",
			*(field for field in SERVICE_OPERATION_POLICY_FIELDS if field not in (*WEEKDAY_POLICY_FIELDS, "allowed_reasons")),
			*LATE_PAYMENT_POLICY_FIELDS,
			"supersedes_revision",
			"superseded_by",
			"recorded_by",
			"recorded_at",
			"change_reason",
		],
		order_by="revision_number desc",
	)
	_attach_policy_tables(revisions)
	return revisions


def assert_no_active_overlaps(service_type: str) -> None:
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


def _insert_authorized_revision(doc: Document) -> Document:
	doc_id = id(doc)
	_AUTHORIZED_REVISION_DOC_IDS.add(doc_id)
	try:
		doc.insert(ignore_permissions=True)
	finally:
		_AUTHORIZED_REVISION_DOC_IDS.discard(doc_id)
	return doc


def _save_authorized_revision(doc: Document) -> Document:
	doc_id = id(doc)
	_AUTHORIZED_REVISION_DOC_IDS.add(doc_id)
	try:
		doc.save(ignore_permissions=True)
	finally:
		_AUTHORIZED_REVISION_DOC_IDS.discard(doc_id)
	return doc


def create_initial_revision(
	*,
	service_type: str,
	effective_from: str | datetime.date,
	allow_discounts: int,
	incomplete_period_policy: str,
	incomplete_period_threshold_days: int,
	operation_values: dict,
	late_values: dict,
	change_reason: str,
) -> Document | None:
	"""Create Revision 1 for a newly inserted Service Type if none exists."""
	if frappe.db.exists("Service Type Policy Revision", {"service_type": service_type}):
		return None

	rev = frappe.get_doc(
		{
			"doctype": "Service Type Policy Revision",
			"service_type": service_type,
			"revision_number": 1,
			"status": "Active",
			"effective_from": effective_from,
			"effective_to": None,
			"allow_discounts": cint(allow_discounts),
			"incomplete_period_policy": incomplete_period_policy,
			"incomplete_period_threshold_days": cint(incomplete_period_threshold_days),
			**{
				field: weekday_rows(operation_values.get(field, []))
				if field in WEEKDAY_POLICY_FIELDS
				else reason_rows(operation_values.get(field)) if field == "allowed_reasons"
				else operation_values.get(field)
				for field in SERVICE_OPERATION_POLICY_FIELDS
			},
			**{field: late_values.get(field) for field in LATE_PAYMENT_POLICY_FIELDS},
			"recorded_by": frappe.session.user,
			"recorded_at": now_datetime(),
			"change_reason": change_reason or _("Initial service type policy"),
		}
	)
	return _insert_authorized_revision(rev)


def publish_policy_revision(
	*,
	service_type: str,
	effective_from: datetime.date,
	allow_discounts: int,
	incomplete_period_policy: str,
	incomplete_period_threshold_days: int,
	operation_values: dict,
	late_values: dict,
	change_reason: str,
	allow_historical: bool = False,
	pre_insert_guard=None,
) -> dict:
	"""Lock existing revisions for `service_type`, resolve intervals, supersede/split, and verify no overlaps."""
	all_revisions = frappe.db.sql(
		"""
		SELECT
			name, revision_number, status, effective_from, effective_to,
			allow_discounts, incomplete_period_policy, incomplete_period_threshold_days,
			is_suspendable, allow_suspension_for_arrears, allow_suspension_for_refinancing_arrears,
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
		(service_type,),
		as_dict=True,
	)

	active_revisions = [r for r in all_revisions if r.status == "Active"]
	plan = resolve_revision_plan(active_revisions, effective_from, allow_historical=allow_historical)
	if pre_insert_guard is not None:
		pre_insert_guard(plan)

	if plan["action"] == "supersede_same_start":
		target = plan["target"]
		_attach_policy_tables([target])
		same_billing = (
			cint(target.allow_discounts) == allow_discounts
			and target.incomplete_period_policy == incomplete_period_policy
			and cint(target.incomplete_period_threshold_days) == incomplete_period_threshold_days
		)
		same_operation_policy = all(
			(
				weekday_names(target[field]) == weekday_names(value)
				if field in WEEKDAY_POLICY_FIELDS
				else target[field] == value if field == "allowed_reasons"
				else flt(target.get(field)) == flt(value)
			)
			for field, value in operation_values.items()
		)
		same_late = all(
			(
				cint(target.get(field)) == cint(value)
				if field in ("enable_late_payment_charges", "late_payment_grace_days", "late_payment_max_days")
				else (target.get(field) or "") == (value or "")
			)
			for field, value in late_values.items()
		)
		if same_billing and same_operation_policy and same_late:
			frappe.throw(
				_("Policy revision {0} already has identical policy values for effective date {1}.").format(
					target.name, effective_from
				)
			)

	next_num = max((cint(r.revision_number) for r in all_revisions), default=0) + 1
	new_rev = frappe.get_doc(
		{
			"doctype": "Service Type Policy Revision",
			"service_type": service_type,
			"revision_number": next_num,
			"status": "Active",
			"effective_from": effective_from,
			"effective_to": plan["new_to"],
			"allow_discounts": allow_discounts,
			"incomplete_period_policy": incomplete_period_policy,
			"incomplete_period_threshold_days": incomplete_period_threshold_days,
			**operation_values,
			**late_values,
			"supersedes_revision": plan["target"]["name"]
			if plan["action"] == "supersede_same_start"
			else None,
			"recorded_by": frappe.session.user,
			"recorded_at": now_datetime(),
			"change_reason": change_reason,
		}
	)
	_insert_authorized_revision(new_rev)

	if plan["action"] == "supersede_same_start":
		target_doc = frappe.get_doc("Service Type Policy Revision", plan["target"]["name"])
		target_doc.status = "Superseded"
		target_doc.superseded_by = new_rev.name
		_save_authorized_revision(target_doc)
	elif plan["action"] == "split_interval":
		target_doc = frappe.get_doc("Service Type Policy Revision", plan["target"]["name"])
		target_doc.effective_to = plan["target_new_to"]
		_save_authorized_revision(target_doc)

	assert_no_active_overlaps(service_type)
	return new_rev.as_dict()


class ServiceTypePolicyRevision(DocumentWithProtectedChildren):
	"""Stores an immutable policy snapshot and effective date interval for a Service Type."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.service_management.doctype.service_policy_weekday.service_policy_weekday import ServicePolicyWeekday

		allow_discounts: DF.Check
		allow_suspension_for_arrears: DF.Check
		allow_suspension_for_refinancing_arrears: DF.Check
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
		validate_child_row_provenance(self, "allowed_reasons", "Service Policy Reason", frozen=not self.is_new())
		# Validate child-table anti-transplant on every save first.
		validate_child_row_provenance(self, 'allowed_suspension_weekdays', 'Service Policy Weekday', frozen=not self.is_new())
		validate_child_row_provenance(self, 'allowed_reconnection_weekdays', 'Service Policy Weekday', frozen=not self.is_new())
		for wf in WEEKDAY_POLICY_FIELDS:
			validate_child_row_provenance(self, wf, "Service Policy Weekday", frozen=False)

		if not self.is_new():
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
				elif field == "allowed_reasons":
					prev_val = reason_rows(prev_val)
					curr_val = reason_rows(curr_val)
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

			for wf in WEEKDAY_POLICY_FIELDS:
				validate_child_row_provenance(self, wf, "Service Policy Weekday", frozen=True)

		if id(self) not in _AUTHORIZED_REVISION_DOC_IDS:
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

	def on_trash(self):
		frappe.throw(
			_("Service Type policy revisions are immutable financial records and cannot be deleted.")
		)

	def before_rename(self, olddn, newdn, merge=False):
		frappe.throw(
			_("Service Type policy revisions are immutable financial records and cannot be renamed.")
		)


def get_verified_segment_policy_revision(
	policy_revision_name: str,
	*,
	service_type: str,
	allow_discounts: int,
):
	"""Owner verification that a stored Service Type Policy Revision matches a billed segment."""
	policy = frappe.get_doc("Service Type Policy Revision", policy_revision_name)
	if policy.service_type != service_type or cint(policy.allow_discounts) != cint(allow_discounts):
		return None
	return policy
