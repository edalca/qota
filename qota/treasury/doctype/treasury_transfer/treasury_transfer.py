# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from __future__ import annotations

from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.common.dates import local_now
from qota.treasury.doctype.cash_session.cash_session import lock_cash_sessions
from qota.treasury.doctype.collection_point.collection_point import (
	lock_and_validate_point_access,
	lock_collection_points,
)
from qota.treasury.doctype.collection_user.collection_user import get_collection_user_for_user
from qota.treasury.doctype.treasury_account.treasury_account import lock_treasury_accounts
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	ALLOWED_CONTAINER_TYPES,
	_TRANSFER_POSTING_AUTH,
	get_container_balances,
	record_transfer_movement,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open
from qota.treasury.doctype.treasury_settings.treasury_settings import assert_treasury_enabled
from qota.treasury.naming import next_treasury_document_name

DOCTYPE = "Treasury Transfer"
PENDING = "Pending Receipt"
_DRAFT_WRITE = object()
_TRANSFER_DECISION = object()
_RESERVATION_LINK = object()


def on_doctype_update():
	for direction in ("origin", "destination"):
		frappe.db.add_index(
			DOCTYPE, [f"{direction}_session", "docstatus", "status"], f"ttr_{direction}_pending"
		)


def _endpoint(doc, side):
	return doc.get(f"{side}_type"), doc.get(f"{side}_name")


def _can_read_endpoint(doc, side, user=None):
	container_type, name = _endpoint(doc, side)
	return container_type in ALLOWED_CONTAINER_TYPES and bool(name) and frappe.has_permission(
		container_type, "read", doc=name, user=user
	)


def has_permission(doc, ptype=None, user=None, **kwargs):
	"""Limit native document permissions to users authorized on a relevant endpoint."""
	if ptype == "cancel":
		return _can_read_endpoint(doc, "origin", user) and doc.emitted_by == (user or frappe.session.user)
	if ptype in ("create", "delete") or (cint(doc.docstatus) == 0 and ptype in ("write", "submit")):
		return _can_read_endpoint(doc, "origin", user)
	return any(_can_read_endpoint(doc, side, user) for side in ("origin", "destination"))


def get_permission_query_conditions(user=None):
	"""Use the native permission-filtered population of each container DocType."""
	user = user or frappe.session.user
	conditions = []
	for container_type in ALLOWED_CONTAINER_TYPES:
		if not frappe.has_permission(container_type, "read", user=user):
			continue
		names = frappe.get_list(container_type, pluck="name", limit_page_length=0, user=user)
		if not names:
			continue
		safe_names = ", ".join(frappe.db.escape(name) for name in names)
		for side in ("origin", "destination"):
			conditions.append(
				f"(`tabTreasury Transfer`.`{side}_type` = {frappe.db.escape(container_type)}"
				f" AND `tabTreasury Transfer`.`{side}_name` IN ({safe_names}))"
			)
	return "(" + " OR ".join(conditions) + ")" if conditions else "1 = 0"


def _exact_positive_amount(value, quantum):
	try:
		amount = Decimal(str(value))
		if amount.is_finite() and amount > 0 and amount % quantum == 0:
			return amount.quantize(quantum)
	except (InvalidOperation, ValueError):
		pass
	frappe.throw(_("Transfer amount must be positive and an exact multiple of {0}.").format(quantum))


