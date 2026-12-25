# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Subscriber master with normalized identification uniqueness and phone capture validation."""

import hashlib
import json
import re
import uuid
from hashlib import sha256

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate, today

from qota.service_management.doctype.institutional_settings.institutional_settings import (
	get_validated_default_phone_region,
)
from qota.service_management.phones import (
	PhoneError,
	format_international_e164,
	validate_international_for_region,
	validate_phone,
)

_IDENTITY_FORMATS = {
	"DNI": (13, 1, 1),
	"Residence Card": (20, 0, 1),
	"RTN": (14, 0, 0),
}


def _identity_traits(id_type):
	length, honduran, resident = _IDENTITY_FORMATS.get(id_type, (30, 0, 0))
	return {"max_length": length, "is_honduran": honduran, "is_resident": resident}


@frappe.whitelist(methods=["GET"])
def get_subscriber_identity_form(subscriber_type: str, id_type: str | None = None) -> dict:
	frappe.has_permission("Subscriber", "read", throw=True)
	if subscriber_type == "Juridical Person":
		options = ["RTN", "Tax ID", "Other"]
		id_type = id_type if id_type in options else "RTN"
	else:
		options = ["DNI", "National ID", "Passport", "Residence Card", "Other"]
		id_type = "DNI" if id_type in ("RTN", "Tax ID") else id_type
	return {"options": options, "id_type": id_type, **_identity_traits(id_type)}


PHONE_REGION_ASSIGNMENT_NOTICE = (
	"Assigning a region does not prove ownership, actual location or activity of a telephone line. "
	"Original telephone values, including invalid numbers, will be preserved."
)


def stored_phone(
	row,
	legacy="primary_phone",
	region="primary_phone_region",
	national=None,
	e164="primary_phone_e164",
):
	"""Validate stored Subscriber phone evidence afresh; derived columns are never authoritative."""
	national_value = row.get(national) if national else None
	raw = national_value or row.get(legacy)
	if not raw:
		raise PhoneError("missing_phone")
	selected = row.get(region)
	if national is not None and isinstance(raw, str) and raw.startswith("+"):
		parsed = validate_international_for_region(selected, raw)
	else:
		parsed = validate_phone(selected, raw)
	legacy_value = row.get(legacy)
	if national_value and legacy_value:
		legacy_e164 = (
			format_international_e164(legacy_value)
			if legacy_value.startswith("+")
			else validate_phone(selected, legacy_value).e164
		)
		if legacy_e164 != parsed.e164:
			raise PhoneError("inconsistent_legacy")
	if row.get(e164) and row.get(e164) != parsed.e164:
		raise PhoneError("inconsistent_e164")
	return parsed


def _authorize_phone_region_backfill() -> None:
	frappe.only_for("System Manager")
	for doctype in ("Institutional Settings", "Subscriber"):
		for permission in ("read", "write"):
			frappe.has_permission(doctype, permission, throw=True)


def _pending_missing_phone_region_subscribers(*, lock: bool = False):
	return frappe.db.sql(
		"""SELECT name, modified, primary_phone, primary_phone_region, primary_phone_e164
		FROM `tabSubscriber`
		WHERE COALESCE(primary_phone, '') != ''
		  AND COALESCE(primary_phone_region, '') = ''
		ORDER BY name"""
		+ (" FOR UPDATE" if lock else ""),
		as_dict=True,
	)


def _summarize_phone_region_candidates(rows, region: str) -> dict:
	valid = 0
	for row in rows:
		candidate = dict(row, primary_phone_region=region)
		try:
			stored_phone(candidate)
			valid += 1
		except PhoneError:
			pass
	return dict(region=region, eligible=len(rows), valid=valid, invalid=len(rows) - valid)


def _phone_region_universe_fingerprint(rows, region: str) -> str:
	return hashlib.sha256(json.dumps([region, rows], sort_keys=True, default=str).encode()).hexdigest()


def preview_default_phone_region_backfill() -> dict:
	"""Preview missing-region Subscribers eligible for controlled default-region assignment."""
	_authorize_phone_region_backfill()
	region = get_validated_default_phone_region(lock=False)
	rows = _pending_missing_phone_region_subscribers(lock=False)
	token = uuid.uuid4().hex
	frappe.cache.set_value(
		"qota-phone-region-preview:" + token,
		dict(
			user=frappe.session.user,
			region=region,
			fingerprint=_phone_region_universe_fingerprint(rows, region),
		),
		expires_in_sec=600,
	)
	return dict(_summarize_phone_region_candidates(rows, region), token=token, warning=_(PHONE_REGION_ASSIGNMENT_NOTICE))


