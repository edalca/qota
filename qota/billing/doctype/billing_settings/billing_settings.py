# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import calendar
from datetime import date
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, add_months, cint, formatdate, getdate, now_datetime
from frappe.utils.data import get_currency_precision
from frappe.utils.number_format import NumberFormat

from qota.common.transactions import block_single_deletion


def get_institutional_currency() -> str:
	"""Return the institutional currency from System Defaults or Billing Settings."""
	sys_currency = (frappe.db.get_default("currency") or "").strip()
	billing_currency = (frappe.db.get_single_value("Billing Settings", "default_currency") or "").strip()
	return sys_currency or billing_currency or "HNL"


def get_global_currency_current() -> str:
	"""Read the persisted site default without Frappe's defaults cache."""
	rows = frappe.db.sql(
		"""SELECT defvalue FROM `tabDefaultValue`
		WHERE parent = '__default' AND defkey = 'currency'
		ORDER BY creation, name LOCK IN SHARE MODE"""
	)
	return (rows[0][0] or "").strip() if rows else ""


def get_settings_value_current(doctype: str, fieldname: str):
	"""Read the current persisted value without exclusively locking the setting."""
	rows = frappe.db.sql(
		"SELECT value FROM `tabSingles` WHERE doctype = %s AND field = %s LOCK IN SHARE MODE",
		(doctype, fieldname),
	)
	return rows[0][0] if rows else None


def validate_institutional_currency_coherence(
	candidate_doctype: str | None = None,
	candidate_currency: str | None = None,
	*,
	current: bool = False,
) -> str:
	"""Validate coherence between System Settings and Billing Settings currency."""
	if candidate_doctype == "System Settings":
		sys_currency = (candidate_currency or "").strip()
		billing_value = (
			get_settings_value_current("Billing Settings", "default_currency")
			if current
			else frappe.db.get_single_value("Billing Settings", "default_currency")
		)
		billing_currency = (billing_value or "").strip()
	elif candidate_doctype == "Billing Settings":
		sys_currency = (
			get_global_currency_current()
			if current
			else (frappe.db.get_default("currency") or "").strip()
		)
		billing_currency = (candidate_currency or "").strip()
	else:
		sys_currency = (
			get_global_currency_current()
			if current
			else (frappe.db.get_default("currency") or "").strip()
		)
		billing_value = (
			get_settings_value_current("Billing Settings", "default_currency")
			if current
			else frappe.db.get_single_value("Billing Settings", "default_currency")
		)
		billing_currency = (billing_value or "").strip()

	if sys_currency and billing_currency and sys_currency != billing_currency:
		frappe.throw(
			_("Institutional currency mismatch between System Defaults ({0}) and Billing Settings ({1}).").format(
				sys_currency,
				billing_currency,
			)
		)
	currency = sys_currency or billing_currency or "HNL"
	if not frappe.db.exists("Currency", currency):
		frappe.throw(_("Configured institutional currency {0} does not exist in Currency.").format(currency))
	return currency


def _precision_for_currency(currency: str, current: bool = False) -> int:
	format_string, units = frappe.db.get_value(
		"Currency", currency, ["number_format", "fraction_units"], cache=not current, for_update=current
	) or (None, None)
	if format_string:
		return NumberFormat.from_string(format_string).precision
	return max(0, -(Decimal(1) / Decimal(units or 100)).normalize().as_tuple().exponent)


def get_currency_quantum(currency: str | None = None, *, current: bool = False) -> tuple[Decimal, int]:
	"""Return the effective institutional precision with the currency catalog as fallback."""
	if current:
		precision = get_settings_value_current("System Settings", "currency_precision")
		precision = int(precision) if precision not in (None, "") else None
	else:
		precision = get_currency_precision()
	if precision is None:
		precision = _precision_for_currency(currency or get_institutional_currency(), current=current)
	return Decimal(1).scaleb(-precision), precision


def validate_currency_coherence_on_save(doc, method=None) -> None:
	"""Validate currency coherence when System Settings or Billing Settings is saved."""
	candidate_currency = doc.currency if doc.doctype == "System Settings" else doc.default_currency
	validate_institutional_currency_coherence(
		candidate_doctype=doc.doctype,
		candidate_currency=candidate_currency,
		current=True,
	)


def _has_billing_cycle_manager_role() -> bool:
	return any(r in frappe.get_roles() for r in ("System Manager", "Billing Manager"))


