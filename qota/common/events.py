# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Post-commit transactional domain event dispatcher immune to rollbacks and savepoints."""

from __future__ import annotations

from collections.abc import Callable

import frappe


_IN_PROCESS_SUBSCRIBERS: list[Callable[[str, dict], None]] = []


def register_domain_event_subscriber(handler: Callable[[str, dict], None]) -> None:
	"""Register an internal in-process domain event callback (testing or decoupled listeners)."""
	if handler not in _IN_PROCESS_SUBSCRIBERS:
		_IN_PROCESS_SUBSCRIBERS.append(handler)


def unregister_domain_event_subscriber(handler: Callable[[str, dict], None]) -> None:
	"""Remove a previously registered in-process domain event callback."""
	if handler in _IN_PROCESS_SUBSCRIBERS:
		_IN_PROCESS_SUBSCRIBERS.remove(handler)


def queue_domain_event(
	event_name: str,
	payload: dict,
	*,
	source_doctype: str | None = None,
	source_name: str | None = None,
	transition_field: str | None = None,
	transition_time=None,
	verify_state: dict | None = None,
	verify_db: Callable[[], bool] | None = None,
) -> None:
	"""Queue a domain event to dispatch after commit only if persisted state still matches.

	Immune to transaction rollbacks and savepoint rollbacks because verification runs
	against the committed database state inside frappe.db.after_commit, and deduplicates
	identical event dispatches within the same commit.
	"""
	event_payload = dict(payload)
	resolved_doctype = source_doctype or event_payload.get("source_doctype")
	resolved_name = source_name or event_payload.get("source_name")
	if resolved_doctype:
		event_payload["source_doctype"] = resolved_doctype
	if resolved_name:
		event_payload["source_name"] = resolved_name

	dedup_key = (
		event_name,
		resolved_doctype,
		resolved_name,
		transition_field,
		str(transition_time) if transition_time is not None else None,
		tuple(sorted((k, str(v)) for k, v in (verify_state or {}).items())),
	)
	if not hasattr(frappe.local, "_qota_queued_domain_events"):
		frappe.local._qota_queued_domain_events = set()
	if dedup_key in frappe.local._qota_queued_domain_events:
		return
	frappe.local._qota_queued_domain_events.add(dedup_key)

	def _clear_dedup() -> None:
		if hasattr(frappe.local, "_qota_queued_domain_events"):
			frappe.local._qota_queued_domain_events.discard(dedup_key)

	frappe.db.after_rollback.add(_clear_dedup)

	def dispatch() -> None:
		_clear_dedup()
		if verify_db is not None:
			if not verify_db():
				return
		elif resolved_doctype and resolved_name:
			if not frappe.db.exists(resolved_doctype, resolved_name):
				return
			if transition_field:
				stored_val = frappe.db.get_value(resolved_doctype, resolved_name, transition_field)
				if stored_val != transition_time:
					return
			if verify_state:
				fields = list(verify_state.keys())
				stored = frappe.db.get_value(resolved_doctype, resolved_name, fields, as_dict=True)
				if not stored:
					return
				for field_name, expected_val in verify_state.items():
					if stored.get(field_name) != expected_val:
						return

		for subscriber in list(_IN_PROCESS_SUBSCRIBERS):
			subscriber(event_name, dict(event_payload))
		for dotted_path in frappe.get_hooks("qota_domain_event_handlers") or []:
			frappe.call(dotted_path, event_name=event_name, payload=dict(event_payload))

	frappe.db.after_commit.add(dispatch)
