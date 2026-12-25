# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Controlled registry of individual cash count discrepancies awaiting formal reconciliation."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_datetime, now

from qota.common.dates import local_now
from qota.common.money import to_decimal
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	lock_active_enablement_cycle,
)
from qota.common.naming import next_document_name

_RECONCILIATION_INSERT_AUTH = object()
_RECONCILIATION_UPDATE_AUTH = object()

ACTIVE_ITEM_TYPES: tuple[str, ...] = ("Cash Shortage", "Cash Surplus")
ACTIVE_ORIGIN_STAGES: tuple[str, ...] = ("Opening", "Closing")
ALLOWED_CONTAINER_TYPES: tuple[str, ...] = ("Collection Point", "Treasury Account", "Bank Account")


def reconciliation_container_conditions(doctype, fields, user=None):
	"""Limit native list queries to real containers visible under Frappe permissions."""
	user = user or frappe.session.user
	if user == "Administrator":
		return None
	names_by_type = {}
	for container_type in ALLOWED_CONTAINER_TYPES:
		if frappe.has_permission(container_type, "read", user=user):
			names_by_type[container_type] = frappe.get_list(
				container_type, pluck="name", limit_page_length=0, user=user
			)
	table = f"`tab{doctype}`"
	conditions = []
	for type_field, name_field, optional in fields:
		kind = f"{table}.`{type_field}`"
		name = f"{table}.`{name_field}`"
		branches = []
		for container_type, names in names_by_type.items():
			if names:
				allowed = ", ".join(frappe.db.escape(entry) for entry in names)
				branches.append(f"({kind} = {frappe.db.escape(container_type)} AND {name} IN ({allowed}))")
		if optional:
			branches.append(f"(COALESCE({kind}, '') = '' AND COALESCE({name}, '') = '')")
		conditions.append(f"({' OR '.join(branches)})" if branches else "1 = 0")
	return " AND ".join(conditions)


def can_read_reconciliation_containers(doc, fields, user=None):
	"""Apply native container permissions to protected Dynamic Links."""
	for type_field, name_field, optional in fields:
		container_type, container_name = doc.get(type_field), doc.get(name_field)
		if not container_name and (doc.is_new() or (optional and not container_type)):
			continue
		if container_type not in ALLOWED_CONTAINER_TYPES or not container_name:
			return False
		if not frappe.has_permission(container_type, "read", doc=container_name, user=user):
			return False
	# Frappe still applies DocPerm and User Permission after a successful hook.
	return True


_CONTAINER_FIELDS = (("container_type", "container_name", False),)


def get_permission_query_conditions(user=None):
	return reconciliation_container_conditions("Treasury Reconciliation Item", _CONTAINER_FIELDS, user)


def has_permission(doc, user=None, permission_type=None, **kwargs):
	return can_read_reconciliation_containers(doc, _CONTAINER_FIELDS, user)


def on_container_disable_validation(doc, method=None) -> None:
	"""Veto disabling a Treasury Account or Bank Account while reconciliation items are pending."""
	pending = frappe.db.sql(
		"""
		SELECT name
		FROM `tabTreasury Reconciliation Item`
		WHERE container_type = %s
		  AND container_name = %s
		  AND (status IN ('Open', 'Partially Resolved') OR pending_amount > 0)
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.doctype, doc.name),
	)
	if pending:
		frappe.throw(
			_("Cannot disable {0} {1} while reconciliation item {2} is pending.").format(
				_(doc.doctype), doc.name, pending[0][0]
			)
		)


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	count = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabTreasury Reconciliation Item`
		WHERE status IN ('Open', 'Partially Resolved') OR pending_amount > 0
		LOCK IN SHARE MODE""",
	)[0][0]
	reason = _("Unresolved reconciliation items ({0})").format(count)
	seal.record("Treasury Reconciliation Item", ok=not count, reason=reason)


