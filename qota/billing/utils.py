# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""One-way RPC adapter delegating Billing UI endpoints to Billing Cycle and Monthly Bill."""

from __future__ import annotations

import frappe

from qota.billing.doctype.billing_cycle.billing_cycle import (
	generate_bills_and_link_advances as _generate_bills_and_link_advances,
	generate_bills_for_periods as _generate_bills_for_periods,
	get_billing_gaps as _get_billing_gaps,
	get_missing_periods_for_contract as _get_missing_periods_for_contract,
	get_next_cycle_defaults as _get_next_cycle_defaults,
)
from qota.billing.doctype.monthly_bill.monthly_bill import (
	get_annual_payment_projection as _get_annual_payment_projection,
	get_monthly_billing_breakdown as _get_monthly_billing_breakdown,
)


@frappe.whitelist(methods=["GET", "POST"])
def get_monthly_billing_breakdown(contract_name, billing_month, billing_year, start_date, end_date, billing_cycle=None):
	return _get_monthly_billing_breakdown(
		contract_name=contract_name,
		billing_month=billing_month,
		billing_year=billing_year,
		start_date=start_date,
		end_date=end_date,
		billing_cycle=billing_cycle,
	)


@frappe.whitelist(methods=["GET", "POST"])
def get_annual_payment_projection(contract_name: str, billing_year: str) -> dict:
	return _get_annual_payment_projection(contract_name=contract_name, billing_year=billing_year)


@frappe.whitelist(methods=["GET", "POST"])
def get_next_cycle_defaults() -> dict:
	return _get_next_cycle_defaults()


@frappe.whitelist(methods=["GET", "POST"])
def get_billing_gaps():
	return _get_billing_gaps()


@frappe.whitelist(methods=["POST"])
def generate_bills_and_link_advances(gap_list):
	return _generate_bills_and_link_advances(gap_list)


@frappe.whitelist(methods=["GET", "POST"])
def get_missing_periods_for_contract(contract, from_date, to_date):
	return _get_missing_periods_for_contract(contract, from_date, to_date)


@frappe.whitelist(methods=["POST"])
def generate_bills_for_periods(contract, periods):
	return _generate_bills_for_periods(contract, periods)


def _annual_evidence(year):
	from qota.billing.doctype.billing_cycle.billing_cycle import billing_periods_between
	from qota.billing.doctype.billing_regularization.billing_regularization import annual_effects
	from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum, get_institutional_currency
	from qota.billing.doctype.meter_reading.meter_reading import annual_consumption
	from qota.billing.doctype.monthly_bill.monthly_bill import annual_bills
	from qota.billing.periods import annual_pairs
	from qota.service_management.doctype.contract_service.contract_service import annual_services
	from qota.service_management.doctype.service_contract.service_contract import annual_contracts

	calendar = billing_periods_between(year.start_date, year.end_date, include_ordinary=True)
	end = max([year.end_date] + [p["end_date"] for p in calendar])
	contracts = annual_contracts(year.start_date, end)
	start = min([year.start_date] + [c.start_date for c in contracts])
	if start < year.start_date:
		calendar = billing_periods_between(start, year.end_date, include_ordinary=True)
	keys = [c.name for c in contracts]
	services = annual_services(keys)
	consumption = annual_consumption(keys)
	effects = annual_effects({year.name} | {p["year"] for p in calendar if p["scope"] == "Open"})
	bills = annual_bills(year.name, start, end)
	pairs = annual_pairs(contracts, calendar, bills, effects, services, consumption)
	from qota.common.transactions import canonical_payload_digest

	return dict(periods=calendar, pairs=pairs, bills=bills, effects=[r for r in effects if r.fiscal_year == year.name],
		history=canonical_payload_digest([contracts, services, consumption]),
		currency=get_institutional_currency(), precision=get_currency_quantum()[1])


@frappe.whitelist(methods=["POST"])
def review_billing_year(name: str, offset: int = 0):
	from qota.billing.doctype.billing_year.billing_year import review_year

	return review_year(name, _annual_evidence, offset=offset)


@frappe.whitelist(methods=["POST"])
def close_billing_year(name: str, revision: str, confirmed: int):
	from qota.billing.doctype.billing_year.billing_year import review_year

	if str(confirmed) != "1":
		raise frappe.PermissionError
	return review_year(name, _annual_evidence, revision=revision, confirmed=True)
