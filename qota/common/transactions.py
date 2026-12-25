# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Canonical transactional lock hierarchy, execution capabilities, savepoint isolation,
and bilateral historical provenance guards shared across Qota modules.

This package is strictly autonomous and must never import functional Qota modules.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from qota.common.money import to_decimal

# ---------------------------------------------------------------------------
# Canonical 30-level lock hierarchy (L0 -> L18)
# ---------------------------------------------------------------------------

LOCK_LEVEL_ORDER: tuple[str, ...] = (
	"L0",    # DocType Treasury Enablement Cycle sentinel
	"L0b",   # Treasury Period Lock sentinel & rows
	"L0c",   # Active Treasury Enablement Cycle
	"L1a",   # Billing Year -> Billing Cycle
	"L1b",   # Premises
	"L2",    # Service Contract (name ASC)
	"L3",    # Contract Service & History & Meter Reading
	"L4a",   # Debt Sources (BR -> MB -> CB -> SCH -> SF -> SR -> SSC)
	"L4b",   # Debt Ledger Entry (name ASC)
	"L5",    # Advance Ledger Entry (FIFO)
	"L6",    # Debt Refinancing & Revision
	"L7b",   # Payment Receipt
	"L7c",   # Payment Receipt Adjustment / Advance Operation
	"L8",    # Collection User
	"L9",    # Collection Point
	"L10",   # Cash Session & Exceptional Closure
	"L11a",  # Bank Account
	"L11b",  # POS Terminal
	"L12a",  # Bank Deposit
	"L12b",  # Bank Deposit Refund
	"L13",   # Treasury Account
	"L14b",  # Treasury Opening Balance
	"L15a",  # Treasury Reconciliation Item
	"L15b",  # Treasury Reconciliation Operation -> Account Reconciliation
	"L16a",  # Treasury Beneficiary
	"L16b",  # Fund Advance
	"L16c",  # Expense Receipt -> Income Receipt
	"L16d",  # Fund Settlement
	"L17",   # Treasury Transfer
	"L18",   # Currency Denomination / Singles / Catalogs
)

LOCK_LEVEL_RANK: dict[str, int] = {level: idx for idx, level in enumerate(LOCK_LEVEL_ORDER)}

# ---------------------------------------------------------------------------
# Transaction generation tracking (per db connection / transaction boundary)
# ---------------------------------------------------------------------------


def get_tx_generation() -> int:
	"""Return a monotonically increasing transaction generation for the current request/tx."""
	_ensure_tx_hooks_registered()
	return getattr(frappe.local, "_qota_tx_generation", 0)


def _ensure_tx_hooks_registered() -> None:
	db = getattr(frappe.local, "db", None)
	if db is None:
		return
	if db._conn is None:
		db.connect()
	identity = (db, db._conn)
	if getattr(frappe.local, "_qota_tx_connection", None) == identity:
		return
	_reset_transaction()
	frappe.local._qota_tx_connection = identity

	def end_transaction() -> None:
		if getattr(frappe.local, "_qota_tx_connection", None) == identity:
			_reset_transaction()

	db.after_commit.add(end_transaction)
	db.after_rollback.add(end_transaction)


def _transaction_authorizations() -> dict:
	if not hasattr(frappe.local, "_qota_tx_authorizations"):
		frappe.local._qota_tx_authorizations = {}
	return frappe.local._qota_tx_authorizations


def register_transaction_authorization(identity, authorization) -> None:
	get_tx_generation()
	registry = _transaction_authorizations()
	if identity in registry:
		raise ValueError("Transaction authorization is already registered")
	registry[identity] = authorization


def pop_transaction_authorization(identity):
	get_tx_generation()
	return _transaction_authorizations().pop(identity, None)


def _reset_transaction() -> None:
	frappe.local._qota_tx_generation = getattr(frappe.local, "_qota_tx_generation", 0) + 1
	frappe.local._qota_tx_connection = None
	for authorization in _transaction_authorizations().values():
		authorization.valid = False
	_transaction_authorizations().clear()
	frappe.local._qota_tx_locked_set = set()
	frappe.local._qota_tx_max_lock_rank = -1


