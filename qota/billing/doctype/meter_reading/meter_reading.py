# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from decimal import Decimal

import frappe
from qota.billing.doctype.billing_year.billing_year import lock_calendar, open_year_filters, validate_open_service_interval
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, formatdate, getdate, now_datetime


from qota.common.transactions import block_document_rename
from qota.service_management.doctype.contract_service.contract_service import (
	ServiceHistoryIssueError,
	active_service_days,
)
from qota.common.transactions import block_finalized_document_trash


def _dec(val) -> Decimal:
	return Decimal(str(val if val is not None else 0))


def missing_meter_reading(metered_days, cycle_end, periodic_row, operational_rows):
	"""Return 'Periodic', 'Closing', or None when evaluating metered-day reading coverage."""
	if not metered_days or periodic_row:
		return None
	last_metered_day = max(day["date"] for day in metered_days)
	if last_metered_day == cycle_end:
		return "Periodic"
	closing_types = {"Suspension Cut", "Termination Final", "Meter Replacement Final"}
	if not any(
		row.reading_type in closing_types and getdate(row.reading_date) >= last_metered_day
		for row in operational_rows
	):
		return "Closing"
	return None


def record_operational_reading(
	*,
	service_contract: str,
	contract_service: str,
	reading_type: str,
	reading_date,
	current_reading,
	meter_id: str | None = None,
	exception_reason: str = "",
	is_rollover: int = 0,
) -> str:
	"""Owner entrypoint to insert and submit an operational Meter Reading (0 is valid)."""
	if current_reading is None or str(current_reading).strip() == "":
		frappe.throw(_("A meter reading value is required for {0}.").format(_(reading_type)))
	resolved_meter_id = meter_id
	if not resolved_meter_id:
		resolved_meter_id = frappe.db.get_value("Contract Service", contract_service, "meter_id")
	mr = frappe.get_doc(
		{
			"doctype": "Meter Reading",
			"service_contract": service_contract,
			"contract_service": contract_service,
			"reading_type": reading_type,
			"reading_date": str(getdate(reading_date)),
			"current_reading": flt(current_reading),
			"meter_id": resolved_meter_id,
			"is_rollover": cint(is_rollover),
			"exception_reason": (exception_reason or "").strip() or _(reading_type),
		}
	)
	mr.insert()
	mr.submit()
	return mr.name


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

	def check_if_latest(self):
		lock_calendar()
		return super().check_if_latest()

	def before_insert(self):
		lock_calendar()
		if not self.recorded_at:
			self.recorded_at = now_datetime()

	def validate(self):
		if self.reading_date:
			validate_open_service_interval(self.reading_date, self.reading_date)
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
		if self.reading_date:
			validate_open_service_interval(self.reading_date, self.reading_date)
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
				try:
					active = active_service_days(cs, end, end)
				except ServiceHistoryIssueError as exc:
					frappe.throw(exc.details)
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

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)


def on_contract_service_termination_validation(
	cs_doc,
	method=None,
	*,
	seal,
	contract,
	was_suspended: bool,
	was_active_metered: bool,
	eff_date,
	clean_reason: str,
	final_reading=None,
) -> None:
	"""Fail-closed reaction on Contract Service termination: record 1 Termination Final reading for Active Metered."""
	if not was_active_metered:
		seal.record("Meter Reading", ok=True)
		return

	if final_reading is None or str(final_reading).strip() == "":
		seal.record(
			"Meter Reading",
			ok=False,
			reason=_(
				"A closing meter reading is required to terminate Active Metered Contract Service {0}."
			).format(cs_doc.name),
		)
		return

	# Ensure no duplicate Termination Final reading already exists for this date/service
	existing = frappe.db.exists(
		"Meter Reading",
		{
			"contract_service": cs_doc.name,
			"reading_type": "Termination Final",
			"reading_date": str(eff_date),
			"docstatus": 1,
		},
	)
	if existing:
		seal.record(
			"Meter Reading",
			ok=False,
			reason=_("A Termination Final Meter Reading ({0}) already exists for Contract Service {1}.").format(
				existing, cs_doc.name
			),
		)
		return

	mr_name = record_operational_reading(
		service_contract=cs_doc.service_contract,
		contract_service=cs_doc.name,
		reading_type="Termination Final",
		reading_date=eff_date,
		current_reading=final_reading,
		meter_id=cs_doc.meter_id,
		exception_reason=clean_reason,
	)
	seal.record("Meter Reading", ok=True, summary={"meter_reading": mr_name})


