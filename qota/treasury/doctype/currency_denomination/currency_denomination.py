# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Configurable currency denominations for denomination-based cash counts."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.billing.doctype.billing_settings.billing_settings import (
	get_currency_quantum,
	get_settings_value_current,
	get_institutional_currency,
	validate_institutional_currency_coherence,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	lock_active_enablement_cycle,
	lock_enablement_transition,
)

ALLOWED_DENOMINATION_TYPES: tuple[str, ...] = ("Bill", "Coin")
ALLOWED_COUNT_STAGES: tuple[str, ...] = ("Opening", "Closing", "Opening Balance", "Reconciliation")


def _parse_exact_decimal(value) -> Decimal:
	if value is None or value == "":
		frappe.throw(_("Denomination Value is required."))
	try:
		amount = Decimal(str(value).strip())
		if amount.is_finite():
			return amount
	except (InvalidOperation, ValueError):
		pass
	frappe.throw(_("Denomination Value must be a valid decimal number."))


def _is_denomination_referenced(name: str) -> bool:
	if not name or not frappe.db.exists("DocType", "Cash Count Denomination"):
		return False
	rows = frappe.db.sql(
		"""SELECT name FROM `tabCash Count Denomination`
		WHERE denomination = %s LIMIT 1 LOCK IN SHARE MODE""",
		(name,),
	)
	return bool(rows)


def _ensure_active_denominations_remain(currency: str, exclude_name: str | None = None) -> None:
	if not frappe.db.exists("DocType", "Treasury Settings"):
		return
	active = lock_active_enablement_cycle("SHARE")
	mode = get_settings_value_current("Treasury Settings", "cash_count_mode")
	if not active or mode != "By Denomination" or active["currency"] != currency:
		return
	quantum = Decimal(1).scaleb(-cint(active["currency_precision"]))
	rows = frappe.db.sql(
		"""SELECT denomination_value FROM `tabCurrency Denomination`
		WHERE currency = %s AND is_active = 1 AND name != %s LOCK IN SHARE MODE""",
		(currency, exclude_name or ""),
	)
	if not any(_is_compatible(value, quantum) for (value,) in rows):
		frappe.throw(
			_(
				"At least one active Currency Denomination for {0} is required while Treasury is enabled in By Denomination mode."
			).format(currency)
		)


def _is_compatible(value, quantum: Decimal) -> bool:
	amount = Decimal(str(value))
	return amount.is_finite() and amount > 0 and amount % quantum == 0


def assert_active_denominations_configured(currency: str, precision: int) -> None:
	"""Owner check ensuring at least one active, quantum-compatible denomination exists for `currency`."""
	rows = frappe.db.sql(
		"""
		SELECT denomination_value
		FROM `tabCurrency Denomination`
		WHERE currency = %s AND is_active = 1
		LOCK IN SHARE MODE
		""",
		(currency,),
	)
	quantum = Decimal(1).scaleb(-cint(precision))
	if not any(_is_compatible(value, quantum) for (value,) in rows):
		frappe.throw(
			_(
				"At least one active Currency Denomination for {0} must be configured before using By Denomination mode."
			).format(currency)
		)


