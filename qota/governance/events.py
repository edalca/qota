# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Governance facade re-exporting Qota's shared transactional domain event dispatcher."""

from __future__ import annotations

from qota.common.events import (
	_IN_PROCESS_SUBSCRIBERS,
	queue_domain_event as _queue_domain_event,
	register_domain_event_subscriber,
	unregister_domain_event_subscriber,
)


def queue_domain_event(
	event_name: str,
	payload: dict,
	*,
	transition_field: str | None = None,
	transition_time=None,
	source_doctype: str | None = None,
	source_name: str | None = None,
	verify_db=None,
) -> None:
	"""Backward-compatible Governance wrapper defaulting Service Status Cycle source metadata."""
	resolved_doctype = source_doctype or ("Service Status Cycle" if "cycle" in payload else None)
	resolved_name = source_name or payload.get("cycle")
	_queue_domain_event(
		event_name,
		payload,
		source_doctype=resolved_doctype,
		source_name=resolved_name,
		transition_field=transition_field,
		transition_time=transition_time,
		verify_db=verify_db,
	)


__all__ = [
	"_IN_PROCESS_SUBSCRIBERS",
	"queue_domain_event",
	"register_domain_event_subscriber",
	"unregister_domain_event_subscriber",
]