def count_pending_periodic_readings() -> dict | None:
	"""Count permission-scoped (Contract Service, Billing Cycle) pairs awaiting a periodic reading."""
	from collections import defaultdict

	from qota.billing.periods import (
		BILLED,
		EXCLUDED,
		BillingIssueError,
		ContractPeriodEvidence,
		billing_period,
	)
	from qota.common.dates import local_today
	from qota.common.home import can_read_fields, read_rows

	def _complete(doctype, fields, filters):
		if not can_read_fields(doctype, fields):
			return None
		rows = read_rows(doctype, fields, filters, order_by=None, limit_page_length=0)
		return rows

	cycle_fields = (
		"name",
		"fiscal_year",
		"fiscal_month",
		"start_date",
		"end_date",
		"billing_basis",
		"reading_window_days_applied",
		"reading_window_start",
		"earliest_billing_date",
		"docstatus",
		"status",
		"is_transition_cycle",
	)
	cycles = read_rows(
		"Billing Cycle",
		cycle_fields,
		{
			"docstatus": ["!=", 2],
			"reading_window_days_applied": [">", 0],
			"reading_window_start": ["<=", local_today()],
		},
		order_by="end_date, name",
		limit_page_length=0,
	)
	if cycles is None:
		return None
	years = read_rows("Billing Year", ("name",), open_year_filters(), limit_page_length=0, order_by=None)
	if years is None:
		return None
	open_years = {row.name for row in years}
	cycles = [cycle for cycle in cycles if cycle.fiscal_year in open_years]
	if not cycles:
		return {"count": 0, "services": [], "cycle": None}

	contracts = read_rows(
		"Service Contract",
		("name", "start_date"),
		{"docstatus": 1, "status": ["in", ["Active", "Suspended"]], "start_date": ["<=", cycles[-1].end_date]},
		order_by="name",
		limit_page_length=0,
	)
	if contracts is None:
		return None
	names = [row.name for row in contracts]
	if not names:
		return {"count": 0, "services": [], "cycle": None}

	contract_filters = {"service_contract": ["in", names]}
	bills = _complete(
		"Monthly Bill",
		("name", "service_contract", "billing_cycle", "docstatus", "fiscal_year", "fiscal_month", "start_date", "end_date"),
		{**contract_filters, "docstatus": 1},
	)
	services = _complete(
		"Contract Service",
		(
			"name",
			"service_contract",
			"status",
			"activation_date",
			"end_date",
			"has_ambiguous_history",
			"ambiguity_notes",
			"service_category",
			"billing_basis",
			"meter_id",
		),
		contract_filters,
	)
	if bills is None or services is None:
		return None

	svc_names = [s.name for s in services]
	history_by_svc = defaultdict(list)
	if svc_names:
		if not can_read_fields(
			"Contract Service History",
			(
				"parent",
				"sequence_no",
				"event_type",
				"is_accredited",
				"operational_status",
				"effective_from",
				"effective_to",
				"service_category",
				"requires_individual_rate",
				"billing_basis",
				"meter_id",
			),
		):
			return None
		hist_rows = frappe.get_all(
			"Contract Service History",
			filters={"parenttype": "Contract Service", "parentfield": "plan_history", "parent": ["in", svc_names]},
			fields=[
				"parent",
				"sequence_no",
				"event_type",
				"is_accredited",
				"operational_status",
				"effective_from",
				"effective_to",
				"service_category",
				"requires_individual_rate",
				"billing_basis",
				"meter_id",
			],
			order_by="sequence_no asc",
		)
		for row in hist_rows:
			history_by_svc[row.parent].append(row)
	for svc in services:
		svc.plan_history = history_by_svc[svc.name]

	exclusions = []
	if frappe.db.exists("DocType", "Billing Regularization"):
		if not can_read_fields("Billing Regularization", ("name", "docstatus", "mode")) or not can_read_fields(
			"Billing Regularization Item",
			("parent", "service_contract", "billing_cycle", "billing_year", "fiscal_month", "result"),
		):
			return None
		regs = read_rows(
			"Billing Regularization",
			("name",),
			{"docstatus": 1, "mode": "Period Exclusion"},
			order_by=None,
			limit_page_length=0,
		)
		if regs is None:
			return None
		if regs:
			ex_rows = frappe.get_all(
				"Billing Regularization Item",
				filters={
					"parenttype": "Billing Regularization",
					"parent": ["in", [r.name for r in regs]],
					"service_contract": ["in", names],
					"result": "Processed",
				},
				fields=["parent as name", "service_contract", "billing_cycle", "billing_year as fiscal_year", "fiscal_month"],
			)
			exclusions = ex_rows

	by_bill = defaultdict(list)
	for b in bills:
		by_bill[b.service_contract].append(b)
	by_excl = defaultdict(list)
	for ex in exclusions:
		by_excl[ex.service_contract].append(ex)
	by_svc = defaultdict(list)
	for s in services:
		by_svc[s.service_contract].append(s)

	evidence = {
		n: ContractPeriodEvidence(
			n, bills=by_bill[n], exclusions=by_excl[n], services=by_svc[n], consumption=[]
		)
		for n in names
	}

	metered = {}
	for cycle in cycles:
		period = billing_period(
			cycle.start_date, cycle.end_date, cycle=cycle.name, year=cycle.fiscal_year, month=cycle.fiscal_month
		)
		for contract in contracts:
			if contract.start_date > cycle.end_date:
				continue
			proof = evidence[contract.name]
			if proof.classify(period, existing_only=True)["state"] in (BILLED, EXCLUDED):
				continue
			try:
				days = {
					svc.name: active_service_days(svc, cycle.start_date, cycle.end_date) for svc in proof.services
				}
			except (BillingIssueError, ServiceHistoryIssueError):
				return None
			bases = {day["billing_basis"] for active in days.values() for day in active}
			if cycle.billing_basis not in ("All", "", None) and bases != {cycle.billing_basis}:
				continue
			for name, active in days.items():
				metered_days = [day for day in active if day["billing_basis"] == "Metered"]
				if metered_days:
					metered[(name, cycle.name)] = (cycle, metered_days)

	if not metered:
		return {"count": 0, "services": [], "cycle": None}

	mr_filters = {"contract_service": ["in", sorted({name for name, _ in metered})], "docstatus": 1}
	mr_fields = ("contract_service", "reading_type", "billing_cycle", "reading_date")
	periodic = _complete(
		"Meter Reading",
		mr_fields,
		{**mr_filters, "billing_cycle": ["in", [cycle.name for cycle in cycles]], "reading_type": "Periodic"},
	)
	operational = _complete(
		"Meter Reading",
		mr_fields,
		{
			**mr_filters,
			"reading_type": ["!=", "Periodic"],
			"reading_date": ["between", [cycles[0].start_date, cycles[-1].end_date]],
		},
	)
	if periodic is None or operational is None:
		return None

	periodic_set = {(row.contract_service, row.billing_cycle) for row in periodic}
	op_by_svc = defaultdict(list)
	for row in operational:
		op_by_svc[row.contract_service].append(row)

	missing = []
	for key, (cycle, days) in metered.items():
		name, _ = key
		closing = [row for row in op_by_svc[name] if cycle.start_date <= row.reading_date <= cycle.end_date]
		if missing_meter_reading(days, cycle.end_date, key in periodic_set, closing):
			missing.append(key)

	missing_cycles = {cycle for _, cycle in missing}
	return {
		"count": len(missing),
		"services": sorted({name for name, _ in missing}),
		"cycle": next(iter(missing_cycles)) if len(missing_cycles) == 1 else None,
	}


