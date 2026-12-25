# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from decimal import Decimal, InvalidOperation
from typing import NamedTuple

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, getdate

from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import validate_effective_time
from qota.common.dates import local_now, local_today
from qota.common.files import validate_private_supporting_attachment
from qota.billing.doctype.billing_settings.billing_settings import get_settings_value_current
from qota.common.money import to_decimal
from qota.collections.doctype.collection_point.collection_point import lock_collection_points
from qota.collections.doctype.collection_user.collection_user import lock_collection_users
from qota.treasury.doctype.cash_session.cash_session import get_and_lock_active_cash_session
from qota.treasury.doctype.treasury_account.treasury_account import (
	get_authorized_treasury_account,
	lock_treasury_accounts,
)
from qota.treasury.doctype.treasury_enablement_cycle.treasury_enablement_cycle import lock_enablement_transition
from qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry import (
	validate_movement_time,
	ALLOWED_CONTAINER_TYPES,
	get_container_balances,
	record_fund_advance_movement,
)
from qota.treasury.doctype.treasury_period_lock.treasury_period_lock import assert_period_open
from qota.treasury.doctype.treasury_settings.treasury_settings import assert_treasury_enabled
from qota.common.naming import next_document_name
from qota.common.transactions import block_document_rename, block_finalized_document_trash


class FundAdvanceCapacity(NamedTuple):
	limit: Decimal
	outstanding: Decimal
	remaining: Decimal
	utilization: Decimal | None


def calculate_fund_advance_capacity(limit, outstanding, quantum) -> FundAdvanceCapacity:
	"""Owner capacity calculation for a cash origin's outstanding fund advances."""
	limit_dec = to_decimal(limit, quantum)
	outstanding_dec = to_decimal(outstanding, quantum)
	zero = Decimal("0").quantize(quantum)
	return FundAdvanceCapacity(
		limit_dec,
		outstanding_dec,
		max(zero, limit_dec - outstanding_dec),
		outstanding_dec * 100 / limit_dec if limit_dec > zero else None,
	)


calculate_origin_advance_capacity = calculate_fund_advance_capacity

