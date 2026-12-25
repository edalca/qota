# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from decimal import Decimal, ROUND_HALF_UP

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt

from qota.common.money import reconcile_additive_largest_remainder
from qota.service_management.doctype.service_category.service_category import require_category_member


def _dec(val) -> Decimal:
	return Decimal(str(val if val is not None else 0))


def _qround(val: Decimal, quantum: Decimal = Decimal("0.01")) -> Decimal:
	return val.quantize(quantum, rounding=ROUND_HALF_UP)


def _service_discount_amounts(lines: list[dict], rules: list[dict], quantum: Decimal) -> list[Decimal]:
	"""Apply service percentages on their common base, then each fixed rule once per service."""
	gross = [_qround(_dec(line["gross_amount"]), quantum) for line in lines]
	discounts = [Decimal(0)] * len(lines)
	groups = {}
	for i, line in enumerate(lines):
		if cint(line.get("allow_discounts")) and gross[i] > 0:
			groups.setdefault(line.get("contract_service") or i, []).append(i)

	service_rules = [r for r in rules if r.get("application_scope") == "Service"]
	for indices in groups.values():
		percentages = {i: Decimal(0) for i in indices}
		fixed = []
		for rule in service_rules:
			matching = [
				i
				for i in indices
				if all(
					not rule.get(field) or rule[field] == lines[i].get(field)
					for field in ("service_type", "service_category")
				)
			]
			if rule["discount_type"] == "Percentage":
				for i in matching:
					percentages[i] += _dec(rule["discount_percentage"])
			elif matching:
				fixed.append((matching, rule))
		raw = [gross[i] * min(percentages[i], 100) / 100 for i in indices]
		for i, value in zip(indices, reconcile_additive_largest_remainder(raw, sum(raw), quantum)):
			discounts[i] = value

		for matching, rule in sorted(fixed, key=lambda pair: (len(pair[0]), pair[1]["name"])):
			bases = [gross[i] - discounts[i] for i in matching]
			base = sum(bases)
			if base:
				amount = min(base, _qround(_dec(rule["fixed_amount"]), quantum))
				parts = [amount * part / base for part in bases]
				for i, value in zip(matching, reconcile_additive_largest_remainder(parts, amount, quantum)):
					discounts[i] += value
	return discounts


def compute_discount_totals(
	service_lines: list[dict],
	selected_rules: list[dict],
	quantum: Decimal = Decimal("0.01"),
) -> dict:
	"""Execute the exact seven-step discount & rounding pipeline in pure Decimal."""
	line_outputs: list[dict] = []
	gross_services_total = Decimal("0")
	service_discounts_total = Decimal("0")

	per_line_discounts = _service_discount_amounts(service_lines, selected_rules, quantum)
	for line, svc_discount in zip(service_lines, per_line_discounts):
		gross = _qround(_dec(line["gross_amount"]), quantum)
		gross_services_total += gross
		eligible = cint(line.get("allow_discounts")) == 1

		net_line = max(Decimal("0"), gross - svc_discount)
		service_discounts_total += svc_discount
		line_outputs.append(
			{
				**line,
				"gross_amount": float(gross),
				"service_discount_amount": float(svc_discount),
				"amount": float(net_line),
				"_net_dec": net_line,
				"_gross_dec": gross,
				"_eligible": eligible,
			}
		)

	net_services_subtotal = sum((x["_net_dec"] for x in line_outputs), Decimal("0"))
	general_eligible_base = sum((x["_net_dec"] for x in line_outputs if x["_eligible"]), Decimal("0"))

	gen_pct_rules = [
		r
		for r in selected_rules
		if (r.get("application_scope") or "General") == "General" and r.get("discount_type") == "Percentage"
	]
	gen_pct = min(sum((_dec(r.get("discount_percentage")) for r in gen_pct_rules), Decimal("0")), Decimal("100"))
	gen_pct_amt = min(general_eligible_base, _qround(general_eligible_base * gen_pct / Decimal("100"), quantum))
	total_after_gen_pct = max(Decimal("0"), net_services_subtotal - gen_pct_amt)

	gen_fixed_rules = [
		r
		for r in selected_rules
		if (r.get("application_scope") or "General") == "General" and r.get("discount_type") == "Fixed Amount"
	]
	gen_fixed = sum((_dec(r.get("fixed_amount")) for r in gen_fixed_rules), Decimal("0"))
	gen_fixed_amt = min(total_after_gen_pct, _qround(gen_fixed, quantum))
	grand_total = max(Decimal("0"), total_after_gen_pct - gen_fixed_amt)

	has_general_fixed = any(
		(r.get("application_scope") or "General") == "General" and r.get("discount_type") == "Fixed Amount"
		for r in selected_rules
	)
	applicable_eligible_base = total_after_gen_pct if has_general_fixed else general_eligible_base

	total_discount_applied = gross_services_total - grand_total

	for x in line_outputs:
		x.pop("_net_dec", None)
		x.pop("_gross_dec", None)
		x.pop("_eligible", None)

	return {
		"items": line_outputs,
		"gross_services_total": float(gross_services_total),
		"service_discounts_total": float(service_discounts_total),
		"net_services_subtotal": float(net_services_subtotal),
		"general_eligible_base": float(general_eligible_base),
		"general_pct_discount_amount": float(gen_pct_amt),
		"general_fixed_discount_amount": float(gen_fixed_amt),
		"total_discount_applied": float(total_discount_applied),
		"applicable_eligible_base": applicable_eligible_base,
		"grand_total": float(grand_total),
		"selected_rules": [
			{
				"name": r["name"],
				"discount_name": r.get("discount_name"),
				"application_scope": r.get("application_scope") or "General",
				"discount_type": r.get("discount_type"),
				"service_type": r.get("service_type"),
				"service_category": r.get("service_category"),
				"discount_percentage": str(_dec(r.get("discount_percentage"))),
				"fixed_amount": str(_dec(r.get("fixed_amount"))),
			}
			for r in selected_rules
		],
	}


