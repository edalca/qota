# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import calendar
from datetime import date

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, add_months, cint, formatdate, getdate, now_datetime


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


def _find_open_billing_year(target_date: date) -> str:
	"""Locate an open Billing Year covering target_date (or matching year)."""
	by_name = frappe.db.get_value(
		"Billing Year",
		{
			"is_closed": 0,
			"start_date": ["<=", str(target_date)],
			"end_date": [">=", str(target_date)],
		},
		"name",
	)
	if not by_name:
		by_name = frappe.db.get_value(
			"Billing Year",
			{"year_name": target_date.year, "is_closed": 0},
			"name",
		)
	if not by_name:
		frappe.throw(
			_("No open Billing Year found covering {0}. Please create or reopen the corresponding Billing Year first.").format(
				formatdate(target_date)
			)
		)
	return str(by_name)


def _assert_cycle_change_preconditions() -> tuple[dict, int]:
	"""Validate permissions and absence of conflicting cycles under lock."""
	if not _has_billing_cycle_manager_role():
		frappe.throw(_("Only Billing Manager or System Manager can change Cycle Start Day."), frappe.PermissionError)
	frappe.has_permission("Billing Settings", "write", throw=True)
	frappe.has_permission("Billing Cycle", "create", throw=True)

	# Lock Billing Settings single row and all Billing Cycles to prevent concurrent incompatible changes
	frappe.db.sql(
		"SELECT field FROM `tabSingles` WHERE doctype = 'Billing Settings' AND field = 'cycle_start_day' FOR UPDATE"
	)
	cycles = frappe.db.sql(
		"""
		SELECT name, docstatus, status, start_date, end_date, is_transition_cycle
		FROM `tabBilling Cycle`
		WHERE docstatus != 2
		ORDER BY end_date DESC, creation DESC
		FOR UPDATE
		""",
		as_dict=True,
	)

	if not cycles:
		frappe.throw(
			_("No established Billing Cycles exist yet. Edit Cycle Start Day directly on Billing Settings.")
		)

	blocking = [c for c in cycles if c.docstatus == 0 or c.status == "Queue"]
	if blocking:
		frappe.throw(
			_(
				"Cannot change Cycle Start Day while Draft or queued Billing Cycles exist ({0}). "
				"Submit, finish, or delete them first."
			).format(", ".join(c.name for c in blocking))
		)

	prev_day = cint(frappe.db.get_single_value("Billing Settings", "cycle_start_day") or 1)
	return cycles[0], prev_day


@frappe.whitelist(methods=["POST"])
def preview_cycle_start_day_change(
	new_cycle_start_day: int | str,
	effective_date: str | None = None,
) -> dict:
	"""Preview the transition and first ordinary period for a Cycle Start Day change."""
	if not _has_billing_cycle_manager_role():
		frappe.throw(_("Only Billing Manager or System Manager can preview Cycle Start Day changes."), frappe.PermissionError)
	frappe.has_permission("Billing Settings", "read", throw=True)

	cycles = frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": ["!=", 2]},
		fields=["name", "docstatus", "status", "start_date", "end_date"],
		order_by="end_date desc, creation desc",
		limit=1,
	)
	if not cycles:
		frappe.throw(_("No established Billing Cycles exist yet. Edit Cycle Start Day directly on Billing Settings."))

	last_cycle = cycles[0]
	prev_day = cint(frappe.db.get_single_value("Billing Settings", "cycle_start_day") or 1)
	preview = compute_cycle_start_day_transition(
		new_cycle_start_day=cint(new_cycle_start_day),
		previous_cycle_start_day=prev_day,
		last_end_date=last_cycle.end_date,
		effective_date=effective_date or None,
	)
	preview["last_cycle"] = last_cycle.name
	preview["user"] = frappe.session.user
	return preview


@frappe.whitelist(methods=["POST"])
def change_cycle_start_day(
	new_cycle_start_day: int | str,
	reason: str,
	effective_date: str | None = None,
) -> dict:
	"""Controlled operation to change Cycle Start Day and create the contiguous transition Billing Cycle."""
	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("A Reason is required to change Cycle Start Day."))

	got_lock = frappe.db.sql("SELECT GET_LOCK('qota_cycle_start_day_change', 0)")[0][0]
	if not got_lock:
		frappe.throw(_("Another Cycle Start Day change is currently in progress. Please retry in a moment."))

	try:
		last_cycle, prev_day = _assert_cycle_change_preconditions()
		plan = compute_cycle_start_day_transition(
			new_cycle_start_day=cint(new_cycle_start_day),
			previous_cycle_start_day=prev_day,
			last_end_date=last_cycle.end_date,
			effective_date=effective_date or None,
		)

		transition_cycle_name = None
		if plan["transition_needed"]:
			t_start = getdate(plan["transition_start"])
			billing_year = _find_open_billing_year(t_start)
			cycle = frappe.new_doc("Billing Cycle")
			cycle.fiscal_year = billing_year
			cycle.fiscal_month = calendar.month_name[t_start.month]
			cycle.billing_basis = "All"
			cycle.start_date = plan["transition_start"]
			cycle.end_date = plan["transition_end"]
			cycle.posting_date = str(getdate())
			cycle.edit_posting_date = 0
			cycle.is_transition_cycle = 1
			cycle.previous_cycle_start_day = prev_day
			cycle.applied_cycle_start_day = plan["new_cycle_start_day"]
			cycle.transition_effective_date = plan["effective_date"]
			cycle.cycle_change_reason = clean_reason
			cycle.cycle_change_user = frappe.session.user
			cycle.cycle_change_at = now_datetime()
			cycle.insert()
			transition_cycle_name = cycle.name

		frappe.flags.in_controlled_cycle_change = True
		try:
			settings = frappe.get_doc("Billing Settings")
			settings.cycle_start_day = plan["new_cycle_start_day"]
			settings.save()
			settings.add_comment(
				"Info",
				_(
					"Cycle Start Day changed from {0} to {1} (effective {2}). Transition cycle: {3}. Reason: {4}"
				).format(
					prev_day,
					plan["new_cycle_start_day"],
					formatdate(plan["effective_date"]),
					transition_cycle_name or _("None"),
					clean_reason,
				),
			)
		finally:
			frappe.flags.in_controlled_cycle_change = False

		frappe.db.commit()
		plan["transition_cycle"] = transition_cycle_name
		plan["user"] = frappe.session.user
		plan["reason"] = clean_reason
		return plan
	finally:
		frappe.db.sql("SELECT RELEASE_LOCK('qota_cycle_start_day_change')")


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
