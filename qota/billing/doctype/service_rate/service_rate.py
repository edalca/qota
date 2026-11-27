# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, formatdate, getdate, now_datetime


def _lock_rate_key(rate_scope: str, service_type: str, billing_basis: str, key_value: str) -> list[dict]:
	"""Lock existing rates sharing the exact scope/key/modality tuple."""
	key_col = "contract_service" if rate_scope == "Individual" else "service_category"
	return frappe.db.sql(
		f"""
		SELECT name, effective_from, effective_to, docstatus
		FROM `tabService Rate`
		WHERE rate_scope = %s
		  AND service_type = %s
		  AND billing_basis = %s
		  AND {key_col} = %s
		  AND docstatus != 2
		ORDER BY effective_from ASC, creation ASC
		FOR UPDATE
		""",
		(rate_scope, service_type, billing_basis, key_value),
		as_dict=True,
	)


@frappe.whitelist(methods=["POST"])
def end_individual_rate(rate_name: str, effective_to: str, reason: str) -> dict:
	"""Controlled action to terminate an Individual Service Rate agreement cleanly on a given date."""
	if not any(r in frappe.get_roles() for r in ("System Manager", "Billing Manager")):
		frappe.throw(_("Only Billing Manager or System Manager can end a rate agreement."), frappe.PermissionError)

	clean_reason = (reason or "").strip()
	if not clean_reason:
		frappe.throw(_("A Reason is required to end a rate agreement."))

	frappe.has_permission("Service Rate", "write", rate_name, throw=True)
	frappe.db.sql("SELECT name FROM `tabService Rate` WHERE name = %s FOR UPDATE", (rate_name,))
	doc = frappe.get_doc("Service Rate", rate_name)
	if doc.docstatus != 1:
		frappe.throw(_("Only submitted Service Rates can be ended."))
	if doc.rate_scope != "Individual":
		frappe.throw(_("End Rate Agreement applies only to Individual rate agreements."))

	end_dt = getdate(effective_to)
	if end_dt < getdate(doc.effective_from):
		frappe.throw(_("Effective To cannot precede Effective From ({0}).").format(formatdate(doc.effective_from)))

	# Reject truncating before any already-billed day using this Individual rate
	billed = frappe.db.sql(
		"""
		SELECT mb.name, COALESCE(mbi.segment_end, mb.end_date) AS billed_until
		FROM `tabMonthly Bill Item` mbi
		JOIN `tabMonthly Bill` mb ON mb.name = mbi.parent
		WHERE mb.docstatus = 1
		  AND mbi.service_rate = %s
		  AND COALESCE(mbi.segment_end, mb.end_date) > %s
		LIMIT 1
		""",
		(doc.name, str(end_dt)),
		as_dict=True,
	)
	if billed:
		frappe.throw(
			_("Cannot set Effective To before {0} because Monthly Bill {1} already used this rate.").format(
				formatdate(billed[0].billed_until), billed[0].name
			)
		)

	frappe.flags.allow_controlled_rate_end = True
	try:
		doc.effective_to = str(end_dt)
		doc.ended_by = frappe.session.user
		doc.ended_at = now_datetime()
		doc.end_reason = clean_reason
		doc.save()
		doc.add_comment(
			"Info",
			_("Rate agreement ended on {0} by {1}. Reason: {2}").format(
				formatdate(end_dt), frappe.session.user, clean_reason
			),
		)
	finally:
		frappe.flags.allow_controlled_rate_end = False

	return {
		"name": doc.name,
		"effective_to": str(end_dt),
		"ended_by": doc.ended_by,
		"ended_at": str(doc.ended_at),
		"end_reason": doc.end_reason,
	}


