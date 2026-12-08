# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, getdate

from qota.common.dates import local_now, local_today
from qota.common.files import validate_private_supporting_attachment
from qota.common.money import get_settings_value_current, to_decimal
from qota.treasury.doctype.cash_session.cash_session import get_and_lock_active_cash_session
from qota.treasury.doctype.treasury_account.treasury_account import get_authorized_treasury_account
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import lock_enablement_transition
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	ALLOWED_CONTAINER_TYPES,
	_P08_POSTING_AUTH,
	get_container_balances,
	record_treasury_movement,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open
from qota.treasury.doctype.treasury_settings.treasury_settings import assert_treasury_enabled
from qota.treasury.naming import next_treasury_document_name

_ADVANCE_FIELDS = [
	"name", "docstatus", "status", "treasury_beneficiary", "complement_for", "enablement_cycle",
	"currency", "currency_precision", "amount", "pending_amount", "posting_date", "treasury_ledger_entry",
]
_COMPLEMENT_CREATION = object()


def _setting(field):
	return get_settings_value_current("Treasury Settings", field)


def exact_positive_amount(value, quantum):
	try:
		amount = Decimal(str(value))
		if amount.is_finite() and amount > 0 and amount % quantum == 0:
			return amount.quantize(quantum)
	except (InvalidOperation, ValueError):
		pass
	frappe.throw(_("Enter a positive amount in whole units of the currency precision ({0}).").format(quantum))


def lock_fund_beneficiary(name):
	if not name:
		frappe.throw(_("Treasury Beneficiary is required."))
	beneficiary = frappe.db.get_value(
		"Treasury Beneficiary", name, ["name", "enabled"], as_dict=True, for_update=True
	)
	if not beneficiary:
		frappe.throw(_("Treasury Beneficiary {0} does not exist.").format(name))
	return beneficiary


def get_fund_advance(name, *, for_update=False):
	if not name:
		frappe.throw(_("Fund Advance is required."))
	frappe.has_permission("Fund Advance", "read", doc=name, throw=True)
	row = frappe.db.get_value("Fund Advance", name, _ADVANCE_FIELDS, as_dict=True, for_update=for_update)
	if not row:
		frappe.throw(_("Fund Advance {0} does not exist.").format(name))
	return row


def lock_fund_container(kind, name):
	if kind not in ALLOWED_CONTAINER_TYPES or not name:
		frappe.throw(_("Select an authorized Treasury Account or Collection Point."))
	if kind == "Collection Point":
		return get_and_lock_active_cash_session(name, current=True)
	get_authorized_treasury_account(name, for_update=True)
	return None


def get_complementary_advance_name(settlement_name):
	# Lock the existing settlement row, not an absent unique-key range on the
	# advance table. Distinct beneficiaries can request advances concurrently.
	return frappe.db.get_value("Fund Settlement", settlement_name, "complementary_advance", for_update=True)


def create_complementary_advance(settlement):
	"""Create the unissued advance for an authorized, locked settlement draft."""
	settlement.check_permission("write")
	advance = frappe.get_doc({
		"doctype": "Fund Advance",
		"treasury_beneficiary": settlement.treasury_beneficiary,
		"amount": settlement.complement_required,
		"purpose": _("Complementary disbursement for Fund Settlement {0}.").format(settlement.name),
		"complement_for": settlement.name,
	})
	advance.flags.complement_creation = _COMPLEMENT_CREATION
	advance.insert()
	# This protected pointer can only be written after the counterpart exists.
	# The settlement lock and the unique complement_for key protect both links.
	settlement.db_set("complementary_advance", advance.name)
	return advance