def apply_default_phone_region_backfill(token: str, confirmed=False) -> dict:
	"""Atomically assign Institutional Settings' default phone region to missing-region Subscribers."""
	_authorize_phone_region_backfill()
	if confirmed not in (True, 1, "1") or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
		frappe.throw(_("Explicit confirmation of the historical region assignment is required."))
	with frappe.cache.lock("qota-phone-region-assignment", timeout=120, blocking_timeout=5):
		key = "qota-phone-region-preview:" + token
		preview = frappe.cache.get_value(key)
		audit_name = "qota-phone-region-" + token
		if frappe.db.exists("Version", audit_name):
			audit = frappe.get_doc("Version", audit_name)
			data = json.loads(audit.data)["phone_region_assignment"]
			if data["actor"] != frappe.session.user:
				frappe.throw(_("Not permitted."), frappe.PermissionError)
			return dict(data["result"], repeated=True)
		if not preview or preview["user"] != frappe.session.user:
			frappe.throw(_("The review has expired. Review the historical numbers again."))
		region = get_validated_default_phone_region(lock=True)
		rows = _pending_missing_phone_region_subscribers(lock=True)
		if region != preview["region"] or _phone_region_universe_fingerprint(rows, region) != preview["fingerprint"]:
			frappe.throw(_("The configuration or eligible records changed. Review the historical numbers again."))
		result = _summarize_phone_region_candidates(rows, region)
		for row in rows:
			# Bounded owner backfill: updates only empty primary_phone_region without rewriting digits.
			frappe.db.sql(
				"UPDATE `tabSubscriber` SET primary_phone_region = %s WHERE name = %s AND COALESCE(primary_phone_region, '') = ''",
				(region, row.name),
			)
		for row in rows:
			actual = frappe.db.get_value(
				"Subscriber",
				row.name,
				["primary_phone", "primary_phone_e164", "primary_phone_region"],
				as_dict=True,
			)
			if (
				any(actual.get(f) != row.get(f) for f in ("primary_phone", "primary_phone_e164"))
				or actual.primary_phone_region != region
			):
				frappe.throw(_("Historical region assignment verification failed."))
		result.update(assigned=len(rows), remaining=len(_pending_missing_phone_region_subscribers(lock=True)))
		frappe.get_doc(
			dict(
				doctype="Version",
				name=audit_name,
				ref_doctype="Institutional Settings",
				docname="Institutional Settings",
				data=json.dumps(
					dict(
						phone_region_assignment=dict(
							actor=frappe.session.user,
							at=str(frappe.utils.now_datetime()),
							region=region,
							result=result,
						)
					)
				),
			)
		).db_insert()
		return result


def normalize_id_number(value: str | None) -> str:
	"""Return an uppercase alphanumeric/canonical form of an identification number."""
	return re.sub(r"[\s\-]+", "", (value or "").strip()).upper()