@frappe.whitelist(methods=["GET"])
def preview_meter_consumption(
	current_reading, previous_reading, meter_max_reading, reading_type, is_rollover=0, exception_reason=None,
) -> dict:
	"""Preview the consumption calculation using the same checks as a saved reading."""
	if not (frappe.has_permission("Meter Reading", "create") or frappe.has_permission("Meter Reading", "write")):
		raise frappe.PermissionError
	doc = frappe.new_doc("Meter Reading")
	doc.update({
		"current_reading": current_reading, "previous_reading": previous_reading,
		"meter_max_reading": meter_max_reading, "reading_type": reading_type,
		"is_rollover": is_rollover, "exception_reason": exception_reason,
	})
	muted = frappe.flags.mute_messages
	frappe.flags.mute_messages = True
	try:
		doc._calculate_consumption()
	except frappe.ValidationError as error:
		return {"consumption": None, "description": str(error)}
	finally:
		frappe.flags.mute_messages = muted
	return {
		"consumption": doc.consumption,
		"description": _("Calculated via odometer rollover.") if cint(doc.is_rollover) else "",
	}


def verify_historical_billed_consumption(
	contract_service: str,
	reading_names: list[str],
	expected_consumption: Decimal,
) -> tuple[bool, Decimal]:
	"""Owner verification that submitted Meter Readings substantiate historical billed consumption."""
	readings = frappe.get_all(
		"Meter Reading",
		filters={
			"name": ["in", reading_names],
			"docstatus": 1,
			"contract_service": contract_service,
		},
		fields=["name", "consumption"],
	)
	consumption = sum((Decimal(str(row.consumption or 0)) for row in readings), Decimal(0))
	if len(readings) != len(reading_names) or consumption != expected_consumption:
		return False, consumption
	return True, consumption