def get_tx_locked_set() -> frozenset[tuple[str, str, str]]:
	"""Return the set of (level, doctype, name) acquired in the current transaction."""
	return frozenset(getattr(frappe.local, "_qota_tx_locked_set", set()))


def record_tx_lock(level: str, doctype: str, name: str, *, allow_recheck: bool = True) -> None:
	"""Record an acquired lock in the current transaction's canonical order tracker."""
	if level not in LOCK_LEVEL_RANK:
		raise ValueError(f"Unknown canonical lock level: {level!r}")
	_ensure_tx_hooks_registered()
	locked_set: set[tuple[str, str, str]] = getattr(frappe.local, "_qota_tx_locked_set", None)
	if locked_set is None:
		locked_set = set()
		frappe.local._qota_tx_locked_set = locked_set
	key = (level, doctype, str(name))
	if key in locked_set and allow_recheck:
		return
	rank = LOCK_LEVEL_RANK[level]
	max_rank = getattr(frappe.local, "_qota_tx_max_lock_rank", -1)
	if rank < max_rank:
		frappe.throw(
			_("Transactional lock order violation: cannot acquire {0} ({1} {2}) after a higher lock level.").format(
				level, doctype, name
			)
		)
	locked_set.add(key)
	if rank > max_rank:
		frappe.local._qota_tx_max_lock_rank = rank


def canonical_payload_digest(payload: Any) -> str:
	"""Compute a deterministic SHA-256 digest over canonical JSON-serializable data."""
	encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
	return hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# Canonical lock acquisition helper
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LockSpec:
	level: str
	doctype: str
	name: str
	mode: str = "UPDATE"  # "UPDATE" or "SHARE"
	subrank: int = 0


def acquire_canonical_locks(specs: Sequence[LockSpec]) -> frozenset[tuple[str, str, str]]:
	"""Acquire a batch of row locks in strict canonical L0..L18 order.

	Deduplicates identical (level, doctype, name) entries by upgrading to the strongest
	requested mode (UPDATE > SHARE) and earliest intra-level subrank before acquiring
	any lock, preventing lock upgrades and intra-level inversions.
	"""
	if not specs:
		return frozenset()

	merged: dict[tuple[str, str, str], tuple[str, int]] = {}
	for spec in specs:
		if spec.level not in LOCK_LEVEL_RANK:
			raise ValueError(f"Unknown canonical lock level: {spec.level!r}")
		mode = spec.mode.upper()
		if mode not in ("UPDATE", "SHARE"):
			raise ValueError(f"Unsupported lock mode: {spec.mode!r}")
		key = (spec.level, spec.doctype, str(spec.name))
		prev = merged.get(key)
		if prev is None:
			merged[key] = (mode, int(spec.subrank))
		else:
			prev_mode, prev_subrank = prev
			eff_mode = "UPDATE" if "UPDATE" in (prev_mode, mode) else "SHARE"
			merged[key] = (eff_mode, min(prev_subrank, int(spec.subrank)))

	ordered = sorted(
		merged.items(),
		key=lambda item: (
			LOCK_LEVEL_RANK[item[0][0]],
			item[1][1],
			item[0][1],
			item[0][2],
		),
	)

	acquired: set[tuple[str, str, str]] = set()
	for (level, doctype, name), (mode, _subrank) in ordered:
		clause = "FOR UPDATE" if mode == "UPDATE" else "LOCK IN SHARE MODE"
		record_tx_lock(level, doctype, name)
		if doctype == "Singles":
			frappe.db.sql(f"SELECT field FROM `tabSingles` WHERE doctype = %s ORDER BY field ASC {clause}", (name,))
		else:
			table = f"tab{doctype}"
			frappe.db.sql(f"SELECT name FROM `{table}` WHERE name = %s {clause}", (name,))
		acquired.add((level, doctype, name))

	return frozenset(acquired)


