# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Institutional expense receipt compatible with native Frappe Workflow (Draft -> Submitted)."""

from __future__ import annotations

from collections import defaultdict, deque
from contextvars import ContextVar
import ast
import json
import math
import unicodedata
from decimal import Decimal

import frappe
from frappe import _
from frappe.model import workflow as native_workflow
from frappe.model.document import Document
from frappe.utils import cint, getdate

from qota.collections.doctype.bank_account.bank_account import (
	clean_bank_statement_reference,
	get_authorized_bank_account,
	lock_bank_accounts,
)
from qota.common.transactions import (
	assert_execution_capability,
	authorized_execution_plan,
	block_document_rename,
	block_finalized_document_trash,
	get_active_capability,
)
from qota.common.transactions import validate_cancellation_content
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import validate_effective_time
from qota.common.dates import local_now, local_today
from qota.common.files import validate_private_supporting_attachment
from qota.common.money import to_decimal
from qota.common.naming import next_document_name
from qota.treasury.doctype.fund_advance.fund_advance import exact_positive_amount, get_fund_advance, lock_fund_beneficiary
from qota.treasury.doctype.treasury_account.treasury_account import (
	get_authorized_treasury_account,
	lock_treasury_accounts,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import (
	lock_active_enablement_cycle,
	lock_enablement_transition,
)
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	validate_movement_time,
	get_container_balances,
	record_expense_receipt_movement,
)
from qota.treasury.doctype.treasury_opening_balance.treasury_opening_balance import (
	get_confirmed_bank_opening_balance,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import (
	assert_period_open,
	lock_period_sentinel_shared,
)
from qota.treasury.doctype.treasury_settings.treasury_settings import assert_treasury_enabled

ALLOWED_FUNDING_SOURCE_TYPES: tuple[str, ...] = ("Treasury Account", "Bank Account", "Fund Advance")
ALLOWED_EXPENSE_PURPOSES: tuple[str, ...] = ("General Institutional Expense", "POS Reversal Bank Debit")
ALLOWED_PAYMENT_METHODS: tuple[str, ...] = (
	"Cash",
	"Bank Transfer",
	"Bank Deposit",
	"Card",
	"Check",
)
_workflow_exec_ctx: ContextVar[tuple[str, str, int, str, str, str, int, str | None, bool] | None] = ContextVar(
	"qota_expense_workflow_ctx", default=None
)


_RESOLUTION_FIELDS = (
	"approval_workflow", "approval_state_field", "approval_state",
	"rejected_by", "rejected_at", "rejection_action", "rejection_reason",
)


def _assert_unresolved(doc):
	if doc and (doc.status == "Rejected" or doc.rejected_at):
		frappe.throw(_("A definitively rejected expense is immutable. Create a new receipt."), frappe.PermissionError)


def _lock_expense_workflow_sentinel(*, exclusive: bool = False) -> None:
	"""Serialize Expense Receipt workflow administration against receipt lifecycle transitions without global locks."""
	clause = "FOR UPDATE" if exclusive else "LOCK IN SHARE MODE"
	frappe.db.sql(
		f"SELECT name FROM `tabDocType` WHERE name = %s {clause}",
		("Expense Receipt",),
	)


def _load_current_expense_workflow(*, lock: bool = False):
	"""Return the currently committed active Workflow for Expense Receipt, bypassing stale MVCC snapshots when locked."""
	if not lock:
		wf_name = native_workflow.get_workflow_name("Expense Receipt")
		return native_workflow.get_workflow("Expense Receipt") if wf_name else None

	_lock_expense_workflow_sentinel(exclusive=False)
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabWorkflow`
		WHERE document_type = 'Expense Receipt' AND is_active = 1
		ORDER BY name ASC
		LIMIT 1
		LOCK IN SHARE MODE
		""",
	)
	wf_name = rows[0][0] if rows else ""
	if frappe.cache.hget("workflow", "Expense Receipt") != wf_name:
		frappe.cache.hset("workflow", "Expense Receipt", wf_name)
	if not wf_name:
		return None

	wf_rows = frappe.db.sql(
		"SELECT * FROM `tabWorkflow` WHERE name = %s LOCK IN SHARE MODE",
		(wf_name,),
		as_dict=True,
	)
	if not wf_rows:
		frappe.cache.hset("workflow", "Expense Receipt", "")
		return None
	state_rows = frappe.db.sql(
		"SELECT * FROM `tabWorkflow Document State` WHERE parent = %s AND parenttype = 'Workflow' ORDER BY idx ASC LOCK IN SHARE MODE",
		(wf_name,),
		as_dict=True,
	)
	transition_rows = frappe.db.sql(
		"SELECT * FROM `tabWorkflow Transition` WHERE parent = %s AND parenttype = 'Workflow' ORDER BY idx ASC LOCK IN SHARE MODE",
		(wf_name,),
		as_dict=True,
	)
	payload = dict(wf_rows[0])
	payload["doctype"] = "Workflow"
	payload["states"] = [dict(r, doctype="Workflow Document State") for r in state_rows]
	payload["transitions"] = [dict(r, doctype="Workflow Transition") for r in transition_rows]
	wf_doc = frappe.get_doc(payload)
	key = frappe.get_document_cache_key("Workflow", wf_name)
	frappe._set_document_in_cache(key, wf_doc)
	return wf_doc


def _format_binding_recovery_message(doc) -> str:
	if doc and getattr(doc, "approval_workflow", None):
		state_label = getattr(doc, "approval_state", None) or getattr(doc, getattr(doc, "approval_state_field", None) or "workflow_state", None) or ""
		field_label = getattr(doc, "approval_state_field", None) or "workflow_state"
		if state_label:
			return _(
				"Restore active Workflow '{0}' with state '{1}' on field '{2}' to continue resolving this Expense Receipt."
			).format(doc.approval_workflow, state_label, field_label)
		return _(
			"Restore active Workflow '{0}' on field '{1}' to continue resolving this Expense Receipt."
		).format(doc.approval_workflow, field_label)
	return _("Restore the original expense workflow and state to continue.")


def _check_binding(doc, workflow):
	if not doc or doc.docstatus:
		return
	if doc.approval_workflow:
		if (
			not workflow or workflow.name != doc.approval_workflow
			or workflow.workflow_state_field != doc.approval_state_field
			or doc.get(doc.approval_state_field) != doc.approval_state
		):
			frappe.throw(_format_binding_recovery_message(doc), frappe.PermissionError)
	elif not workflow and frappe.db.exists("Workflow Action", {
		"reference_doctype": "Expense Receipt", "reference_name": doc.name,
	}):
		frappe.throw(_("Restore the original expense workflow and state to continue."), frappe.PermissionError)


_UNRESOLVED = object()
_BLOCKED_SAFE_EVAL_NODES = (ast.NamedExpr, ast.Lambda)
_MAX_STATIC_AST_NODES = 128
_MAX_STATIC_AST_DEPTH = 24
_MAX_STATIC_CONTAINER_ITEMS = 32
_MAX_STATIC_SCALAR_LEN = 4096
_MAX_STATIC_INT_BITS = 256


def _apply_static_comparison(op: ast.cmpop, left_val: object, right_val: object) -> bool | object:
	try:
		if isinstance(op, ast.Eq):
			return bool(left_val == right_val)
		if isinstance(op, ast.NotEq):
			return bool(left_val != right_val)
		if isinstance(op, ast.Lt):
			return bool(left_val < right_val)  # type: ignore[operator]
		if isinstance(op, ast.LtE):
			return bool(left_val <= right_val)  # type: ignore[operator]
		if isinstance(op, ast.Gt):
			return bool(left_val > right_val)  # type: ignore[operator]
		if isinstance(op, ast.GtE):
			return bool(left_val >= right_val)  # type: ignore[operator]
		if isinstance(op, (ast.Is, ast.IsNot)):
			if (
				left_val is None
				or right_val is None
				or isinstance(left_val, bool)
				or isinstance(right_val, bool)
			):
				res = left_val is right_val
				return res if isinstance(op, ast.Is) else (not res)
			return _UNRESOLVED
		if isinstance(op, (ast.In, ast.NotIn)):
			res = left_val in right_val  # type: ignore[operator]
			return bool(res) if isinstance(op, ast.In) else (not bool(res))
	except TypeError:
		return _UNRESOLVED
	return _UNRESOLVED


def _resolve_static_condition_node(node: ast.AST, *, depth: int = 0) -> object:
	if depth > _MAX_STATIC_AST_DEPTH:
		return _UNRESOLVED

	if isinstance(node, ast.Constant):
		val = node.value
		if val is None or isinstance(val, bool):
			return val
		if isinstance(val, int):
			return val if val.bit_length() <= _MAX_STATIC_INT_BITS else _UNRESOLVED
		if isinstance(val, float):
			return val if math.isfinite(val) else _UNRESOLVED
		if isinstance(val, (str, bytes)):
			return val if len(val) <= _MAX_STATIC_SCALAR_LEN else _UNRESOLVED
		return _UNRESOLVED

	if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
		if len(node.elts) > _MAX_STATIC_CONTAINER_ITEMS:
			return _UNRESOLVED
		items = []
		for elt in node.elts:
			if isinstance(elt, ast.Starred):
				return _UNRESOLVED
			resolved_elt = _resolve_static_condition_node(elt, depth=depth + 1)
			if resolved_elt is _UNRESOLVED:
				return _UNRESOLVED
			items.append(resolved_elt)
		if isinstance(node, ast.Tuple):
			return tuple(items)
		if isinstance(node, ast.List):
			return items
		try:
			return set(items)
		except TypeError:
			return _UNRESOLVED

	if isinstance(node, ast.Dict):
		if len(node.keys) > _MAX_STATIC_CONTAINER_ITEMS:
			return _UNRESOLVED
		mapping = {}
		for key_node, val_node in zip(node.keys, node.values, strict=True):
			if key_node is None:
				return _UNRESOLVED
			resolved_key = _resolve_static_condition_node(key_node, depth=depth + 1)
			if resolved_key is _UNRESOLVED:
				return _UNRESOLVED
			resolved_val = _resolve_static_condition_node(val_node, depth=depth + 1)
			if resolved_val is _UNRESOLVED:
				return _UNRESOLVED
			try:
				mapping[resolved_key] = resolved_val
			except TypeError:
				return _UNRESOLVED
		return mapping

	if isinstance(node, ast.UnaryOp):
		if isinstance(node.op, ast.Not):
			operand = _resolve_static_condition_node(node.operand, depth=depth + 1)
			return _UNRESOLVED if operand is _UNRESOLVED else (not bool(operand))
		if isinstance(node.op, (ast.UAdd, ast.USub)):
			operand = _resolve_static_condition_node(node.operand, depth=depth + 1)
			if isinstance(operand, (int, float)):
				res = +operand if isinstance(node.op, ast.UAdd) else -operand
				if isinstance(res, int) and res.bit_length() > _MAX_STATIC_INT_BITS:
					return _UNRESOLVED
				if isinstance(res, float) and not math.isfinite(res):
					return _UNRESOLVED
				return res
		return _UNRESOLVED

	if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
		left_val = _resolve_static_condition_node(node.left, depth=depth + 1)
		if left_val is _UNRESOLVED:
			return _UNRESOLVED
		right_val = _resolve_static_condition_node(node.right, depth=depth + 1)
		if right_val is _UNRESOLVED:
			return _UNRESOLVED
		if isinstance(left_val, (int, float)) and isinstance(right_val, (int, float)):
			res = left_val + right_val if isinstance(node.op, ast.Add) else left_val - right_val
			if isinstance(res, int) and res.bit_length() > _MAX_STATIC_INT_BITS:
				return _UNRESOLVED
			if isinstance(res, float) and not math.isfinite(res):
				return _UNRESOLVED
			return res
		if isinstance(node.op, ast.Add) and type(left_val) is str and type(right_val) is str:
			if len(left_val) + len(right_val) <= _MAX_STATIC_SCALAR_LEN:
				return left_val + right_val
		return _UNRESOLVED

	if isinstance(node, ast.Compare):
		left_val = _resolve_static_condition_node(node.left, depth=depth + 1)
		if left_val is _UNRESOLVED:
			return _UNRESOLVED
		for op, comparator in zip(node.ops, node.comparators, strict=True):
			right_val = _resolve_static_condition_node(comparator, depth=depth + 1)
			if right_val is _UNRESOLVED:
				return _UNRESOLVED
			matched = _apply_static_comparison(op, left_val, right_val)
			if matched is _UNRESOLVED:
				return _UNRESOLVED
			if not matched:
				return False
			left_val = right_val
		return True

	if isinstance(node, ast.BoolOp):
		if isinstance(node.op, ast.And):
			last_val: object = True
			for value_node in node.values:
				last_val = _resolve_static_condition_node(value_node, depth=depth + 1)
				if last_val is _UNRESOLVED:
					return _UNRESOLVED
				if not bool(last_val):
					return last_val
			return last_val
		if isinstance(node.op, ast.Or):
			last_val = False
			for value_node in node.values:
				last_val = _resolve_static_condition_node(value_node, depth=depth + 1)
				if last_val is _UNRESOLVED:
					return _UNRESOLVED
				if bool(last_val):
					return last_val
			return last_val
		return _UNRESOLVED

	if isinstance(node, ast.IfExp):
		test_val = _resolve_static_condition_node(node.test, depth=depth + 1)
		if test_val is _UNRESOLVED:
			return _UNRESOLVED
		branch = node.body if bool(test_val) else node.orelse
		return _resolve_static_condition_node(branch, depth=depth + 1)

	return _UNRESOLVED


def _evaluate_static_workflow_condition(condition: str | None) -> bool | None:
	"""Classify a Workflow transition condition statically without executing it.

	Returns True when provably truthy, False when provably falsy, and None when
	dynamic or indeterminate. Raises SyntaxError when invalid under Frappe safe_eval.
	"""
	if not condition:
		return True
	if not isinstance(condition, str):
		raise SyntaxError("Workflow condition must be a string.")
	code = unicodedata.normalize("NFKC", condition)
	try:
		parsed = ast.parse(code, mode="eval")
	except (SyntaxError, ValueError, RecursionError) as exc:
		raise SyntaxError("Invalid workflow condition syntax.") from exc

	node_count = 0
	for node in ast.walk(parsed):
		if isinstance(node, _BLOCKED_SAFE_EVAL_NODES):
			raise SyntaxError("Disallowed syntax in workflow condition.")
		node_count += 1
	if node_count > _MAX_STATIC_AST_NODES:
		return None

	resolved = _resolve_static_condition_node(parsed.body, depth=0)
	return None if resolved is _UNRESOLVED else bool(resolved)


def _is_structurally_traversable_condition(condition: str | None) -> bool:
	"""Distinguish structurally dead/invalid conditions from runtime business expressions."""
	try:
		return _evaluate_static_workflow_condition(condition) is not False
	except SyntaxError:
		return False


def _analyze_expense_workflow_graph(wf_doc) -> dict:
	"""Classify structural states and directed resolution reachability for an Expense Receipt Workflow."""
	states_list = list(getattr(wf_doc, "states", None) or [])
	transitions_list = list(getattr(wf_doc, "transitions", None) or [])
	initial_state = states_list[0].state if states_list else None

	first_state_by_name: dict[str, object] = {}
	edit_roles_by_state: dict[str, set[str]] = defaultdict(set)
	for row in states_list:
		sname = (getattr(row, "state", None) or "").strip()
		if not sname:
			continue
		if sname not in first_state_by_name:
			first_state_by_name[sname] = row
		role = (getattr(row, "allow_edit", None) or "").strip()
		if role:
			edit_roles_by_state[sname].add(role)

	all_outgoing_states = {
		(getattr(t, "state", None) or "").strip()
		for t in transitions_list
		if (getattr(t, "state", None) or "").strip()
	}

	draft_states: set[str] = set()
	approval_states: set[str] = set()
	rejection_states: set[str] = set()
	invalid_states: set[str] = set()

	for sname, srow in first_state_by_name.items():
		upd_field = (getattr(srow, "update_field", None) or "").strip()
		upd_val = getattr(srow, "update_value", None)
		is_expr = bool(cint(getattr(srow, "evaluate_as_expression", 0)))
		dstatus = cint(getattr(srow, "doc_status", 0))

		if upd_field in _RESOLUTION_FIELDS:
			invalid_states.add(sname)
			continue

		is_reject_decl = upd_field == "status" and upd_val == "Rejected" and not is_expr
		if is_reject_decl:
			if dstatus == 0 and sname != initial_state and sname not in all_outgoing_states:
				rejection_states.add(sname)
			else:
				invalid_states.add(sname)
			continue

		if dstatus == 1:
			if upd_field == "status" and (upd_val or "") not in ("", "Submitted") and not is_expr:
				invalid_states.add(sname)
			else:
				approval_states.add(sname)
		elif dstatus == 0:
			if edit_roles_by_state.get(sname):
				draft_states.add(sname)
			else:
				invalid_states.add(sname)

	adj: dict[str, set[str]] = defaultdict(set)
	for t in transitions_list:
		src = (getattr(t, "state", None) or "").strip()
		dst = (getattr(t, "next_state", None) or "").strip()
		act = (getattr(t, "action", None) or "").strip()
		role = (getattr(t, "allowed", None) or "").strip()
		if not (src and dst and act and role):
			continue
		if src not in draft_states:
			continue
		if dst not in (draft_states | approval_states | rejection_states):
			continue
		if not _is_structurally_traversable_condition(getattr(t, "condition", None)):
			continue
		if not frappe.db.exists("Role", role):
			continue
		adj[src].add(dst)

	reachable_map: dict[str, set[str]] = {}
	for sname in draft_states:
		visited: set[str] = {sname}
		queue: deque[str] = deque([sname])
		while queue:
			curr = queue.popleft()
			for nxt in adj.get(curr, ()):
				if nxt not in visited:
					visited.add(nxt)
					if nxt in draft_states:
						queue.append(nxt)
		reachable_map[sname] = visited

	return {
		"initial_state": initial_state,
		"draft_states": draft_states,
		"approval_states": approval_states,
		"rejection_states": rejection_states,
		"invalid_states": invalid_states,
		"reachable": reachable_map,
	}


def _get_pending_workflow_expense_receipts(
	workflow_name: str,
	*,
	fallback_state_field: str = "workflow_state",
	include_unbound_with_actions: bool = False,
) -> list[dict]:
	"""Return active-cycle unresolved Expense Receipts depending on `workflow_name` under SHARE lock."""
	if not workflow_name:
		return []
	valid_cols = set(frappe.db.get_table_columns("Expense Receipt"))
	extra_col = (
		f", er.`{fallback_state_field}` AS `_fallback_state`"
		if fallback_state_field and fallback_state_field.isidentifier() and fallback_state_field in valid_cols
		else ""
	)
	rows = frappe.db.sql(
		f"""
		SELECT er.name, er.workflow_state, er.approval_workflow, er.approval_state_field, er.approval_state{extra_col}
		FROM `tabExpense Receipt` er
		LEFT JOIN `tabTreasury Enablement Cycle` c ON c.name = er.enablement_cycle
		WHERE er.docstatus = 0
		  AND COALESCE(er.is_historical_migrated, 0) = 0
		  AND (er.enablement_cycle IS NULL OR c.status = 'Active')
		  AND (COALESCE(er.status, '') != 'Rejected' OR er.rejected_at IS NULL OR COALESCE(er.rejected_by, '') = '')
		  AND (
		    er.approval_workflow = %s
		    OR (
		      %s = 1
		      AND COALESCE(er.approval_workflow, '') = ''
		      AND EXISTS (
		        SELECT 1 FROM `tabWorkflow Action` wa
		        WHERE wa.reference_doctype = 'Expense Receipt'
		          AND wa.reference_name = er.name
		      )
		    )
		  )
		ORDER BY er.name ASC
		LOCK IN SHARE MODE
		""",
		(workflow_name, 1 if include_unbound_with_actions else 0),
		as_dict=True,
	)
	result: list[dict] = []
	for row in rows:
		field_name = (row.get("approval_state_field") or fallback_state_field or "workflow_state").strip()
		eff_state = (row.get("approval_state") or "").strip()
		if not eff_state:
			if field_name == fallback_state_field and "_fallback_state" in row:
				eff_state = (row.get("_fallback_state") or "").strip()
			elif field_name == "workflow_state":
				eff_state = (row.get("workflow_state") or "").strip()
			elif field_name.isidentifier() and field_name in valid_cols:
				eff_state = (frappe.db.get_value("Expense Receipt", row.name, field_name) or "").strip()
		result.append(
			{
				"name": row.name,
				"state_field": field_name,
				"state": eff_state or _("Unassigned"),
				"raw_state": eff_state,
			}
		)
	return result


def _summarize_pending_receipts(pending: list[dict]) -> tuple[int, str, str]:
	count = len(pending)
	states = sorted({row["state"] for row in pending})
	states_str = ", ".join(f"'{s}'" for s in states)
	sample = pending[0]["name"]
	return count, states_str, sample


def _register_workflow_rollback_cache_clear(workflow_name: str | None = None) -> None:
	def _clear():
		frappe.clear_cache(doctype="Expense Receipt")
		if workflow_name:
			frappe.clear_document_cache("Workflow", workflow_name)

	if hasattr(frappe.db, "after_rollback"):
		frappe.db.after_rollback.add(_clear)


class ExpenseWorkflowDefaults:
	"""Protect pending Expense Receipts during Workflow changes and shield resolved drafts from default state updates."""

	def before_insert(self):
		if self.document_type == "Expense Receipt":
			_lock_expense_workflow_sentinel(exclusive=True)
			_register_workflow_rollback_cache_clear(self.workflow_name or self.name)
		if hasattr(super(), "before_insert"):
			return super().before_insert()

	def check_if_latest(self):
		prev_dt = (
			frappe.db.get_value("Workflow", self.name, "document_type")
			if self.name and not self.is_new()
			else None
		)
		if self.document_type == "Expense Receipt" or prev_dt == "Expense Receipt":
			_lock_expense_workflow_sentinel(exclusive=True)
			_register_workflow_rollback_cache_clear(self.name)
		return super().check_if_latest()

	def validate(self):
		self._validate_pending_expense_receipt_protection()
		return super().validate()

	def on_trash(self):
		if self.document_type == "Expense Receipt":
			_lock_expense_workflow_sentinel(exclusive=True)
			_register_workflow_rollback_cache_clear(self.name)
			pending = _get_pending_workflow_expense_receipts(
				self.name,
				fallback_state_field=self.workflow_state_field or "workflow_state",
				include_unbound_with_actions=bool(cint(self.is_active)),
			)
			if pending:
				count, states_str, sample = _summarize_pending_receipts(pending)
				frappe.throw(
					_(
						"Cannot delete Workflow '{0}' because there are {1} pending Expense Receipt(s) awaiting resolution in state(s) {2} (for example, {3}). Complete or resolve the pending documents before continuing."
					).format(self.name, count, states_str, sample)
				)
		return super().on_trash()

	def before_rename(self, old, new, merge=False):
		if self.document_type == "Expense Receipt":
			_lock_expense_workflow_sentinel(exclusive=True)
			_register_workflow_rollback_cache_clear(old)
			pending = _get_pending_workflow_expense_receipts(
				old,
				fallback_state_field=self.workflow_state_field or "workflow_state",
				include_unbound_with_actions=bool(cint(self.is_active)),
			)
			if pending:
				count, states_str, sample = _summarize_pending_receipts(pending)
				frappe.throw(
					_(
						"Cannot rename or reassign Workflow '{0}' because there are {1} pending Expense Receipt(s) awaiting resolution in state(s) {2} (for example, {3}). Complete or resolve the pending documents before continuing."
					).format(old, count, states_str, sample)
				)
		if hasattr(super(), "before_rename"):
			return super().before_rename(old, new, merge=merge)

	def _validate_pending_expense_receipt_protection(self) -> None:
		previous = None if self.is_new() else self.get_doc_before_save()
		prev_dt = getattr(previous, "document_type", None) if previous else None
		if self.document_type != "Expense Receipt" and prev_dt != "Expense Receipt":
			return

		wf_key = (previous.name if previous else None) or self.workflow_name or self.name
		_lock_expense_workflow_sentinel(exclusive=True)
		_register_workflow_rollback_cache_clear(wf_key)

		# 1. If activating this Workflow for Expense Receipt, ensure no OTHER active Expense Receipt Workflow has pending documents
		if self.document_type == "Expense Receipt" and cint(self.is_active):
			other_workflows = frappe.db.sql(
				"""
				SELECT name, is_active, workflow_state_field
				FROM `tabWorkflow`
				WHERE document_type = 'Expense Receipt' AND name != %s
				ORDER BY name ASC
				FOR UPDATE
				""",
				(wf_key or "",),
				as_dict=True,
			)
			for other in other_workflows:
				if not cint(other.is_active):
					continue
				other_pending = _get_pending_workflow_expense_receipts(
					other.name,
					fallback_state_field=other.workflow_state_field or "workflow_state",
					include_unbound_with_actions=True,
				)
				if other_pending:
					count, states_str, sample = _summarize_pending_receipts(other_pending)
					frappe.throw(
						_(
							"Cannot activate Workflow '{0}' to replace '{1}' because '{1}' has {2} pending Expense Receipt(s) awaiting resolution in state(s) {3} (for example, {4}). Complete or resolve those documents in '{1}' before activating a replacement workflow."
						).format(wf_key, other.name, count, states_str, sample)
					)

		# 2. Check pending documents bound to THIS Workflow
		was_active_expense_wf = bool(previous and prev_dt == "Expense Receipt" and cint(previous.is_active))
		own_pending = _get_pending_workflow_expense_receipts(
			wf_key,
			fallback_state_field=(previous.workflow_state_field if previous else self.workflow_state_field) or "workflow_state",
			include_unbound_with_actions=was_active_expense_wf,
		)
		if not own_pending:
			return

		count, states_str, sample = _summarize_pending_receipts(own_pending)

		# Reassigning document_type away from Expense Receipt leaves bound documents orphaned
		if self.document_type != "Expense Receipt":
			frappe.throw(
				_(
					"Cannot rename or reassign Workflow '{0}' because there are {1} pending Expense Receipt(s) awaiting resolution in state(s) {2} (for example, {3}). Complete or resolve the pending documents before continuing."
				).format(wf_key, count, states_str, sample)
			)

		# Deactivating an active Workflow with pending receipts is prohibited;
		# creating/restoring or preparing an ALREADY inactive historical Workflow remains permitted for recovery.
		if not cint(self.is_active):
			if was_active_expense_wf:
				frappe.throw(
					_(
						"Cannot deactivate Workflow '{0}' because there are {1} pending Expense Receipt(s) awaiting resolution in state(s) {2} (for example, {3}). Complete or resolve the pending documents before continuing."
					).format(wf_key, count, states_str, sample)
				)
			return

		# Workflow is active (is_active == 1) and has pending dependent documents: verify full structural compatibility
		new_field = (self.workflow_state_field or "workflow_state").strip()
		mismatched_field = [
			row for row in own_pending if row["state_field"] and row["state_field"] != new_field
		]
		if mismatched_field:
			m_cnt, m_states, m_sample = _summarize_pending_receipts(mismatched_field)
			req_field = mismatched_field[0]["state_field"]
			frappe.throw(
				_(
					"Cannot change the Workflow State Field of '{0}' from '{1}' to '{2}' while {3} pending Expense Receipt(s) depend on it in state(s) {4} (for example, {5}). Keep field '{1}' or resolve the pending documents before continuing."
				).format(wf_key, req_field, new_field, m_cnt, m_states, m_sample)
			)

		new_graph = _analyze_expense_workflow_graph(self)
		prev_graph = _analyze_expense_workflow_graph(previous) if was_active_expense_wf else None

		broken_rows: list[dict] = []
		reasons: list[str] = []

		if not new_graph["initial_state"] or new_graph["initial_state"] not in new_graph["draft_states"]:
			broken_rows = list(own_pending)
			reasons.append(_("the initial workflow state must remain an editable Draft state"))

		occupied_by_state: dict[str, list[dict]] = defaultdict(list)
		for row in own_pending:
			occupied_by_state[row["raw_state"]].append(row)

		for st_name in sorted(occupied_by_state.keys()):
			rows_for_state = occupied_by_state[st_name]
			if not st_name or st_name not in new_graph["draft_states"]:
				broken_rows.extend(rows_for_state)
				reasons.append(_("state '{0}' was removed or is no longer a valid Draft state").format(st_name or _("Unassigned")))
				continue

			reach = new_graph["reachable"].get(st_name, set())
			reaches_app = bool(reach & new_graph["approval_states"])
			reaches_rej = bool(reach & new_graph["rejection_states"])

			if not (reaches_app or reaches_rej):
				broken_rows.extend(rows_for_state)
				reasons.append(_("state '{0}' has no valid transition route to resolution").format(st_name))
				continue

			if prev_graph is not None and st_name in prev_graph["draft_states"]:
				prev_reach = prev_graph["reachable"].get(st_name, set())
				prev_app = bool(prev_reach & prev_graph["approval_states"])
				prev_rej = bool(prev_reach & prev_graph["rejection_states"])
				if prev_app and not reaches_app:
					broken_rows.extend(rows_for_state)
					reasons.append(_("state '{0}' lost its transition route to approval").format(st_name))
					continue
				if prev_rej and not reaches_rej:
					broken_rows.extend(rows_for_state)
					reasons.append(_("state '{0}' lost its transition route to definitive rejection").format(st_name))
					continue
			elif new_graph["approval_states"] and not reaches_app:
				broken_rows.extend(rows_for_state)
				reasons.append(_("state '{0}' has no valid transition route to approval").format(st_name))
				continue

			# Ensure no intermediate/return-for-correction draft state reachable from `st_name` loses its resolution route or introduces a new dead-end trap
			for inter in sorted((reach & new_graph["draft_states"]) - {st_name}):
				inter_reach = new_graph["reachable"].get(inter, set())
				inter_app = bool(inter_reach & new_graph["approval_states"])
				inter_rej = bool(inter_reach & new_graph["rejection_states"])
				if prev_graph is not None and inter in prev_graph["draft_states"]:
					prev_inter_reach = prev_graph["reachable"].get(inter, set())
					prev_inter_app = bool(prev_inter_reach & prev_graph["approval_states"])
					prev_inter_rej = bool(prev_inter_reach & prev_graph["rejection_states"])
					if prev_inter_app and not inter_app:
						broken_rows.extend(rows_for_state)
						reasons.append(
							_("reachable state '{0}' from '{1}' lost its transition route to approval").format(
								inter, st_name
							)
						)
						break
					if (prev_inter_app or prev_inter_rej) and not (inter_app or inter_rej):
						broken_rows.extend(rows_for_state)
						reasons.append(
							_("reachable state '{0}' from '{1}' has no valid transition route to resolution").format(
								inter, st_name
							)
						)
						break
				elif not (inter_app or inter_rej):
					broken_rows.extend(rows_for_state)
					reasons.append(
						_("reachable state '{0}' from '{1}' has no valid transition route to resolution").format(
							inter, st_name
						)
					)
					break

		if broken_rows:
			dedup = {r["name"]: r for r in broken_rows}
			b_cnt, b_states, b_sample = _summarize_pending_receipts(list(dedup.values()))
			detail_str = "; ".join(dict.fromkeys(reasons))
			frappe.throw(
				_(
					"Cannot save incompatible changes to Workflow '{0}' because {1} pending Expense Receipt(s) in state(s) {2} (for example, {3}) would lose a valid resolution route ({4}). Keep the required states and transitions or resolve the pending documents before continuing."
				).format(wf_key, b_cnt, b_states, b_sample, detail_str)
			)

	def update_default_workflow_status(self):
		if self.document_type != "Expense Receipt":
			return super().update_default_workflow_status()
		field = self.workflow_state_field
		if field != "workflow_state" and not (
			field.startswith("custom_") and field.isidentifier()
			and frappe.get_meta(self.document_type).get_field(field).options == "Workflow State"
		):
			frappe.throw(_("Select a dedicated Workflow State field."))
		receipt = frappe.qb.DocType(self.document_type)
		column = receipt[field]
		seen = set()
		for row in self.states:
			if row.doc_status in seen:
				continue
			seen.add(row.doc_status)
			(frappe.qb.update(receipt).set(column, row.state)
				.where(column.isnull() | (column == ""))
				.where(receipt.docstatus == row.doc_status)
				.where(receipt.rejected_at.isnull()).run())


def on_custom_field_trash(doc, method=None) -> None:
	"""Block deleting a Custom Field on Expense Receipt while pending receipts depend on it as their workflow state field."""
	if getattr(doc, "dt", None) != "Expense Receipt" or not getattr(doc, "fieldname", None):
		return
	_lock_expense_workflow_sentinel(exclusive=True)
	rows = frappe.db.sql(
		"""
		SELECT er.name, er.approval_workflow
		FROM `tabExpense Receipt` er
		LEFT JOIN `tabTreasury Enablement Cycle` c ON c.name = er.enablement_cycle
		WHERE er.docstatus = 0
		  AND COALESCE(er.is_historical_migrated, 0) = 0
		  AND (er.enablement_cycle IS NULL OR c.status = 'Active')
		  AND (COALESCE(er.status, '') != 'Rejected' OR er.rejected_at IS NULL OR COALESCE(er.rejected_by, '') = '')
		  AND er.approval_state_field = %s
		ORDER BY er.name ASC
		LOCK IN SHARE MODE
		""",
		(doc.fieldname,),
		as_dict=True,
	)
	if rows:
		wf_label = rows[0].approval_workflow or _("Active Workflow")
		frappe.throw(
			_(
				"Cannot delete Custom Field '{0}' on Expense Receipt because {1} pending Expense Receipt(s) under Workflow '{2}' (for example, {3}) depend on it. Complete or resolve the pending documents before continuing."
			).format(doc.fieldname, len(rows), wf_label, rows[0].name)
		)


def protect_rejection_history(doc, method=None):
	if doc.doctype == "Version":
		doctype, name = doc.ref_doctype, doc.docname
	else:
		if doc.doctype == "Comment" and doc.comment_type != "Workflow":
			return
		doctype, name = doc.reference_doctype, doc.reference_name
	if doctype == "Expense Receipt" and name and frappe.db.has_column(doctype, "rejected_at"):
		if frappe.db.get_value(doctype, name, "rejected_at", for_update=True):
			frappe.throw(_("A definitively rejected expense is immutable. Create a new receipt."))


def protect_rejection_evidence(urls):
	if not urls or not frappe.db.has_column("Expense Receipt", "rejected_at"):
		return
	if frappe.db.sql(
		"""SELECT r.name FROM `tabExpense Receipt` r
		WHERE r.rejected_at IS NOT NULL AND (
			r.supporting_attachment IN %s OR EXISTS (
				SELECT 1 FROM `tabFile` f WHERE f.attached_to_doctype = 'Expense Receipt'
				AND f.attached_to_name = r.name AND f.file_url IN %s
			)
		) LIMIT 1 LOCK IN SHARE MODE""",
		(sorted(urls), sorted(urls)),
	):
		frappe.throw(_("This file supports a definitively rejected expense."))


def _validate_bank_cutoff_for_expense(
	bank_account: str,
	enablement_cycle: str,
	posting_date,
	same_day_classification: str | None,
	cutoff_note: str | None,
	*,
	require_opening: bool,
) -> tuple[str, str | None]:
	tob = get_confirmed_bank_opening_balance(bank_account, enablement_cycle, lock_mode="SHARE")
	if not tob:
		if require_opening:
			frappe.throw(
				_("Bank Account {0} requires a confirmed Treasury Opening Balance before posting.").format(
					bank_account
				)
			)
		return (same_day_classification or "").strip(), (cutoff_note or "").strip() or None
	cutoff_date = getdate(tob["cutoff_date"])
	pdate = getdate(posting_date)
	if pdate < cutoff_date:
		frappe.throw(
			_(
				"Posting Date ({0}) precedes the confirmed opening cutoff date ({1}) for Bank Account {2}."
			).format(pdate, cutoff_date, bank_account)
		)
	if pdate == cutoff_date:
		cls_val = (same_day_classification or "").strip()
		note_val = (cutoff_note or "").strip()
		if cls_val != "After Cutoff" or not note_val:
			frappe.throw(
				_(
					"Transactions dated on the Bank Account opening cutoff date ({0}) require Same-Day Opening Cutoff Classification 'After Cutoff' and a Cutoff Determination Note."
				).format(cutoff_date)
			)
		return cls_val, note_val
	return "", None


def on_bank_account_trash(doc, method=None) -> None:
	"""Veto deleting a Bank Account referenced by any Expense Receipt (including cancelled)."""
	rows = frappe.db.sql(
		"""
		SELECT name
		FROM `tabExpense Receipt`
		WHERE bank_account = %s
		LIMIT 1 LOCK IN SHARE MODE
		""",
		(doc.name,),
	)
	if rows:
		frappe.throw(
			_("Cannot delete Bank Account {0} because it is referenced by Expense Receipt {1}.").format(
				doc.name, rows[0][0]
			)
		)


class ExpenseReceipt(Document):
	_execution_issuer = object()

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		amount: DF.Currency
		bank_account: DF.Link | None
		cancellation_reason: DF.SmallText | None
		currency: DF.Link | None
		currency_precision: DF.Int
		cutoff_determination_note: DF.SmallText | None
		description: DF.SmallText
		enablement_cycle: DF.Link | None
		expense_category: DF.Link
		funding_source_type: DF.Literal["Treasury Account", "Bank Account", "Fund Advance"]
		has_invoice: DF.Check
		invoice_date: DF.Date | None
		invoice_number: DF.Data | None
		is_historical_migrated: DF.Check
		legacy_expense_voucher: DF.Link | None
		legacy_payee: DF.Data | None
		legacy_payment_method: DF.Data | None
		legacy_posting_datetime: DF.Datetime | None
		payment_method: DF.Literal["Cash", "Bank Transfer", "Bank Deposit", "Card", "Check"]
		posting_date: DF.Date
		reference_no: DF.Data | None
		reversal_ledger_entry: DF.Link | None
		same_day_cutoff_classification: DF.Literal["", "After Cutoff"]
		status: DF.Literal["Draft", "Submitted", "Cancelled", "Rejected"]
		supporting_attachment: DF.Attach | None
		treasury_account: DF.Link | None
		treasury_beneficiary: DF.Link
		treasury_ledger_entry: DF.Link | None
	# end: auto-generated types

	def autoname(self) -> None:
		self.name = next_document_name(self)

	def _save(self, *args, **kwargs):
		from qota.common.transactions import get_tx_generation

		wf_ctx = _workflow_exec_ctx.get()
		if (
			wf_ctx is not None
			and get_active_capability(self) is None
			and wf_ctx[0] == self.name
			and wf_ctx[1] == frappe.session.user
			and wf_ctx[2] == get_tx_generation()
			and self.get(native_workflow.get_workflow(self.doctype).workflow_state_field) == wf_ctx[5]
			and cint(self.docstatus) == wf_ctx[6]
		):
			_workflow_exec_ctx.set(None)
			if wf_ctx[8]:
				self.rejected_by = frappe.session.user
				self.rejected_at = local_now()
				self.rejection_action = wf_ctx[4]
				self.rejection_reason = wf_ctx[7]
			if wf_ctx[6] == 2:
				self.cancellation_reason = wf_ctx[7]
			with authorized_execution_plan(
				self,
				issuer=ExpenseReceipt._execution_issuer,
				operation="apply_expense_receipt_workflow",
				payload=wf_ctx[4:],
				action="workflow",
				expected_modified=wf_ctx[3],
			):
				assert_execution_capability(
					self,
					action="workflow",
					operation="apply_expense_receipt_workflow",
					start=True,
				)
				res = super()._save(*args, **kwargs)
				assert_execution_capability(
					self,
					action="workflow",
					operation="apply_expense_receipt_workflow",
					consume=True,
				)
				return res
		# Desk sets the initial state before save delegates to insert. The same
		# before_insert guard covers both entry points, including direct insert.
		if self.name and not self.is_new():
			self._prelock_upstream(use_db_state=True)
			workflow = _load_current_expense_workflow(lock=True)
			if workflow:
				field = workflow.workflow_state_field
				previous = frappe.db.get_value(self.doctype, self.name, field, for_update=True) if self.name else None
				initial = workflow.states[0].state
				edit_roles = {row.allow_edit for row in workflow.states if row.state == (previous or initial)}
				if (
					cint(self.docstatus)
					or (self.get(field) or initial) != (previous or initial)
					or not edit_roles.intersection(frappe.get_roles())
				):
					frappe.throw(_("Execution capability source state has changed."), frappe.PermissionError)
		cap = get_active_capability(self)
		if cap is None:
			return super()._save(*args, **kwargs)
		assert_execution_capability(self, action="cancel", operation="cancel_expense_receipt", start=True)
		result = super()._save(*args, **kwargs)
		assert_execution_capability(self, action="cancel", consume=True)
		return result

	def _validate_resolution(self):
		previous = self.get_doc_before_save()
		_assert_unresolved(previous)
		cap = get_active_capability(self)
		transition = cap and cap.started and cap.action == "workflow"
		if not transition and (
			self.status == "Rejected"
			or any((self.get(k) or None) != ((previous and previous.get(k)) or None) for k in _RESOLUTION_FIELDS)
		):
			frappe.throw(_("Only a native workflow action can resolve an expense."), frappe.PermissionError)
		workflow = _load_current_expense_workflow(lock=True)
		_check_binding(previous, workflow)
		if workflow and (transition or not self.docstatus):
			self.approval_workflow = workflow.name
			self.approval_state_field = workflow.workflow_state_field
			self.approval_state = self.get(workflow.workflow_state_field)
		if transition and self.rejected_at:
			if not previous or previous.docstatus or self.docstatus or self.status != "Rejected":
				raise frappe.ValidationError
			return True
		return False

	def before_insert(self):
		from qota.common.transactions import reject_direct_submitted_insert

		reject_direct_submitted_insert(self)
		self._prelock_upstream()
		workflow = _load_current_expense_workflow(lock=True)
		if workflow:
			state = self.get(workflow.workflow_state_field)
			if cint(workflow.states[0].doc_status) or (state and state != workflow.states[0].state):
				frappe.throw(_("Execution capability source state has changed."), frappe.PermissionError)
			self.set(workflow.workflow_state_field, workflow.states[0].state)

	def _prelock_upstream(self, *, use_db_state: bool = False) -> None:
		"""Acquire canonical L0 -> L0b -> L0w -> L0c -> L11a/L13 -> L14b -> L16a -> L16b locks before L16c."""
		lock_enablement_transition(shared=True)
		lock_period_sentinel_shared()
		_lock_expense_workflow_sentinel(exclusive=False)
		active_cycle = lock_active_enablement_cycle("SHARE")
		if use_db_state and self.name:
			stored = frappe.db.get_value(
				self.doctype,
				self.name,
				["docstatus", "funding_source_type", "bank_account", "treasury_account", "fund_advance"],
				as_dict=True,
			)
			# REST loads the old draft before applying the proposed destination.
			# Only submitted receipts own a financial effect in the stored account.
			if stored and not cint(stored.docstatus):
				return
			ftype = ((stored or {}).get("funding_source_type") or "Treasury Account").strip()
			bank_acc = (stored or {}).get("bank_account")
			treas_acc = (stored or {}).get("treasury_account")
			f_adv = (stored or {}).get("fund_advance")
		else:
			ftype = (self.funding_source_type or "Treasury Account").strip()
			bank_acc = self.bank_account
			treas_acc = self.treasury_account
			f_adv = self.fund_advance
		if ftype == "Fund Advance" and f_adv:
			advance = get_fund_advance(f_adv)
			lock_fund_beneficiary(advance.treasury_beneficiary)
			get_fund_advance(f_adv, for_update=True)
		elif ftype == "Bank Account" and bank_acc:
			lock_bank_accounts([bank_acc])
			if active_cycle:
				get_confirmed_bank_opening_balance(bank_acc, active_cycle["name"], lock_mode="SHARE")
		elif treas_acc:
			lock_treasury_accounts([treas_acc])

	def load_from_db(self):
		decision = _workflow_exec_ctx.get()
		if decision and decision[0] == self.name and decision[1] == frappe.session.user:
			# Native Workflow reloads the document before evaluating tasks. Use the locked version.
			self.flags.for_update = True
			super().load_from_db()
			if str(self.modified) != decision[3]:
				raise frappe.TimestampMismatchError
			return
		if self.flags.for_update:
			self._prelock_upstream(use_db_state=True)
		return super().load_from_db()

	def check_if_latest(self):
		if self.name and not self.is_new() and cint(self.docstatus) != 2:
			self._prelock_upstream(use_db_state=True)
			frappe.db.get_value(self.doctype, self.name, "name", for_update=True)
		# Cancellation must never lock a participant chosen in the cancellation payload.
		self._prelock_upstream(use_db_state=cint(self.docstatus) == 2)
		return super().check_if_latest()

	def _lock_funding_advance(self):
		lock_enablement_transition(shared=True)
		advance = get_fund_advance(self.fund_advance)
		lock_fund_beneficiary(advance.treasury_beneficiary)
		return get_fund_advance(self.fund_advance, for_update=True)

	def validate(self) -> None:
		if self._validate_resolution():
			# Native Workflow reloaded the locked draft. No new financial effect,
			# even if the source was disabled or its posting period has closed.
			return
		if not self.is_new():
			self._validate_historical_read_only()
		if not frappe.flags.get("in_patch") and (
			cint(self.is_historical_migrated)
			or self.legacy_expense_voucher
			or self.legacy_payee
			or self.legacy_payment_method
			or self.legacy_posting_datetime
		):
			frappe.throw(_("Historical migration fields cannot be set manually on Expense Receipt."))

		submitting = cint(self.docstatus) == 1
		self.treasury_ledger_entry = None
		self.reversal_ledger_entry = None
		self.cancellation_reason = None
		self.fund_settlement = None
		self.status = "Draft"

		self.posting_date = getdate(self.posting_date or local_today())
		if self.posting_date > getdate(local_today()):
			frappe.throw(_("Posting Date cannot be in the future."))

		if not self.expense_category:
			frappe.throw(_("Expense Category is required."))
		cat_active = frappe.db.get_value("Expense Category", self.expense_category, "is_active")
		if cat_active is None:
			frappe.throw(_("Expense Category {0} does not exist.").format(self.expense_category))
		if not cint(cat_active):
			frappe.throw(_("Expense Category {0} is inactive.").format(self.expense_category))

		if not self.treasury_beneficiary:
			frappe.throw(_("Beneficiary is required."))
		ben_enabled = frappe.db.get_value("Treasury Beneficiary", self.treasury_beneficiary, "enabled")
		if ben_enabled is None:
			frappe.throw(_("Treasury Beneficiary {0} does not exist.").format(self.treasury_beneficiary))
		if not cint(ben_enabled):
			frappe.throw(_("Treasury Beneficiary {0} is disabled.").format(self.treasury_beneficiary))

		funding_type = (self.funding_source_type or "Treasury Account").strip()
		if funding_type == "Collection Point":
			frappe.throw(
				_("Direct institutional expenses cannot be paid from a Collection Point. Use an active Treasury Account.")
			)
		if funding_type not in ALLOWED_FUNDING_SOURCE_TYPES:
			frappe.throw(_("Invalid Funding Source Type '{0}'.").format(funding_type))
		self.funding_source_type = funding_type

		purpose = (self.expense_purpose or "General Institutional Expense").strip()
		if purpose not in ALLOWED_EXPENSE_PURPOSES:
			frappe.throw(_("Invalid Expense Purpose '{0}'.").format(purpose))
		self.expense_purpose = purpose
		if purpose == "POS Reversal Bank Debit" and funding_type != "Bank Account":
			frappe.throw(_("POS Reversal Bank Debit must be funded from a Bank Account."))

		account = advance = bank_acc = None
		if funding_type == "Fund Advance":
			self.treasury_account = None
			self.bank_account = None
			self.same_day_cutoff_classification = ""
			self.cutoff_determination_note = None
			advance = self._lock_funding_advance()
		elif funding_type == "Bank Account":
			self.treasury_account = None
			self.fund_advance = None
			if not self.bank_account:
				frappe.throw(_("Paying Bank Account is required."))
			bank_acc = get_authorized_bank_account(
				self.bank_account,
				ptype="read",
				require_enabled=True,
				for_update=submitting,
			)
		else:
			self.fund_advance = None
			self.bank_account = None
			self.same_day_cutoff_classification = ""
			self.cutoff_determination_note = None
			if not self.treasury_account:
				frappe.throw(_("Paying Treasury Account is required."))
			if frappe.db.exists("Collection Point", self.treasury_account):
				frappe.throw(
					_("Direct institutional expenses cannot be paid from a Collection Point. Use an active Treasury Account.")
				)
			account = get_authorized_treasury_account(self.treasury_account, for_update=submitting)

		active_cycle = assert_treasury_enabled(lock_mode="SHARE")
		previous = self.get_doc_before_save()
		if previous and previous.enablement_cycle and previous.enablement_cycle != active_cycle.name:
			frappe.throw(_("This receipt belongs to a closed Treasury cycle."))
		validate_effective_time(active_cycle, self.posting_date)
		self.enablement_cycle = active_cycle["name"]
		self.currency = active_cycle["currency"]
		self.currency_precision = cint(active_cycle["currency_precision"])
		if advance and (
			cint(advance.docstatus) != 1 or not advance.treasury_ledger_entry or not advance.pending_amount
			or advance.treasury_beneficiary != self.treasury_beneficiary
			or advance.enablement_cycle != self.enablement_cycle or getdate(advance.posting_date) > self.posting_date
		):
			frappe.throw(_("The Expense Receipt requires a disbursed, pending Fund Advance for the same beneficiary and cycle."))

		pm = (self.payment_method or "").strip()
		if pm not in ALLOWED_PAYMENT_METHODS:
			frappe.throw(_("Invalid Payment Method '{0}'.").format(pm))
		self.payment_method = pm

		if bank_acc is not None:
			if pm == "Cash":
				frappe.throw(_("Cash expenses cannot be paid from a Bank Account."))
			self.reference_no = clean_bank_statement_reference(self.reference_no)
			cls_val, note_val = _validate_bank_cutoff_for_expense(
				self.bank_account,
				self.enablement_cycle,
				self.posting_date,
				self.same_day_cutoff_classification,
				self.cutoff_determination_note,
				require_opening=submitting,
			)
			self.same_day_cutoff_classification = cls_val
			self.cutoff_determination_note = note_val
		else:
			clean_ref = (self.reference_no or "").strip() or None
			if pm == "Cash":
				if account and account.account_type != "Main Cash":
					frappe.throw(
						_("Paying Treasury Account {0} must be of type Main Cash for Cash expenses.").format(
							self.treasury_account
						)
					)
				self.reference_no = None
			else:
				if account:
					frappe.throw(
						_("Paying Treasury Account {0} supports only Cash expenses. Select Bank Account for {1}.").format(
							self.treasury_account, _(pm)
						)
					)
				if not clean_ref:
					frappe.throw(_("Reference / Check No. is required for {0}.").format(_(pm)))
				self.reference_no = clean_ref

		if cint(self.has_invoice):
			self.invoice_number = (self.invoice_number or "").strip()
			if not self.invoice_number or not self.invoice_date:
				frappe.throw(_("Invoice Number and Invoice Date are required when Has Supplier Invoice is checked."))
			if getdate(self.invoice_date) > getdate(local_today()):
				frappe.throw(_("Invoice Date cannot be in the future."))
		else:
			self.invoice_number = None
			self.invoice_date = None

		quantum = Decimal(1).scaleb(-self.currency_precision)
		amt_dec = to_decimal(self.amount, quantum)
		if amt_dec < quantum:
			frappe.throw(_("Expense Receipt amount must be greater than zero."))
		self.amount = float(amt_dec)

		self.description = (self.description or "").strip()
		if not self.description:
			frappe.throw(_("Description is required."))

		if self.supporting_attachment:
			self.supporting_attachment = validate_private_supporting_attachment(
				self.supporting_attachment,
				field_label=_("Supporting Attachment"),
			)

		# Financial funds validation and ledger posting occur strictly on submission (docstatus == 1),
		# so saving drafts or traversing intermediate native Frappe Workflow states produces zero financial movements.
		if submitting and advance:
			assert_period_open(self.posting_date)
		if submitting and not advance:
			validate_movement_time(
				active_cycle, self.funding_source_type, self.treasury_account if account else self.bank_account,
				self.posting_date,
			)
		if submitting and account:
			balances = get_container_balances(
				"Treasury Account", self.treasury_account, self.enablement_cycle, for_update=True
			)
			if balances["available_balance"] < amt_dec:
				frappe.throw(
					_(
						"Insufficient available balance in Treasury Account {0} ({1} < {2}) to confirm this expense."
					).format(self.treasury_account, balances["available_balance"], amt_dec)
				)
		if submitting and bank_acc is not None:
			balances = get_container_balances(
				"Bank Account", self.bank_account, self.enablement_cycle, for_update=True
			)
			if balances["available_balance"] < amt_dec:
				frappe.throw(
					_(
						"Insufficient available balance in Bank Account {0} ({1} < {2}) to confirm this expense."
					).format(self.bank_account, balances["available_balance"], amt_dec)
				)

	def on_submit(self) -> None:
		if self.funding_source_type == "Fund Advance":
			self.db_set("status", "Submitted")
			return
		tle = record_expense_receipt_movement(self.name, reversing=False)
		self.db_set("treasury_ledger_entry", tle.name)
		self.db_set("status", "Submitted")

	def before_cancel(self) -> None:
		wf_cancel = _load_current_expense_workflow(lock=True)
		validate_cancellation_content(self, allowed_fields=("cancellation_reason", wf_cancel.workflow_state_field if wf_cancel else None,))
		self._validate_historical_read_only()
		if not (self.cancellation_reason or "").strip():
			frappe.throw(_("Cancellation Reason is required to cancel an Expense Receipt."))

		previous = self.get_doc_before_save()
		if (
			previous.funding_source_type != self.funding_source_type
			or previous.fund_advance != self.fund_advance
			or previous.treasury_account != self.treasury_account
			or previous.bank_account != self.bank_account
		):
			frappe.throw(_("The funding source of a submitted Expense Receipt is immutable."))
		if self.funding_source_type == "Fund Advance":
			if previous.fund_settlement:
				frappe.throw(_("Cancel the Fund Settlement before cancelling its Expense Receipt."))
			cycle = assert_treasury_enabled()
			if previous.enablement_cycle != cycle.name:
				frappe.throw(_("The Expense Receipt belongs to a closed Treasury enablement cycle."))
			assert_period_open(previous.posting_date)
			assert_period_open(local_today())
			return

		if self.funding_source_type == "Bank Account":
			get_authorized_bank_account(
				self.bank_account,
				ptype="read",
				require_enabled=True,
				for_update=True,
			)
		else:
			get_authorized_treasury_account(
				self.treasury_account,
				ptype="read",
				require_enabled=True,
				for_update=True,
			)
		assert_treasury_enabled(lock_mode="SHARE")

	def _validate_historical_read_only(self) -> None:
		if frappe.db.get_value(self.doctype, self.name, "is_historical_migrated"):
			frappe.throw(_("Historical migration fields cannot be set manually on Expense Receipt."))

	def before_update_after_submit(self) -> None:
		self._validate_historical_read_only()
		frappe.throw(
			_("Submitted Expense Receipt records cannot be edited."),
			frappe.PermissionError,
		)

	def on_trash(self) -> None:
		workflow = _load_current_expense_workflow(lock=True)
		locked = frappe.get_doc(self.doctype, self.name, for_update=True)
		_assert_unresolved(locked)
		_check_binding(locked, workflow)
		block_finalized_document_trash(self)
		self._validate_historical_read_only()

	def before_rename(self, *args, **kwargs) -> None:
		block_document_rename(self)

	def on_cancel(self) -> None:
		if self.funding_source_type == "Fund Advance":
			self.db_set("status", "Cancelled")
			return
		self.db_set("cancellation_reason", (self.cancellation_reason or "").strip(), update_modified=False)
		rev_tle = record_expense_receipt_movement(self.name, reversing=True)
		self.db_set("reversal_ledger_entry", rev_tle.name)
		self.db_set("status", "Cancelled")

	def get_available_settlement_amount(self, *, advance_names, beneficiary, cycle, currency, posting_date, quantum):
		self.check_permission("read")
		if (
			cint(self.docstatus) != 1 or self.funding_source_type != "Fund Advance"
			or self.fund_advance not in advance_names or self.fund_settlement
			or self.treasury_beneficiary != beneficiary or self.enablement_cycle != cycle
			or self.currency != currency or getdate(self.posting_date) > getdate(posting_date)
		):
			frappe.throw(_("Expense Receipt {0} is not available for this Fund Settlement.").format(self.name))
		return exact_positive_amount(self.amount, quantum)

	def apply_fund_settlement(self, settlement, *, reversing=False):
		"""Claim or release this receipt under the settlement's advance and receipt locks."""
		self.check_permission("read")
		settlement.check_permission("cancel" if reversing else "submit")
		if (
			cint(self.docstatus) != 1 or self.funding_source_type != "Fund Advance"
			or self.fund_advance not in (settlement.fund_advance, settlement.complementary_advance)
			or (self.fund_settlement != settlement.name if reversing else bool(self.fund_settlement))
		):
			frappe.throw(_("Expense Receipt {0} is not available for this Fund Settlement.").format(self.name))
		# The financial source is otherwise immutable and can be reviewed by an
		# authorized settler who lacks write permission on the original receipt.
		self.db_set("fund_settlement", None if reversing else settlement.name)


@frappe.whitelist(methods=["POST"])
def cancel_expense_receipt_with_reason(
	receipt_name: str,
	cancellation_reason: str,
	request_id: str | None = None,
) -> dict:
	"""Controlled Desk cancellation helper recording mandatory cancellation_reason idempotently."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)
	clean_reason = (cancellation_reason or "").strip()
	if not clean_reason:
		frappe.throw(_("Cancellation Reason is required."))
	probe = frappe.new_doc("Expense Receipt")
	probe.name = receipt_name
	probe._prelock_upstream(use_db_state=True)
	doc = frappe.get_doc("Expense Receipt", receipt_name, for_update=True)
	doc.check_permission("cancel")
	if cint(doc.docstatus) == 2:
		if (doc.cancellation_reason or "").strip() == clean_reason:
			return {"name": doc.name, "status": doc.status, "idempotent_replay": True}
		frappe.throw(_("Expense Receipt {0} is already cancelled.").format(doc.name))
	doc.cancellation_reason = clean_reason
	workflow = _load_current_expense_workflow(lock=True)
	if workflow:
		cancelled = {state.state for state in workflow.states if cint(state.doc_status) == 2}
		actions = [
			t.action for t in native_workflow.get_transitions(doc, workflow) if t.next_state in cancelled
		]
		if len(actions) != 1:
			frappe.throw(_("Execution capability source state has changed."), frappe.PermissionError)
		result = apply_expense_receipt_workflow(doc, actions[0])
		return {"name": result.name, "status": result.status}
	with authorized_execution_plan(
		doc,
		issuer=ExpenseReceipt._execution_issuer,
		operation="cancel_expense_receipt",
		action="cancel",
		from_docstatus=1,
		to_docstatus=2,
		expected_modified=str(doc.modified),
	):
		doc.cancel()
	return {"name": doc.name, "status": doc.status}


@frappe.whitelist(methods=["POST"])
def apply_expense_receipt_workflow(doc, action: str):
	"""Pre-lock canonical Treasury participants and bind ExecutionCapability before delegating to Workflow."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required."), frappe.PermissionError)

	parsed = json.loads(doc) if isinstance(doc, str) else doc
	if isinstance(parsed, Document):
		name = parsed.name
		client_modified = parsed.modified
	elif isinstance(parsed, dict):
		name = parsed.get("name")
		client_modified = parsed.get("modified")
	else:
		frappe.throw(_("Valid Expense Receipt document payload is required."))

	if not name:
		frappe.throw(_("Expense Receipt name is required for Workflow action."))

	snapshot = frappe.db.get_value(
		"Expense Receipt",
		name,
		[
			"name",
			"docstatus",
			"funding_source_type",
			"treasury_account",
			"bank_account",
			"fund_advance",
			"posting_date",
		],
		as_dict=True,
	)
	if not snapshot:
		frappe.throw(_("Expense Receipt {0} does not exist.").format(name), frappe.DoesNotExistError)
	frappe.has_permission("Expense Receipt", "read", doc=name, throw=True)

	# Acquire canonical locks L0 (SHARE) -> L0b -> L0w -> L0c -> container / L16a -> L16b -> L16c
	lock_enablement_transition(shared=True)
	lock_period_sentinel_shared()
	workflow = _load_current_expense_workflow(lock=True)
	active_cycle = lock_active_enablement_cycle("SHARE")
	if not cint(snapshot.docstatus):
		current = frappe.db.get_value("Expense Receipt", name, "docstatus", for_update=True)
		if current != snapshot.docstatus:
			frappe.throw(
				_("Expense Receipt {0} has been modified since you opened it. Please refresh.").format(name),
				frappe.TimestampMismatchError,
			)
	if snapshot.funding_source_type == "Fund Advance" and snapshot.fund_advance:
		advance = get_fund_advance(snapshot.fund_advance)
		lock_fund_beneficiary(advance.treasury_beneficiary)
		get_fund_advance(snapshot.fund_advance, for_update=True)
	elif snapshot.funding_source_type == "Bank Account" and snapshot.bank_account:
		lock_bank_accounts([snapshot.bank_account])
		if active_cycle:
			get_confirmed_bank_opening_balance(snapshot.bank_account, active_cycle["name"], lock_mode="SHARE")
	elif snapshot.funding_source_type == "Treasury Account" and snapshot.treasury_account:
		lock_treasury_accounts([snapshot.treasury_account])

	fresh_doc = frappe.get_doc("Expense Receipt", name, for_update=True)
	if (
		fresh_doc.docstatus != snapshot.docstatus
		or fresh_doc.funding_source_type != snapshot.funding_source_type
		or fresh_doc.treasury_account != snapshot.treasury_account
		or fresh_doc.bank_account != snapshot.bank_account
		or fresh_doc.fund_advance != snapshot.fund_advance
	):
		frappe.throw(
			_("Expense Receipt {0} changed concurrently before Workflow execution. Refresh and retry.").format(
				name
			)
		)
	if client_modified and str(client_modified) != str(fresh_doc.modified):
		frappe.throw(
			_("Expense Receipt {0} has been modified since you opened it. Please refresh.").format(name),
			frappe.TimestampMismatchError,
		)
	from qota.common.transactions import get_tx_generation

	fresh_doc.check_permission("read")
	_assert_unresolved(fresh_doc)
	if not workflow:
		frappe.throw(_format_binding_recovery_message(fresh_doc), frappe.PermissionError)
	_check_binding(fresh_doc, workflow)
	transition = next((t for t in native_workflow.get_transitions(fresh_doc, workflow) if t.action == action), None)
	if not transition or not native_workflow.has_approval_access(frappe.session.user, fresh_doc, transition):
		frappe.throw(_("Execution capability source state has changed."), frappe.PermissionError)
	target = next(state for state in workflow.states if state.state == transition.next_state)
	reason = (parsed.get("cancellation_reason") or "").strip() if cint(target.doc_status) == 2 else None
	rejecting = (
		target.update_field == "status" and target.update_value == "Rejected"
		and not cint(target.evaluate_as_expression)
	)
	if target.update_field in _RESOLUTION_FIELDS or (rejecting and (
		fresh_doc.docstatus or cint(target.doc_status) or target.state == workflow.states[0].state
		or any(t.state == target.state for t in workflow.transitions)
	)):
		frappe.throw(_("Final rejection requires a non-initial draft state without outgoing transitions."))
	if rejecting:
		reason = (parsed.get("rejection_reason") or "").strip() or None
		if fresh_doc.supporting_attachment:
			validate_private_supporting_attachment(fresh_doc.supporting_attachment)
	elif snapshot.posting_date:
		assert_period_open(snapshot.posting_date)
	if cint(target.doc_status) == 2 and not reason:
		frappe.throw(_("Cancellation Reason is required."))
	token = _workflow_exec_ctx.set(
		(fresh_doc.name, frappe.session.user, get_tx_generation(), str(fresh_doc.modified),
		 action, target.state, cint(target.doc_status), reason, rejecting)
	)
	try:
		from qota.common.transactions import isolated_savepoint

		with isolated_savepoint("expense_workflow"):
			return native_workflow.apply_workflow(fresh_doc, action)
	finally:
		_workflow_exec_ctx.reset(token)


def require_all_funded_expenses(advances, selected):
	"""Check submitted receipts while the settlement holds the relevant advance locks."""
	rows = frappe.db.get_values(
		"Expense Receipt", {"docstatus": 1, "fund_advance": ("in", advances), "funding_source_type": "Fund Advance"},
		["name", "fund_settlement"], as_dict=True, for_update=True,
	)
	for row in rows:
		if not row.fund_settlement and row.name not in selected:
			frappe.throw(_("Include Expense Receipt {0} before completing this Fund Settlement.").format(row.name))


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	rows = frappe.db.sql(
		"""SELECT name FROM `tabExpense Receipt`
		WHERE (docstatus = 0 AND enablement_cycle = %s AND
			(COALESCE(status, '') != 'Rejected' OR rejected_at IS NULL OR COALESCE(rejected_by, '') = ''))
		OR (docstatus = 1 AND funding_source_type = 'Fund Advance' AND COALESCE(fund_settlement, '') = '')
		LOCK IN SHARE MODE""", (active_cycle_name,),
	)
	count = len(rows)
	reason = _("Expenses awaiting approval, execution or settlement ({0})").format(count)
	seal.record("Expense Receipt", ok=not count, reason=reason)
