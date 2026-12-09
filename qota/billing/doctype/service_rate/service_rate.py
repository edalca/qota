# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, formatdate, getdate, now_datetime

from qota.billing.historical_pricing import calculate_retroactive_bill as calculate_retroactive_bill
from qota.billing.historical_pricing import get_historical_discount_rules as get_historical_discount_rules
from qota.service_management.doctype.service_category.service_category import require_category_member


def get_affected_monthly_bills(service_rate) -> list[dict]:
	"""Identify invoices intersecting the newly established rate's historical scope."""
	if isinstance(service_rate, str):
		service_rate = frappe.get_doc("Service Rate", service_rate)
	if not service_rate.effective_from or not service_rate.billing_basis:
		return []
	scope = service_rate.rate_scope or "Standard"
	individual = scope == "Individual"
	contract = service_rate.service_contract if individual else None
	service = service_rate.contract_service if individual else None
	if individual and not contract and service:
		contract = frappe.db.get_value("Contract Service", service, "service_contract")
	category = service_rate.service_category if not individual else None
	if not (contract or category):
		return []
	end = getdate(service_rate.effective_to) if service_rate.effective_to else None
	rates = _lock_rate_key(scope, service_rate.service_type, service_rate.billing_basis, contract or category)
	next_starts = [
		getdate(rate.effective_from) for rate in rates
		if rate.docstatus == 1 and rate.effective_from and getdate(rate.effective_from) > getdate(service_rate.effective_from)
	]
	if next_starts:
		boundary = getdate(add_days(min(next_starts), -1))
		end = min(end, boundary) if end else boundary
	params = {
		"category": category, "service": service, "contract": contract, "scope": scope,
		"type": service_rate.service_type, "basis": service_rate.billing_basis,
		"start": getdate(service_rate.effective_from), "end": end or getdate("9999-12-31"),
	}

	return frappe.db.sql(
		"""
		SELECT DISTINCT bill.name, bill.service_contract, bill.billing_cycle, bill.fiscal_year,
		                bill.fiscal_month, bill.start_date, bill.end_date
		FROM `tabMonthly Bill` bill
		WHERE bill.docstatus = 1 AND bill.end_date >= %(start)s AND bill.start_date <= %(end)s
		  AND (EXISTS (
		      SELECT 1 FROM `tabMonthly Bill Item` item
		      WHERE item.parent = bill.name AND item.parenttype = 'Monthly Bill'
		        AND item.service_type = %(type)s AND item.billing_basis = %(basis)s
		        AND ((%(scope)s = 'Individual' AND bill.service_contract = %(contract)s
		              AND (%(service)s IS NULL OR item.contract_service = %(service)s))
		             OR (%(scope)s = 'Standard' AND item.service_category = %(category)s
		                 AND COALESCE(item.rate_scope, '') != 'Individual'))
		        AND COALESCE(item.segment_end, bill.end_date) >= %(start)s
		        AND COALESCE(item.segment_start, bill.start_date) <= %(end)s
		  ) OR (
		      (%(scope)s = 'Standard' OR bill.service_contract = %(contract)s)
		      AND EXISTS (
		          SELECT 1 FROM `tabContract Service` legacy_service
		          JOIN `tabContract Service History` history ON history.parent = legacy_service.name
		          WHERE legacy_service.service_contract = bill.service_contract
		            AND legacy_service.service_type = %(type)s AND history.billing_basis = %(basis)s
		            AND (%(service)s IS NULL OR legacy_service.name = %(service)s)
		            AND (%(scope)s = 'Individual' OR history.service_category = %(category)s)
		            AND history.effective_from <= LEAST(bill.end_date, %(end)s)
		            AND COALESCE(history.effective_to, bill.end_date) >= GREATEST(bill.start_date, %(start)s)
		      )
		      AND NOT EXISTS (
		          SELECT 1 FROM `tabMonthly Bill Item` historic
		          WHERE historic.parent = bill.name AND historic.parenttype = 'Monthly Bill'
		            AND COALESCE(historic.contract_service, '') != ''
		      )
		  ))
		ORDER BY bill.service_contract, bill.start_date, bill.name
		""",
		params, as_dict=True,
	)