# ---------------------------------------------------------------------------
# Private in-memory ExecutionCapability registry (never in doc.flags / client)
# ---------------------------------------------------------------------------


@dataclass
class ExecutionCapability:
	capability_id: str
	site: str | None
	db_id: int
	tx_generation: int
	actor: str
	operation: str
	doctype: str
	name: str | None
	doc_id: int
	expected_modified: str | None
	action: str
	from_docstatus: int | None
	to_docstatus: int | None
	from_status: str | None
	to_status: str | None
	payload_digest: str
	document_digest: str
	locked_set: frozenset[tuple[str, str, str]]
	consumed: bool = False
	started: bool = False
	valid: bool = True
	_effect_digest: str | None = None

	@contextmanager
	def authorize_effect(self, doc, issuer, participant, payload):
		"""Bind one participant call to the active owner's exact values."""
		if (
			not self.started or self._effect_digest is not None
			or get_active_capability(doc) is not self
			or _transaction_authorizations().get((_OWNER_SCOPE, id(doc))) is not self
			or issuer is not type(doc)._execution_issuer
		):
			raise frappe.PermissionError
		self._effect_digest = canonical_payload_digest((participant, payload))
		try:
			yield
			if self._effect_digest is not None:
				raise frappe.PermissionError
		finally:
			self._effect_digest = None

	def consume_effect(self, participant, payload):
		if self._effect_digest != canonical_payload_digest((participant, payload)):
			raise frappe.PermissionError
		self._effect_digest = None


def _execution_document_digest(doc) -> str:
	data = doc.as_dict()
	data.pop("docstatus", None)
	return canonical_payload_digest(data)


_OWNER_SCOPE = object()


@contextmanager
def authorized_execution_plan(
	doc,
	*,
	operation: str,
	action: str,
	from_docstatus: int | None = None,
	to_docstatus: int | None = None,
	from_status: str | None = None,
	to_status: str | None = None,
	expected_modified: str | None = None,
	payload: Any = None,
	issuer=None,
	locked_set: frozenset[tuple[str, str, str]] | None = None,
) -> Iterator[ExecutionCapability]:
	"""Bind a private, single-use ExecutionCapability to a specific document instance.

	Must only be entered by top-level owner entrypoints AFTER actor/scope authorization,
	lock-free discovery, full union pre-locking, and fresh re-read.
	"""
	tx_gen = get_tx_generation()
	doc_id = id(doc)
	registry = _transaction_authorizations()
	key = ("execution", doc_id)
	if key in registry:
		frappe.throw(_("Nested or re-entrant execution capability is not permitted for {0}.").format(doc.doctype))

	if issuer is not None:
		from frappe.model.base_document import get_controller

		controller = get_controller(doc.doctype)
		if not isinstance(doc, controller) or issuer is not getattr(controller, "_execution_issuer", None):
			raise frappe.PermissionError
	cap = ExecutionCapability(
		capability_id=secrets.token_hex(16),
		site=getattr(frappe.local, "site", None),
		db_id=id(frappe.local.db),
		tx_generation=tx_gen,
		actor=frappe.session.user,
		operation=operation,
		doctype=doc.doctype,
		name=doc.name,
		doc_id=doc_id,
		expected_modified=str(expected_modified) if expected_modified is not None else None,
		action=action,
		from_docstatus=from_docstatus,
		to_docstatus=to_docstatus,
		from_status=from_status,
		to_status=to_status,
		payload_digest=canonical_payload_digest(payload),
		document_digest=_execution_document_digest(doc),
		locked_set=locked_set if locked_set is not None else get_tx_locked_set(),
	)
	registry[key] = cap
	owner_key = (_OWNER_SCOPE, doc_id)
	if issuer is not None:
		registry[owner_key] = cap
	try:
		yield cap
		if not cap.consumed:
			frappe.throw(_("Execution capability did not complete its authorized operation."), frappe.PermissionError)
	finally:
		cap.valid = False
		if registry.get(owner_key) is cap:
			registry.pop(owner_key)
		if registry.get(key) is cap:
			registry.pop(key)


