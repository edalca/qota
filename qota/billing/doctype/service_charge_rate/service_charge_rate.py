# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Historical rate master for non-recurring charges (Connection, Reconnection, Fine, Surcharge)."""

from datetime import date
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, formatdate, getdate

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.service_management.doctype.contract_service.contract_service import category_on_date
from qota.service_management.doctype.service_category.service_category import require_category_member
from qota.common.transactions import block_document_rename, block_finalized_document_trash


RATE_SCOPES = ("General", "Service Type", "Service Category")
RECONNECTION_REASONS = ("Arrears", "Administrative")
CALCULATION_MODES = ("Fixed Amount", "Daily Fixed Amount", "Daily Percentage")
DAILY_CALCULATION_MODES = ("Daily Fixed Amount", "Daily Percentage")
MODIFICATION_SETTING_BY_CATEGORY = {
	"Connection": "allow_connection_charge_modification",
	"Reconnection": "allow_reconnection_charge_modification",
	"Fine": "allow_fine_modification",
	"Surcharge": "allow_surcharge_modification",
}


class MissingServiceChargeRate(frappe.ValidationError):
	"""Raised when a required Service Charge Rate is missing for the requested scope and date."""


class ServiceChargeRate(Document):
	"""Submittable effective-dated rate for a Service Charge Type."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		amount: DF.Currency
		charge_category: DF.Literal["", "Connection", "Reconnection", "Fine", "Surcharge"]
		charge_type: DF.Link
		effective_from: DF.Date
		effective_to: DF.Date | None
		notes: DF.SmallText | None
		scope: DF.Literal["General", "Service Type", "Service Category"]
		service_category: DF.Link | None
		service_type: DF.Link | None
		status: DF.Literal["Draft", "Active", "Superseded", "Cancelled"]
		suspension_reason: DF.Literal["", "Arrears", "Administrative"]
	# end: auto-generated types

	def validate(self) -> None:
		self._validate_charge_type_and_reason()
		self._validate_scope_fields()
		self._validate_dates_and_amount()
		if not self.is_new() and self.docstatus == 1:
			return
		self._validate_history_under_lock(for_submit=False)

	def before_update_after_submit(self) -> None:
		if self.charge_category == "Reconnection":
			frappe.throw(_("Submit a new rate to change reconnection terms."))

	def on_submit(self) -> None:
		previous = self._validate_history_under_lock(for_submit=True)
		if previous and not previous.effective_to:
			prev_end = add_days(getdate(self.effective_from), -1)
			frappe.db.set_value(
				"Service Charge Rate",
				previous.name,
				{"effective_to": prev_end, "status": "Superseded"},
				update_modified=False,
			)
		self.db_set("status", "Active")

	def before_cancel(self) -> None:
		self._lock_scope_history(exclude_name=self.name)
		self._validate_cancellation_allowed()

	def on_cancel(self) -> None:
		previous = self._lock_scope_history(exclude_name=self.name)
		if previous and previous[-1].effective_to == add_days(getdate(self.effective_from), -1):
			frappe.db.set_value(
				"Service Charge Rate",
				previous[-1].name,
				{"effective_to": None, "status": "Active"},
				update_modified=False,
			)
		self.db_set("status", "Cancelled")

	def _validate_charge_type_and_reason(self) -> None:
		if not self.charge_type:
			frappe.throw(_("Service Charge Type is required."))
		ct = frappe.db.get_value(
			"Service Charge Type",
			self.charge_type,
			["charge_category", "surcharge_mode", "is_active"],
			as_dict=True,
		)
		if not ct:
			frappe.throw(_("Service Charge Type {0} does not exist.").format(self.charge_type))
		if not cint(ct.is_active):
			frappe.throw(_("Service Charge Type '{0}' is inactive.").format(self.charge_type))
		self.charge_category = ct.charge_category

		if not self.calculation_mode:
			self.calculation_mode = "Fixed Amount"
		if self.calculation_mode not in CALCULATION_MODES:
			frappe.throw(
				_("Calculation Mode must be one of: {0}.").format(", ".join(CALCULATION_MODES))
			)

		is_auto_late = ct.charge_category == "Surcharge" and ct.surcharge_mode == "Automatic Late Payment"
		if is_auto_late:
			if self.calculation_mode not in DAILY_CALCULATION_MODES:
				frappe.throw(
					_(
						"Automatic Late Payment surcharge rates must use Calculation Mode 'Daily Fixed Amount' or 'Daily Percentage'."
					)
				)
		elif self.calculation_mode != "Fixed Amount":
			frappe.throw(
				_("Only Automatic Late Payment surcharge types may use Calculation Mode '{0}'.").format(
					_(self.calculation_mode)
				)
			)

		if self.charge_category == "Reconnection":
			if self.scope == "General" or not self.service_type:
				frappe.throw(_("Select a service type for the reconnection rate."))
			if (self.suspension_reason == "Administrative") != bool(self.administrative_reason):
				frappe.throw(_("An administrative reason is required only for administrative suspensions."))
			if self.suspension_reason not in RECONNECTION_REASONS:
				frappe.throw(
					_("Suspension Reason is required for Reconnection rates ({0}).").format(
						", ".join(RECONNECTION_REASONS)
					)
				)
		elif self.suspension_reason or self.administrative_reason:
			frappe.throw(
				_("Suspension Reason is only permitted for Reconnection charge rates, not '{0}'.").format(
					_(self.charge_category)
				)
			)

	def _validate_scope_fields(self) -> None:
		if self.scope not in RATE_SCOPES:
			frappe.throw(_("Scope must be one of: {0}.").format(", ".join(RATE_SCOPES)))
		if self.scope == "General":
			self.service_type = None
			self.service_category = None
		elif self.scope == "Service Type":
			if not self.service_type:
				frappe.throw(_("Service Type is required when Scope is Service Type."))
			self.service_category = None
		else:
			if not self.service_category:
				frappe.throw(_("Service Category is required when Scope is Service Category."))
			previous = self.get_doc_before_save()
			if self.docstatus == 0 or not previous or previous.docstatus == 0:
				require_category_member(self.service_category, self.service_type)

	def _validate_dates_and_amount(self) -> None:
		if not self.effective_from:
			frappe.throw(_("Effective From is required."))
		if self.effective_to and getdate(self.effective_to) < getdate(self.effective_from):
			frappe.throw(_("Effective To cannot precede Effective From."))

		quantum, _prec = get_currency_quantum()
		if self.charge_category == "Reconnection" and self.amount in (None, ""):
			frappe.throw(_("A valid non-negative rate amount is required."))
		raw_amount = Decimal(str(self.amount if self.amount is not None else 0))
		if not raw_amount.is_finite() or raw_amount < 0:
			frappe.throw(_("Service Charge Rate amount cannot be negative."))
		if self.calculation_mode == "Daily Percentage":
			if raw_amount > Decimal("100"):
				frappe.throw(_("Daily Percentage rate cannot exceed 100%."))
			self.amount = float(to_decimal(raw_amount, Decimal("0.0001")))
		else:
			self.amount = float(to_decimal(raw_amount, quantum))

	def _lock_scope_history(self, exclude_name: str | None = None) -> list[dict]:
		frappe.db.sql(
			"SELECT name FROM `tabService Charge Type` WHERE name = %s FOR UPDATE",
			(self.charge_type,),
		)
		calc_mode = self.calculation_mode or "Fixed Amount"
		return frappe.db.sql(
			"""
			SELECT name, effective_from, effective_to, status
			FROM `tabService Charge Rate`
			WHERE docstatus = 1
			  AND charge_type = %s
			  AND COALESCE(calculation_mode, 'Fixed Amount') = %s
			  AND scope = %s
			  AND COALESCE(service_type, '') = %s
			  AND COALESCE(service_category, '') = %s
			  AND COALESCE(suspension_reason, '') = %s
			  AND COALESCE(administrative_reason, '') = %s
			  AND name != %s
			ORDER BY effective_from ASC, name ASC
			FOR UPDATE
			""",
			(
				self.charge_type,
				calc_mode,
				self.scope,
				self.service_type or "",
				self.service_category or "",
				self.suspension_reason or "",
				self.administrative_reason or "",
				exclude_name or "",
			),
			as_dict=True,
		)

	def _validate_history_under_lock(self, *, for_submit: bool) -> dict | None:
		existing = self._lock_scope_history(exclude_name=self.name or "")
		if for_submit and self.charge_category == "Reconnection":
			# A new scope or revision cannot displace a formalized valuation.
			used = frappe.db.sql(
				"""
				SELECT c.name, c.contract_service, c.reconnection_order_date, r.scope FROM `tabService Status Cycle` c
				JOIN `tabService Charge Rate` r ON r.name = c.reconnection_charge_rate
				WHERE c.reconnection_order_date >= %s AND r.service_type = %s
				  AND r.suspension_reason = %s AND COALESCE(r.administrative_reason, '') = %s
				  AND (r.scope = %s AND COALESCE(r.service_category, '') = %s
				       OR (%s = 'Service Category' AND r.scope = 'Service Type'))
				FOR UPDATE
				""", (self.effective_from, self.service_type, self.suspension_reason,
					self.administrative_reason or "", self.scope, self.service_category or "",
					self.scope),
			)
			for cycle, service, request_date, scope in used:
				if scope == self.scope or category_on_date(service, request_date) == self.service_category:
					frappe.throw(_("This rate would change the valuation of reconnection {0}.").format(cycle))
		if not existing:
			return None

		new_start = getdate(self.effective_from)
		latest = existing[-1]
		latest_start = getdate(latest.effective_from)
		if new_start <= latest_start:
			frappe.throw(
				_(
					"Effective From ({0}) must be strictly later than the latest submitted rate ({1}: {2}) for this scope."
				).format(formatdate(new_start), latest.name, formatdate(latest_start))
			)

		if latest.effective_to and getdate(latest.effective_to) >= new_start:
			frappe.throw(
				_("Effective From ({0}) overlaps with rate {1} ending on {2}.").format(
					formatdate(new_start), latest.name, formatdate(latest.effective_to)
				)
			)
		return latest if for_submit else None

	def _validate_cancellation_allowed(self) -> None:
		calc_mode = self.calculation_mode or "Fixed Amount"
		later = frappe.db.sql(
			"""
			SELECT name FROM `tabService Charge Rate`
			WHERE docstatus = 1
			  AND charge_type = %s
			  AND COALESCE(calculation_mode, 'Fixed Amount') = %s
			  AND scope = %s
			  AND COALESCE(service_type, '') = %s
			  AND COALESCE(service_category, '') = %s
			  AND COALESCE(suspension_reason, '') = %s
			  AND COALESCE(administrative_reason, '') = %s
			  AND effective_from > %s
			  AND name != %s
			LIMIT 1
			FOR UPDATE
			""",
			(
				self.charge_type,
				calc_mode,
				self.scope,
				self.service_type or "",
				self.service_category or "",
				self.suspension_reason or "",
				self.administrative_reason or "",
				self.effective_from,
				self.name,
			),
		)
		if later:
			frappe.throw(
				_("Cannot cancel Service Charge Rate {0} because a later rate ({1}) exists.").format(
					self.name, later[0][0]
				)
			)

		for doctype, fieldname in (
			("Connection Bill", "service_charge_rate"),
			("Service Charge", "service_charge_rate"),
			("Service Status Cycle", "reconnection_charge_rate"),
		):
			if frappe.db.get_value(doctype, {fieldname: self.name, "docstatus": ["!=", 2]}, "name", for_update=True):
				frappe.throw(
					_("Cannot cancel Service Charge Rate {0} because submitted {1} documents reference it.").format(
						self.name, _(doctype)
					)
				)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)


def get_daily_surcharge_rates(charge_types) -> tuple[dict, dict]:
	"""Load submitted daily rates and their charge type metadata by type."""
	if not charge_types:
		return {}, {}
	types = frappe.get_all(
		"Service Charge Type", filters={"name": ["in", sorted(charge_types)]},
		fields=["name", "charge_name", "charge_category", "surcharge_mode", "is_active"],
	)
	rates = frappe.get_all(
		"Service Charge Rate",
		filters={"charge_type": ["in", sorted(charge_types)], "docstatus": 1,
				 "calculation_mode": ["in", ["Daily Fixed Amount", "Daily Percentage"]]},
		fields=["name", "charge_type", "charge_category", "calculation_mode", "scope", "service_type",
				"service_category", "suspension_reason", "effective_from", "effective_to", "amount"],
		order_by="effective_from desc, name desc",
	)
	grouped = {}
	for rate in rates:
		grouped.setdefault((rate.charge_type, rate.calculation_mode), []).append(rate)
	return {row.name: row for row in types}, grouped


def get_daily_surcharge_rate_candidates(rates, service_type, service_category):
	"""Select the possible dated daily rate tiers for a service."""
	return [
		rate for rate in rates
		if (not rate.suspension_reason and (
			rate.scope == "General"
			or (rate.service_type == service_type and (
				rate.scope == "Service Type" or rate.service_category == service_category
			))
		))
	]


def resolve_service_charge_rate(
	charge_type: str,
	target_date: str | date,
	*,
	service_type: str | None = None,
	service_category: str | None = None,
	suspension_reason: str | None = None,
	administrative_reason: str | None = None,
	lock: bool = False,
	calculation_mode: str | None = None,
	rate_catalog: tuple[dict, dict] | None = None,
) -> dict:
	"""
	Resolve the effective submitted Service Charge Rate using hierarchy:
	Service Category > Service Type > General.
	Raises MissingServiceChargeRate if no valid rate covers `target_date`.
	"""
	ct = rate_catalog[0].get(charge_type) if rate_catalog is not None else frappe.db.get_value(
		"Service Charge Type",
		charge_type,
		["name", "charge_name", "charge_category", "surcharge_mode", "is_active"],
		as_dict=True,
	)
	if not ct:
		frappe.throw(_("Service Charge Type {0} does not exist.").format(charge_type))
	if not cint(ct.is_active):
		frappe.throw(_("Service Charge Type '{0}' is inactive.").format(ct.charge_name))

	if ct.charge_category == "Reconnection":
		if suspension_reason not in RECONNECTION_REASONS:
			frappe.throw(
				_("Valid Suspension Reason is required to resolve a Reconnection charge rate.")
			)
		if not service_type or (suspension_reason == "Administrative") != bool(administrative_reason):
			frappe.throw(_("Select the service type and the original suspension reason."))
		if lock:
			frappe.db.sql("SELECT name FROM `tabService Charge Type` WHERE name=%s LOCK IN SHARE MODE", (charge_type,))
		effective_reason = suspension_reason
	else:
		effective_reason = ""

	if service_category and not service_type:
		members = frappe.get_all(
			"Service Category Member", filters={"parent": service_category, "parenttype": "Service Category"},
			pluck="service_type", limit_page_length=2,
		)
		if len(members) != 1:
			frappe.throw(_("Service Type is required to resolve charges for category {0}.").format(service_category))
		service_type = members[0]

	dt = getdate(target_date)
	candidate_tiers = []
	if service_category and service_type:
		candidate_tiers.append(("Service Category", service_type, service_category))
	if service_type:
		candidate_tiers.append(("Service Type", service_type, ""))
	if not effective_reason:
		candidate_tiers.append(("General", "", ""))

	mode_filter_sql = " AND COALESCE(calculation_mode, 'Fixed Amount') = %s" if calculation_mode else ""

	for scope_name, st_val, sc_val in candidate_tiers:
		params = [ct.name, scope_name, st_val, sc_val, effective_reason, administrative_reason or "", dt, dt]
		if calculation_mode:
			params.append(calculation_mode)
		if rate_catalog is not None:
			rows = [
				row for row in rate_catalog[1].get((charge_type, calculation_mode), ())
				if row.scope == scope_name
				and (row.service_type or "") == st_val
				and (row.service_category or "") == sc_val
				and (row.suspension_reason or "") == effective_reason
				and (row.get("administrative_reason") or "") == (administrative_reason or "")
				and row.effective_from <= dt
				and (not row.effective_to or row.effective_to >= dt)
			]
		else:
			rows = frappe.db.sql(
				f"""
				SELECT name, charge_type, charge_category, calculation_mode, scope, service_type, service_category,
				       suspension_reason, administrative_reason, effective_from, effective_to, amount
				FROM `tabService Charge Rate`
				WHERE docstatus = 1
				  AND charge_type = %s
				  AND scope = %s
				  AND COALESCE(service_type, '') = %s
				  AND COALESCE(service_category, '') = %s
				  AND COALESCE(suspension_reason, '') = %s
			  AND COALESCE(administrative_reason, '') = %s
				  AND effective_from <= %s
				  AND (effective_to IS NULL OR effective_to >= %s)
				  {mode_filter_sql}
				ORDER BY effective_from DESC, name DESC
				{"LOCK IN SHARE MODE" if lock else ""}
				""",
				tuple(params),
				as_dict=True,
			)

		if len(rows) > 1:
			frappe.throw(
				_(
					"Ambiguous Service Charge Rate configuration for '{0}' ({1}) on {2}: {3}."
				).format(
					ct.charge_name,
					scope_name,
					formatdate(dt),
					", ".join(r.name for r in rows),
				)
			)
		if len(rows) == 1:
			if rows[0].amount is None or rows[0].amount < 0:
				frappe.throw(_("A valid non-negative rate amount is required."))
			return rows[0]

	if effective_reason:
		frappe.throw(
			_("Configure a submitted reconnection rate for {0}, {1}, effective on {2}.").format(
				service_type, administrative_reason or _(effective_reason), formatdate(dt)
			), exc=MissingServiceChargeRate,
		)

	frappe.throw(
		_(
			"No valid Service Charge Rate found for '{0}' ({1}) covering {2}. "
			"Please configure a submitted rate first."
		).format(
			ct.charge_name,
			_(effective_reason) if effective_reason else (service_category or service_type or _("General")),
			formatdate(dt),
		),
		exc=MissingServiceChargeRate,
	)


def resolve_and_validate_charge_amount(
	*,
	charge_type: str,
	target_date: str | date,
	service_type: str | None = None,
	service_category: str | None = None,
	suspension_reason: str | None = None,
	administrative_reason: str | None = None,
	lock: bool = False,
	submitted_amount: float | Decimal | None = None,
	use_submitted_amount: bool = False,
	modification_reason: str | None = None,
) -> dict:
	"""
	Resolve the effective rate and enforce Billing Settings modification controls.
	Returns normalized rate, default_amount, final_amount, flags, and actor.
	"""
	rate = resolve_service_charge_rate(
		charge_type,
		target_date,
		service_type=service_type,
		service_category=service_category,
		suspension_reason=suspension_reason,
		administrative_reason=administrative_reason,
		lock=lock,
	)
	quantum, _prec = get_currency_quantum()
	default_amt = to_decimal(rate.amount, quantum)

	setting_field = MODIFICATION_SETTING_BY_CATEGORY.get(rate.charge_category)
	allow_modification = cint(frappe.db.get_single_value("Billing Settings", setting_field) or 0) if setting_field else 0

	if not use_submitted_amount or submitted_amount is None:
		final_amt = default_amt
	else:
		raw_submitted = Decimal(str(submitted_amount))
		if raw_submitted < 0:
			frappe.throw(_("Charge amount cannot be negative."))
		final_amt = to_decimal(raw_submitted, quantum)

	is_modified = 1 if final_amt != default_amt else 0
	if is_modified and rate.charge_category == "Reconnection" and not default_amt:
		frappe.throw(_("A free reconnection cannot be charged."))
	if is_modified and not allow_modification:
		frappe.throw(
			_("Modifying the default {0} charge amount ({1}) is disabled in Billing Settings.").format(
				_(rate.charge_category), float(default_amt)
			)
		)

	reason_clean = " ".join((modification_reason or "").split())
	if is_modified and not reason_clean:
		frappe.throw(_("Modification Reason is required when changing the default charge amount."))

	return {
		"rate_name": rate.name,
		"charge_type": rate.charge_type,
		"charge_category": rate.charge_category,
		"default_amount": float(default_amt),
		"amount": float(final_amt),
		"is_amount_modified": is_modified,
		"allow_modification_applied": allow_modification,
		"amount_modified_by": frappe.session.user if is_modified else None,
		"modification_reason": reason_clean if is_modified else None,
	}


def compute_daily_surcharge_slice(
	basis_amount: Decimal,
	rate_value: Decimal,
	days: int,
	calculation_mode: str,
) -> Decimal:
	"""Compute an unrounded daily late-surcharge slice for a single rate/balance interval."""
	if days <= 0 or basis_amount <= Decimal("0"):
		return Decimal("0")
	rate_dec = Decimal(str(rate_value))
	days_dec = Decimal(days)
	if calculation_mode == "Daily Percentage":
		return basis_amount * (rate_dec / Decimal("100")) * days_dec
	if calculation_mode == "Daily Fixed Amount":
		return rate_dec * days_dec
	raise ValueError(f"Unsupported daily surcharge calculation mode: {calculation_mode!r}")