REGULARIZATION_CHARGE_MODES = ("Per Period", "Consolidated")


def get_regularization_charge_mode() -> str:
	"""Return the current operational presentation mode for independent regularization charges."""
	value = (frappe.db.get_single_value("Billing Settings", "regularization_charge_mode") or "").strip()
	return value if value in REGULARIZATION_CHARGE_MODES else "Per Period"


def _ordinary_cycle_bounds(target_date: date, start_day: int) -> tuple[date, date]:
	"""Return (start_date, end_date) of the ordinary cycle containing `target_date`."""
	if target_date.day >= start_day:
		ord_start = date(target_date.year, target_date.month, start_day)
	else:
		prev_month_end = add_days(date(target_date.year, target_date.month, 1), -1)
		ord_start = date(prev_month_end.year, prev_month_end.month, start_day)
	ord_end = add_days(add_months(ord_start, 1), -1)
	return ord_start, ord_end


def build_ordinary_reference_slices(
	start_date: date | str,
	end_date: date | str,
	reference_start_day: int,
) -> list[dict]:
	"""
	Split [start_date, end_date] into contiguous slices aligned to the ordinary
	reference cycles defined by `reference_start_day` (1..28).
	Each slice exposes slice_start, slice_end, ordinary_start, ordinary_end,
	overlap_days, and ordinary_days.
	"""
	start_dt = getdate(start_date)
	end_dt = getdate(end_date)
	start_day = cint(reference_start_day)
	if start_day < 1 or start_day > 28:
		frappe.throw(_("Cycle Start Day must be between 1 and 28."))
	if end_dt < start_dt:
		frappe.throw(_("End Date cannot be earlier than Start Date."))

	slices: list[dict] = []
	cursor = start_dt
	while cursor <= end_dt:
		ord_start, ord_end = _ordinary_cycle_bounds(cursor, start_day)
		slice_end = min(end_dt, ord_end)
		overlap_days = (slice_end - cursor).days + 1
		ordinary_days = (ord_end - ord_start).days + 1
		slices.append(
			{
				"slice_start": cursor,
				"slice_end": slice_end,
				"ordinary_start": ord_start,
				"ordinary_end": ord_end,
				"overlap_days": overlap_days,
				"ordinary_days": ordinary_days,
			}
		)
		cursor = add_days(slice_end, 1)

	return slices


def compute_cycle_start_day_transition(
	new_cycle_start_day: int,
	previous_cycle_start_day: int,
	last_end_date: date | str,
	effective_date: date | str | None = None,
) -> dict:
	"""Compute the contiguous transition period and first ordinary cycle for a cycle start day change."""
	prev_day = cint(previous_cycle_start_day)
	new_day = cint(new_cycle_start_day)
	if new_day < 1 or new_day > 28:
		frappe.throw(_("Cycle Start Day must be between 1 and 28 to ensure compatibility with all months."))
	if new_day == prev_day:
		frappe.throw(_("New Cycle Start Day must differ from the current Cycle Start Day ({0}).").format(prev_day))

	last_end = getdate(last_end_date)
	transition_start = add_days(last_end, 1)

	if effective_date:
		eff_date = getdate(effective_date)
	else:
		if transition_start.day <= new_day:
			eff_date = date(transition_start.year, transition_start.month, new_day)
		else:
			next_month = add_months(date(transition_start.year, transition_start.month, 1), 1)
			eff_date = date(next_month.year, next_month.month, new_day)

	if eff_date.day != new_day:
		frappe.throw(
			_("Effective Date ({0}) must fall on day {1} of the month to match New Cycle Start Day.").format(
				formatdate(eff_date), new_day
			)
		)
	if eff_date < transition_start:
		frappe.throw(
			_("Effective Date ({0}) cannot be earlier than the next contiguous day ({1}).").format(
				formatdate(eff_date), formatdate(transition_start)
			)
		)
	max_eff_date = add_months(transition_start, 2)
	if eff_date > max_eff_date:
		frappe.throw(
			_("Transition period cannot exceed 2 months (latest allowed Effective Date: {0}).").format(
				formatdate(max_eff_date)
			)
		)

	transition_needed = eff_date > transition_start
	transition_end = add_days(eff_date, -1) if transition_needed else None
	transition_days = (transition_end - transition_start).days + 1 if transition_end else 0
	reference_slices = (
		build_ordinary_reference_slices(transition_start, transition_end, prev_day) if transition_needed else []
	)

	first_ordinary_start = eff_date
	first_ordinary_end = add_days(add_months(first_ordinary_start, 1), -1)

	return {
		"previous_cycle_start_day": prev_day,
		"new_cycle_start_day": new_day,
		"last_cycle_end_date": str(last_end),
		"effective_date": str(eff_date),
		"transition_needed": transition_needed,
		"transition_start": str(transition_start) if transition_needed else None,
		"transition_end": str(transition_end) if transition_end else None,
		"transition_days": transition_days,
		"first_ordinary_start": str(first_ordinary_start),
		"first_ordinary_end": str(first_ordinary_end),
		"reference_slices": [
			{
				"slice_start": str(s["slice_start"]),
				"slice_end": str(s["slice_end"]),
				"ordinary_start": str(s["ordinary_start"]),
				"ordinary_end": str(s["ordinary_end"]),
				"overlap_days": s["overlap_days"],
				"ordinary_days": s["ordinary_days"],
			}
			for s in reference_slices
		],
	}


