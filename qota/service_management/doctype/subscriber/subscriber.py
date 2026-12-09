# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Subscriber master with normalized identification uniqueness and phone capture validation."""

import re
from hashlib import sha256

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate, today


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
		from qota.service_management.phone_capture import validate_document_phone

		validate_document_phone(
			self,
			"primary_phone",
			"primary_phone_region",
			"primary_phone",
			"primary_phone_e164",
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

		if self.id_type == "DNI":
			if not id_clean.isdigit() or len(id_clean) != 13:
				frappe.throw(_("DNI must be exactly 13 digits."))
			self.is_honduran = 1
			self.is_resident = 1

		elif self.id_type == "Residence Card":
			self.is_honduran = 0
			self.is_resident = 1

		elif self.id_type == "RTN":
			if not id_clean.isdigit() or len(id_clean) != 14:
				frappe.throw(_("RTN must be exactly 14 digits."))
			if self.subscriber_type == "Natural Person":
				frappe.throw(_("Natural Persons cannot use RTN as primary ID."))
			self.is_honduran = 0
			self.is_resident = 0

		elif self.id_type == "Tax ID" and self.subscriber_type == "Natural Person":
			frappe.throw(_("Natural Persons cannot use Tax ID as primary ID."))

		else:
			self.is_honduran = 0
			self.is_resident = 0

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

	def on_trash(self):
		if frappe.db.exists("Service Contract", {"subscriber": self.name}):
			frappe.throw(
				_("Cannot delete Subscriber {0} because Service Contract records reference it.").format(
					self.name
				)
			)