def get_active_capability(doc) -> ExecutionCapability | None:
	"""Return the active ExecutionCapability bound by object identity to `doc`, if valid."""
	generation = get_tx_generation()
	cap = _transaction_authorizations().get(("execution", id(doc)))
	if cap is None or not cap.valid or cap.consumed:
		return None
	if (
		cap.site != getattr(frappe.local, "site", None)
		or cap.db_id != id(frappe.local.db)
		or cap.tx_generation != generation
		or cap.actor != frappe.session.user
		or cap.doctype != doc.doctype
		or cap.doc_id != id(doc)
	):
		cap.valid = False
		return None
	if cap.name is not None and doc.name is not None and cap.name != doc.name:
		return None
	return cap


def assert_execution_capability(
	doc,
	*,
	action: str,
	operation: str | None = None,
	expected_to_docstatus: int | None = None,
	start: bool = False,
	consume: bool = False,
) -> ExecutionCapability:
	"""Verify that `doc` holds a valid, matching ExecutionCapability for `action`.

	Fails immediately on `self` without acquiring any upward locks when unauthorized.
	"""
	cap = get_active_capability(doc)
	if cap is None:
		frappe.throw(
			_("Direct {0} on {1} is not permitted. Use the authorized server operation.").format(
				action, doc.doctype
			),
			frappe.PermissionError,
		)
	if _transaction_authorizations().get((_OWNER_SCOPE, id(doc))) is not cap:
		from frappe.model.base_document import get_controller

		if hasattr(get_controller(doc.doctype), "_execution_issuer"):
			raise frappe.PermissionError
	if cap.action != action:
		frappe.throw(
			_("Execution capability action mismatch for {0}: expected {1}, got {2}.").format(
				doc.doctype, cap.action, action
			),
			frappe.PermissionError,
		)
	if operation is not None and cap.operation != operation:
		frappe.throw(
			_("Execution capability operation mismatch for {0}.").format(doc.doctype),
			frappe.PermissionError,
		)
	if expected_to_docstatus is not None and (
		cap.to_docstatus != expected_to_docstatus or cint(doc.docstatus) != expected_to_docstatus
	):
		frappe.throw(
			_("Execution capability target docstatus mismatch for {0}.").format(doc.doctype),
			frappe.PermissionError,
		)
	if not cap.locked_set.issubset(get_tx_locked_set()):
		frappe.throw(_("Execution capability lock scope has changed."), frappe.PermissionError)
	if start:
		if cap.started or _execution_document_digest(doc) != cap.document_digest:
			frappe.throw(_("Execution capability document has changed."), frappe.PermissionError)
		cap.started = True
	elif not cap.started:
		frappe.throw(_("Execution capability has not been activated."), frappe.PermissionError)
	prev = doc.get_doc_before_save() if not start else None
	if prev is not None:
		if cap.from_docstatus is not None and cint(prev.docstatus) != cap.from_docstatus:
			frappe.throw(_("Execution capability source state has changed."), frappe.PermissionError)
		if cap.from_status is not None and prev.get("status") != cap.from_status:
			frappe.throw(_("Execution capability source state has changed."), frappe.PermissionError)
		if cap.to_status is not None and doc.get("status") != cap.to_status:
			frappe.throw(_("Execution capability target state has changed."), frappe.PermissionError)
	if cap.expected_modified is not None:
		compare_modified = prev.modified if prev is not None else doc.modified
		if str(compare_modified) != cap.expected_modified:
			frappe.throw(
				_("{0} {1} was modified concurrently. Please reload and retry.").format(doc.doctype, doc.name)
			)
	if consume:
		cap.consumed = True
	return cap


