# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import hashlib
from decimal import Decimal
from pathlib import Path

import frappe
from frappe import _
from frappe.utils import getdate

from qota.billing.doctype.billing_settings.billing_settings import (
	get_currency_quantum,
	get_institutional_currency,
)
from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import (
	historical_reference_in_use,
	make_debt_ledger_entry,
	void_unsettled_debt_for_source,
)
from qota.common.dates import local_now, local_today
from qota.common.files import validate_private_supporting_attachment
from qota.common.home import can_read_fields
from qota.common.transactions import (
	DocumentWithProtectedChildren,
	block_document_rename,
	block_finalized_document_trash,
	isolated_savepoint,
	reject_direct_submitted_insert,
	validate_cancellation_content,
	validate_child_row_provenance,
)
from qota.service_management.doctype.service_contract.service_contract import (
	get_regularization_contract_header,
	is_open_contract,
)


class HistoricalDebtBalance(DocumentWithProtectedChildren):
	before_rename = block_document_rename
	on_trash = block_finalized_document_trash
	before_insert = reject_direct_submitted_insert

	def load_from_db(self):
		if self.flags.for_update:
			contract = frappe.db.get_value(self.doctype, self.name, "service_contract")
			if contract:
				get_regularization_contract_header(contract, for_update=True)
		return super().load_from_db()

	_persistence = object()

	def insert(self, *args, **kwargs):
		self._inserting = self._persistence
		try:
			with isolated_savepoint("insert_historical_balance"):
				return super().insert(*args, **kwargs)
		finally:
			self._inserting = None

	def copy_attachments_from_amended_from(self):
		# The optional field may have been removed or replaced during amendment.
		if self.supporting_document == frappe.db.get_value(
			self.doctype, self.amended_from, "supporting_document"
		):
			return super().copy_attachments_from_amended_from()
		from frappe.desk.form.load import get_attachments

		for attachment in get_attachments(self.doctype, self.amended_from):
			if attachment.attached_to_field != "supporting_document":
				frappe.get_doc("File", attachment.name).create_attachment_copy(
					self.doctype,
					self.name,
					attachment.attached_to_field,
				)

	def _save(self, *args, **kwargs):
		with isolated_savepoint("historical_balance"):
			self._writing = self._persistence
			try:
				return super()._save(*args, **kwargs)
			finally:
				self._writing = None

	def db_update(self):
		if getattr(self, "_writing", None) is not self._persistence:
			frappe.throw(_("Submitted historical balances are immutable."))
		return super().db_update()

	def db_insert(self, *args, **kwargs):
		reject_direct_submitted_insert(self)
		if getattr(self, "_inserting", None) is not self._persistence:
			raise frappe.PermissionError
		return super().db_insert(*args, **kwargs)

	def db_set(self, *args, **kwargs):
		frappe.throw(_("Submitted historical balances are immutable."))

	def validate(self):
		validate_child_row_provenance(self, "items", "Historical Debt Balance Item", frozen=False)
		contract = get_regularization_contract_header(self.service_contract, for_update=True)
		if not is_open_contract(contract):
			frappe.throw(_("Historical debt requires an open service contract."))
		frappe.has_permission("Service Contract", "read", doc=contract.name, throw=True)
		self.subscriber, self.premises = contract.subscriber, contract.premises
		currency = get_institutional_currency()
		if self.currency and self.currency != currency:
			frappe.throw(_("Check the concept and currency of each item."))
		self.currency = currency
		quantum, self.currency_precision = get_currency_quantum(self.currency)
		self.posting_date = local_today()
		if (
			not self.historical_debt_through_date
			or getdate(self.historical_debt_through_date) >= self.posting_date
		):
			frappe.throw(_("Historical debt must precede the posting date."))
		self._validate_chain()
		temporary_name = self.get("__temporary_name")
		if temporary_name and frappe.db.exists(self.doctype, temporary_name):
			frappe.throw(_("Invalid historical debt source."))
		self.cancelled_by = self.cancelled_at = self.cancellation_reason = None
		self.submitted_at = self.submitted_by = self.supporting_digest = None
		self.supporting_document = validate_private_supporting_attachment(self.supporting_document)
		if self.supporting_document:
			if not frappe.db.sql(
				"""SELECT name FROM `tabFile` WHERE file_url=%s
					AND is_private=1 LOCK IN SHARE MODE""",
				self.supporting_document,
			):
				frappe.throw(_("Invalid historical debt source."))
			path = Path(frappe.get_site_path(self.supporting_document.lstrip("/")))
			self.supporting_digest = hashlib.sha256(path.read_bytes()).hexdigest()
		if self.use_breakdown:
			if not self.items:
				frappe.throw(_("Enter at least one historical debt item."))
			total = Decimal(0)
			for item in self.items:
				if not (item.concept or "").strip() or item.currency not in (None, "", self.currency):
					frappe.throw(_("Check the concept and currency of each item."))
				item.currency = self.currency
				total += _amount(item.amount, quantum)
			if self.total_amount and Decimal(str(self.total_amount)) != total:
				frappe.throw(_("The total must match the historical debt items."))
			self.total_amount = total
		elif self.items:
			frappe.throw(_("Remove the items before disabling the breakdown."))
		else:
			self.total_amount = _amount(self.total_amount, quantum)

	def _validate_chain(self):
		previous = self.get_doc_before_save()
		if previous and (
			previous.service_contract != self.service_contract
			or (previous.amended_from or "") != (self.amended_from or "")
		):
			frappe.throw(_("The contract and predecessor cannot be changed."))
		self.root_contract = None if self.amended_from else self.service_contract
		self.predecessor_key = self.amended_from or None
		rows = frappe.db.sql(
			"""SELECT name, docstatus, amended_from FROM `tabHistorical Debt Balance`
			WHERE service_contract=%s AND name!=%s ORDER BY name FOR UPDATE""",
			(self.service_contract, self.name or ""),
			as_dict=True,
		)
		if self.amended_from:
			frappe.has_permission(self.doctype, "read", doc=self.amended_from, throw=True)
			frappe.has_permission(self.doctype, "amend", doc=self.amended_from, throw=True)
			if any(r.name == self.amended_from and r.docstatus == 2 for r in rows) and not any(
				r.amended_from == self.amended_from for r in rows
			):
				return
		elif not rows:
			return
		frappe.throw(
			_("Only one historical debt chain is allowed per contract. Amend the last cancelled balance.")
		)

	def before_submit(self):
		if not (self.justification or "").strip():
			frappe.throw(_("Justify the additional historical debt before submitting."))
		if self.document_reference and historical_reference_in_use(
			self.service_contract, self.document_reference
		):
			frappe.throw(_("This reference already identifies an obligation on the contract."))
		self.submitted_at, self.submitted_by = local_now(), frappe.session.user

	def on_submit(self):
		make_debt_ledger_entry(
			self.service_contract,
			"Historical Debt",
			self.total_amount,
			self.doctype,
			self.name,
			_("Historical debt through {0}").format(self.historical_debt_through_date),
			reference_date=self.historical_debt_through_date,
		)

	def before_update_after_submit(self):
		frappe.throw(_("Submitted historical balances are immutable."))

	def before_cancel(self):
		validate_cancellation_content(self, allowed_fields=("cancellation_reason",))
		validate_child_row_provenance(self, "items", "Historical Debt Balance Item", frozen=True)
		if not (self.cancellation_reason or "").strip():
			frappe.throw(_("Enter a cancellation reason."))
		self.cancelled_at, self.cancelled_by = local_now(), frappe.session.user
		self.ignore_linked_doctypes = ("Debt Ledger Entry",)

	def on_cancel(self):
		if (
			len(void_unsettled_debt_for_source(self.doctype, self.name, void_reason=self.cancellation_reason))
			!= 1
		):
			frappe.throw(_("Expected one historical obligation."))

	@frappe.whitelist(methods=["POST"])
	def cancel_balance(self, reason):
		doc = frappe.get_doc(self.doctype, self.name, for_update=True)
		doc.check_permission("cancel")
		if (
			doc.docstatus == 2
			and doc.cancelled_by == frappe.session.user
			and doc.cancellation_reason == reason
		):
			return doc.name
		if doc.docstatus != 1 or str(doc.modified) != str(self.modified):
			frappe.throw(_("Reload the balance before cancelling."))
		doc.cancellation_reason = reason
		doc.cancel()
		return doc.name