class CurrencyDenomination(Document):
	def check_if_latest(self):
		lock_enablement_transition()
		lock_active_enablement_cycle("SHARE")
		return super().check_if_latest()

	def validate(self) -> None:
		inst_currency = validate_institutional_currency_coherence(current=True)
		if not self.currency:
			self.currency = inst_currency
		self.currency = self.currency.strip()
		if self.currency != inst_currency:
			frappe.throw(
				_("Currency Denomination must use the institutional currency ({0}).").format(inst_currency)
			)

		if self.denomination_type not in ALLOWED_DENOMINATION_TYPES:
			frappe.throw(_("Denomination Type must be Bill or Coin."))

		active = lock_active_enablement_cycle("SHARE")
		quantum = (
			Decimal(1).scaleb(-cint(active["currency_precision"]))
			if active else get_currency_quantum(inst_currency, current=True)[0]
		)
		raw_dec = _parse_exact_decimal(self.denomination_value)
		if raw_dec <= Decimal("0") or raw_dec < quantum:
			frappe.throw(
				_("Denomination Value must be greater than or equal to the currency minimum unit ({0}).").format(
					quantum
				)
			)
		if (raw_dec % quantum) != Decimal("0"):
			frappe.throw(
				_("Denomination Value must be an exact multiple of the currency minimum unit ({0}).").format(
					quantum
				)
			)
		quantized = raw_dec.quantize(quantum)
		self.denomination_value = float(quantized)

		self._validate_immutability_if_referenced(quantized)
		self._validate_uniqueness(quantized)
		if not cint(self.is_active):
			_ensure_active_denominations_remain(self.currency, exclude_name=self.name if not self.is_new() else None)

	def _validate_immutability_if_referenced(self, quantized: Decimal) -> None:
		if self.is_new():
			return
		if not _is_denomination_referenced(self.name):
			return
		previous = frappe.db.get_value(
			"Currency Denomination",
			self.name,
			["currency", "denomination_type", "denomination_value"],
			as_dict=True,
			for_update=True,
		)
		if not previous:
			return
		prev_value = Decimal(str(previous.denomination_value))
		if (
			previous.currency != self.currency
			or previous.denomination_type != self.denomination_type
			or prev_value != quantized
		):
			frappe.throw(
				_("Currency, Denomination Type, and Denomination Value cannot be modified once used in cash counts.")
			)

	def _validate_uniqueness(self, quantized: Decimal) -> None:
		existing = frappe.db.sql(
			"""
			SELECT name, denomination_value
			FROM `tabCurrency Denomination`
			WHERE currency = %s
				AND denomination_type = %s
			LOCK IN SHARE MODE
			""",
			(self.currency, self.denomination_type),
			as_dict=True,
		)
		for row in existing:
			if not self.is_new() and row["name"] == self.name:
				continue
			if Decimal(str(row["denomination_value"])) == quantized:
				frappe.throw(
					_("A Currency Denomination already exists for {0} {1} ({2}).").format(
						self.currency,
						self.denomination_type,
						quantized,
					)
				)

	def on_trash(self) -> None:
		current = frappe.db.get_value(
			self.doctype, self.name, ["currency", "is_active"], as_dict=True, for_update=True
		)
		if _is_denomination_referenced(self.name):
			frappe.throw(_("Currency Denomination {0} cannot be deleted because it is used in cash counts.").format(self.name))
		if current and cint(current.is_active):
			try:
				lock_enablement_transition(wait=False)
				lock_active_enablement_cycle("SHARE", wait=False)
			except frappe.QueryTimeoutError:
				frappe.throw(_("Treasury configuration is being modified. Please try again."))
			_ensure_active_denominations_remain(current.currency, exclude_name=self.name)


def lock_cash_count_denominations(rows) -> dict:
	"""Read and lock selected denominations by name before touching count rows."""
	names = sorted({str(row.get("denomination") or "").strip() for row in rows} - {""})
	if not names:
		return {}
	placeholders = ", ".join(["%s"] * len(names))
	current = frappe.db.sql(
		f"""SELECT name, currency, denomination_type, denomination_value, is_active
		FROM `tabCurrency Denomination` WHERE name IN ({placeholders})
		ORDER BY name LOCK IN SHARE MODE""",
		tuple(names), as_dict=True,
	)
	return {row.name: row for row in current}