def validate_cancellation_content(doc, *, allowed_fields=()) -> None:
	"""Compare the persisted business columns before Frappe writes a cancellation."""
	previous = doc.get_doc_before_save()
	if not previous or cint(previous.docstatus) != 1:
		frappe.throw(_("Execution capability source state has changed."), frappe.PermissionError)
	for field in doc.meta.get_valid_columns():
		if field in ("docstatus", "modified", "modified_by", "_user_tags", "_comments", "_assign", "_liked_by", "_seen") or field in allowed_fields:
			continue
		if doc.has_value_changed(field):
			frappe.throw(_("Execution capability document has changed."), frappe.PermissionError)


def reject_direct_submitted_insert(doc) -> None:
	"""Reject `insert()` with docstatus != 0 before `set_new_name` assigns a series."""
	if cint(getattr(doc, "docstatus", 0)) != 0:
		frappe.throw(
			_("Direct insertion of {0} with docstatus {1} is not permitted. Create a Draft first.").format(
				doc.doctype, cint(doc.docstatus)
			),
			frappe.PermissionError,
		)


# ---------------------------------------------------------------------------
# Savepoint isolation (MariaDB savepoint + Frappe DB callback queues + events)
# ---------------------------------------------------------------------------


@contextmanager
def isolated_savepoint(name: str) -> Iterator[None]:
	"""Execute a block inside a MariaDB SAVEPOINT while also isolating Frappe's
	in-memory DB callback queues and queued domain event deduplication keys.

	If an exception escapes the block, the MariaDB savepoint is rolled back AND
	any callbacks or domain events queued inside the block are discarded.
	"""
	db = frappe.db
	get_tx_generation()
	queues = (db.before_commit, db.after_commit, db.before_rollback, db.after_rollback)
	queue_counts = [len(q) for q in queues]
	events_snap = set(getattr(frappe.local, "_qota_queued_domain_events", set()))
	registry = _transaction_authorizations()
	authorizations = {
		key: (value, getattr(value, "started", None), value.consumed)
		for key, value in registry.items()
	}
	generation = get_tx_generation()

	db.savepoint(name)
	try:
		yield
	except BaseException:
		try:
			db.rollback(save_point=name)
			db.release_savepoint(name)
		except Exception:
			# An engine-level deadlock may already have rolled back the whole unit.
			# Clear its callback state and let the original failure reach the caller.
			db.rollback()
		finally:
			for key, authorization in list(registry.items()):
				current = (authorization, getattr(authorization, "started", None), authorization.consumed)
				snapshot = authorizations.get(key)
				if not snapshot or snapshot[0] is not authorization or snapshot[1:] != current[1:]:
					authorization.valid = False
					registry.pop(key)
			if generation == get_tx_generation():
				for queue, count in zip(queues, queue_counts, strict=True):
					queue.cut(count)
				frappe.local._qota_queued_domain_events = events_snap
		raise
	else:
		db.release_savepoint(name)


# ---------------------------------------------------------------------------
# Fail-closed Mandatory Participant Coordination Seal
# ---------------------------------------------------------------------------


@dataclass
class ParticipantAttestation:
	participant: str
	execution_id: str
	ok: bool
	reason: str = ""
	summary: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExecutionSeal:
	doctype: str
	name: str
	action: str
	version: str
	execution_id: str = field(default_factory=lambda: secrets.token_hex(12))
	attestations: dict[str, ParticipantAttestation] = field(default_factory=dict)

	def record(
		self,
		participant: str,
		*,
		ok: bool,
		reason: str = "",
		summary: dict[str, Any] | None = None,
	) -> None:
		if participant in self.attestations:
			frappe.throw(
				_("Duplicate coordination response from participant '{0}' during {1} on {2} {3}.").format(
					participant, self.action, self.doctype, self.name
				)
			)
		self.attestations[participant] = ParticipantAttestation(
			participant=participant,
			execution_id=self.execution_id,
			ok=bool(ok),
			reason=(reason or "").strip(),
			summary=dict(summary or {}),
		)


