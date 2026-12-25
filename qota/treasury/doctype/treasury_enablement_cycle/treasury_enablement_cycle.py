# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Controlled lifecycle record isolating Treasury enablement periods and frozen currency precision."""

from __future__ import annotations

from typing import Literal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, format_datetime, formatdate, get_datetime, getdate

from qota.common.dates import local_now

_CYCLE_WRITE_AUTH = object()

_CYCLE_LOCK_MODES: dict[str, str] = {
	"SHARE": "LOCK IN SHARE MODE",
	"UPDATE": "FOR UPDATE",
}


def lock_enablement_transition(*, shared: bool = False, wait: bool = True) -> None:
	"""Coordinate Treasury transitions with financial decisions on the existing DocType row."""
	if shared:
		nowait = "" if wait else " NOWAIT"
		frappe.db.sql(
			f"SELECT name FROM `tabDocType` WHERE name = %s LOCK IN SHARE MODE{nowait}",
			("Treasury Enablement Cycle",),
		)
		return
	frappe.db.get_value(
		"DocType",
		"Treasury Enablement Cycle",
		"name",
		for_update=True,
		wait=wait,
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
		SELECT name, cycle_number, status, currency, currency_precision, enabled_at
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


def validate_effective_time(cycle, posting_date, *, effective_at=None, opening=None, session_start=None, label=None):
	"""Dates have calendar precision. Only actual timed events have an intraday limit."""
	day = getdate(posting_date)
	minimum = getdate(cycle.enabled_at)
	instants = [get_datetime(cycle.enabled_at)]
	if opening:
		minimum = max(minimum, getdate(opening.posting_date))
		instants.append(get_datetime(opening.confirmed_at))
	if session_start:
		minimum = max(minimum, getdate(session_start))
		instants.append(get_datetime(session_start))
	if day < minimum:
		frappe.throw(
			_("{0} cannot precede {1}, the earliest date allowed by the Treasury cycle, opening or session.").format(
				label or _("Posting Date"), formatdate(minimum)
			)
		)
	if effective_at and get_datetime(effective_at) < max(instants):
		frappe.throw(
			_("{0} cannot precede the latest Treasury activation or opening at {1}.").format(
				label or _("Posting Datetime"), format_datetime(max(instants))
			)
		)


class TreasuryEnablementCycle(Document):
	def db_insert(self, *args, **kwargs):
		if self.flags.get("cycle_write_auth") is not _CYCLE_WRITE_AUTH:
			frappe.throw(
				_("Treasury Enablement Cycle records can only be created through Treasury Settings."),
				frappe.PermissionError,
			)
		if self.status != "Active":
			frappe.throw(_("A new Treasury Enablement Cycle must start in Active status."))
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		if self.flags.get("cycle_write_auth") is not _CYCLE_WRITE_AUTH:
			frappe.throw(
				_("Treasury Enablement Cycle records can only be updated through Treasury Settings."),
				frappe.PermissionError,
			)
		previous = frappe.db.get_value(
			"Treasury Enablement Cycle",
			self.name,
			[
				"cycle_number",
				"status",
				"currency",
				"currency_precision",
				"enabled_at",
				"enabled_by",
				"activation_reason",
			],
			as_dict=True,
			for_update=True,
		)
		if not previous:
			frappe.throw(_("Treasury Enablement Cycle {0} does not exist.").format(self.name))
		if previous["status"] != "Active" or self.status != "Closed":
			frappe.throw(_("A Treasury Enablement Cycle can only transition once from Active to Closed."))
		if (
			cint(previous["cycle_number"]) != cint(self.cycle_number)
			or previous["currency"] != self.currency
			or cint(previous["currency_precision"]) != cint(self.currency_precision)
			or get_datetime(previous["enabled_at"]) != get_datetime(self.enabled_at)
			or previous["enabled_by"] != self.enabled_by
			or (previous["activation_reason"] or "") != (self.activation_reason or "")
		):
			frappe.throw(_("Immutable Treasury Enablement Cycle attributes cannot be modified."))
		return super().db_update()

	def before_rename(self, *args, **kwargs):
		frappe.throw(_("Treasury Enablement Cycle records cannot be renamed."), frappe.PermissionError)

	def on_trash(self):
		frappe.throw(_("Treasury Enablement Cycle records cannot be deleted."), frappe.PermissionError)


def get_active_enablement_cycle(
	lock_mode: Literal["SHARE", "UPDATE"] | None = None,
) -> dict | None:
	"""Return the active Treasury Enablement Cycle dict, optionally acquiring an InnoDB lock."""
	if lock_mode is not None:
		return lock_active_enablement_cycle(mode=lock_mode)
	rows = frappe.db.sql(
		"""
		SELECT name, cycle_number, status, currency, currency_precision, enabled_at
		FROM `tabTreasury Enablement Cycle`
		WHERE status = 'Active'
		ORDER BY name ASC
		""",
		as_dict=True,
	)
	if len(rows) > 1:
		frappe.throw(_("Multiple active Treasury Enablement Cycles were detected."))
	return rows[0] if rows else None


def assert_active_enablement_cycle(
	lock_mode: Literal["SHARE", "UPDATE"] = "SHARE",
) -> dict:
	"""Lock and return the active Treasury Enablement Cycle, or throw when Treasury is inactive."""
	cycle = get_active_enablement_cycle(lock_mode=lock_mode)
	if not cycle:
		frappe.throw(_("Treasury is not enabled. Enable Treasury in Treasury Settings first."))
	return cycle


def _verify_settings_decision(settings, action, payload):
	from qota.common.transactions import assert_execution_capability, canonical_payload_digest

	if not settings or settings.doctype != "Treasury Settings" or not settings.get_doc_before_save():
		raise frappe.PermissionError
	if not frappe.has_permission(settings.doctype, "write", doc=settings):
		raise frappe.PermissionError
	cap = assert_execution_capability(settings, operation="treasury_settings", action=action, start=True, consume=True)
	if cap.payload_digest != canonical_payload_digest(payload) or bool(cint(settings.enable_treasury)) != (action == "open"):
		raise frappe.PermissionError
	if action == "close" and settings.current_enablement_cycle != payload[0]:
		raise frappe.PermissionError


def open_enablement_cycle(currency: str, precision: int, reason: str | None = None, *, settings=None) -> Document:
	"""Create a new Active Treasury Enablement Cycle under the caller's transition lock."""
	_verify_settings_decision(settings, "open", (currency, precision, reason))
	existing_active = lock_active_enablement_cycle(mode="UPDATE")
	if existing_active:
		frappe.throw(
			_("Treasury Enablement Cycle {0} is already Active.").format(existing_active["name"])
		)

	max_num = frappe.db.sql(
		"SELECT COALESCE(MAX(cycle_number), 0) FROM `tabTreasury Enablement Cycle` FOR UPDATE"
	)[0][0]
	next_number = cint(max_num) + 1

	doc = frappe.new_doc("Treasury Enablement Cycle")
	doc.cycle_number = next_number
	doc.status = "Active"
	doc.currency = currency
	doc.currency_precision = precision
	doc.enabled_at = local_now()
	doc.enabled_by = frappe.session.user
	doc.activation_reason = (reason or "").strip() or None
	doc.flags.cycle_write_auth = _CYCLE_WRITE_AUTH
	try:
		doc.insert(ignore_permissions=True)
	finally:
		doc.flags.pop("cycle_write_auth", None)
		doc.flags.pop("ignore_permissions", None)
	return doc


def close_enablement_cycle(cycle_name: str, reason: str | None = None, *, settings=None) -> Document:
	"""Close the specified Active Treasury Enablement Cycle under the caller's locks."""
	_verify_settings_decision(settings, "close", (cycle_name, reason))
	doc = frappe.get_doc("Treasury Enablement Cycle", cycle_name, for_update=True)
	if doc.status != "Active":
		frappe.throw(_("Treasury Enablement Cycle {0} is not Active.").format(cycle_name))
	doc.status = "Closed"
	doc.disabled_at = local_now()
	doc.disabled_by = frappe.session.user
	doc.deactivation_reason = (reason or "").strip() or None
	doc.flags.cycle_write_auth = _CYCLE_WRITE_AUTH
	try:
		doc.save(ignore_permissions=True)
	finally:
		doc.flags.pop("cycle_write_auth", None)
		doc.flags.pop("ignore_permissions", None)
	return doc