def _amount(value, quantum):
	amount = Decimal(str(value or 0))
	if not amount.is_finite() or amount <= 0 or amount != amount.quantize(quantum):
		frappe.throw(_("Enter a positive amount at the institutional currency precision."))
	return amount


_FILE_FIELDS = (
	"file_url",
	"is_private",
	"file_name",
	"content_hash",
	"file_size",
	"file_type",
	"attached_to_doctype",
	"attached_to_name",
	"attached_to_field",
	"is_folder",
)


def _protected_file(urls, hashes=()):
	"""Frappe changes privacy for every alias with the same content hash."""
	urls = {url for url in urls if url and url.startswith("/private/files/")}
	hashes = {value for value in hashes if value}
	if not (urls or hashes) or not frappe.db.table_exists("Historical Debt Balance"):
		return False
	if hashes:
		urls.update(
			row[0]
			for row in frappe.db.sql(
				"SELECT file_url FROM `tabFile` WHERE content_hash IN %s AND is_private=1 LOCK IN SHARE MODE",
				(sorted(hashes),),
			)
		)
	for check in frappe.get_hooks("protected_evidence_checks"):
		frappe.get_attr(check)(urls)
	return urls and frappe.db.sql(
		"""SELECT name FROM `tabHistorical Debt Balance`
		WHERE supporting_document IN %s AND docstatus IN (1,2) LIMIT 1 LOCK IN SHARE MODE""",
		(sorted(urls),),
	)


def _deny_file_change():
	frappe.throw(_("This file supports a formal historical debt balance."))