def get_reconciliation_items_summary(item_names: Iterable[str], quantum: Decimal) -> list[dict]:
	"""Owner summary projection for specific Treasury Reconciliation Item identifiers."""
	names = sorted({str(name).strip() for name in (item_names or ()) if name and str(name).strip()})
	if not names:
		return []
	placeholders = ", ".join(["%s"] * len(names))
	rows = frappe.db.sql(
		f"""
		SELECT name, item_type, origin_stage, status, original_amount, pending_amount, reason
		FROM `tabTreasury Reconciliation Item`
		WHERE name IN ({placeholders})
		ORDER BY detected_at ASC, name ASC LOCK IN SHARE MODE
		""",
		tuple(names),
		as_dict=True,
	)
	return [
		{
			"name": item["name"],
			"item_type": item["item_type"],
			"origin_stage": item["origin_stage"],
			"status": item["status"],
			"original_amount": str(to_decimal(item["original_amount"], quantum)),
			"pending_amount": str(to_decimal(item["pending_amount"], quantum)),
			"reason": item["reason"] or "",
		}
		for item in rows
	]


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any Treasury Reconciliation Item."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabTreasury Reconciliation Item`
		WHERE container_type = 'Bank Account' AND container_name = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by Treasury Reconciliation Item {1}.").format(
				doc.name, rows[0][0]
			)
		)


def on_collection_point_trash(doc, method=None) -> None:
	"""Veto deleting a Collection Point referenced by any Treasury Reconciliation Item."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabTreasury Reconciliation Item`
		WHERE collection_point = %s OR (container_type = 'Collection Point' AND container_name = %s)
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name, doc.name),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Collection Point {0} because it is referenced by Treasury Reconciliation Item {1}.").format(
				doc.name, rows[0][0]
			)
		)


def on_collection_user_trash(doc, method=None) -> None:
	"""Veto deleting a Collection User referenced by any Treasury Reconciliation Item."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabTreasury Reconciliation Item`
		WHERE collection_user = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Collection User {0} because it is referenced by Treasury Reconciliation Item {1}.").format(
				doc.name, rows[0][0]
			)
		)


def exact_reconciliation_amount(value, quantum: Decimal) -> Decimal:
	try:
		amount = Decimal(str(value))
		if amount.is_finite() and amount % quantum == 0:
			return amount.quantize(quantum)
	except (InvalidOperation, ValueError):
		pass
	frappe.throw(_("Enter an amount that is an exact multiple of the currency minimum unit ({0}).").format(quantum))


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
		self.name = next_document_name(self)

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


def apply_reconciliation_resolution(item, amount: Decimal, *, reversal: bool = False) -> None:
	"""Update only the disposition of an item already locked by its authorized operation."""
	item.check_permission("read")
	quantum = Decimal(1).scaleb(-cint(item.currency_precision))
	amount = exact_reconciliation_amount(amount, quantum)
	original = to_decimal(item.original_amount, quantum)
	resolved = to_decimal(item.resolved_amount, quantum)
	pending = to_decimal(item.pending_amount, quantum)
	if amount <= 0 or pending < 0 or resolved < 0 or resolved + pending != original:
		frappe.throw(_("The reconciliation item has invalid amounts."))
	resolved += -amount if reversal else amount
	if not 0 <= resolved <= original:
		frappe.throw(_("The amount exceeds the balance of reconciliation item {0}.").format(item.name))
	pending = original - resolved
	item.resolved_amount = resolved
	item.pending_amount = pending
	item.status = "Open"
	if resolved:
		item.status = "Partially Resolved" if pending else "Resolved"
	item.modified = now()
	item.modified_by = frappe.session.user
	# The item is read-only to operators. Its authorized parent transaction
	# writes the derived fields while retaining the original locked record.
	item.flags.reconciliation_update_auth = _RECONCILIATION_UPDATE_AUTH
	try:
		item.db_update()
	finally:
		item.flags.pop("reconciliation_update_auth", None)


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