def _lock_endpoints(doc, operating_side):
	"""Lock operator, points, sessions and accounts before the transfer header."""
	origin, destination = _endpoint(doc, "origin"), _endpoint(doc, "destination")
	endpoints = (origin, destination)
	if any(kind not in ALLOWED_CONTAINER_TYPES or not name for kind, name in endpoints) or origin == destination:
		frappe.throw(_("Select two different Treasury containers."))
	if not _can_read_endpoint(doc, operating_side):
		frappe.throw(_("You do not have access to this transfer's operating container."), frappe.PermissionError)

	kind, point = _endpoint(doc, operating_side)
	if kind == "Collection Point":
		get_collection_user_for_user(for_update=True)
	points = [name for kind, name in endpoints if kind == "Collection Point"]
	lock_collection_points(points)
	operator = None
	if kind == "Collection Point":
		operator, _ = lock_and_validate_point_access(point)

	if cint(doc.docstatus) == 0 or not doc.emitted_by:
		sessions = frappe.db.get_values(
			"Cash Session",
			{"collection_point": ("in", points), "status": "Open", "docstatus": 1},
			["name", "collection_point", "collection_user", "enablement_cycle", "opened_at", "status", "docstatus"],
			as_dict=True,
			order_by="name asc",
			for_update=True,
		) if points else []
	else:
		names = lock_cash_sessions([doc.origin_session, doc.destination_session])
		sessions = [
			frappe.db.get_value(
				"Cash Session", name,
				["name", "collection_point", "collection_user", "enablement_cycle", "opened_at", "status", "docstatus"],
				as_dict=True, for_update=True,
			)
			for name in names
		]
	lock_treasury_accounts(name for kind, name in endpoints if kind == "Treasury Account")
	return {session.collection_point: session for session in sessions}, operator


def _check_operating_sessions(doc, sessions, operator, side, cycle, at, *, issuing=False):
	for current_side in ("origin", "destination"):
		kind, name = _endpoint(doc, current_side)
		if kind != "Collection Point":
			continue
		session = sessions.get(name)
		if (
			not session or session.status != "Open" or cint(session.docstatus) != 1
			or session.enablement_cycle != cycle.name
			or (issuing and (not session.opened_at or getdate(session.opened_at) != getdate(at)))
			or (not issuing and doc.get(f"{current_side}_session") != session.name)
		):
			frappe.throw(_("Collection Point {0} requires its open Cash Session for this transfer.").format(name))
		if current_side == side and (not operator or session.collection_user != operator.name):
			frappe.throw(_("Only the operator responsible for the Cash Session can act on this transfer."), frappe.PermissionError)
		if issuing:
			doc.set(f"{current_side}_session", session.name)


def _check_enabled_endpoints(doc, *, include_destination=True):
	sides = ("origin", "destination") if include_destination else ("origin",)
	for side in sides:
		kind, name = _endpoint(doc, side)
		if not cint(frappe.db.get_value(kind, name, "enabled", for_update=True)):
			frappe.throw(_("Treasury container {0} is disabled.").format(name))


