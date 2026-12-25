"""Shared persistence and state helpers for legacy v16 schema migrations."""

import json
from hashlib import sha256

import frappe
from frappe.modules.patch_handler import PatchError

STAGE_KEY = "qota_legacy_migration_stage"
SOURCE_KEY = "qota_legacy_migration_source"
AUDIT_FIELDS = ("creation", "modified", "owner", "modified_by")


def require(condition, message):
	if not condition:
		raise PatchError(message)


def stage():
	return frappe.db.get_value("DefaultValue", {"parent": "__default", "defkey": STAGE_KEY}, "defvalue")


def pending():
	return stage() == "pending"


def get_source_context() -> dict:
	raw = frappe.db.get_value("DefaultValue", {"parent": "__default", "defkey": SOURCE_KEY}, "defvalue")
	if not raw:
		require(not pending(), "Missing historical migration evidence.")
		return {}
	try:
		data = json.loads(raw)
	except (TypeError, ValueError) as exc:
		raise PatchError("Unreadable historical migration evidence.") from exc
	require(isinstance(data, dict) and data.get("receipt_cutoff"), "Invalid historical migration evidence.")
	return data


def set_source_context(data: dict) -> dict:
	payload = dict(data or {})
	frappe.defaults.set_global_default(SOURCE_KEY, json.dumps(payload, sort_keys=True, default=str))
	return payload


def update_source_context(**updates) -> dict:
	context = get_source_context()
	context.update(updates)
	return set_source_context(context)


def clear_legacy_migration_state() -> None:
	for key in (STAGE_KEY, SOURCE_KEY):
		frappe.defaults.clear_default(key=key, parent="__default")


def stable_id(prefix, *source):
	key = "|".join(map(str, source))
	return f"{prefix}-MIG-{sha256(key.encode()).hexdigest()[:24]}"


def insert_history(doctype, name, fields, source):
	"""Persist a historical record without invoking operational side effects."""
	values = {**fields, **{key: source[key] for key in AUDIT_FIELDS}}
	document = frappe.new_doc(doctype)
	document.name = name
	document.update(values)
	document.db_insert()
	for row in document.get_all_children():
		row.update({key: source[key] for key in AUDIT_FIELDS})
		row.parent = name
		row.docstatus = document.docstatus
		row.name = stable_id("ITEM", doctype, name, row.parentfield, row.idx)
		row.db_insert()
	return document