def _check_file_change(doc, *, values=None, force=False):
	previous = doc.get_doc_before_save()
	if doc.name and not doc.is_new() and not previous:
		previous = frappe.db.get_value("File", doc.name, list(_FILE_FIELDS), as_dict=True, for_update=True)
	previous = previous or {}
	current = {key: doc.get(key) for key in _FILE_FIELDS}
	current.update(values or {})
	if (
		not force
		and not doc.get("content")
		and all(previous.get(key) == current.get(key) for key in _FILE_FIELDS)
	):
		return
	hashes = ()
	if previous.get("is_private") != current.get("is_private"):
		hashes = (previous.get("content_hash"), current.get("content_hash"))
	if _protected_file((previous.get("file_url"), current.get("file_url")), hashes):
		_deny_file_change()


class HistoricalEvidenceFile:
	"""Guard protected blobs before File's physical operations and rollback callbacks."""

	def validate_private_file_access(self):
		super().validate_private_file_access()
		if not _protected_file([self.file_url]):
			return
		if not self.is_new():
			_deny_file_change()
		# The parent has already validated the contract, permissions and predecessor.
		# Only reuse a private blob for the actual attachment field of a writable draft.
		if (
			not self.is_private
			or self.content
			or self.attached_to_doctype != "Historical Debt Balance"
			or self.attached_to_field != "supporting_document"
			or not self.attached_to_name
		):
			_deny_file_change()
		parent = frappe.get_doc(self.attached_to_doctype, self.attached_to_name, for_update=True)
		parent.check_permission("write")
		if parent.docstatus or parent.supporting_document != self.file_url:
			_deny_file_change()
		validate_private_supporting_attachment(self.file_url)
		source = frappe.db.get_value(
			"File",
			{"file_url": self.file_url, "is_private": 1},
			["file_name", "content_hash", "file_size", "file_type"],
			as_dict=True,
		)
		self.update(source)
		self.flags.copy_from_existing_file = True

	def before_validate(self):
		if not self.is_new():
			_check_file_change(self)
		elif _protected_file([self.file_url]):
			self.validate_private_file_access()
		super().before_validate()

	def handle_is_private_changed(self):
		_check_file_change(self, force=True)
		return super().handle_is_private_changed()

	def save_file(self, content=None, decode=False, ignore_existing_file_check=False, overwrite=False):
		from frappe.core.doctype.file.utils import decode_file_content, get_content_hash

		# A new File with an explicit upload can have neither a URL nor self.content yet.
		if self.file_url and self.is_remote_file:
			return super().save_file(content, decode, ignore_existing_file_check, overwrite)
		if not self.is_new():
			_check_file_change(self, force=True)

		# Frappe uses a nonempty argument in preference to the cached upload.
		# Decode it exactly as File.get_content does, before File can write or deduplicate.
		if content:
			payload = decode_file_content(content) if decode else content
		elif not self.flags.new_file and self.get("content"):
			payload = decode_file_content(self.content) if self.decode else self.content
		else:
			payload = getattr(self, "_content", None)
		if _protected_file([self.file_url], [get_content_hash(payload)] if payload else ()):
			_deny_file_change()
		return super().save_file(content, decode, ignore_existing_file_check, overwrite)

	def write_file(self):
		if _protected_file([self.file_url]):
			_deny_file_change()
		return super().write_file()

	def db_set(self, fieldname, value=None, *args, **kwargs):
		values = fieldname if isinstance(fieldname, dict) else {fieldname: value}
		if values.keys() & set(_FILE_FIELDS):
			_check_file_change(self, values=values)
		return super().db_set(fieldname, value, *args, **kwargs)

	def db_insert(self, *args, **kwargs):
		if _protected_file([self.file_url]):
			self.validate_private_file_access()
		return super().db_insert(*args, **kwargs)

	def db_update(self, *args, **kwargs):
		if not self.is_new():
			_check_file_change(self)
		return super().db_update(*args, **kwargs)

	def before_rename(self, old, new, merge=False):
		_check_file_change(self, force=True)
		if merge and _protected_file([frappe.db.get_value("File", new, "file_url")]):
			_deny_file_change()

	def on_trash(self):
		_check_file_change(self, force=True)
		return super().on_trash()


@frappe.whitelist()
def get_prior_documents(contract, through_date):
	frappe.has_permission("Service Contract", "read", doc=contract, throw=True)
	frappe.has_permission("Historical Debt Balance", "create", throw=True)
	result = []
	for doctype, date_field, amount in (
		("Monthly Bill", "start_date", "grand_total"),
		("Payment Receipt", "payment_date", "total_to_pay"),
		("Debt Ledger Entry", "creation", "amount"),
	):
		if not frappe.has_permission(doctype, "read") or not can_read_fields(
			doctype, (date_field, amount, "service_contract")
		):
			continue
		rows = frappe.get_list(
			doctype,
			filters={
				"service_contract": contract,
				"docstatus": ["!=", 2],
				date_field: ["<", frappe.utils.add_days(getdate(through_date), 1)],
			},
			fields=["name", date_field, amount],
			order_by=f"{date_field} desc",
			limit_page_length=10,
		)
		result.extend(
			dict(doctype=doctype, name=row.name, date=row.get(date_field), amount=row.get(amount))
			for row in rows
		)
	return result