_ADVANCE_FIELDS = [
	"name", "docstatus", "status", "treasury_beneficiary", "complement_for", "enablement_cycle",
	"currency", "currency_precision", "amount", "pending_amount", "posting_date", "treasury_ledger_entry",
	"origin_type", "origin_name",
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


def get_settleable_pending_amount(advance, quantum):
	pending = to_decimal(advance.pending_amount, quantum)
	if cint(advance.docstatus) != 1 or not advance.treasury_ledger_entry or advance.complement_for or pending <= 0:
		frappe.throw(_("Choose a disbursed Fund Advance with a pending balance."))
	return pending


def validate_disbursed_complement(advance, *, beneficiary, cycle, amount, posting_date, quantum):
	if (
		cint(advance.docstatus) != 1 or not advance.treasury_ledger_entry
		or advance.treasury_beneficiary != beneficiary or advance.enablement_cycle != cycle
		or to_decimal(advance.pending_amount, quantum) != amount or getdate(advance.posting_date) > getdate(posting_date)
	):
		frappe.throw(_("The complementary Fund Advance must be fully disbursed before submitting the settlement."))


def get_fund_advance(name, *, for_update=False):
	if not name:
		frappe.throw(_("Fund Advance is required."))
	frappe.has_permission("Fund Advance", "read", doc=name, throw=True)
	row = frappe.db.get_value("Fund Advance", name, _ADVANCE_FIELDS, as_dict=True, for_update=for_update)
	if not row:
		frappe.throw(_("Fund Advance {0} does not exist.").format(name))
	return row


def lock_fund_container(kind, name, *, cash_only=False):
	if kind not in ALLOWED_CONTAINER_TYPES or not name:
		frappe.throw(_("Select an authorized Treasury Account or Collection Point."))
	if kind == "Collection Point":
		return get_and_lock_active_cash_session(name, current=True)
	get_authorized_treasury_account(
		name, for_update=True, expected_account_types=("Main Cash",) if cash_only else None,
	)
	return None


def lock_fund_origin_headers(origins, *, lock_operator=False):
	points = {name for kind, name in origins if kind == "Collection Point" and name}
	accounts = {name for kind, name in origins if kind == "Treasury Account" and name}
	if points and lock_operator:
		operator = frappe.db.get_value("Collection User", {"user": frappe.session.user}, "name")
		if operator:
			lock_collection_users([operator])
	lock_collection_points(points)
	lock_treasury_accounts(accounts)


def get_complementary_advance_name(settlement_name):
	# Lock the existing settlement row, not an absent unique-key range on the
	# advance table. Distinct beneficiaries can request advances concurrently.
	return frappe.db.get_value("Fund Settlement", settlement_name, "complementary_advance", for_update=True)


def create_complementary_advance(settlement):
	"""Create the unissued advance for an authorized, locked settlement draft.

	The caller (Fund Settlement) persists its own `complementary_advance` self-link under L16d.
	"""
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
	return advance


class FundAdvance(Document):
	def before_insert(self):
		self._lock_draft_scope()

	def autoname(self):
		self.name = next_document_name(self)

	def check_if_latest(self):
		# Frappe locks the previous document here. Financial operations first
		# lock the transition, the operating container and then the beneficiary.
		if cint(self.docstatus) in (1, 2):
			self._lock_operation()
		else:
			self._lock_draft_scope()
		return super().check_if_latest()

	def _lock_draft_scope(self):
		lock_enablement_transition(shared=True)
		origins = {(self.origin_type, self.origin_name)}
		if not self.is_new():
			previous = frappe.db.get_value(self.doctype, self.name, ["origin_type", "origin_name"])
			if previous:
				origins.add(previous)
		# Keep the lock order when callers insert or save and then submit in
		# one transaction. A draft needs no operating session.
		lock_fund_origin_headers(origins, lock_operator=True)
		lock_fund_beneficiary(self.treasury_beneficiary)

	def _lock_operation(self):
		lock_enablement_transition(shared=True)
		self.flags.operating_session = lock_fund_container(
			self.origin_type, self.origin_name, cash_only=cint(self.docstatus) == 1,
		)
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
		validate_effective_time(cycle, self.posting_date)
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
				get_authorized_treasury_account(self.origin_name, expected_account_types=("Main Cash",))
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
			if getdate(self.posting_date) != getdate(local_today()):
				frappe.throw(_("A Collection Point disbursement must be posted on the current institutional date."))
			self.origin_session = session.name

		validate_movement_time(
			assert_treasury_enabled(), self.origin_type, self.origin_name, self.posting_date,
			session=self.origin_session if self.origin_type == "Collection Point" else None,
		)
		self._validate_disbursement_policy()
		balances = get_container_balances(self.origin_type, self.origin_name, self.enablement_cycle, for_update=True)
		if balances["available_balance"] < self.amount:
			frappe.throw(_("Insufficient available funds for this Fund Advance."))
		days = _setting("fund_advance_settlement_days")
		self.due_date = add_days(self.posting_date, 30 if days is None else cint(days))
		self.emitted_by = frappe.session.user
		self.emitted_at = local_now()
		self.pending_amount = self.amount
		self.status = "Pending Settlement"

	def _validate_disbursement_policy(self):
		policy = frappe.db.get_value(
			self.origin_type, self.origin_name,
			["allow_fund_advances", "allow_multiple_pending_fund_advances", "fund_advance_limit"],
			as_dict=True, for_update=True,
		)
		if not cint(policy.allow_fund_advances):
			frappe.throw(_("Fund advances are disabled for this cash origin."))

		# The locked origin serializes disbursements and policy changes. A
		# locking read observes current balances even after a transaction waited.
		outstanding, ordinary = frappe.db.sql(
			"""
			SELECT COALESCE(SUM(pending_amount), 0),
				COUNT(CASE WHEN COALESCE(complement_for, '') = '' THEN 1 END)
			FROM `tabFund Advance` FORCE INDEX (origin_name)
			WHERE origin_name = %s AND origin_type = %s
				AND docstatus = 1 AND pending_amount > 0
			LOCK IN SHARE MODE
			""",
			(self.origin_name, self.origin_type),
		)[0]
		if not self.complement_for:
			if ordinary and not cint(policy.allow_multiple_pending_fund_advances):
				frappe.throw(_("This cash origin already has a pending ordinary fund advance."))
			if not cint(_setting("allow_multiple_fund_advances")) and frappe.db.sql(
				"""
				SELECT name FROM `tabFund Advance` FORCE INDEX (treasury_beneficiary)
				WHERE treasury_beneficiary = %s AND docstatus = 1 AND pending_amount > 0
					AND COALESCE(complement_for, '') = ''
				LIMIT 1 LOCK IN SHARE MODE
				""",
				(self.treasury_beneficiary,),
			):
				frappe.throw(_("Treasury Beneficiary {0} already has a pending Fund Advance.").format(self.treasury_beneficiary))

		quantum = Decimal(1).scaleb(-self.currency_precision)
		if self.amount > calculate_fund_advance_capacity(policy.fund_advance_limit, outstanding, quantum).remaining:
			frappe.throw(_("The amount exceeds the remaining fund advance capacity of this cash origin."))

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
		session = self.flags.operating_session
		return record_fund_advance_movement(
			self.name,
			cash_session=session.name if session else None,
			reversing=reversing,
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

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def on_trash(self):
		block_finalized_document_trash(self)


def on_treasury_transition_validation(doc, method=None, *, active_cycle_name=None, seal):
	count = frappe.db.sql(
		"""SELECT COUNT(*) FROM `tabFund Advance`
		WHERE (docstatus = 1 AND pending_amount > 0) OR (docstatus = 0 AND enablement_cycle = %s)
		LOCK IN SHARE MODE""", (active_cycle_name,),
	)[0][0]
	reason = _("Fund advances awaiting disbursement or settlement ({0})").format(count)
	seal.record("Fund Advance", ok=not count, reason=reason)


@frappe.whitelist(methods=["POST"])
def cancel_fund_advance(advance_name, reason):
	advance = frappe.get_doc("Fund Advance", advance_name)
	advance.check_permission("cancel")
	advance.cancellation_reason = reason
	advance.cancel()
	return advance.name