class ServiceRate(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF
		from qota.billing.doctype.service_rate_additional_fee.service_rate_additional_fee import (
			ServiceRateAdditionalFee,
		)
		from qota.billing.doctype.service_rate_consumption_range.service_rate_consumption_range import (
			ServiceRateConsumptionRange,
		)

		additional_fees: DF.Table[ServiceRateAdditionalFee]
		amended_from: DF.Link | None
		billing_basis: DF.Literal["Flat Rate", "Metered"]
		cistern_fee: DF.Currency
		contract_service: DF.Link | None
		effective_from: DF.Date
		effective_to: DF.Date | None
		end_reason: DF.SmallText | None
		ended_at: DF.Datetime | None
		ended_by: DF.Link | None
		fixed_charge: DF.Currency
		flat_rate_price: DF.Currency
		metered_calculation_method: DF.Literal["Progressive Tiered", "Block Reached"]
		min_consumption: DF.Float
		ranges: DF.Table[ServiceRateConsumptionRange]
		rate_name: DF.Data
		rate_scope: DF.Literal["Standard", "Individual"]
		service_category: DF.Link | None
		service_type: DF.Link
		status: DF.Literal["Active", "Inactive"]
	# end: auto-generated types

	def validate(self):
		self.rate_scope = self.rate_scope or "Standard"
		self.resolve_scope_and_service_type()
		self.validate_positive_values()
		self.validate_ranges()
		self.validate_effective_dates_and_overlap(check_strict_ascending=False)

	def before_submit(self):
		self.rate_scope = self.rate_scope or "Standard"
		self.resolve_scope_and_service_type()
		self.validate_positive_values()
		self.validate_ranges()
		self.validate_effective_dates_and_overlap(check_strict_ascending=True)

	def before_update_after_submit(self):
		if frappe.flags.get("allow_controlled_rate_end") or frappe.flags.get("allow_historical_rate"):
			return
		prev = frappe.db.get_value(
			"Service Rate",
			self.name,
			["effective_from", "effective_to", "rate_scope", "service_type", "service_category", "contract_service", "billing_basis"],
			as_dict=True,
		)
		if prev and str(prev.effective_to or "") != str(self.effective_to or ""):
			frappe.throw(_("Use End Rate Agreement to set or modify Effective To on a submitted Service Rate."))

	def before_cancel(self):
		used = frappe.db.sql(
			"""
			SELECT mb.name
			FROM `tabMonthly Bill Item` mbi
			JOIN `tabMonthly Bill` mb ON mb.name = mbi.parent
			WHERE mbi.service_rate = %s AND mb.docstatus = 1
			LIMIT 1
			""",
			(self.name,),
		)
		if used:
			frappe.throw(
				_("Cannot cancel Service Rate {0} because it is referenced by submitted Monthly Bill {1}.").format(
					self.name, used[0][0]
				)
			)

	def resolve_scope_and_service_type(self):
		"""Ensure scope target and service_type alignment cleanly."""
		if self.rate_scope == "Standard":
			if not self.service_category:
				frappe.throw(_("Service Category is required for a Standard Service Rate."))
			cat_type = frappe.db.get_value("Service Category", self.service_category, "service_type")
			if not cat_type:
				frappe.throw(_("Service Category {0} does not exist.").format(self.service_category))
			if self.service_type and self.service_type != cat_type:
				frappe.throw(
					_("Service Category '{0}' belongs to Service Type '{1}', not '{2}'.").format(
						self.service_category, cat_type, self.service_type
					)
				)
			self.service_type = cat_type
			self.contract_service = None
			if self.effective_to and not frappe.flags.get("allow_historical_rate"):
				frappe.throw(_("Standard Service Rates do not support manual Effective To unless closed historically."))
		elif self.rate_scope == "Individual":
			if not self.contract_service:
				frappe.throw(_("Contract Service is required for an Individual Service Rate."))
			cs = frappe.db.get_value(
				"Contract Service",
				self.contract_service,
				["service_type", "service_category"],
				as_dict=True,
			)
			if not cs:
				frappe.throw(_("Contract Service {0} does not exist.").format(self.contract_service))
			if self.service_type and self.service_type != cs.service_type:
				frappe.throw(
					_("Contract Service '{0}' belongs to Service Type '{1}', not '{2}'.").format(
						self.contract_service, cs.service_type, self.service_type
					)
				)
			self.service_type = cs.service_type
			self.service_category = None

	def validate_positive_values(self):
		if flt(self.fixed_charge) < 0 or flt(self.flat_rate_price) < 0 or flt(self.min_consumption) < 0:
			frappe.throw(_("Price and consumption values cannot be negative."))
		if self.effective_from and self.effective_to and getdate(self.effective_to) < getdate(self.effective_from):
			frappe.throw(_("Effective To cannot be earlier than Effective From."))

	def validate_ranges(self):
		"""Validate metered consumption range continuity and non-negative unit prices."""
		if self.billing_basis != "Metered" or not self.ranges:
			return

		last_to_unit = flt(self.min_consumption or 0)
		for idx, d in enumerate(self.ranges):
			if flt(d.price_per_unit) < 0:
				frappe.throw(_("Row {0}: Price per unit cannot be negative.").format(d.idx))
			if d.to_unit and flt(d.to_unit) <= flt(d.from_unit):
				frappe.throw(_("Row {0}: 'To' unit must be greater than 'From' unit.").format(d.idx))
			if flt(d.from_unit) < last_to_unit:
				frappe.throw(
					_("Row {0}: 'From' unit ({1}) overlaps the previous limit ({2}).").format(
						d.idx, d.from_unit, last_to_unit
					)
				)
			if not d.to_unit and idx < len(self.ranges) - 1:
				frappe.throw(_("Row {0}: Open-ended range (To Unit = 0) must be the final row.").format(d.idx))
			last_to_unit = flt(d.to_unit) if d.to_unit else float("inf")

	def validate_effective_dates_and_overlap(self, check_strict_ascending: bool = False):
		"""Verify non-overlap within scope/key/modality and strictly ascending ordinary effective_from."""
		if not self.effective_from:
			frappe.throw(_("Effective From is required."))

		eff_from = getdate(self.effective_from)
		eff_to = getdate(self.effective_to) if self.effective_to else None
		key_val = self.contract_service if self.rate_scope == "Individual" else self.service_category
		if not key_val:
			return

		locked_rows = _lock_rate_key(self.rate_scope, self.service_type, self.billing_basis, key_val)
		submitted = [r for r in locked_rows if r.name != self.name and int(r.docstatus) == 1]

		if not frappe.flags.get("allow_historical_rate"):
			# Strictly ascending ordinary Effective From relative to latest submitted rate
			if submitted:
				latest_eff = max(getdate(r.effective_from) for r in submitted)
				if check_strict_ascending or self.docstatus == 0:
					if eff_from <= latest_eff:
						# Standard scope closes prior rate cleanly if Individual or newer? No: require strictly ascending!
						frappe.throw(
							_(
								"Ordinary Service Rate Effective From ({0}) must be strictly after the "
								"latest confirmed rate ({1})."
							).format(formatdate(eff_from), formatdate(latest_eff))
						)

			# Reject creating/submitting an ordinary rate covering already-billed dates
			if self.rate_scope == "Individual":
				billed = frappe.db.sql(
					"""
					SELECT mb.name, COALESCE(mbi.segment_end, mb.end_date) AS end_dt
					FROM `tabMonthly Bill Item` mbi
					JOIN `tabMonthly Bill` mb ON mb.name = mbi.parent
					WHERE mb.docstatus = 1
					  AND mbi.contract_service = %s
					  AND COALESCE(mbi.segment_end, mb.end_date) >= %s
					LIMIT 1
					""",
					(self.contract_service, str(eff_from)),
					as_dict=True,
				)
			else:
				billed = frappe.db.sql(
					"""
					SELECT mb.name, COALESCE(mbi.segment_end, mb.end_date) AS end_dt
					FROM `tabMonthly Bill Item` mbi
					JOIN `tabMonthly Bill` mb ON mb.name = mbi.parent
					WHERE mb.docstatus = 1
					  AND mbi.service_category = %s
					  AND mbi.billing_basis = %s
					  AND COALESCE(mbi.segment_end, mb.end_date) >= %s
					LIMIT 1
					""",
					(self.service_category, self.billing_basis, str(eff_from)),
					as_dict=True,
				)
			if billed:
				frappe.throw(
					_(
						"Cannot apply an ordinary Service Rate from {0} because Monthly Bill {1} already "
						"billed up to {2}."
					).format(formatdate(eff_from), billed[0].name, formatdate(billed[0].end_dt))
				)

		# Close previous open-ended Standard rate or reject explicit date collisions of equal priority
		for row in submitted:
			r_start = getdate(row.effective_from)
			r_end = getdate(row.effective_to) if row.effective_to else None

			# Open-ended Standard/Individual prior rate stays non-overlapping up to eff_from - 1 when superseded,
			# OR for explicit Individual bounded overlap, block overlapping [effective_from, effective_to] ranges.
			if self.rate_scope == "Standard":
				# Open-ended Standard rates supersede strictly chronologically (r_start < eff_from),
				# only conflicting if both share identical start date or bounded range overlaps
				if r_start == eff_from:
					frappe.throw(
						_("Another confirmed Standard Service Rate ({0}) already starts on {1}.").format(
							row.name, formatdate(eff_from)
						)
					)
				if r_end and eff_from <= r_end and (not eff_to or r_start <= eff_to):
					frappe.throw(
						_("Service Rate validity overlaps with confirmed rate {0} ({1} to {2}).").format(
							row.name, formatdate(r_start), formatdate(r_end)
						)
					)
			else:
				# Individual rate agreement: if prior rate is open-ended and r_start < eff_from, require prior to be ended first
				if r_end is None and eff_from <= r_start:
					frappe.throw(
						_("Individual rate {0} overlaps effective dates starting {1}.").format(
							row.name, formatdate(r_start)
						)
					)
				if r_end is None and r_start < eff_from:
					# Require explicit closure via End Rate Agreement OR reject unclosed overlap if not historical
					if check_strict_ascending and not frappe.flags.get("allow_historical_rate"):
						frappe.throw(
							_(
								"Active Individual Service Rate {0} is open-ended. End it with End Rate Agreement "
								"before confirming a new Individual rate for this Contract Service."
							).format(row.name)
						)
				elif r_end is not None:
					if eff_from <= r_end and (eff_to is None or r_start <= eff_to):
						frappe.throw(
							_("Individual Service Rate {0} ({1} to {2}) overlaps the requested dates.").format(
								row.name, formatdate(r_start), formatdate(r_end)
							)
						)
