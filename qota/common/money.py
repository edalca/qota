# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Institutional Decimal monetary precision and Largest Remainder reconciliation."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, localcontext
from typing import TypeVar

import frappe
from frappe.utils.data import get_currency_precision
from frappe.utils.number_format import NumberFormat

K = TypeVar("K")


def _precision_for_currency(currency: str) -> int:
	format_string, units = frappe.db.get_value(
		"Currency", currency, ["number_format", "fraction_units"], cache=True
	) or (None, None)
	if format_string:
		return NumberFormat.from_string(format_string).precision
	return max(0, -(Decimal(1) / Decimal(units or 100)).normalize().as_tuple().exponent)


def get_currency_quantum(currency: str | None = None) -> tuple[Decimal, int]:
	"""Return the minimum positive currency unit (e.g., Decimal('0.01')) and decimal precision."""
	if currency:
		precision = _precision_for_currency(currency)
	else:
		precision = get_currency_precision()
		if precision is None:
			default_currency = frappe.db.get_single_value("Billing Settings", "default_currency") or "HNL"
			precision = _precision_for_currency(default_currency)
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