def verify_mandatory_participants(
	seal: ExecutionSeal,
	required_participants: Sequence[str],
) -> tuple[bool, list[dict[str, Any]]]:
	"""Verify fail-closed that every mandatory participant explicitly attested once.

	Missing, duplicate, unexpected, or mismatched-seal responses always fail closed.
	"""
	required_set = set(required_participants)
	recorded_set = set(seal.attestations.keys())

	missing = sorted(required_set - recorded_set)
	unexpected = sorted(recorded_set - required_set)

	blockers: list[dict[str, Any]] = []
	for p in missing:
		blockers.append(
			{
				"participant": p,
				"code": "MISSING_PARTICIPANT",
				"message": _("Mandatory verification participant '{0}' did not respond.").format(p),
			}
		)
	for p in unexpected:
		blockers.append(
			{
				"participant": p,
				"code": "UNEXPECTED_PARTICIPANT",
				"message": _("Unexpected coordination participant '{0}' responded.").format(p),
			}
		)

	for p in required_participants:
		att = seal.attestations.get(p)
		if att is None:
			continue
		if att.execution_id != seal.execution_id:
			blockers.append(
				{
					"participant": p,
					"code": "SEAL_MISMATCH",
					"message": _("Coordination seal mismatch for participant '{0}'.").format(p),
				}
			)
			continue
		if not att.ok:
			blockers.append(
				{
					"participant": p,
					"code": att.summary.get("code") or "GATE_BLOCKED",
					"message": att.reason or _("Condition failed for participant '{0}'.").format(p),
					"details": att.summary,
				}
			)

	return (len(blockers) == 0), blockers


# ---------------------------------------------------------------------------
# Bilateral Child-Table Provenance & Historical Protection Guards
# ---------------------------------------------------------------------------


