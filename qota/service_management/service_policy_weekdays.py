# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from datetime import date

import frappe
from frappe import _
from frappe.utils import getdate


WEEKDAY_NAMES = (
	"Monday",
	"Tuesday",
	"Wednesday",
	"Thursday",
	"Friday",
	"Saturday",
	"Sunday",
)

WEEKDAY_POLICY_FIELDS = (
	"allowed_suspension_weekdays",
	"allowed_reconnection_weekdays",
)


def weekday_names(rows):
	"""Validate a structured selection and return its identifiers in calendar order."""
	if not isinstance(rows, (list, tuple)):
		frappe.throw(_("Select weekdays from the weekday catalog."))

	selected = set()
	for row in rows:
		weekday = row.get("weekday") if isinstance(row, dict) else getattr(row, "weekday", None)
		if weekday not in WEEKDAY_NAMES:
			frappe.throw(_("Select weekdays from the weekday catalog."))
		if weekday in selected:
			frappe.throw(_("Select each weekday only once."))
		selected.add(weekday)

	return tuple(day for day in WEEKDAY_NAMES if day in selected)


def weekday_rows(rows):
	"""Copy the selection without its child document identities."""
	return [{"weekday": day} for day in weekday_names(rows)]


def sort_weekday_children(doc):
	"""Validate both selections and store them in calendar order."""
	for field in WEEKDAY_POLICY_FIELDS:
		children = doc.get(field)
		weekday_names(children)
		children.sort(key=lambda row: WEEKDAY_NAMES.index(row.weekday))
		for index, child in enumerate(children, start=1):
			child.idx = index


def attach_policy_weekdays(revisions):
	"""Load children for a batch of revision projections."""
	if not revisions:
		return

	by_name = {row.name: row for row in revisions}
	for revision in revisions:
		for field in WEEKDAY_POLICY_FIELDS:
			revision[field] = []

	rows = frappe.get_all(
		"Service Policy Weekday",
		filters={
			"parenttype": "Service Type Policy Revision",
			"parent": ["in", list(by_name)],
			"parentfield": ["in", WEEKDAY_POLICY_FIELDS],
		},
		fields=["parent", "parentfield", "weekday"],
		order_by="idx",
	)
	for row in rows:
		by_name[row.parent][row.parentfield].append({"weekday": row.weekday})


def is_weekday_allowed(rows, target_date: str | date) -> bool:
	"""An empty selection permits every day."""
	return not rows or WEEKDAY_NAMES[getdate(target_date).weekday()] in weekday_names(rows)
