# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate

from qota.common.dates import local_now

DOCTYPE = "Treasury Period Lock"
_ACTIVATION_LOCK = object()
_ACTIVATE = object()
_RELEASE = object()


def on_doctype_update() -> None:
	frappe.db.add_index(DOCTYPE, ["status", "from_date", "to_date"], "tpl_active_range")


def _active_period_overlapping(from_date, to_date) -> str | None:
	# The caller holds the DocType row. A locking read sees the current range
	# even when an earlier read started an older transaction snapshot.
	rows = frappe.db.sql(
		"""
		SELECT name FROM `tabTreasury Period Lock`
		WHERE status = 'Active' AND from_date <= %s AND to_date >= %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(to_date, from_date),
	)
	return rows[0][0] if rows else None


def lock_period_sentinel_shared() -> None:
	"""Acquire canonical level L0b shared sentinel lock without throwing on active period locks."""
	if not frappe.db.exists("DocType", DOCTYPE):
		return
	frappe.db.sql(
		"SELECT name FROM `tabDocType` WHERE name = %s LOCK IN SHARE MODE",
		(DOCTYPE,),
	)


def assert_period_open(posting_date) -> None:
	"""Keep the checked institutional date open until the operation commits."""
	if not frappe.db.exists("DocType", DOCTYPE):
		return
	day = getdate(posting_date)
	# Financial operations take compatible shared locks. Period administration
	# takes the same row exclusively and never locks the treasury containers or cycle.
	lock_period_sentinel_shared()
	if period := _active_period_overlapping(day, day):
		frappe.throw(_("Posting date {0} falls within active Treasury Period Lock {1}.").format(day, period))


class TreasuryPeriodLock(Document):
	def before_insert(self) -> None:
		frappe.has_permission(DOCTYPE, "create", doc=self, throw=True)
		frappe.db.get_value("DocType", DOCTYPE, "name", for_update=True)
		self.flags.period_lock_write = _ACTIVATION_LOCK
		self.status = "Active"
		self.locked_at = local_now()
		self.locked_by = frappe.session.user
		self.release_reason = self.released_by = self.released_at = None

	def validate(self) -> None:
		if not self.is_new():
			if self.flags.period_lock_write is not _RELEASE:
				frappe.throw(
					_("Treasury Period Locks can only be changed through Release Period Lock."),
					frappe.PermissionError,
				)
			return
		if self.flags.period_lock_write is not _ACTIVATION_LOCK:
			frappe.throw(_("Treasury Period Locks must be created through the document lifecycle."), frappe.PermissionError)
		if not self.from_date or not self.to_date or getdate(self.from_date) > getdate(self.to_date):
			frappe.throw(_("Enter a valid Treasury Period Lock date range."))
		self.from_date = getdate(self.from_date)
		self.to_date = getdate(self.to_date)
		self.reason = (self.reason or "").strip()
		if not self.reason:
			frappe.throw(_("Reason is required."))
		if _active_period_overlapping(self.from_date, self.to_date):
			frappe.throw(_("Active Treasury Period Locks cannot overlap."))
		self.flags.period_lock_write = _ACTIVATE

	def db_insert(self, *args, **kwargs):
		if self.flags.period_lock_write is not _ACTIVATE:
			frappe.throw(_("Treasury Period Locks must be created through the document lifecycle."), frappe.PermissionError)
		self.flags.pop("period_lock_write", None)
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		if self.flags.period_lock_write is not _RELEASE:
			frappe.throw(_("Treasury Period Locks can only be changed through Release Period Lock."), frappe.PermissionError)
		return super().db_update()

	def db_set(self, *args, **kwargs):
		frappe.throw(_("Treasury Period Locks can only be changed through Release Period Lock."), frappe.PermissionError)

	def before_rename(self, *args, **kwargs):
		frappe.throw(_("Treasury Period Locks are retained for audit."), frappe.PermissionError)

	def on_trash(self):
		frappe.throw(_("Treasury Period Locks are retained for audit."), frappe.PermissionError)

	@frappe.whitelist(methods=["POST"])
	def release_period_lock(self, reason: str) -> str:
		frappe.has_permission(DOCTYPE, "write", doc=self.name, throw=True)
		clean_reason = (reason or "").strip()
		if not clean_reason:
			frappe.throw(_("Reason is required."))
		frappe.db.get_value("DocType", DOCTYPE, "name", for_update=True)
		doc = frappe.get_doc(DOCTYPE, self.name, for_update=True)
		frappe.has_permission(DOCTYPE, "write", doc=doc, throw=True)
		if doc.status == "Released" and doc.release_reason == clean_reason:
			return doc.status
		if doc.status != "Active":
			frappe.throw(_("Only an active Treasury Period Lock can be released."))
		doc.release_reason = clean_reason
		doc.status = "Released"
		doc.released_at = local_now()
		doc.released_by = frappe.session.user
		doc.flags.period_lock_write = _RELEASE
		try:
			doc.save()
		finally:
			doc.flags.pop("period_lock_write", None)
		return doc.status