class TreasuryTransfer(Document):
	def autoname(self):
		self.name = next_treasury_document_name(self)

	def check_if_latest(self):
		if cint(self.docstatus) == 1 and self.flags.transfer_decision is not _TRANSFER_DECISION:
			self.flags.transfer_submission_locks = _lock_endpoints(self, "origin")
		return super().check_if_latest()

	def validate(self):
		previous = self.get_doc_before_save()
		ptype = "create" if self.is_new() else "write"
		if not frappe.has_permission(DOCTYPE, ptype, doc=self) or not _can_read_endpoint(self, "origin"):
			frappe.throw(_("You cannot write this Treasury Transfer."), frappe.PermissionError)
		if previous and (cint(previous.docstatus) != 0 or not _can_read_endpoint(previous, "origin")):
			frappe.throw(_("Only authorized draft transfers can be edited."), frappe.PermissionError)
		origin, destination = _endpoint(self, "origin"), _endpoint(self, "destination")
		if any(kind not in ALLOWED_CONTAINER_TYPES or not name for kind, name in (origin, destination)) or origin == destination:
			frappe.throw(_("Select two different Treasury containers."))
		try:
			amount = Decimal(str(self.amount))
			if not amount.is_finite() or amount <= 0:
				raise ValueError
		except (InvalidOperation, ValueError):
			frappe.throw(_("Transfer amount must be positive."))

		self.status = "Draft"
		for field in (
			"enablement_cycle", "currency", "origin_session", "destination_session", "emitted_by",
			"emitted_at", "decided_by", "decided_at", "decision_reason", "reservation_entry",
			"origin_entry", "destination_entry", "release_entry",
		):
			self.set(field, None)
		self.custody_confirmed = 0
		self.flags.transfer_draft_write = _DRAFT_WRITE

	def before_submit(self):
		if not frappe.has_permission(DOCTYPE, "submit", doc=self):
			frappe.throw(_("You cannot submit this Treasury Transfer."), frappe.PermissionError)
		sessions, operator = self.flags.transfer_submission_locks
		now = local_now()
		assert_period_open(getdate(now))
		cycle = assert_treasury_enabled(lock_mode="SHARE")
		_check_enabled_endpoints(self)
		_check_operating_sessions(self, sessions, operator, "origin", cycle, now, issuing=True)
		quantum = Decimal(1).scaleb(-cint(cycle.currency_precision))
		self.amount = _exact_positive_amount(self.amount, quantum)
		for side in ("origin", "destination"):
			kind, name = _endpoint(self, side)
			balances = get_container_balances(kind, name, cycle.name, for_update=True)
			if not balances["has_opening_balance"]:
				frappe.throw(_("Treasury container {0} requires an opening balance.").format(name))
		self.enablement_cycle = cycle.name
		self.currency = cycle.currency
		self.emitted_at = now
		self.emitted_by = frappe.session.user
		self.status = PENDING

	def db_insert(self, *args, **kwargs):
		if self.flags.transfer_draft_write is not _DRAFT_WRITE:
			frappe.throw(_("Treasury Transfers must be saved through the document lifecycle."), frappe.PermissionError)
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		if self.flags.transfer_decision is not _TRANSFER_DECISION and (
			self.flags.transfer_draft_write is not _DRAFT_WRITE
			or not self.get_doc_before_save()
			or cint(self.get_doc_before_save().docstatus) != 0
		):
			frappe.throw(_("Submitted Treasury Transfers cannot be edited directly."), frappe.PermissionError)
		return super().db_update()

	def db_set(self, fieldname, value=None, *args, **kwargs):
		if self.flags.transfer_reservation_link is not _RESERVATION_LINK or fieldname != "reservation_entry":
			frappe.throw(_("Treasury Transfers must be saved through the document lifecycle."), frappe.PermissionError)
		return super().db_set(fieldname, value, *args, **kwargs)

	def on_submit(self):
		entry = record_transfer_movement(
			self.name, "Transfer Reservation", self.emitted_at, posting_authority=_TRANSFER_POSTING_AUTH
		)
		self.flags.transfer_reservation_link = _RESERVATION_LINK
		try:
			self.db_set("reservation_entry", entry.name)
		finally:
			self.flags.pop("transfer_reservation_link", None)

	def before_cancel(self):
		if self.flags.transfer_decision is not _TRANSFER_DECISION:
			frappe.throw(_("Use the authorized transfer cancellation action with reason and custody confirmation."))
		# The ledger preserves the reservation and release as links to this
		# historical request. Other dependent documents still block cancellation.
		self.ignore_linked_doctypes = ("Treasury Ledger Entry",)

	def before_update_after_submit(self):
		if self.flags.transfer_decision is not _TRANSFER_DECISION:
			frappe.throw(_("Submitted Treasury Transfers cannot be edited directly."), frappe.PermissionError)

	def on_trash(self):
		if cint(self.docstatus) or not _can_read_endpoint(self, "origin"):
			frappe.throw(_("Only authorized draft transfers can be deleted."), frappe.PermissionError)


def _can_decide(doc, status):
	side = "origin" if status == "Cancelled" else "destination"
	permission = "cancel" if status == "Cancelled" else "submit"
	actor = frappe.session.user
	return (
		actor and actor != "Guest"
		and ((actor == doc.emitted_by) == (side == "origin"))
		and frappe.has_permission(DOCTYPE, permission, doc=doc)
		and frappe.has_permission(DOCTYPE, "write", doc=doc)
		and _can_read_endpoint(doc, side)
	)


