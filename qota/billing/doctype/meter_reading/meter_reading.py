# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, formatdate, getdate, now_datetime


def _dec(val) -> Decimal:
	return Decimal(str(val if val is not None else 0))


class MeterReading(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		billing_cycle: DF.Link | None
		consumption: DF.Float
		contract_service: DF.Link | None
		current_reading: DF.Float
		exception_reason: DF.SmallText | None
		full_name: DF.Data | None
		is_late_reading: DF.Check
		is_rollover: DF.Check
		meter_id: DF.Data | None
		meter_max_reading: DF.Float
		premises: DF.Link | None
		previous_reading: DF.Float
		reading_date: DF.Date
		reading_type: DF.Literal[
			"Periodic",
			"Initial",
			"Suspension Cut",
			"Reconnection Start",
			"Meter Replacement Final",
			"Meter Replacement Initial",
			"Termination Final",
		]
		recorded_at: DF.Datetime | None
		remarks: DF.SmallText | None
		service_contract: DF.Link
		service_type: DF.Link | None
		subscriber: DF.Link | None
	# end: auto-generated types

	def before_insert(self):
		if not self.recorded_at:
			self.recorded_at = now_datetime()

	def validate(self):
		if not self.recorded_at:
			self.recorded_at = now_datetime()
		self.reading_type = self.reading_type or "Periodic"
		self._resolve_contract_service()
		self._validate_service_and_cycle_eligibility()
		self._validate_reading_window_and_late_rules()
		self._check_chronology()
		self._check_duplicates()
		self._populate_previous_reading()
		self._calculate_consumption()

	def before_submit(self):
		if self.contract_service:
			frappe.db.sql("SELECT name FROM `tabContract Service` WHERE name = %s FOR UPDATE", (self.contract_service,))
		self.validate()

	def before_cancel(self):
		# Prevent cancelling readings used by submitted Monthly Bills
		used_in_item = frappe.db.sql(
			"""
			SELECT mb.name
			FROM `tabMonthly Bill Item` mbi
			JOIN `tabMonthly Bill` mb ON mb.name = mbi.parent
			WHERE mbi.meter_reading = %s AND mb.docstatus = 1
			LIMIT 1
			""",
			(self.name,),
		)
		if used_in_item:
			frappe.throw(
				_("Cannot cancel Meter Reading {0} because it is billed in Monthly Bill {1}.").format(
					self.name, used_in_item[0][0]
				)
			)
		if self.reading_type == "Periodic" and self.billing_cycle and self.service_contract:
			billed = frappe.db.exists(
				"Monthly Bill",
				{
					"service_contract": self.service_contract,
					"billing_cycle": self.billing_cycle,
					"docstatus": 1,
				},
			)
			if billed:
				frappe.throw(
					_(
						"Cannot cancel Meter Reading {0} because Monthly Bill {1} is already submitted "
						"for Billing Cycle {2}."
					).format(self.name, billed, self.billing_cycle)
				)

		# Prevent breaking subsequent reading chronology
		later_filters = {
			"docstatus": 1,
			"name": ["!=", self.name],
			"reading_date": [">", self.reading_date],
		}
		if self.contract_service:
			later_filters["contract_service"] = self.contract_service
		else:
			later_filters["service_contract"] = self.service_contract
		later = frappe.db.exists("Meter Reading", later_filters)
		if later:
			frappe.throw(
				_("Cannot cancel Meter Reading {0} while newer reading {1} remains submitted.").format(
					self.name, later
				)
			)

	def _resolve_contract_service(self):
		"""Resolve and lock the Metered Contract Service and meter metadata."""
		if self.contract_service:
			cs = frappe.db.get_value(
				"Contract Service",
				self.contract_service,
				["service_contract", "service_type", "billing_basis", "meter_id", "meter_max_reading"],
				as_dict=True,
			)
			if not cs:
				frappe.throw(_("Contract Service {0} does not exist.").format(self.contract_service))
			if self.service_contract and self.service_contract != cs.service_contract:
				frappe.throw(
					_("Contract Service {0} belongs to Service Contract {1}, not {2}.").format(
						self.contract_service, cs.service_contract, self.service_contract
					)
				)
			self.service_contract = cs.service_contract
			self.service_type = cs.service_type
			if not self.meter_id:
				self.meter_id = cs.meter_id
			self.meter_max_reading = flt(cs.meter_max_reading or 0)
			return

		if not self.service_contract:
			frappe.throw(_("Service Contract or Contract Service is required."))

		contract_services = frappe.get_all(
			"Contract Service",
			filters={"service_contract": self.service_contract},
			fields=["name", "billing_basis", "service_type", "meter_id", "meter_max_reading", "status"],
		)
		metered_services = [cs for cs in contract_services if cs.billing_basis == "Metered"]

		if self.reading_type == "Periodic":
			if len(metered_services) == 1:
				cs = metered_services[0]
				self.contract_service = cs.name
				self.service_type = cs.service_type
				if not self.meter_id:
					self.meter_id = cs.meter_id
				self.meter_max_reading = flt(cs.meter_max_reading or 0)
				return
			frappe.throw(
				_("Periodic Meter Readings must specify a Metered Contract Service.")
			)

		# Operational readings support legacy unmigrated contracts with 0 Contract Service rows
		if not contract_services:
			contract_basis = frappe.db.get_value("Service Contract", self.service_contract, "billing_basis")
			if contract_basis != "Metered":
				frappe.throw(_("Meter Reading is only valid for Metered services."))
			if not self.meter_id:
				self.meter_id = frappe.db.get_value("Service Contract", self.service_contract, "meter_id")
			self.meter_max_reading = 0
			return

		if len(metered_services) == 1:
			cs = metered_services[0]
			self.contract_service = cs.name
			self.service_type = cs.service_type
			if not self.meter_id:
				self.meter_id = cs.meter_id
			self.meter_max_reading = flt(cs.meter_max_reading or 0)
			return

		frappe.throw(_("Specify the Contract Service for this Meter Reading."))

	def _validate_service_and_cycle_eligibility(self):
		"""Ensure the Contract Service supports Metered readings (currently or historically in cycle)."""
		if not self.contract_service:
			return
		cs = frappe.get_doc("Contract Service", self.contract_service)
		if cs.status == "Pending Activation" and self.reading_type == "Periodic":
			frappe.throw(
				_("Contract Service {0} is in Pending Activation and cannot accept Periodic readings.").format(
					cs.name
				)
			)

		if self.reading_type == "Periodic":
			if not self.billing_cycle:
				frappe.throw(_("Billing Cycle is mandatory for Periodic Meter Readings."))
			cycle = frappe.db.get_value(
				"Billing Cycle",
				self.billing_cycle,
				["docstatus", "start_date", "end_date"],
				as_dict=True,
			)
			if not cycle or cycle.docstatus == 2:
				frappe.throw(_("Billing Cycle {0} is invalid or cancelled.").format(self.billing_cycle))

			from qota.billing.engine import _reconstruct_service_days

			missing = frappe.db.sql(
				"""SELECT c.name, c.end_date FROM `tabBilling Cycle` c
				   WHERE c.docstatus != 2 AND c.end_date >= %s AND c.end_date < %s
				   AND NOT EXISTS (SELECT 1 FROM `tabMeter Reading` r
				       WHERE r.contract_service = %s AND r.billing_cycle = c.name
				         AND r.docstatus = 1 AND r.reading_type = 'Periodic')
				   ORDER BY c.end_date""",
				(cs.start_date, cycle.start_date, cs.name), as_dict=True,
			)
			for prior in missing:
				end = getdate(prior.end_date)
				active = _reconstruct_service_days(cs, end, end)
				if active and active[0]["billing_basis"] == "Metered":
					frappe.throw(_("Record the required periodic reading for earlier cycle {0} first.").format(prior.name))

			if cs.billing_basis != "Metered":
				had_metered_plan = any(
					h.billing_basis == "Metered"
					and getdate(h.effective_from) <= getdate(cycle.end_date)
					and (not h.effective_to or getdate(h.effective_to) >= getdate(cycle.start_date))
					for h in (cs.plan_history or [])
				)
				if not had_metered_plan:
					frappe.throw(
						_("Contract Service {0} was not Metered during Billing Cycle {1}.").format(
							cs.name, self.billing_cycle
						)
					)

	def _validate_reading_window_and_late_rules(self):
		"""Enforce reading window boundaries and late-reading authorization rules."""
		if self.reading_type != "Periodic":
			self.is_late_reading = 0
			return

		cycle = frappe.db.get_value(
			"Billing Cycle",
			self.billing_cycle,
			[
				"name",
				"end_date",
				"reading_window_days_applied",
				"reading_window_start",
				"reading_window_end",
				"docstatus",
			],
			as_dict=True,
		)
		if not cycle or cycle.docstatus == 2:
			frappe.throw(_("Billing Cycle {0} does not exist or is cancelled.").format(self.billing_cycle))

		window_days = cint(cycle.reading_window_days_applied or 0)
		window_start = getdate(cycle.reading_window_start or add_days(cycle.end_date, 1))
		window_end = getdate(cycle.reading_window_end or add_days(cycle.end_date, window_days))
		r_date = getdate(self.reading_date)

		if r_date < window_start:
			frappe.throw(
				_(
					"Early Reading Error: Ordinary readings for Billing Cycle {0} cannot be taken before {1}."
				).format(cycle.name, formatdate(window_start))
			)

		billed = frappe.db.exists(
			"Monthly Bill",
			{
				"service_contract": self.service_contract,
				"billing_cycle": self.billing_cycle,
				"docstatus": 1,
			},
		)
		if billed:
			frappe.throw(
				_(
					"Cannot enter a Periodic reading for Billing Cycle {0} because Monthly Bill {1} "
					"is already submitted for contract {2}."
				).format(cycle.name, billed, self.service_contract)
			)

		if r_date > window_end:
			self.is_late_reading = 1
			if not (self.exception_reason or "").strip():
				frappe.throw(
					_(
						"Late readings taken after the reading window ended ({0}) require an Exception Reason."
					).format(formatdate(window_end))
				)
		else:
			self.is_late_reading = 0

	def _check_chronology(self):
		"""Ensure readings do not move backwards in date relative to existing submitted readings."""
		filters = {
			"reading_date": [">", self.reading_date],
			"docstatus": 1,
			"name": ["!=", self.name or ""],
		}
		if self.contract_service:
			filters["contract_service"] = self.contract_service
		else:
			filters["service_contract"] = self.service_contract

		newer_reading = frappe.db.exists("Meter Reading", filters)
		if newer_reading:
			frappe.throw(
				_("Chronology Error: A newer reading already exists ({0}). Readings must stay chronological.").format(
					newer_reading
				)
			)

	def _check_duplicates(self):
		"""Prevent duplicate Periodic readings for the same Contract Service and Billing Cycle."""
		if self.reading_type == "Periodic" and self.billing_cycle:
			dup_filters = {
				"billing_cycle": self.billing_cycle,
				"reading_type": "Periodic",
				"docstatus": ["!=", 2],
				"name": ["!=", self.name or ""],
			}
			if self.contract_service:
				dup_filters["contract_service"] = self.contract_service
			else:
				dup_filters["service_contract"] = self.service_contract

			duplicate = frappe.db.exists("Meter Reading", dup_filters)
			if duplicate:
				frappe.throw(
					_("Duplicate Error: A Periodic reading ({0}) already exists for Billing Cycle {1}.").format(
						duplicate, self.billing_cycle
					)
				)

	def _get_prior_submitted_reading(self) -> dict | None:
		filters = {
			"docstatus": 1,
			"name": ["!=", self.name or ""],
			"reading_date": ["<=", self.reading_date],
		}
		if self.contract_service:
			filters["contract_service"] = self.contract_service
		else:
			filters["service_contract"] = self.service_contract

		rows = frappe.get_all(
			"Meter Reading",
			filters=filters,
			fields=["name", "reading_type", "current_reading", "reading_date", "meter_id"],
			order_by="reading_date desc, creation desc",
			limit=1,
		)
		return rows[0] if rows else None

	def _populate_previous_reading(self):
		"""Populate previous_reading cleanly across normal, initial, and replacement lifecycles."""
		curr = flt(self.current_reading)
		if curr < 0:
			frappe.throw(_("Current reading cannot be negative."))

		if self.reading_type in ("Initial", "Meter Replacement Initial"):
			prior = self._get_prior_submitted_reading()
			if self.reading_type == "Meter Replacement Initial" and prior and prior.reading_type != "Meter Replacement Final":
				frappe.throw(
					_(
						"Meter Replacement Initial requires a preceding submitted Meter Replacement Final "
						"reading (last submitted reading is {0}: {1})."
					).format(prior.name, prior.reading_type)
				)
			self.previous_reading = curr
			return

		prior = self._get_prior_submitted_reading()
		if prior is not None:
			self.previous_reading = flt(prior.current_reading)
			return

		if self.contract_service:
			self.previous_reading = flt(
				frappe.db.get_value("Contract Service", self.contract_service, "initial_reading") or 0
			)
		else:
			self.previous_reading = flt(
				frappe.db.get_value("Service Contract", self.service_contract, "start_reading") or 0
			)

	def _calculate_consumption(self):
		"""Compute m3 consumption, enforcing strict rollover checks (A3) on decreasing values."""
		curr = _dec(self.current_reading)
		prev = _dec(self.previous_reading)

		module = _dec(self.meter_max_reading)
		if min(prev, curr) < 0 or (module > 0 and max(prev, curr) >= module):
			frappe.throw(_("Readings must be nonnegative and strictly below the configured meter modulus."))
		if cint(self.is_rollover) and (curr >= prev or self.reading_type in ("Initial", "Meter Replacement Initial")):
			frappe.throw(_("Rollover requires a decreasing reading on the same meter."))

		if self.reading_type in ("Initial", "Meter Replacement Initial"):
			self.consumption = 0.0
			return

		if curr >= prev:
			self.consumption = float(curr - prev)
			return

		if not cint(self.is_rollover):
			frappe.throw(
				_(
					"Decreasing reading rejected ({0} < {1}). Enable Odometer Rollover with an Exception "
					"Reason only when the meter rolled over its maximum reading, or record a Meter Replacement."
				).format(float(curr), float(prev))
			)

		if not (self.exception_reason or "").strip():
			frappe.throw(_("Odometer Rollover requires a non-empty Exception Reason."))

		if module <= Decimal("0"):
			frappe.throw(
				_("Odometer Rollover requires a positive Meter Max Reading configured on the Contract Service.")
			)

		self.consumption = float((module - prev) + curr)