def validate_child_row_provenance(
	parent_doc,
	table_fieldname: str,
	child_doctype: str,
	*,
	frozen: bool = False,
	tracked_fields: Sequence[str] | None = None,
	allow_append_only: bool = False,
	allowed_update_fields: Sequence[str] | None = None,
) -> None:
	"""Defeat child-row transplant, silent replacement, deletion, and tampering.

	1. For EVERY row carrying an existing DB name (even on Drafts/Inserts!), verifies in DB
	   that the row belongs strictly to `(parent_doc.doctype, parent_doc.name, table_fieldname)`.
	   Fails immediately on any foreign row without acquiring any lock on the foreign parent.
	2. Rejects duplicate child row names within the same parent table.
	3. When `frozen=True` (or `allow_append_only=True`), compares current rows against the
	   persisted rows of `parent_doc` to prevent deletion, reordering, swapping, or tampering
	   outside `allowed_update_fields`.
	"""
	rows = list(parent_doc.get(table_fieldname) or [])
	seen_names: set[str] = set()
	candidate_names: list[str] = []

	for row in rows:
		rname = getattr(row, "name", None)
		if rname:
			if rname in seen_names:
				frappe.throw(
					_("Duplicate child row identifier '{0}' in {1}.{2}.").format(
						rname, parent_doc.doctype, table_fieldname
					),
					frappe.PermissionError,
				)
			seen_names.add(rname)
			candidate_names.append(rname)

	# 1. Anti-transplant check: verify persisted provenance for every named row
	if candidate_names:
		persisted = frappe.db.get_all(
			child_doctype,
			filters={"name": ["in", candidate_names]},
			fields=["name", "parenttype", "parent", "parentfield"],
		)
		persisted_map = {r["name"]: r for r in persisted}
		for rname in candidate_names:
			existing = persisted_map.get(rname)
			if existing is None:
				continue
			if (
				existing["parenttype"] != parent_doc.doctype
				or existing["parent"] != parent_doc.name
				or existing["parentfield"] != table_fieldname
			):
				frappe.throw(
					_(
						"Child row '{0}' ({1}) belongs to {2} {3} ({4}) and cannot be attached to {5} {6} ({7})."
					).format(
						rname,
						child_doctype,
						existing["parenttype"],
						existing["parent"],
						existing["parentfield"],
						parent_doc.doctype,
						parent_doc.name or _("New"),
						table_fieldname,
					),
					frappe.PermissionError,
				)

	if not frozen and not allow_append_only:
		return

	if parent_doc.is_new():
		return

	# 2. Fetch persisted rows for this exact parent/field to enforce immutability/append-only
	meta = frappe.get_meta(child_doctype)
	if tracked_fields is None:
		data_fields = [
			df.fieldname
			for df in meta.fields
			if df.fieldtype not in ("Section Break", "Column Break", "Tab Break", "HTML", "Button", "Table")
		]
	else:
		data_fields = list(tracked_fields)
	allowed_set = set(allowed_update_fields or ())

	query_fields = ["name", "idx", *data_fields]
	db_rows = frappe.db.get_all(
		child_doctype,
		filters={
			"parenttype": parent_doc.doctype,
			"parent": parent_doc.name,
			"parentfield": table_fieldname,
		},
		fields=query_fields,
		order_by="idx asc, name asc",
	)
	db_by_name = {r["name"]: r for r in db_rows}
	current_by_name = {getattr(r, "name", None): r for r in rows if getattr(r, "name", None)}

	# Detect missing (deleted) persisted rows
	for db_row in db_rows:
		rname = db_row["name"]
		if rname not in current_by_name:
			frappe.throw(
				_("Historical child row '{0}' in {1}.{2} cannot be removed.").format(
					rname, parent_doc.doctype, table_fieldname
				),
				frappe.PermissionError,
			)

	# Detect added rows when strictly frozen
	if frozen and not allow_append_only:
		for row in rows:
			rname = getattr(row, "name", None)
			if not rname or rname not in db_by_name:
				frappe.throw(
					_("Cannot add rows to frozen child table {0}.{1}.").format(
						parent_doc.doctype, table_fieldname
					),
					frappe.PermissionError,
				)

	expected_order = [row["name"] for row in db_rows]
	actual_order = [row.name for row in rows if row.name in db_by_name]
	if actual_order != expected_order or (
		allow_append_only and [row.name for row in rows[:len(db_rows)]] != expected_order
	):
		frappe.throw(
			_("Cannot reorder historical rows in {0}.{1}.").format(parent_doc.doctype, table_fieldname),
			frappe.PermissionError,
		)

	# Preserve stored indices as well as the relative order of historical rows.
	for row in rows:
		rname = getattr(row, "name", None)
		if not rname or rname not in db_by_name:
			continue
		db_row = db_by_name[rname]
		if cint(db_row.get("idx")) != cint(row.idx):
			frappe.throw(
				_("Cannot reorder historical child row '{0}' in {1}.{2}.").format(
					rname, parent_doc.doctype, table_fieldname
				),
				frappe.PermissionError,
			)
		for fname in data_fields:
			if fname in allowed_set:
				continue
			old_val = db_row.get(fname)
			new_val = row.get(fname)
			if not document_field_values_match(row, fname, old_val, new_val, parent=parent_doc):
				frappe.throw(
					_("Cannot modify frozen field '{0}' on child row '{1}' in {2}.{3}.").format(
						fname, rname, parent_doc.doctype, table_fieldname
					),
					frappe.PermissionError,
				)


def document_field_values_match(doc, fieldname: str, old: Any, new: Any, *, parent=None) -> bool:
	"""Compare stored and in-memory values using the field's storage semantics."""
	field = doc.meta.get_field(fieldname)
	fieldtype = field.fieldtype if field else None
	if fieldtype in ("Currency", "Float", "Percent"):
		precision = parent.get("currency_precision") if parent and fieldtype == "Currency" else None
		if precision is None:
			precision = parent.precision(fieldname, doc.parentfield) if parent else doc.precision(fieldname)
		quantum = Decimal(1).scaleb(-precision)
		return to_decimal(old, quantum) == to_decimal(new, quantum)
	if fieldtype in ("Int", "Check"):
		return cint(old) == cint(new)
	return str(old if old is not None else "") == str(new if new is not None else "")