def _decide_transfer(name, status, *, amount=None, reason=None):
	doc = frappe.get_doc(DOCTYPE, name)
	if not _can_decide(doc, status):
		frappe.throw(_("You cannot make this Treasury Transfer decision."), frappe.PermissionError)
	side = "origin" if status == "Cancelled" else "destination"
	sessions, operator = _lock_endpoints(doc, side)
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	if not _can_decide(doc, status):
		frappe.throw(_("You cannot make this Treasury Transfer decision."), frappe.PermissionError)

	if status == "Received":
		precision = frappe.db.get_value("Treasury Enablement Cycle", doc.enablement_cycle, "currency_precision")
		quantum = Decimal(1).scaleb(-cint(precision))
		if _exact_positive_amount(amount, quantum) != Decimal(str(doc.amount)):
			frappe.throw(_("Confirm the full amount actually received."))
	elif not (reason := (reason or "").strip()):
		frappe.throw(_("A reason is required."))

	if doc.status == status and doc.decided_by == frappe.session.user and (doc.decision_reason or None) == reason:
		return {"name": doc.name, "status": doc.status}
	if cint(doc.docstatus) != 1 or doc.status != PENDING or not doc.reservation_entry:
		frappe.throw(_("This transfer is no longer pending receipt."))

	now = local_now()
	assert_period_open(getdate(now))
	cycle = assert_treasury_enabled(lock_mode="SHARE")
	if doc.enablement_cycle != cycle.name:
		frappe.throw(_("This transfer does not belong to the active Treasury cycle."))
	_check_enabled_endpoints(doc, include_destination=status == "Received")
	_check_operating_sessions(doc, sessions, operator, side, cycle, now)
	if status == "Received":
		doc.origin_entry = record_transfer_movement(
			doc.name, "Transfer Out", now, posting_authority=_TRANSFER_POSTING_AUTH
		).name
		doc.destination_entry = record_transfer_movement(
			doc.name, "Transfer In", now, posting_authority=_TRANSFER_POSTING_AUTH
		).name
	else:
		doc.release_entry = record_transfer_movement(
			doc.name, "Transfer Release", now, posting_authority=_TRANSFER_POSTING_AUTH
		).name
	doc.status = status
	doc.decided_at = now
	doc.decided_by = frappe.session.user
	doc.decision_reason = reason
	doc.custody_confirmed = int(status == "Cancelled")
	doc.flags.transfer_decision = _TRANSFER_DECISION
	try:
		if status == "Cancelled":
			doc.cancel()
		else:
			doc.save()
	finally:
		doc.flags.pop("transfer_decision", None)
	return {"name": doc.name, "status": doc.status}


@frappe.whitelist(methods=["POST"])
def accept_transfer(name: str, received_amount):
	return _decide_transfer(name, "Received", amount=received_amount)


@frappe.whitelist(methods=["POST"])
def reject_transfer(name: str, reason: str):
	return _decide_transfer(name, "Rejected", reason=reason)


@frappe.whitelist(methods=["POST"])
def cancel_pending_transfer(name: str, reason: str, custody_confirmed: bool):
	if custody_confirmed is not True:
		frappe.throw(_("Confirm that the funds remain in the custody of the origin."))
	return _decide_transfer(name, "Cancelled", reason=reason)


@frappe.whitelist(methods=["GET"])
def get_transfer_actions(name: str):
	doc = frappe.get_doc(DOCTYPE, name)
	doc.check_permission("read")
	if cint(doc.docstatus) != 1 or doc.status != PENDING:
		return {}
	actions = {}
	for status in ("Received", "Rejected", "Cancelled"):
		side = "origin" if status == "Cancelled" else "destination"
		if not _can_decide(doc, status):
			continue
		kind, _ = _endpoint(doc, side)
		if kind == "Collection Point":
			session = doc.get(f"{side}_session")
			operator = frappe.db.get_value("Cash Session", session, "collection_user") if session else None
			if not operator or frappe.db.get_value("Collection User", operator, "user") != frappe.session.user:
				continue
		actions[status] = True
	return actions