def set_cycle_start_day_controlled(
	new_cycle_start_day: int,
	*,
	previous_cycle_start_day: int,
	effective_date: str,
	reason: str,
	transition_cycle_name: str | None = None,
) -> None:
	"""Owner operation to persist a controlled Cycle Start Day change under caller's L1a -> L18 lock."""
	frappe.has_permission("Billing Settings", "write", throw=True)
	frappe.flags.in_controlled_cycle_change = True
	try:
		settings = frappe.get_doc("Billing Settings")
		settings.cycle_start_day = cint(new_cycle_start_day)
		settings.save()
		settings.add_comment(
			"Info",
			_(
				"Cycle Start Day changed from {0} to {1} (effective {2}). Transition cycle: {3}. Reason: {4}"
			).format(
				cint(previous_cycle_start_day),
				cint(new_cycle_start_day),
				formatdate(effective_date),
				transition_cycle_name or _("None"),
				reason,
			),
		)
	finally:
		frappe.flags.in_controlled_cycle_change = False


class BillingSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		apply_isv: DF.Check
		apply_late_fee: DF.Check
		auto_billing_enabled: DF.Check
		benefit_selection_priority: DF.Literal["Highest", "Lowest"]
		bill_footer_message: DF.TextEditor | None
		company_name: DF.Data
		connection_debt_deadline_days: DF.Int
		allow_connection_charge_modification: DF.Check
		allow_fine_modification: DF.Check
		allow_reconnection_charge_modification: DF.Check
		allow_surcharge_modification: DF.Check
		contract_discount_selection_priority: DF.Literal["Highest", "Lowest"]
		cycle_start_day: DF.Int
		days_until_due: DF.Int
		default_connection_fee: DF.Currency
		default_currency: DF.Link
		grace_period: DF.Int
		isv_percent: DF.Percent
		late_fee_policy: DF.SmallText | None
		late_fee_type: DF.Literal["Fixed Amount", "Percentage"]
		late_fee_value: DF.Currency
		max_backdating_limit_days: DF.Int
		max_discounts_per_connection: DF.Int
		max_discounts_per_subscriber: DF.Int
		min_debt_for_suspension: DF.Currency
		reading_window_days: DF.Int
		reconnection_fee_item: DF.Currency
		separate_cistern_fee: DF.Check
		show_debt_details: DF.Check
		suspension_months_limit: DF.Int
		truncate_discount_decimals: DF.Check
		water_service_label: DF.Data
	# end: auto-generated types

	def on_trash(self):
		block_single_deletion(self)

	def before_validate(self):
		if not self.contract_discount_selection_priority:
			self.contract_discount_selection_priority = "Highest"
		if not self.benefit_selection_priority:
			self.benefit_selection_priority = "Highest"
		if not (self.regularization_charge_mode or "").strip():
			self.regularization_charge_mode = "Per Period"

	def validate(self):
		self.apply_late_fee = 0
		self.allow_connection_charge_modification = cint(self.allow_connection_charge_modification)
		self.allow_reconnection_charge_modification = cint(self.allow_reconnection_charge_modification)
		self.allow_fine_modification = cint(self.allow_fine_modification)
		self.allow_surcharge_modification = cint(self.allow_surcharge_modification)
		self.late_fee_policy = _(
			"Overdue months do not generate automatic surcharges. Service suspension eligibility "
			"is configured per Service Type policy revision. Reconnection and non-recurring charges "
			"resolve from Service Charge Rate rules."
		)
		self.validate_cycle_day()
		self.validate_cycle_day_lock()
		self.validate_reading_window()
		self.validate_regularization_charge_mode()
		self.validate_discount_settings()
		self.validate_percents()

	def validate_regularization_charge_mode(self):
		value = (self.regularization_charge_mode or "").strip() or "Per Period"
		if value not in REGULARIZATION_CHARGE_MODES:
			frappe.throw(_("Select a valid regularization charge presentation mode in Billing Settings."))
		self.regularization_charge_mode = value

	def validate_cycle_day(self):
		"""Ensure the cycle start day is valid (1-28 to avoid issues with February)."""
		if cint(self.cycle_start_day) < 1 or cint(self.cycle_start_day) > 28:
			frappe.throw(
				_("Cycle Start Day must be between 1 and 28 to ensure compatibility with all months.")
			)

	def validate_cycle_day_lock(self):
		"""Block direct changes to cycle_start_day once Billing Cycles exist."""
		if frappe.flags.get("in_controlled_cycle_change"):
			return
		previous_db_day = frappe.db.get_single_value("Billing Settings", "cycle_start_day")
		if previous_db_day is None:
			return
		if cint(previous_db_day) == cint(self.cycle_start_day):
			return
		if frappe.db.exists("Billing Cycle", {"docstatus": ["!=", 2]}):
			frappe.throw(
				_(
					"Cycle Start Day cannot be modified directly once Billing Cycles exist. "
					"Use the controlled Change Cycle Start Day action instead."
				)
			)

	def validate_reading_window(self):
		"""Disallow a 0-day reading window when Metered services or pending metered cycles exist."""
		window_days = cint(self.reading_window_days if self.reading_window_days is not None else 0)
		if window_days < 0:
			frappe.throw(_("Reading Window (Days) cannot be negative."))
		if window_days == 0:
			active_metered = frappe.db.exists(
				"Contract Service",
				{"billing_basis": "Metered", "status": ["in", ["Active", "Suspended"]]},
			)
			if active_metered:
				frappe.throw(
					_(
						"Reading Window (Days) cannot be set to 0 while active or suspended Metered "
						"Contract Services exist ({0})."
					).format(active_metered)
				)
			pending_cycles = frappe.get_all(
				"Billing Cycle",
				filters={"docstatus": ["!=", 2], "status": ["in", ["Draft", "Pending"]]},
				fields=["name", "billing_basis", "start_date", "end_date"],
			)
			for cycle in pending_cycles:
				if cycle.billing_basis == "Flat Rate":
					continue
				has_missing_issue = frappe.db.exists(
					"Billing Cycle Issue",
					{"parent": cycle.name, "issue_code": "MISSING_READING"},
				)
				if has_missing_issue:
					frappe.throw(
						_(
							"Reading Window (Days) cannot be set to 0 while Billing Cycle {0} has pending "
							"meter reading requirements."
						).format(cycle.name)
					)
				has_historical_metered = frappe.db.sql(
					"""
					SELECT cs.name
					FROM `tabContract Service` cs
					WHERE cs.billing_basis = 'Metered'
					  AND cs.status != 'Pending Activation'
					  AND cs.activation_date <= %s
					  AND (cs.end_date IS NULL OR cs.end_date >= %s)
					LIMIT 1
					""",
					(cycle.end_date, cycle.start_date),
				)
				if has_historical_metered:
					frappe.throw(
						_(
							"Reading Window (Days) cannot be set to 0 while pending Billing Cycle {0} "
							"requires Metered service readings."
						).format(cycle.name)
					)

	def validate_discount_settings(self):
		"""Validate discount cap bounds."""
		if cint(self.max_discounts_per_subscriber or 0) < 0:
			frappe.throw(_("Max Discounts per Subscriber cannot be negative."))
		if cint(self.max_discounts_per_connection or 0) < 0:
			frappe.throw(_("Max Discounts per Connection cannot be negative."))

	def validate_percents(self):
		"""Validate that percentage values are within logical bounds."""
		if self.apply_isv and (self.isv_percent < 0 or self.isv_percent > 100):
			frappe.throw(_("Tax Percentage must be between 0 and 100."))

		if self.apply_late_fee and self.late_fee_type == "Percentage":
			if self.late_fee_value < 0 or self.late_fee_value > 100:
				frappe.throw(_("Late Fee Percentage must be between 0 and 100."))
