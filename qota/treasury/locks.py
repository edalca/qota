# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Deterministic pessimistic locking helpers for Treasury entities.

Callers must acquire locks strictly following the canonical hierarchy:
Collection User -> Collection Point -> Cash Session -> Treasury Account
-> Treasury Reconciliation Item -> Treasury Enablement Coordinator / Cycle.
Cash counts take shared denomination locks after the cycle and before
locking or writing their child rows.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

import frappe
from frappe import _

TREASURY_ENABLEMENT_LOCK_KEY = "TREASURY_ENABLEMENT_LOCK"

_ALLOWED_LOCK_TABLES: dict[str, str] = {
	"Collection User": "tabCollection User",
	"Collection Point": "tabCollection Point",
	"Cash Session": "tabCash Session",
	"Treasury Account": "tabTreasury Account",
	"Treasury Reconciliation Item": "tabTreasury Reconciliation Item",
}

_CYCLE_LOCK_MODES: dict[str, str] = {
	"SHARE": "LOCK IN SHARE MODE",
	"UPDATE": "FOR UPDATE",
}


def _normalize_names(names: Iterable[str]) -> list[str]:
	return sorted({str(name).strip() for name in names if name and str(name).strip()})


def _lock_table_rows(doctype: str, names: Iterable[str] | None) -> list[str]:
	table_name = _ALLOWED_LOCK_TABLES.get(doctype)
	if not table_name:
		raise ValueError(f"Unsupported lock target DocType: {doctype!r}")
	if names is None:
		return [
			row[0] for row in frappe.db.sql(
				f"SELECT name FROM `{table_name}` ORDER BY name ASC FOR UPDATE"
			)
		]
	unique_names = _normalize_names(names)
	if not unique_names:
		return []
	placeholders = ", ".join(["%s"] * len(unique_names))
	rows = frappe.db.sql(
		f"SELECT name FROM `{table_name}` WHERE name IN ({placeholders}) ORDER BY name ASC FOR UPDATE",
		tuple(unique_names),
	)
	return [row[0] for row in rows]


def lock_collection_users(names: Iterable[str] | None) -> list[str]:
	"""Lock Collection User rows in ascending name order."""
	return _lock_table_rows("Collection User", names)


def lock_collection_points(names: Iterable[str] | None) -> list[str]:
	"""Lock Collection Point rows in ascending name order."""
	return _lock_table_rows("Collection Point", names)


def lock_cash_sessions(names: Iterable[str]) -> list[str]:
	"""Lock Cash Session rows in ascending name order."""
	return _lock_table_rows("Cash Session", names)


def lock_treasury_accounts(names: Iterable[str] | None) -> list[str]:
	"""Lock Treasury Account rows in ascending name order."""
	return _lock_table_rows("Treasury Account", names)


def lock_reconciliation_items(names: Iterable[str]) -> list[str]:
	"""Lock Treasury Reconciliation Item rows in ascending name order."""
	return _lock_table_rows("Treasury Reconciliation Item", names)


def lock_enablement_coordinator(*, wait: bool = True) -> None:
	"""Acquire an exclusive global lock coordinating Treasury enablement transitions."""
	if not wait:
		# A native delete already holds the denomination row. Never wait in this
		# direction for a transition that could be waiting on that same row.
		frappe.db.sql(
			"SELECT name FROM `tabSeries` WHERE name = %s FOR UPDATE NOWAIT", (TREASURY_ENABLEMENT_LOCK_KEY,)
		)
		return
	frappe.db.sql(
		"""
		INSERT INTO `tabSeries` (name, current) VALUES (%s, 0)
		ON DUPLICATE KEY UPDATE current = current
		""",
		(TREASURY_ENABLEMENT_LOCK_KEY,),
	)
	frappe.db.sql(
		"SELECT name FROM `tabSeries` WHERE name = %s FOR UPDATE",
		(TREASURY_ENABLEMENT_LOCK_KEY,),
	)


def lock_active_enablement_cycle(
	mode: Literal["SHARE", "UPDATE"] = "SHARE", *, wait: bool = True
) -> dict | None:
	"""Lock and return the active Treasury Enablement Cycle row, or None when inactive."""
	lock_clause = _CYCLE_LOCK_MODES.get(mode)
	if not lock_clause:
		raise ValueError(f"Invalid lock mode for Treasury Enablement Cycle: {mode!r}")
	rows = frappe.db.sql(
		f"""
		SELECT name, cycle_number, status, currency, currency_precision
		FROM `tabTreasury Enablement Cycle`
		WHERE status = 'Active'
		ORDER BY name ASC
		{lock_clause}{"" if wait else " NOWAIT"}
		""",
		as_dict=True,
	)
	if len(rows) > 1:
		frappe.throw(_("Multiple active Treasury Enablement Cycles were detected."))
	return rows[0] if rows else None
