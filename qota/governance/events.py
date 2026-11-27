# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Post-commit domain event dispatcher independent of external messaging apps."""

from __future__ import annotations

from collections.abc import Callable

import frappe


_IN_PROCESS_SUBSCRIBERS: list[Callable[[str, dict], None]] = []


def register_domain_event_subscriber(handler: Callable[[str, dict], None]) -> None:
	"""Register an internal in-process domain event callback (testing or decoupled listeners)."""
	if handler not in _IN_PROCESS_SUBSCRIBERS:
		_IN_PROCESS_SUBSCRIBERS.append(handler)


def unregister_domain_event_subscriber(handler: Callable[[str, dict], None]) -> None:
	if handler in _IN_PROCESS_SUBSCRIBERS:
		_IN_PROCESS_SUBSCRIBERS.remove(handler)


def queue_domain_event(event_name: str, payload: dict, *, transition_field: str, transition_time) -> None:
	"""Publish only the committed transition, including when a caller retries after a savepoint."""
	payload = {**payload, "source_doctype": "Service Status Cycle", "source_name": payload["cycle"]}

	def dispatch():
		stored_time = frappe.db.get_value("Service Status Cycle", payload["cycle"], transition_field)
		if stored_time != transition_time:
			return
		for subscriber in list(_IN_PROCESS_SUBSCRIBERS):
			subscriber(event_name, dict(payload))
		for dotted_path in frappe.get_hooks("qota_domain_event_handlers") or []:
			frappe.call(dotted_path, event_name=event_name, payload=dict(payload))

	frappe.db.after_commit.add(dispatch)
