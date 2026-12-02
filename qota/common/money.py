# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Institutional Decimal monetary precision and Largest Remainder reconciliation."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, localcontext
from typing import TypeVar

import frappe
from frappe import _
from frappe.utils.data import get_currency_precision
from frappe.utils.number_format import NumberFormat

K = TypeVar("K")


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


def validate_institutional_currency_coherence(current: bool = False) -> str:
	"""Validate coherence between System Settings and Billing Settings currency."""
	sys_currency = get_global_currency_current() if current else (frappe.db.get_default("currency") or "").strip()
	billing_value = (
		get_settings_value_current("Billing Settings", "default_currency") if current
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


def to_decimal(val, quantum: Decimal | None = None) -> Decimal:
	"""Convert a numeric value to Decimal quantized with ROUND_HALF_UP (prec=28)."""
	if quantum is None:
		quantum, _precision = get_currency_quantum()
	if val is None or val == "":
		return Decimal("0").quantize(quantum)
	with localcontext() as ctx:
		ctx.prec = 28
		ctx.rounding = ROUND_HALF_UP
		return Decimal(str(val)).quantize(quantum, rounding=ROUND_HALF_UP)


def quantize_money(val, quantum: Decimal | None = None) -> Decimal:
	"""Quantize a monetary value to the configured currency quantum using ROUND_HALF_UP."""
	return to_decimal(val, quantum)


def reconcile_largest_remainder(
	total_amount: Decimal | float | int | str,
	raw_weights_by_key: Mapping[K, Decimal | float | int | str],
	quantum: Decimal | None = None,
) -> dict[K, Decimal]:
	"""Distribute total_amount across keys proportionally using Largest Remainder.

	Uses Decimal precision=28, ROUND_HALF_UP for target normalization, and
	deterministic tie-breaking by ascending key.
	"""
	if quantum is None:
		quantum, _precision = get_currency_quantum()
	zero = Decimal("0").quantize(quantum)

	if not raw_weights_by_key:
		return {}

	target = to_decimal(total_amount, quantum)
	if target == zero:
		return {key: zero for key in raw_weights_by_key}

	sign = Decimal("-1") if target < zero else Decimal("1")
	abs_target = abs(target)

	with localcontext() as ctx:
		ctx.prec = 28
		weights: dict[K, Decimal] = {}
		total_weight = Decimal("0")
		for key, raw_w in raw_weights_by_key.items():
			w = Decimal("0") if (raw_w is None or raw_w == "") else Decimal(str(raw_w))
			if w < Decimal("0"):
				raise ValueError(f"Weight for key {key!r} cannot be negative.")
			weights[key] = w
			total_weight += w

		if total_weight == Decimal("0"):
			return {key: zero for key in raw_weights_by_key}

		floors: dict[K, Decimal] = {}
		remainders: list[tuple[Decimal, K]] = []
		floor_sum = Decimal("0")

		for key, w in weights.items():
			exact_share = (abs_target * w) / total_weight
			floored = exact_share.quantize(quantum, rounding=ROUND_DOWN)
			floors[key] = floored
			floor_sum += floored
			remainders.append((exact_share - floored, key))

		residual = abs_target - floor_sum
		residual_units = int((residual / quantum).to_integral_value(rounding=ROUND_HALF_UP))

		if residual_units > 0:
			remainders.sort(key=lambda item: (-item[0], item[1]))
			for idx in range(residual_units):
				_rem, key = remainders[idx % len(remainders)]
				floors[key] = (floors[key] + quantum).quantize(quantum)

		return {key: (floors[key] * sign).quantize(quantum) for key in raw_weights_by_key}
