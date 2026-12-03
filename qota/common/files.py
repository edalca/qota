# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Validation helpers for private supporting document attachments."""

from __future__ import annotations

from pathlib import Path

import frappe
from frappe import _

ALLOWED_SUPPORTING_EXTENSIONS: frozenset[str] = frozenset({".pdf", ".png", ".jpg", ".jpeg"})
MAX_SUPPORTING_FILE_BYTES: int = 10 * 1024 * 1024

_MAGIC_SIGNATURES: dict[str, bytes] = {
	".pdf": b"%PDF-",
	".png": b"\x89PNG\r\n\x1a\n",
	".jpg": b"\xff\xd8\xff",
	".jpeg": b"\xff\xd8\xff",
}


def validate_private_supporting_attachment(
	file_url: str | None,
	*,
	field_label: str | None = None,
) -> str | None:
	"""Validate that an attachment URL references a genuine private PDF/PNG/JPEG file within size limits."""
	cleaned = (file_url or "").strip()
	if not cleaned:
		return None

	label = field_label or _("Supporting Attachment")
	if "\x00" in cleaned or not cleaned.startswith("/private/files/"):
		frappe.throw(_("{0} must be stored as a private file.").format(label))

	rel_name = cleaned[len("/private/files/") :]
	if not rel_name or "/" in rel_name or "\\" in rel_name or rel_name in (".", ".."):
		frappe.throw(_("{0} has an invalid private file path.").format(label))

	ext = Path(rel_name).suffix.lower()
	if ext not in ALLOWED_SUPPORTING_EXTENSIONS:
		frappe.throw(_("{0} must be a PDF, PNG, or JPEG file.").format(label))

	file_rows = frappe.get_all(
		"File",
		filters={"file_url": cleaned, "is_private": 1},
		fields=["name", "file_size"],
	)
	if not file_rows:
		frappe.throw(_("{0} must reference a registered private file.").format(label))
	file_row = next(
		(row for row in file_rows if frappe.has_permission("File", "read", doc=row.name)), None
	)
	if not file_row:
		frappe.throw(_("You do not have permission to read the private file for {0}.").format(label), frappe.PermissionError)

	if file_row.file_size and int(file_row.file_size) > MAX_SUPPORTING_FILE_BYTES:
		frappe.throw(_("{0} cannot exceed 10 MB.").format(label))

	private_root = Path(frappe.get_site_path("private", "files")).resolve()
	candidate = (private_root / rel_name).resolve()
	if not candidate.is_relative_to(private_root) or not candidate.is_file():
		frappe.throw(_("{0} file content is missing from private storage.").format(label))

	actual_size = candidate.stat().st_size
	if actual_size <= 0:
		frappe.throw(_("{0} cannot be an empty file.").format(label))
	if actual_size > MAX_SUPPORTING_FILE_BYTES:
		frappe.throw(_("{0} cannot exceed 10 MB.").format(label))

	expected_magic = _MAGIC_SIGNATURES[ext]
	with candidate.open("rb") as fh:
		header = fh.read(len(expected_magic))
	if not header.startswith(expected_magic):
		frappe.throw(_("{0} file content does not match its declared file format.").format(label))

	return cleaned