@frappe.whitelist(methods=["POST"])
def preview_rate_retroactivity(rate) -> dict:
	"""Tell the editing user whether the proposed validity needs explicit confirmation."""
	frappe.has_permission("Service Rate", "create", throw=True)
	frappe.has_permission("Monthly Bill", "read", throw=True)
	values = frappe.parse_json(rate)
	if not isinstance(values, dict):
		frappe.throw(_("Invalid Service Rate data."))
	doc = frappe.new_doc("Service Rate")
	for field in ("rate_scope", "service_type", "service_category", "contract_service", "service_contract", "billing_basis",
		"effective_from", "effective_to"):
		doc.set(field, values.get(field))
	doc.rate_scope = doc.rate_scope or "Standard"
	doc.resolve_scope_and_service_type()
	if doc.rate_scope == "Standard":
		frappe.has_permission("Service Category", "read", doc=doc.service_category, throw=True)
	else:
		frappe.has_permission("Service Contract", "read", doc=doc.service_contract, throw=True)
	return {"requires_confirmation": bool(get_affected_monthly_bills(doc))}


def _lock_rate_key(rate_scope: str, service_type: str, billing_basis: str, key_value: str) -> list[dict]:
	"""Lock existing rates sharing the exact scope/key/modality tuple."""
	target = (
		"COALESCE(NULLIF(service_contract, ''), (SELECT cs.service_contract FROM `tabContract Service` cs "
		"WHERE cs.name = `tabService Rate`.contract_service)) = %s"
		if rate_scope == "Individual" else "service_category = %s"
	)
	return frappe.db.sql(
		f"""
		SELECT name, effective_from, effective_to, docstatus
		FROM `tabService Rate`
		WHERE rate_scope = %s
		  AND service_type = %s
		  AND billing_basis = %s
		  AND {target}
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
		if self.docstatus == 0:
			self.rate_scope = self.rate_scope or "Standard"
			self.resolve_scope_and_service_type()
		self.validate_positive_values()
		self.validate_ranges()
		if not self.effective_from:
			frappe.throw(_("Effective From is required."))
		if self.retroactive_confirmed and not any(
			role in frappe.get_roles() for role in ("System Manager", "Billing Manager")
		):
			frappe.throw(_("Only Billing Manager or System Manager can confirm retroactive rates."), frappe.PermissionError)
		if self.docstatus == 0:
			self.validate_effective_dates_and_overlap()

	def before_submit(self):
		self.rate_scope = self.rate_scope or "Standard"
		self.resolve_scope_and_service_type()
		self.validate_positive_values()
		self.validate_ranges()
		self.validate_effective_dates_and_overlap(check_strict_ascending=True)

	def on_submit(self):
		self.close_superseded_individual_rates()

	def close_superseded_individual_rates(self):
		"""Close any earlier overlapping submitted Individual rate when a retroactive Individual rate takes effect."""
		if self.rate_scope != "Individual" or not cint(self.retroactive_confirmed):
			return
		eff_from = getdate(self.effective_from)
		close_date = add_days(eff_from, -1)
		locked_rows = _lock_rate_key(self.rate_scope, self.service_type, self.billing_basis, self.service_contract)
		reason = _("Superseded by retroactive Service Rate {0}").format(self.name)
		frappe.flags.allow_controlled_rate_end = True
		try:
			for row in locked_rows:
				if row.name == self.name or cint(row.docstatus) != 1:
					continue
				row_start = getdate(row.effective_from)
				row_end = getdate(row.effective_to) if row.effective_to else None
				if row_start < eff_from and (row_end is None or row_end >= eff_from):
					prev_doc = frappe.get_doc("Service Rate", row.name)
					prev_doc.effective_to = str(close_date)
					prev_doc.ended_by = frappe.session.user
					prev_doc.ended_at = now_datetime()
					prev_doc.end_reason = reason
					prev_doc.save()
					prev_doc.add_comment(
						"Info",
						_("Rate agreement ended on {0} by {1}. Reason: {2}").format(
							formatdate(close_date), frappe.session.user, reason
						),
					)
		finally:
			frappe.flags.allow_controlled_rate_end = False

	def before_update_after_submit(self):
		previous = self.get_doc_before_save()
		for field in (
			"rate_scope", "service_type", "service_category", "service_contract", "contract_service",
			"billing_basis", "flat_rate_price", "fixed_charge", "min_consumption",
			"metered_calculation_method", "effective_from", "retroactive_confirmed",
		):
			if previous and str(previous.get(field) or "") != str(self.get(field) or ""):
				frappe.throw(_("Field {0} cannot be changed on a confirmed Service Rate.").format(self.meta.get_label(field)))
		if previous and not frappe.flags.get("allow_controlled_rate_end"):
			for field in ("effective_to", "ended_by", "ended_at", "end_reason"):
				if str(previous.get(field) or "") != str(self.get(field) or ""):
					frappe.throw(_("Use End Rate Agreement to set or modify Effective To on a submitted Service Rate."))

	def before_cancel(self):
		if frappe.db.exists("DocType", "Billing Regularization") and frappe.db.exists(
			"Billing Regularization", {"service_rate": self.name, "docstatus": ["!=", 2]},
		):
			frappe.throw(_("Cannot cancel a Service Rate linked to a Billing Regularization."))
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
			require_category_member(self.service_category, self.service_type)
			self.service_contract = None
			self.contract_service = None
			if self.effective_to and not (self.retroactive_confirmed or frappe.flags.get("allow_historical_rate")):
				frappe.throw(_("Standard Service Rates do not support manual Effective To unless closed historically."))
		elif self.rate_scope == "Individual":
			if self.contract_service:
				service = frappe.get_doc("Contract Service", self.contract_service)
				service.check_permission("read")
				if (self.service_type and self.service_type != service.service_type) or (
					self.service_contract and self.service_contract != service.service_contract
				):
					frappe.throw(_("The selected Contract Service must match the contract and service type."))
				self.service_type = service.service_type
				self.service_contract = service.service_contract
			if not self.service_contract or not self.service_type:
				frappe.throw(_("Service Contract and Service Type are required for an Individual Service Rate."))
			contract = frappe.get_doc("Service Contract", self.service_contract, for_update=True)
			contract.check_permission("read")
			if contract.docstatus != 1 or contract.status in ("Closed", "Cancelled"):
				frappe.throw(_("Individual rates require an open submitted Service Contract."))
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
		"""Lock the target's rate timeline and enforce explicit approval for billed dates."""
		if not self.effective_from:
			frappe.throw(_("Effective From is required."))
		eff_from = getdate(self.effective_from)
		key_val = self.service_contract if self.rate_scope == "Individual" else self.service_category
		locked_rows = _lock_rate_key(self.rate_scope, self.service_type, self.billing_basis, key_val)
		submitted = [row for row in locked_rows if row.name != self.name and cint(row.docstatus) == 1]
		retroactive = bool(cint(self.retroactive_confirmed))
		historical_import = bool(frappe.flags.get("allow_historical_rate"))

		if not historical_import:
			affected = get_affected_monthly_bills(self)
			if affected and not retroactive:
				frappe.throw(
					_("Service Rate validity affects previously billed periods. Correct the effective date or confirm retroactive application.")
				)
			if submitted and not retroactive:
				latest = max(getdate(row.effective_from) for row in submitted)
				if eff_from <= latest:
					frappe.throw(
						_("Ordinary Service Rate Effective From ({0}) must be strictly after the latest confirmed rate ({1}).")
						.format(formatdate(eff_from), formatdate(latest))
					)
			if retroactive and not affected:
				frappe.throw(_("This Service Rate does not affect any previously billed period."))

		if retroactive and check_strict_ascending:
			next_start = min(
				(getdate(row.effective_from) for row in submitted if getdate(row.effective_from) > eff_from),
				default=None,
			)
			if next_start and (not self.effective_to or getdate(self.effective_to) >= next_start):
				self.effective_to = add_days(next_start, -1)
		eff_to = getdate(self.effective_to) if self.effective_to else None

		for row in submitted:
			row_start = getdate(row.effective_from)
			row_end = getdate(row.effective_to) if row.effective_to else None
			if row_start == eff_from:
				frappe.throw(
					_("Another confirmed Service Rate ({0}) already starts on {1}.")
					.format(row.name, formatdate(eff_from))
				)
			if (row_end and row_end < eff_from) or (eff_to and eff_to < row_start):
				continue
			if retroactive and row_start < eff_from:
				continue
			if not row_end and row_start < eff_from and (
				self.rate_scope == "Standard" or not check_strict_ascending or historical_import
			):
				continue
			frappe.throw(
				_("Service Rate validity overlaps with confirmed rate {0} ({1} to {2}).")
				.format(row.name, formatdate(row_start), formatdate(row_end) if row_end else _("Open"))
			)
