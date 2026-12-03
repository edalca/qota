# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Controlled registry of individual cash count discrepancies awaiting formal reconciliation."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_datetime

from qota.common.dates import local_now
from qota.common.money import to_decimal
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	lock_active_enablement_cycle,
)
from qota.treasury.naming import next_treasury_document_name

_RECONCILIATION_INSERT_AUTH = object()
_RECONCILIATION_UPDATE_AUTH = object()

ACTIVE_ITEM_TYPES: tuple[str, ...] = ("Cash Shortage", "Cash Surplus")
ACTIVE_ORIGIN_STAGES: tuple[str, ...] = ("Opening", "Closing")
ALLOWED_CONTAINER_TYPES: tuple[str, ...] = ("Collection Point", "Treasury Account")


def lock_reconciliation_items(names: Iterable[str]) -> list[str]:
	"""Lock Treasury Reconciliation Item header rows in ascending name order (`L14`)."""
	unique_names = sorted({str(name).strip() for name in names if name and str(name).strip()})
	if not unique_names:
		return []
	return list(
		frappe.db.get_values(
			"Treasury Reconciliation Item",
			filters={"name": ("in", unique_names)},
			fieldname="name",
			order_by="name asc",
			for_update=True,
			pluck=True,
		)
		or ()
	)


def on_doctype_update() -> None:
	frappe.db.add_index(
		"Treasury Reconciliation Item",
		["enablement_cycle", "container_type", "container_name", "status"],
		"tri_cycle_container_status",
	)
	frappe.db.add_index(
		"Treasury Reconciliation Item",
		["reference_doctype", "reference_name"],
		"tri_reference_lookup",
	)


class TreasuryReconciliationItem(Document):
	def autoname(self) -> None:
		self.name = next_treasury_document_name(self)

	def db_insert(self, *args, **kwargs):
		if self.flags.get("reconciliation_insert_auth") is not _RECONCILIATION_INSERT_AUTH:
			frappe.throw(
				_("Treasury Reconciliation Item records can only be created by authorized Treasury operations."),
				frappe.PermissionError,
			)
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		if self.flags.get("reconciliation_update_auth") is not _RECONCILIATION_UPDATE_AUTH:
			frappe.throw(
				_("Treasury Reconciliation Item records cannot be edited directly."),
				frappe.PermissionError,
			)
		return super().db_update()

	def before_rename(self, *args, **kwargs):
		frappe.throw(_("Treasury Reconciliation Item records cannot be renamed."), frappe.PermissionError)

	def on_trash(self):
		frappe.throw(_("Treasury Reconciliation Item records cannot be deleted."), frappe.PermissionError)