class FundAdvance(Document):
	def autoname(self):
		self.name = next_treasury_document_name(self)

	def check_if_latest(self):
		# Frappe locks the previous document here. Financial operations first
		# lock the transition, the operating container and then the beneficiary.
		if cint(self.docstatus) in (1, 2):
			self._lock_operation()
		else:
			lock_enablement_transition(shared=True)
			lock_fund_beneficiary(self.treasury_beneficiary)
		return super().check_if_latest()

	def _lock_operation(self):
		lock_enablement_transition(shared=True)
		self.flags.operating_session = lock_fund_container(self.origin_type, self.origin_name)
		lock_fund_beneficiary(self.treasury_beneficiary)
		self.flags.operational_locks = True

	def validate(self):
		previous = self.get_doc_before_save()
		if previous and (
			self.treasury_beneficiary != previous.treasury_beneficiary or self.complement_for != previous.complement_for
		):
			frappe.throw(_("The beneficiary and complementary settlement of an advance are immutable."))
		if self.complement_for and self.is_new() and self.flags.complement_creation is not _COMPLEMENT_CREATION:
			frappe.throw(_("Create a complementary advance from its Fund Settlement."), frappe.PermissionError)

		if cint(self.docstatus) == 1 and not self.flags.operational_locks:
			self._lock_operation()
		lock_enablement_transition(shared=True)
		beneficiary = lock_fund_beneficiary(self.treasury_beneficiary)
		if not cint(beneficiary.enabled):
			frappe.throw(_("Treasury Beneficiary {0} is disabled.").format(beneficiary.name))
		cycle = assert_treasury_enabled()
		if previous and previous.enablement_cycle and previous.enablement_cycle != cycle.name:
			frappe.throw(_("The Fund Advance belongs to a closed Treasury enablement cycle."))
		self.enablement_cycle = cycle.name
		self.currency = cycle.currency
		self.currency_precision = cint(cycle.currency_precision)
		quantum = Decimal(1).scaleb(-self.currency_precision)
		self.amount = exact_positive_amount(self.amount, quantum)

		self.posting_date = getdate(self.posting_date or local_today())
		if self.posting_date > getdate(local_today()):
			frappe.throw(_("Posting Date cannot be in the future."))
		self.purpose = (self.purpose or "").strip()
		if not self.purpose:
			frappe.throw(_("Purpose is required."))
		self.reference_no = (self.reference_no or "").strip() or None
		self.supporting_attachment = validate_private_supporting_attachment(self.supporting_attachment)
		if self.origin_name or not self.complement_for:
			if self.origin_type not in ALLOWED_CONTAINER_TYPES or not self.origin_name:
				frappe.throw(_("Select an authorized Treasury Account or Collection Point."))
			if self.origin_type == "Treasury Account":
				get_authorized_treasury_account(self.origin_name)
			else:
				frappe.has_permission("Collection Point", "read", doc=self.origin_name, throw=True)

		self.status = "Draft"
		self.pending_amount = self.due_date = None
		self.origin_session = self.emitted_by = self.emitted_at = None
		self.treasury_ledger_entry = self.reversal_ledger_entry = self.cancellation_reason = None
		if self.complement_for:
			self._validate_complement(quantum)

	def _validate_complement(self, quantum):
		parent = frappe.db.get_value(
			"Fund Settlement", self.complement_for,
			["docstatus", "treasury_beneficiary", "enablement_cycle", "complement_required", "complementary_advance",
			 "fund_advance", "settlement_type", "settlement_amount"],
			as_dict=True, for_update=True,
		)
		if (
			not parent or cint(parent.docstatus) != 0 or parent.treasury_beneficiary != self.treasury_beneficiary
			or parent.enablement_cycle != self.enablement_cycle
			or to_decimal(parent.complement_required, quantum) != self.amount
			or (not self.is_new() and parent.complementary_advance != self.name)
		):
			frappe.throw(_("The complementary advance must match its draft settlement and the exact difference."))
		if cint(self.docstatus) == 1:
			original = get_fund_advance(parent.fund_advance, for_update=True)
			pending = to_decimal(original.pending_amount, quantum)
			portion = to_decimal(parent.settlement_amount, quantum)
			if cint(original.docstatus) != 1 or not 0 < portion <= pending or (
				parent.settlement_type == "Total" and portion != pending
				or parent.settlement_type == "Partial" and portion == pending
			):
				frappe.throw(_("The original Fund Advance balance has changed. Review the settlement before disbursement."))

	def before_submit(self):
		self.check_permission("submit")
		assert_period_open(self.posting_date)
		session = self.flags.operating_session
		if self.origin_type == "Collection Point":
			if not cint(_setting("allow_fund_advances")):
				frappe.throw(_("Fund advances from Collection Points are disabled."))
			if getdate(self.posting_date) != getdate(local_today()):
				frappe.throw(_("A Collection Point disbursement must be posted on the current institutional date."))
			self.origin_session = session.name
		if not self.complement_for and not cint(_setting("allow_multiple_fund_advances")):
			pending = frappe.db.get_value(
				self.doctype,
				{"treasury_beneficiary": self.treasury_beneficiary, "docstatus": 1, "pending_amount": (">", 0)},
				"name", for_update=True,
			)
			if pending:
				frappe.throw(_("Treasury Beneficiary {0} already has a pending Fund Advance.").format(self.treasury_beneficiary))

		balances = get_container_balances(self.origin_type, self.origin_name, self.enablement_cycle, for_update=True)
		if balances["available_balance"] < self.amount:
			frappe.throw(_("Insufficient available funds for this Fund Advance."))
		days = _setting("fund_advance_settlement_days")
		self.due_date = add_days(self.posting_date, 30 if days is None else cint(days))
		self.emitted_by = frappe.session.user
		self.emitted_at = local_now()
		self.pending_amount = self.amount
		self.status = "Pending Settlement"

	def on_submit(self):
		entry = self._record_movement()
		# The submitted source exists before the append-only ledger entry can
		# reference it. Attach its server-generated pointer in the same transaction.
		self.db_set("treasury_ledger_entry", entry.name)

	def before_cancel(self):
		previous = self.get_doc_before_save()
		self.check_permission("cancel")
		reason = (self.cancellation_reason or "").strip()
		if not reason:
			frappe.throw(_("Cancellation Reason is required."))
		if previous.status != "Pending Settlement" or previous.pending_amount != previous.amount:
			frappe.throw(_("Only an entirely pending advance can be cancelled."))
		if previous.complement_for and frappe.db.get_value(
			"Fund Settlement", previous.complement_for, "docstatus", for_update=True
		) == 1:
			frappe.throw(_("Cancel the settlement before reversing its complementary advance."))
		if any(self.get(field) != previous.get(field) for field in ("origin_type", "origin_name", "treasury_beneficiary")):
			frappe.throw(_("The origin of a submitted Fund Advance is immutable."))
		cycle = assert_treasury_enabled()
		if previous.enablement_cycle != cycle.name:
			frappe.throw(_("The Fund Advance belongs to a closed Treasury enablement cycle."))
		assert_period_open(previous.posting_date)
		assert_period_open(local_today())
		for field in self.meta.fields:
			self.set(field.fieldname, previous.get(field.fieldname))
		self.docstatus = 2
		self.cancellation_reason = reason
		self.status = "Cancelled"
		self.pending_amount = 0
		self.ignore_linked_doctypes = ("Treasury Ledger Entry",)

	def on_cancel(self):
		entry = self._record_movement(reversing=True)
		self.db_set("reversal_ledger_entry", entry.name)

	def before_update_after_submit(self):
		frappe.throw(_("Submitted Fund Advances are immutable."))

	def _record_movement(self, *, reversing=False):
		amount = to_decimal(self.amount, Decimal(1).scaleb(-cint(self.currency_precision)))
		session = self.flags.operating_session
		return record_treasury_movement(
			enablement_cycle=self.enablement_cycle, container_type=self.origin_type, container_name=self.origin_name,
			movement_type="Fund Advance Reversal" if reversing else "Fund Advance Disbursement",
			amount=amount, physical_delta=amount if reversing else -amount,
			posting_date=local_today() if reversing else self.posting_date,
			reference_doctype=self.doctype, reference_name=self.name,
			idempotency_key=f"FADV-{'CANCEL' if reversing else 'SUBMIT'}:{self.name}",
			cash_session=session.name if session else None,
			counterparty_type="Treasury Beneficiary", counterparty_name=self.treasury_beneficiary,
			is_reversal=int(reversing), reverses_entry=self.treasury_ledger_entry if reversing else None,
			remarks=self.cancellation_reason if reversing else self.purpose, posting_authority=_P08_POSTING_AUTH,
		)

	def apply_settlement_delta(self, settlement, amount, *, reversing=False):
		"""Persist only derived pending funds while the settlement holds this advance's lock."""
		settlement.check_permission("cancel" if reversing else "submit")
		if self.name not in (settlement.fund_advance, settlement.complementary_advance):
			frappe.throw(_("This advance does not belong to the settlement."))
		quantum = Decimal(1).scaleb(-cint(self.currency_precision))
		total = to_decimal(self.amount, quantum)
		pending = to_decimal(self.pending_amount, quantum) + (amount if reversing else -amount)
		if cint(self.docstatus) != 1 or not 0 <= pending <= total:
			frappe.throw(_("The settlement would exceed the available Fund Advance balance."))
		status = "Settled" if not pending else "Pending Settlement" if pending == total else "Partially Settled"
		# Only these derived fields change. A normal update after submit would
		# needlessly reopen the original disbursement and require its write permission.
		self.db_set({"pending_amount": pending, "status": status})


@frappe.whitelist(methods=["POST"])
def cancel_fund_advance(advance_name, reason):
	advance = frappe.get_doc("Fund Advance", advance_name)
	advance.check_permission("cancel")
	advance.cancellation_reason = reason
	advance.cancel()
	return advance.name
