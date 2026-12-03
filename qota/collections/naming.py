# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Transactional naming for concurrent Collections documents."""

import frappe
from frappe.model.naming import parse_naming_series


def next_collections_document_name(doc) -> str:
	"""Keep the native series format while claiming a missing counter atomically."""
	return parse_naming_series(doc.meta.autoname, doc=doc, number_generator=_increment_series)


next_advance_document_name = next_collections_document_name


def _increment_series(prefix: str, digits: int) -> str:
	# A locking read of a missing key can give both writers a gap lock.
	# Claim the key and increment in one statement, inside the caller's transaction.
	frappe.db.sql(
		"""
		INSERT INTO `tabSeries` (name, current) VALUES (%s, 1)
		ON DUPLICATE KEY UPDATE current = current + 1
		""",
		(prefix,),
	)
	current = frappe.db.sql("SELECT current FROM `tabSeries` WHERE name = %s FOR UPDATE", (prefix,))[0][0]
	return str(current).zfill(digits)
