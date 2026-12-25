"""Expand legacy rates, cistern pricing, additional recurring fees, and discount rules."""

from collections import defaultdict

import frappe
from frappe.utils import cint, getdate

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.patches.v16_11_0_legacy_history import insert_history, pending, require, stable_id
from qota.patches.v16_11_0_migrate_contracts_to_contract_services import (
	fee_key,
	fee_rows,
	service_catalog,
	source_settings,
)
from qota.service_management.doctype.service_type.service_type import (
	record_controlled_historical_policy_revision,
)


def _create_standard_flat_rate(source, service_type, category, amount, *, suffix, quantum):
	amount_dec = to_decimal(amount, quantum)
	values = {
		"rate_name": suffix,
		"service_type": service_type,
		"service_category": category,
		"contract_service": None,
		"service_contract": None,
		"rate_scope": "Standard",
		"effective_from": source.effective_from,
		"billing_basis": "Flat Rate",
		"flat_rate_price": float(amount_dec),
		"status": "Active",
		"docstatus": 1,
	}
	name = stable_id("SVT", service_type, category, None, source.effective_from)
	stored = frappe.db.get_value("Service Rate", name, list(values), as_dict=True)
	if stored:
		for key, val in values.items():
			if key == "flat_rate_price":
				require(
					to_decimal(stored[key], quantum) == amount_dec,
					f"Conflicting migrated rate amount on {name}.",
				)
			else:
				require(stored[key] == val, f"Conflicting migrated rate field {key} on {name}.")
		return
	insert_history("Service Rate", name, values, source)


def _migrate_discount_rules(water: str, settings: dict, cistern_map: dict):
	if not frappe.db.has_table("Discount Rule") or not frappe.db.has_column(
		"Discount Rule", "requires_cistern"
	):
		return

	category_allow_discounts = settings.get("category_allow_discounts") or {}
	legacy_bases = list(
		settings.get("legacy_base_categories")
		or sorted(set(frappe.get_all("Service Category", pluck="name")) - set(cistern_map.values()))
	)

	rules = frappe.db.sql(
		"""
		SELECT name, discount_name, is_active, condition_type, minimum_age, maximum_age,
		       requires_cistern, discount_type, fixed_amount, discount_percentage, description,
		       creation, modified, owner, modified_by
		FROM `tabDiscount Rule`
		WHERE requires_cistern IN ('Yes', 'No')
		ORDER BY creation, name
		""",
		as_dict=True,
	)

	for rule in rules:
		if rule.requires_cistern == "Yes":
			targets = [
				cistern_map[base]
				for base in sorted(cistern_map)
				if cint(category_allow_discounts.get(base, 1)) == 1
			]
			if not targets:
				targets = [cistern_map[base] for base in sorted(cistern_map)]
		else:
			targets = [
				base for base in sorted(legacy_bases) if cint(category_allow_discounts.get(base, 1)) == 1
			]
			if not targets:
				targets = sorted(legacy_bases)

		if not targets:
			frappe.db.set_value(
				"Discount Rule",
				rule.name,
				{"requires_cistern": "Irrelevant", "is_active": 0},
				update_modified=False,
			)
			continue

		frappe.db.set_value(
			"Discount Rule",
			rule.name,
			{
				"application_scope": "Service",
				"service_type": water,
				"service_category": targets[0],
				"requires_cistern": "Irrelevant",
			},
			update_modified=False,
		)

		for extra_category in targets[1:]:
			clone_name = stable_id("DRULE", rule.name, extra_category)
			require(
				not frappe.db.exists("Discount Rule", clone_name), "Migrated discount identity collision."
			)
			insert_history(
				"Discount Rule",
				clone_name,
				{
					"discount_name": f"{rule.discount_name} ({extra_category})",
					"is_active": rule.is_active,
					"condition_type": rule.condition_type,
					"minimum_age": rule.minimum_age,
					"maximum_age": rule.maximum_age,
					"requires_cistern": "Irrelevant",
					"discount_type": rule.discount_type,
					"fixed_amount": rule.fixed_amount,
					"discount_percentage": rule.discount_percentage,
					"description": rule.description,
					"application_scope": "Service",
					"service_type": water,
					"service_category": extra_category,
				},
				rule,
			)
			if rule.condition_type == "Manual Tag" and frappe.db.has_table("Benefit Discount"):
				benefits = frappe.db.sql(
					"""
					SELECT bd.name
					FROM `tabBenefit Discount` bd
					JOIN `tabService Contract` sc ON sc.name = bd.service_contract
					WHERE bd.discount_rule = %s
					  AND sc.service_category = %s
					""",
					(rule.name, extra_category),
					pluck=True,
				)
				for bd_name in benefits:
					frappe.db.set_value(
						"Benefit Discount", bd_name, "discount_rule", clone_name, update_modified=False
					)


