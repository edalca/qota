# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Shared atomic series counter for high-concurrency transactional Qota documents.

Frappe's native `getseries` performs a `SELECT ... FOR UPDATE` followed by an
`INSERT` when a series prefix does not yet exist in `tabSeries`. Under MariaDB
`REPEATABLE-READ`, two concurrent writers opening the first document of a new
`.YY.` series acquire compatible gap locks on the missing key and deadlock
(`1213`) upon inserting. This helper claims missing prefixes and increments in
a single atomic SQL statement inside the caller's transaction.
"""

from __future__ import annotations

import frappe
from frappe.model.naming import parse_naming_series


def next_document_name(doc) -> str:
	"""Preserve native series formatting while claiming missing counters atomically."""
	return parse_naming_series(doc.meta.autoname, doc=doc, number_generator=_increment_series)


def _increment_series(prefix: str, digits: int) -> str:
	frappe.db.sql(
		"""
		INSERT INTO `tabSeries` (name, current) VALUES (%s, 1)
		ON DUPLICATE KEY UPDATE current = current + 1
		""",
		(prefix,),
	)
	current = frappe.db.sql(
		"SELECT current FROM `tabSeries` WHERE name = %s FOR UPDATE",
		(prefix,),
	)[0][0]
	return str(current).zfill(digits)