class Subscriber(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		age: DF.Int
		birth_date: DF.Date | None
		can_read_and_write: DF.Check
		eligible_for_board: DF.Check
		email: DF.Data | None
		full_name: DF.Data
		gender: DF.Literal["Male", "Female", "Other"]
		id_expiration_date: DF.Date | None
		id_issue_date: DF.Date | None
		id_number: DF.Data
		id_type: DF.Literal[
			"DNI",
			"RTN",
			"National ID",
			"Tax ID",
			"Passport",
			"Residence Card",
			"Other",
		]
		identification_key: DF.Data | None
		is_honduran: DF.Check
		is_resident: DF.Check
		issuing_country: DF.Link | None
		legal_representative: DF.Link | None
		primary_phone: DF.Data | None
		primary_phone_e164: DF.Data | None
		primary_phone_region: DF.Literal[None]
		status: DF.Literal["Active", "Inactive", "Blocked"]
		subscriber_type: DF.Literal["Natural Person", "Juridical Person"]
		tax_address: DF.SmallText | None
	# end: auto-generated types

	def before_validate(self):
		self.validate_primary_phone()

	def validate_primary_phone(self):
		"""Validate national phone and region without rewriting stored national digits."""
		from qota.service_management.phones import validate_region

		try:
			if self.primary_phone:
				parsed = validate_phone(self.primary_phone_region, self.primary_phone)
				self.primary_phone_e164 = parsed.e164
			else:
				if self.primary_phone_region:
					validate_region(self.primary_phone_region)
				self.primary_phone_e164 = None
		except PhoneError:
			frappe.throw(
				_(
					"The telephone number is not valid for the selected country. "
					"Correct the number or leave the field empty to continue."
				)
			)

	def validate(self):
		self.calculate_age()
		self.validate_identity()
		self.validate_legal_representative()
		self.validate_id_dates()
		self.check_board_eligibility()

	def db_insert(self, *args, **kwargs):
		self.validate_unique_identity()
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		if not self.is_new() and self.name:
			previous = frappe.db.get_value(
				"Subscriber",
				self.name,
				["id_type", "id_number", "identification_key"],
				as_dict=True,
				for_update=True,
			)
			self.validate_unique_identity(previous)
		return super().db_update()

	def calculate_age(self):
		if self.subscriber_type == "Natural Person" and self.birth_date:
			birth = getdate(self.birth_date)
			now = getdate(today())
			self.age = now.year - birth.year - ((now.month, now.day) < (birth.month, birth.day))
		else:
			self.age = 0

	def validate_identity(self):
		if not self.id_number:
			return

		previous = self.get_doc_before_save()
		number = self.id_number.strip()
		if not previous or self.id_number != previous.id_number:
			self.id_number = number
		if " " in number:
			frappe.throw(_("ID Number cannot contain spaces."))

		id_clean = normalize_id_number(number)
		if not id_clean:
			frappe.throw(_("ID Number is required."))

		if id_clean.strip("0") == "" and (
			not previous or self.id_number != previous.id_number or self.id_type != previous.id_type
		):
			frappe.throw(_("ID Number cannot consist solely of zeros."))

		traits = _identity_traits(self.id_type)
		if self.id_type == "DNI" and (not id_clean.isdigit() or len(id_clean) != traits["max_length"]):
			frappe.throw(_("DNI must be exactly 13 digits."))
		if self.id_type == "RTN" and (not id_clean.isdigit() or len(id_clean) != traits["max_length"]):
			frappe.throw(_("RTN must be exactly 14 digits."))
		if self.subscriber_type == "Natural Person":
			if self.id_type == "RTN":
				frappe.throw(_("Natural Persons cannot use RTN as primary ID."))
			if self.id_type == "Tax ID":
				frappe.throw(_("Natural Persons cannot use Tax ID as primary ID."))
		self.is_honduran = traits["is_honduran"]
		self.is_resident = traits["is_resident"]

	def validate_unique_identity(self, previous=None):
		norm_id = normalize_id_number(self.id_number)
		if previous and (
			previous.id_type == self.id_type and normalize_id_number(previous.id_number) == norm_id
		):
			self.identification_key = previous.identification_key
			return

		if not norm_id or not self.id_type:
			frappe.throw(_("ID Number is required."))

		# MariaDB's unique index arbitrates all new assignments through commit or rollback.
		# The original population keeps NULL keys and can only leave that population.
		self.identification_key = sha256(f"{self.id_type}:{norm_id}".encode()).hexdigest()
		duplicate = frappe.db.get_value(
			"Subscriber", {"identification_key": self.identification_key}, "name"
		)
		if not duplicate:
			legacy = frappe.db.sql(
				"""
				SELECT name, id_number
				FROM `tabSubscriber`
				WHERE identification_key IS NULL
				  AND id_type = %s
				  AND name != %s
				""",
				(self.id_type, self.name or ""),
			)
			duplicate = next(
				(name for name, number in legacy if normalize_id_number(number) == norm_id),
				None,
			)
		if duplicate:
			frappe.throw(
				_("ID {0} ({1}) is already registered to Subscriber {2}.").format(
					self.id_number, _(self.id_type), duplicate
				)
			)

	def validate_legal_representative(self):
		if self.subscriber_type != "Juridical Person":
			return
		if not self.legal_representative:
			return
		if self.legal_representative == self.name:
			frappe.throw(_("A Subscriber cannot be their own legal representative."))
		rep_type = frappe.db.get_value("Subscriber", self.legal_representative, "subscriber_type")
		if rep_type != "Natural Person":
			frappe.throw(_("Legal Representative must be a Natural Person."))

	def validate_id_dates(self):
		if self.id_type in ["Passport", "Residence Card"]:
			if self.id_issue_date and getdate(self.id_issue_date) > getdate(today()):
				frappe.throw(_("Issue date cannot be in the future."))
			if self.id_expiration_date and getdate(self.id_expiration_date) < getdate(today()):
				frappe.throw(_("ID document has expired."))

	def check_board_eligibility(self):
		"""Art. 13: Honduran, Resident, Read/Write, 18+ years old"""
		if (
			self.subscriber_type == "Natural Person"
			and self.is_honduran
			and self.is_resident
			and self.can_read_and_write
			and self.age >= 18
		):
			self.eligible_for_board = 1
		else:
			self.eligible_for_board = 0

	def before_rename(self, old, new, merge=False):
		if merge or frappe.db.exists("Service Contract", {"subscriber": self.name}):
			frappe.throw(
				_("Cannot rename or merge Subscriber {0} because Service Contract records reference it.").format(
					self.name
				),
				frappe.PermissionError,
			)

	def on_trash(self):
		if frappe.db.exists("Service Contract", {"subscriber": self.name}):
			frappe.throw(
				_("Cannot delete Subscriber {0} because Service Contract records reference it.").format(
					self.name
				)
			)
		if frappe.db.exists("Benefit Discount", {"subscriber": self.name}):
			frappe.throw(
				_("Cannot delete Subscriber {0} because Benefit Discount records reference it.").format(
					self.name
				)
			)