@frappe.whitelist(methods=["GET"])
def get_active_denominations(currency: str | None = None, currency_precision: int | None = None) -> list[dict]:
	"""Return active currency denominations ordered by descending value."""
	if not frappe.session.user or frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	frappe.has_permission("Currency Denomination", "read", throw=True)
	target_currency = (currency or get_institutional_currency()).strip()
	rows = frappe.db.sql(
		"""
		SELECT name, currency, denomination_type, denomination_value, is_active
		FROM `tabCurrency Denomination`
		WHERE currency = %s AND is_active = 1
		ORDER BY denomination_value DESC, denomination_type ASC, name ASC
		""",
		(target_currency,),
		as_dict=True,
	)

	quantum = (
		get_currency_quantum(target_currency)[0] if currency_precision is None
		else Decimal(1).scaleb(-int(currency_precision))
	)
	return [row for row in rows if _is_compatible(row.denomination_value, quantum)]


def validate_and_compute_denomination_rows(
	rows,
	currency: str,
	count_stage: str,
	quantum: Decimal,
	allow_empty_zero: bool = False,
) -> Decimal:
	"""Validate cash count denomination rows and return their exact quantized Decimal total."""
	if count_stage not in ALLOWED_COUNT_STAGES:
		frappe.throw(_("Invalid cash count stage: {0}.").format(count_stage))

	zero = Decimal("0").quantize(quantum)
	row_list = list(rows or [])
	if not row_list:
		if allow_empty_zero:
			return zero
		frappe.throw(_("At least one denomination row is required for By Denomination counts."))

	seen_denominations: set[str] = set()
	total = zero
	current = lock_cash_count_denominations(row_list)

	for idx, row in enumerate(row_list, start=1):
		denom_name = (
			row.get("denomination") if hasattr(row, "get") else getattr(row, "denomination", None)
		)
		denom_name = str(denom_name).strip() if denom_name else ""
		if not denom_name:
			frappe.throw(_("Row {0}: Currency Denomination is required.").format(idx))
		if denom_name in seen_denominations:
			frappe.throw(_("Row {0}: Duplicate Currency Denomination {1}.").format(idx, denom_name))
		seen_denominations.add(denom_name)

		denom = current.get(denom_name)
		if not denom:
			frappe.throw(_("Row {0}: Currency Denomination {1} does not exist.").format(idx, denom_name))
		if denom["currency"] != currency:
			frappe.throw(
				_("Row {0}: Denomination {1} belongs to currency {2}, expected {3}.").format(
					idx, denom_name, denom["currency"], currency
				)
			)
		if not cint(denom["is_active"]):
			frappe.throw(_("Row {0}: Currency Denomination {1} is inactive.").format(idx, denom_name))

		raw_qty = row.get("quantity") if hasattr(row, "get") else getattr(row, "quantity", None)
		if raw_qty is None or raw_qty == "":
			frappe.throw(_("Row {0}: Quantity is required.").format(idx))
		try:
			qty_dec = Decimal(str(raw_qty).strip())
		except (InvalidOperation, ValueError):
			frappe.throw(_("Row {0}: Quantity must be a nonnegative integer.").format(idx))
		if not qty_dec.is_finite() or qty_dec < Decimal("0") or qty_dec != qty_dec.to_integral_value():
			frappe.throw(_("Row {0}: Quantity must be a nonnegative integer.").format(idx))
		qty_int = int(qty_dec)

		if not _is_compatible(denom["denomination_value"], quantum):
			frappe.throw(
				_("Denomination Value must be an exact multiple of the currency minimum unit ({0}).").format(
					quantum
				)
			)
		val_dec = Decimal(str(denom["denomination_value"])).quantize(quantum)
		subtotal_dec = (val_dec * Decimal(qty_int)).quantize(quantum)
		total = (total + subtotal_dec).quantize(quantum)

		if hasattr(row, "set"):
			row.set("count_stage", count_stage)
			row.set("denomination_type", denom["denomination_type"])
			row.set("denomination_value", float(val_dec))
			row.set("quantity", qty_int)
			row.set("subtotal", float(subtotal_dec))
		elif isinstance(row, dict):
			row["count_stage"] = count_stage
			row["denomination_type"] = denom["denomination_type"]
			row["denomination_value"] = float(val_dec)
			row["quantity"] = qty_int
			row["subtotal"] = float(subtotal_dec)

	return total
