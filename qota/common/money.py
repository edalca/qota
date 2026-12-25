# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Pure Decimal monetary arithmetic and proportional Largest Remainder reconciliation.

This module has zero dependencies on functional Qota modules or institutional settings.
Callers must supply an explicit currency `quantum` obtained from `Billing Settings`.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, localcontext
from typing import TypeVar

K = TypeVar("K")


def _require_quantum(quantum: Decimal | None) -> Decimal:
	if quantum is None:
		raise ValueError("An explicit Decimal currency quantum is required.")
	if not isinstance(quantum, Decimal):
		quantum = Decimal(str(quantum))
	if quantum <= Decimal("0"):
		raise ValueError("Currency quantum must be positive.")
	return quantum


def to_decimal(val, quantum: Decimal) -> Decimal:
	"""Convert a numeric value to Decimal quantized with ROUND_HALF_UP (prec=28)."""
	q = _require_quantum(quantum)
	if val is None or val == "":
		return Decimal("0").quantize(q)
	with localcontext() as ctx:
		ctx.prec = 28
		ctx.rounding = ROUND_HALF_UP
		return Decimal(str(val)).quantize(q, rounding=ROUND_HALF_UP)


def quantize_money(val, quantum: Decimal) -> Decimal:
	"""Quantize a monetary value to the supplied currency quantum using ROUND_HALF_UP."""
	return to_decimal(val, quantum)


def reconcile_largest_remainder(
	total_amount: Decimal | float | int | str,
	raw_weights_by_key: Mapping[K, Decimal | float | int | str],
	quantum: Decimal,
) -> dict[K, Decimal]:
	"""Distribute total_amount across keys proportionally using Largest Remainder.

	Uses Decimal precision=28, ROUND_HALF_UP for target normalization, and
	deterministic tie-breaking by ascending key.
	"""
	q = _require_quantum(quantum)
	zero = Decimal("0").quantize(q)

	if not raw_weights_by_key:
		return {}

	target = to_decimal(total_amount, q)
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
			floored = exact_share.quantize(q, rounding=ROUND_DOWN)
			floors[key] = floored
			floor_sum += floored
			remainders.append((exact_share - floored, key))

		residual = abs_target - floor_sum
		residual_units = int((residual / q).to_integral_value(rounding=ROUND_HALF_UP))

		if residual_units > 0:
			remainders.sort(key=lambda item: (-item[0], item[1]))
			for idx in range(residual_units):
				_rem, key = remainders[idx % len(remainders)]
				floors[key] = (floors[key] + q).quantize(q)

		return {key: (floors[key] * sign).quantize(q) for key in raw_weights_by_key}


def reconcile_additive_largest_remainder(
	raw_parts: list[Decimal],
	target_total: Decimal,
	quantum: Decimal,
) -> list[Decimal]:
	"""Round `raw_parts` to `quantum` such that their sum equals `target_total`
	using Hamilton's Largest Remainder Method with deterministic index tie-breaking.

	Mathematically distinct from proportional `reconcile_largest_remainder`: operates
	additively on pre-scaled Decimal segments rather than proportional weights.
	"""
	q = _require_quantum(quantum)
	if not raw_parts:
		return []
	target = to_decimal(target_total, q)
	if len(raw_parts) == 1:
		return [target]

	floored: list[Decimal] = []
	remainders: list[tuple[Decimal, int]] = []
	for idx, val in enumerate(raw_parts):
		units = (val / q).to_integral_value(rounding="ROUND_FLOOR")
		fl_val = units * q
		floored.append(fl_val)
		remainders.append((val - fl_val, idx))

	diff_units = int(((target - sum(floored, Decimal("0"))) / q).to_integral_value(rounding=ROUND_HALF_UP))
	if diff_units > 0:
		remainders.sort(key=lambda pair: (-pair[0], pair[1]))
		for i in range(min(diff_units, len(remainders))):
			floored[remainders[i][1]] += q
	elif diff_units < 0:
		remainders.sort(key=lambda pair: (pair[0], -pair[1]))
		for i in range(min(-diff_units, len(remainders))):
			floored[remainders[i][1]] -= q

	return floored