def execute():
	if not pending():
		return
	settings = source_settings()
	water_label = (settings.get("water_service_label") or "").strip()
	catalog = service_catalog()
	water = settings.get("primary_service_type") or (catalog.get(water_label) if water_label else None)
	if not water:
		return

	quantum, _precision = get_currency_quantum()
	cistern_map = dict(settings.get("cistern_map") or {})
	extra_services = dict(settings.get("extra_services") or {})

	old_rates = frappe.db.sql(
		"""
		SELECT name, rate_name, service_category, billing_basis, effective_from, flat_rate_price,
		       cistern_fee, docstatus, creation, modified, owner, modified_by, rate_scope, contract_service
		FROM `tabService Rate`
		WHERE name NOT LIKE 'SVT-MIG-%'
		ORDER BY effective_from, name
		""",
		as_dict=True,
	)
	sources = {row.name: row for row in old_rates}

	for source in old_rates:
		require(
			source.effective_from
			and source.service_category
			and source.billing_basis in ("Flat Rate", "Metered"),
			f"Incomplete historical Service Rate {source.name}.",
		)
		if source.rate_scope == "Individual":
			continue
		changes = {"rate_scope": "Standard", "service_type": water}
		if source.billing_basis == "Metered":
			changes["metered_calculation_method"] = "Progressive Tiered"
		elif cint(source.docstatus) == 1 and source.service_category in cistern_map:
			cistern_category = cistern_map[source.service_category]
			combined = to_decimal(source.flat_rate_price, quantum) + to_decimal(source.cistern_fee, quantum)
			_create_standard_flat_rate(
				source,
				water,
				cistern_category,
				combined,
				suffix=f"{source.rate_name} - {cistern_category}",
				quantum=quantum,
			)
		frappe.db.set_value("Service Rate", source.name, changes, update_modified=False)

	extras_by_key = defaultdict(list)
	for row in fee_rows():
		key = fee_key(row.description)
		if key:
			extras_by_key[key].append(row)

	for key, rows in sorted(extras_by_key.items()):
		meta = extra_services.get(key)
		require(
			meta and meta.get("service_type"), f"Missing migrated Service Type for recurring concept '{key}'."
		)
		service_type = meta["service_type"]
		title = meta["title"]

		seen_amounts = {}
		eligibility_by_date = defaultdict(list)
		for row in rows:
			original = sources.get(row.rate)
			if not original or original.contract_service:
				continue
			base_category = original.service_category
			eff_date = getdate(row.effective_from)
			amount_dec = to_decimal(row.amount, quantum)
			slot = (base_category, eff_date)
			if slot in seen_amounts:
				require(
					seen_amounts[slot] == amount_dec,
					f"Conflicting standard recurring rates for '{title}' in category '{base_category}' on {eff_date}.",
				)
			else:
				seen_amounts[slot] = amount_dec

			eligibility_by_date[eff_date].append(cint(row.allow_discounts))

			target_categories = [base_category]
			if base_category in cistern_map:
				target_categories.append(cistern_map[base_category])

			for category_name in target_categories:
				if not frappe.db.exists(
					"Service Category Member", {"parent": category_name, "service_type": service_type}
				):
					continue
				_create_standard_flat_rate(
					original,
					service_type,
					category_name,
					amount_dec,
					suffix=f"{title} - {category_name} {eff_date.year}",
					quantum=quantum,
				)

		previous = None
		for eff_date in sorted(eligibility_by_date):
			eligible = max(eligibility_by_date[eff_date])
			if (
				previous is not None
				and eligible != previous
				and not frappe.db.exists(
					"Service Type Policy Revision",
					{"service_type": service_type, "effective_from": eff_date},
				)
			):
				record_controlled_historical_policy_revision(
					service_type,
					str(eff_date),
					eligible,
					"Full Charge",
					change_reason="Preserve the historical recurring service discount policy.",
				)
			previous = eligible

	_migrate_discount_rules(water, settings, cistern_map)

	max_sub = max(cint(settings.get("max_discounts_per_subscriber") or 0), 1)
	frappe.db.set_single_value("Billing Settings", "max_discounts_per_subscriber", max_sub)
	if settings.get("max_discounts_per_connection") is not None:
		frappe.db.set_single_value(
			"Billing Settings",
			"max_discounts_per_connection",
			cint(settings["max_discounts_per_connection"]),
		)
	for field in ("contract_discount_selection_priority", "benefit_selection_priority"):
		value = (settings.get(field) or "").strip() or "Highest"
		frappe.db.set_single_value("Billing Settings", field, value)