def create_reconciliation_item(
	*,
	enablement_cycle: str,
	item_type: str,
	origin_stage: str,
	container_type: str,
	container_name: str,
	original_amount,
	reference_doctype: str,
	reference_name: str,
	treasury_ledger_entry: str,
	reason: str,
	idempotency_key: str,
	collection_point: str | None = None,
	collection_user: str | None = None,
	cash_session: str | None = None,
	detected_at=None,
	detected_by: str | None = None,
) -> Document:
	"""Create an individual reconciliation item linked to its Treasury Ledger Entry without netting."""
	if item_type not in ACTIVE_ITEM_TYPES:
		frappe.throw(_("Treasury Reconciliation Item type {0} is not active.").format(item_type))
	if origin_stage not in ACTIVE_ORIGIN_STAGES:
		frappe.throw(_("Treasury Reconciliation Item origin stage {0} is not active.").format(origin_stage))
	if container_type not in ALLOWED_CONTAINER_TYPES:
		frappe.throw(_("Invalid container type: {0}.").format(container_type))
	container_name = (container_name or "").strip()
	if not container_name:
		frappe.throw(_("Container name is required."))

	reason_clean = (reason or "").strip()
	if len(reason_clean) < 3:
		frappe.throw(_("A reason of at least 3 characters is required for reconciliation items."))

	idempotency_key = (idempotency_key or "").strip()
	if not idempotency_key:
		frappe.throw(_("Idempotency Key is required for Treasury Reconciliation Item."))
	if not reference_doctype or not reference_name:
		frappe.throw(_("Reference DocType and Reference Name are required."))
	if not treasury_ledger_entry:
		frappe.throw(_("Treasury Ledger Entry is required for Treasury Reconciliation Item."))

	if (
		container_type != "Collection Point"
		or collection_point != container_name
		or reference_doctype != "Cash Session"
		or reference_name != cash_session
	):
		frappe.throw(_("Treasury movement does not match its source document."))
	if not frappe.db.get_value(container_type, container_name, "name", for_update=True):
		frappe.throw(_("Container name is required."))
	stage = origin_stage.lower()
	source = frappe.db.get_value(
		"Cash Session",
		cash_session,
		["collection_user", f"{stage}_reconciliation_item"],
		as_dict=True,
		for_update=True,
	)
	expected_key = f"TRI:CSES-{'OPEN' if origin_stage == 'Opening' else 'CLOSE'}:{cash_session}"
	if not source or source.collection_user != collection_user or idempotency_key != expected_key:
		frappe.throw(_("Treasury movement does not match its source document."))

	tle_row = frappe.db.get_value(
		"Treasury Ledger Entry",
		treasury_ledger_entry,
		[
			"enablement_cycle",
			"container_type",
			"container_name",
			"currency",
			"currency_precision",
			"amount",
			"movement_type",
			"reference_doctype",
			"reference_name",
			"cash_session",
		],
		as_dict=True,
		for_update=True,
	)
	if not tle_row:
		frappe.throw(_("Treasury Ledger Entry {0} does not exist.").format(treasury_ledger_entry))
	currency = tle_row.currency
	precision = cint(tle_row.currency_precision)
	quantum = Decimal(1).scaleb(-precision)
	zero = Decimal("0").quantize(quantum)
	try:
		raw_amount = Decimal(str(original_amount).strip())
	except (InvalidOperation, ValueError):
		frappe.throw(_("Original Amount must be a valid decimal number."))
	if not raw_amount.is_finite() or raw_amount <= zero or raw_amount % quantum != zero:
		frappe.throw(
			_("Original Amount must be positive and an exact multiple of the currency minimum unit ({0}).").format(
				quantum
			)
		)
	amount_dec = raw_amount.quantize(quantum)
	entries_match = {
		"enablement_cycle": enablement_cycle,
		"container_type": container_type,
		"container_name": container_name,
		"reference_doctype": reference_doctype,
		"reference_name": reference_name,
		"cash_session": cash_session,
	}
	if (
		tle_row.movement_type != f"{origin_stage} {item_type}"
		or to_decimal(tle_row.amount, quantum) != amount_dec
		or any(tle_row.get(field) != value for field, value in entries_match.items())
	):
		frappe.throw(
			_("Treasury Reconciliation Item attributes do not match Treasury Ledger Entry {0}.").format(
				treasury_ledger_entry
			)
		)

	existing_name = source.get(f"{stage}_reconciliation_item") or frappe.db.get_value(
		"Treasury Reconciliation Item", {"idempotency_key": idempotency_key}
	)
	if existing_name:
		existing = frappe.get_doc("Treasury Reconciliation Item", existing_name, for_update=True)
		if (
			existing.idempotency_key == idempotency_key
			and existing.item_type == item_type
			and existing.origin_stage == origin_stage
			and existing.collection_point == collection_point
			and existing.collection_user == collection_user
			and existing.treasury_ledger_entry == treasury_ledger_entry
			and to_decimal(existing.original_amount, quantum) == amount_dec
			and all(existing.get(field) == value for field, value in entries_match.items())
		):
			return existing
		frappe.throw(
			_("Idempotency key collision detected for Treasury Reconciliation Item ({0}).").format(
				idempotency_key
			)
		)

	active = lock_active_enablement_cycle()
	if not active or active["name"] != enablement_cycle:
		frappe.throw(_("Treasury Enablement Cycle {0} is not Active.").format(enablement_cycle))

	item = frappe.new_doc("Treasury Reconciliation Item")
	item.enablement_cycle = enablement_cycle
	item.item_type = item_type
	item.status = "Open"
	item.origin_stage = origin_stage
	item.container_type = container_type
	item.container_name = container_name
	item.treasury_account = container_name if container_type == "Treasury Account" else None
	item.collection_point = collection_point
	item.collection_user = collection_user
	item.cash_session = cash_session
	item.reference_doctype = reference_doctype
	item.reference_name = reference_name
	item.treasury_ledger_entry = treasury_ledger_entry
	item.currency = currency
	item.currency_precision = precision
	item.original_amount = amount_dec
	item.resolved_amount = zero
	item.pending_amount = amount_dec
	item.detected_at = get_datetime(detected_at) if detected_at else local_now()
	item.detected_by = (detected_by or frappe.session.user or "").strip() or "Administrator"
	item.reason = reason_clean
	item.idempotency_key = idempotency_key

	item.flags.reconciliation_insert_auth = _RECONCILIATION_INSERT_AUTH
	try:
		item.insert(ignore_permissions=True)
	finally:
		item.flags.pop("reconciliation_insert_auth", None)
		item.flags.pop("ignore_permissions", None)
	return item
