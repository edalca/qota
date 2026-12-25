"""Migrate historical billing cycles, meter readings, and monthly bill item links."""

import re
from collections import defaultdict

import frappe
from frappe.utils import add_days, cint, getdate

from qota.patches.v16_11_0_legacy_history import pending, require
from qota.patches.v16_11_0_migrate_contracts_to_contract_services import (
	fee_key,
	fee_rows,
	service_catalog,
	source_settings,
)

_DAYS_SUFFIX_RE = re.compile(r"\s*\(\d+\s+(?:days|días|dias)\)\s*$", re.IGNORECASE)
_PRIMARY_EXACT_KEYS = {
	"cistern fee",
	"cargo por cisterna",
	"cuota de cisterna",
	"tarifa de cisterna",
}
_PRIMARY_PREFIX_KEYS = (
	"fixed charge (up to ",
	"cargo fijo (",
	"excess:",
	"excedente:",
)
_DISCOUNT_PREFIX_KEYS = (
	"applied discounts",
	"descuentos aplicados",
)


def _existing_cycles():
	if not frappe.db.has_table("Billing Cycle"):
		return
	for cycle in frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": 1},
		fields=["name", "start_date", "end_date", "applied_cycle_start_day"],
	):
		require(
			cycle.start_date and cycle.end_date and cycle.start_date <= cycle.end_date,
			f"Historical Billing Cycle {cycle.name} lacks a verified date range.",
		)
		if not cycle.applied_cycle_start_day:
			frappe.db.set_value(
				"Billing Cycle",
				cycle.name,
				{
					"applied_cycle_start_day": getdate(cycle.start_date).day,
					"reading_window_days_applied": 0,
					"reading_window_start": add_days(cycle.end_date, 1),
					"reading_window_end": cycle.end_date,
					"earliest_billing_date": add_days(cycle.end_date, 1),
				},
				update_modified=False,
			)


def _resolve_reading_cycle(reading_date, contract_bills, cycles, default_window):
	r_date = getdate(reading_date)
	bill_cycles = [
		b.billing_cycle
		for b in contract_bills
		if b.billing_cycle
		and b.start_date
		and b.end_date
		and getdate(b.start_date) <= r_date <= getdate(b.end_date)
	]
	unique_bill_cycles = list(dict.fromkeys(bill_cycles))
	if len(unique_bill_cycles) == 1:
		return unique_bill_cycles[0]

	direct = [
		c.name
		for c in cycles
		if c.start_date and c.end_date and getdate(c.start_date) <= r_date <= getdate(c.end_date)
	]
	if len(direct) == 1:
		return direct[0]

	window_matches = []
	for c in cycles:
		if not c.end_date:
			continue
		end_dt = getdate(c.end_date)
		win_days = max(cint(c.reading_window_days_applied or 0), default_window)
		if win_days > 0 and end_dt < r_date <= add_days(end_dt, win_days):
			window_matches.append(c.name)
	if len(window_matches) == 1:
		return window_matches[0]
	return None