@frappe.whitelist(methods=["GET"])
def get_meter_reading_defaults(contract_service: str) -> dict:
	"""Owner projection returning Contract Service meter attributes and prior reading defaults."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	if not (frappe.has_permission("Meter Reading", "create") or frappe.has_permission("Meter Reading", "write")):
		raise frappe.PermissionError
	cs_name = (contract_service or "").strip()
	if not cs_name:
		return {}
	frappe.has_permission("Contract Service", "read", doc=cs_name, throw=True)
	cs = frappe.db.get_value(
		"Contract Service",
		cs_name,
		["service_contract", "service_type", "meter_id", "initial_reading", "meter_max_reading"],
		as_dict=True,
	)
	if not cs:
		return {}
	from qota.common.home import can_read_fields

	if not can_read_fields("Contract Service", cs.keys()):
		raise frappe.PermissionError
	prior = frappe.get_all(
		"Meter Reading",
		filters={"contract_service": cs_name, "docstatus": 1},
		fields=["name", "current_reading"],
		order_by="reading_date desc, creation desc",
		limit=1,
	)
	if prior:
		frappe.has_permission("Meter Reading", "read", doc=prior[0].name, throw=True)
		if not can_read_fields("Meter Reading", ["current_reading", "reading_date", "contract_service"]):
			raise frappe.PermissionError
	prev_reading = flt(prior[0].current_reading) if prior else flt(cs.initial_reading or 0)
	return {
		"service_contract": cs.service_contract or "",
		"service_type": cs.service_type or "",
		"meter_id": cs.meter_id or "",
		"meter_max_reading": flt(cs.meter_max_reading or 0),
		"previous_reading": prev_reading,
	}


def annual_consumption(contracts):
	return frappe.db.sql(
		"""SELECT name, service_contract, reading_date, billing_cycle, consumption
		FROM `tabMeter Reading` WHERE docstatus=1 AND consumption>0 AND service_contract IN %s
		ORDER BY name LOCK IN SHARE MODE""", (contracts,), as_dict=True) if contracts else []