def block_single_deletion(doc) -> None:
	"""Unconditionally block deletion of institutional Single configuration DocTypes."""
	frappe.throw(
		_("{0} is a system configuration document and cannot be deleted.").format(doc.doctype),
		frappe.PermissionError,
	)


def block_document_rename(doc, old=None, new=None, merge: bool = False) -> None:
	"""Unconditionally block renaming or merging of protected historical/identity DocTypes."""
	frappe.throw(
		_("{0} records cannot be renamed or merged.").format(doc.doctype),
		frappe.PermissionError,
	)


def block_child_row_trash(doc) -> None:
	"""Unconditionally block direct deletion (REST v1 DELETE / frappe.delete_doc) of child rows."""
	frappe.throw(
		_("Direct deletion of {0} child rows is not permitted.").format(doc.doctype),
		frappe.PermissionError,
	)


def block_direct_child_write(doc) -> None:
	"""Unconditionally block direct standalone insert/save on child table records."""
	frappe.throw(
		_("Direct modification of {0} child rows is not permitted. Modify through the parent document.").format(
			doc.doctype
		),
		frappe.PermissionError,
	)


_child_parent = ContextVar("qota_child_parent", default=None)


class DocumentWithProtectedChildren(Document):
	"""Give Frappe's native parent lifecycle authority over its actual child objects."""

	@contextmanager
	def _child_writes(self):
		token = _child_parent.set(self)
		try:
			yield
		finally:
			_child_parent.reset(token)

	def insert(self, *args, **kwargs):
		with self._child_writes():
			return super().insert(*args, **kwargs)

	def load_doc_before_save(self, *, raise_exception=False):
		super().load_doc_before_save(raise_exception=raise_exception)
		if cint(self.docstatus) == 2 and self.get_doc_before_save():
			for df in self.meta.get_table_fields():
				if not df.is_virtual:
					validate_child_row_provenance(self, df.fieldname, df.options, frozen=True)

	def update_child_table(self, fieldname, df=None):
		df = df or self.meta.get_field(fieldname)
		if not df.is_virtual and df.fieldtype in ("Table", "Table MultiSelect"):
			validate_child_row_provenance(self, fieldname, df.options)
		with self._child_writes():
			return super().update_child_table(fieldname, df)

	def _persist_child_fields(self, row, fields):
		"""Persist owner-validated derived fields after Frappe has saved the parent."""
		with self._child_writes():
			origin = frappe.db.get_value(
				row.doctype, row.name, ["parenttype", "parent", "parentfield"], for_update=True,
			)
			if origin != (self.doctype, self.name, row.parentfield):
				block_direct_child_write(row)
			row.db_set(fields, update_modified=False)


class ProtectedChild(Document):
	def _require_parent_write(self):
		parent = _child_parent.get()
		if not (
			parent is not None
			and self.parenttype == parent.doctype
			and self.parent == parent.name
			and any(row is self for row in parent.get(self.parentfield) or ())
		):
			block_direct_child_write(self)
		return parent

	def db_insert(self, *args, **kwargs):
		self._require_parent_write()
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		self._require_parent_write()
		return super().db_update()

	def db_set(self, *args, **kwargs):
		self._require_parent_write()
		return super().db_set(*args, **kwargs)

	def insert(self, *args, **kwargs):
		block_direct_child_write(self)

	def _save(self, *args, **kwargs):
		block_direct_child_write(self)


def block_finalized_document_trash(doc) -> None:
	"""Block deletion of submitted or cancelled documents while allowing Draft deletion."""
	if cint(frappe.db.get_value(doc.doctype, doc.name, "docstatus", for_update=True)) in (1, 2):
		frappe.throw(
			_("Submitted or cancelled {0} records cannot be deleted.").format(doc.doctype),
			frappe.PermissionError,
		)