def _migrate_meter_readings(water: str, settings: dict):
	if not frappe.db.has_table("Meter Reading"):
		return
	readings = frappe.db.sql(
		"""
		SELECT name, service_contract, contract_service, service_type, billing_cycle,
		       reading_type, reading_date, recorded_at, meter_id, docstatus, creation
		FROM `tabMeter Reading`
		WHERE COALESCE(contract_service, '') = ''
		   OR COALESCE(service_type, '') = ''
		   OR COALESCE(reading_type, '') = ''
		   OR recorded_at IS NULL
		ORDER BY reading_date DESC, creation DESC, name DESC
		""",
		as_dict=True,
	)
	if not readings:
		return

	primary_services = {
		row.service_contract: row
		for row in frappe.get_all(
			"Contract Service",
			filters={"service_type": water},
			fields=["name", "service_contract", "meter_id"],
		)
	}
	contract_docstatus = dict(frappe.get_all("Service Contract", fields=["name", "docstatus"], as_list=True))
	cycles = frappe.get_all(
		"Billing Cycle",
		filters={"docstatus": ["!=", 2]},
		fields=["name", "start_date", "end_date", "reading_window_days_applied"],
		order_by="start_date asc, name asc",
	)
	bills_by_contract = defaultdict(list)
	for bill in frappe.get_all(
		"Monthly Bill",
		filters={"docstatus": 1, "billing_cycle": ["is", "set"]},
		fields=["service_contract", "billing_cycle", "start_date", "end_date"],
	):
		bills_by_contract[bill.service_contract].append(bill)

	default_window = max(cint(settings.get("reading_window_days") or 5), 0)

	existing_periodic_slots = set(
		frappe.db.sql(
			"""
			SELECT contract_service, billing_cycle
			FROM `tabMeter Reading`
			WHERE docstatus = 1
			  AND reading_type = 'Periodic'
			  AND COALESCE(contract_service, '') != ''
			  AND COALESCE(billing_cycle, '') != ''
			"""
		)
	)

	for row in readings:
		cs = primary_services.get(row.service_contract)
		if not cs:
			require(
				cint(row.docstatus) != 1 or cint(contract_docstatus.get(row.service_contract)) != 1,
				f"Submitted Meter Reading {row.name} lacks a migrated primary Contract Service.",
			)
			updates = {
				"service_type": row.service_type or water,
				"reading_type": row.reading_type or "Periodic",
				"recorded_at": row.recorded_at or row.creation,
			}
			frappe.db.set_value("Meter Reading", row.name, updates, update_modified=False)
			continue

		reading_type = row.reading_type or "Periodic"
		cycle_name = row.billing_cycle
		if not cycle_name and row.reading_date and reading_type == "Periodic":
			candidate = _resolve_reading_cycle(
				row.reading_date, bills_by_contract[row.service_contract], cycles, default_window
			)
			if candidate:
				slot = (cs.name, candidate)
				if cint(row.docstatus) != 1 or slot not in existing_periodic_slots:
					cycle_name = candidate
					if cint(row.docstatus) == 1:
						existing_periodic_slots.add(slot)
		elif cycle_name and cint(row.docstatus) == 1 and reading_type == "Periodic":
			existing_periodic_slots.add((cs.name, cycle_name))

		updates = {
			"contract_service": row.contract_service or cs.name,
			"service_type": row.service_type or water,
			"reading_type": reading_type,
			"recorded_at": row.recorded_at or row.creation,
		}
		if not row.meter_id and cs.meter_id:
			updates["meter_id"] = cs.meter_id
		if cycle_name and not row.billing_cycle:
			updates["billing_cycle"] = cycle_name
		frappe.db.set_value("Meter Reading", row.name, updates, update_modified=False)


def _link_identified_items(water: str, settings: dict):
	if not frappe.db.has_table("Monthly Bill Item"):
		return
	label = (settings.get("water_service_label") or "").strip()
	label_key = fee_key(label) if label else ""

	extra_key_to_st = {}
	for key, meta in (settings.get("extra_services") or {}).items():
		if meta and meta.get("service_type"):
			extra_key_to_st[key] = meta["service_type"]
	catalog = service_catalog()
	for row in fee_rows():
		key = fee_key(row.description)
		if key and key not in extra_key_to_st:
			title = " ".join((row.description or "").split())
			if title in catalog:
				extra_key_to_st[key] = catalog[title]

	services_by_contract_type = defaultdict(list)
	for cs in frappe.get_all("Contract Service", fields=["name", "service_contract", "service_type"]):
		services_by_contract_type[(cs.service_contract, cs.service_type)].append(cs.name)

	items = frappe.db.sql(
		"""
		SELECT i.name, i.description, i.amount, b.service_contract
		FROM `tabMonthly Bill Item` i
		JOIN `tabMonthly Bill` b ON b.name = i.parent AND i.parenttype = 'Monthly Bill'
		WHERE COALESCE(i.contract_service, '') = ''
		""",
		as_dict=True,
	)

	links = {}
	for item in items:
		if item.amount is None or item.amount < 0:
			continue
		raw_desc = (item.description or "").strip()
		if not raw_desc:
			continue
		clean_desc = _DAYS_SUFFIX_RE.sub("", raw_desc).strip()
		norm = fee_key(clean_desc)
		if not norm or any(norm.startswith(prefix) for prefix in _DISCOUNT_PREFIX_KEYS):
			continue

		matched_st = None
		if (
			(label_key and (norm == label_key or norm.startswith(f"{label_key} (")))
			or norm in _PRIMARY_EXACT_KEYS
			or any(norm.startswith(prefix) for prefix in _PRIMARY_PREFIX_KEYS)
		):
			matched_st = water
		elif norm in extra_key_to_st:
			matched_st = extra_key_to_st[norm]

		if not matched_st:
			continue
		candidates = services_by_contract_type.get((item.service_contract, matched_st)) or []
		if len(candidates) != 1:
			continue
		links[item.name] = {"contract_service": candidates[0], "service_type": matched_st}
	if links:
		frappe.db.bulk_update("Monthly Bill Item", links, update_modified=False)


def execute():
	if not pending():
		return
	_existing_cycles()
	settings = source_settings()
	water_label = (settings.get("water_service_label") or "").strip()
	catalog = service_catalog()
	water = settings.get("primary_service_type") or (catalog.get(water_label) if water_label else None)
	if not water:
		return
	_migrate_meter_readings(water, settings)
	_link_identified_items(water, settings)