class DiscountRule(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		application_scope: DF.Literal["General", "Service"]
		condition_type: DF.Literal["Age", "Manual Tag", "All Subscribers"]
		description: DF.SmallText | None
		discount_name: DF.Data
		discount_percentage: DF.Percent
		discount_type: DF.Literal["Fixed Amount", "Percentage"]
		fixed_amount: DF.Currency
		is_active: DF.Check
		maximum_age: DF.Int
		minimum_age: DF.Int
		requires_cistern: DF.Literal["Irrelevant", "Yes", "No"]
		service_category: DF.Link | None
		service_type: DF.Link | None
	# end: auto-generated types

	def validate(self):
		self.application_scope = self.application_scope or "General"
		self.requires_cistern = "Irrelevant"
		self.validate_scope()
		self.validate_discount_value()
		if self.condition_type == "Age":
			self.validate_age_range()

	def validate_scope(self):
		"""Ensure General rules carry no service filter and Service rules target a valid type/category."""
		if self.application_scope == "General":
			self.service_type = None
			self.service_category = None
			return

		if not self.service_type and not self.service_category:
			frappe.throw(_("Service-scoped Discount Rules require at least a Service Type or Service Category."))

		if self.service_category:
			previous = self.get_doc_before_save()
			if not previous or (previous.service_category, previous.service_type) != (
				self.service_category, self.service_type
			):
				require_category_member(self.service_category, self.service_type)

	def validate_discount_value(self):
		"""Ensure the selected discount type has a valid positive value."""
		if self.discount_type == "Percentage":
			if flt(self.discount_percentage) <= 0 or flt(self.discount_percentage) > 100:
				frappe.throw(_("Discount percentage must be greater than 0 and at most 100."))
			self.fixed_amount = 0

		elif self.discount_type == "Fixed Amount":
			if flt(self.fixed_amount) <= 0:
				frappe.throw(_("Fixed Amount must be greater than 0."))
			self.discount_percentage = 0

	def validate_age_range(self):
		"""Validate age boundaries when condition type is Age."""
		if flt(self.minimum_age) < 0:
			frappe.throw(_("Minimum Age cannot be negative."))
		if self.minimum_age and self.maximum_age:
			if int(self.minimum_age) >= int(self.maximum_age):
				frappe.throw(_("Minimum Age must be less than Maximum Age."))


def resolve_historical_awarded_rule(selection: dict, bill_creation) -> dict | None:
	"""Reconstruct historical economic parameters for an awarded Discount Rule selection."""
	from frappe.utils import get_datetime

	if all(
		field in selection
		for field in ("discount_percentage", "fixed_amount", "service_type", "service_category")
	):
		return selection
	rule = frappe.db.get_value(
		"Discount Rule",
		selection["name"],
		[
			"name",
			"discount_name",
			"application_scope",
			"discount_type",
			"service_type",
			"service_category",
			"discount_percentage",
			"fixed_amount",
			"modified",
		],
		as_dict=True,
	)
	if (
		not rule
		or not rule.modified
		or not bill_creation
		or get_datetime(rule.modified) > get_datetime(bill_creation)
		or rule.application_scope != selection.get("application_scope")
		or rule.discount_type != selection.get("discount_type")
	):
		return None
	out = dict(rule)
	out.pop("modified", None)
	return out
