# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import json
from collections import Counter, defaultdict
from decimal import Decimal

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate, cint

from qota.common.dates import local_now, local_today
from qota.common.transactions import (
	assert_execution_capability,
	authorized_execution_plan,
	block_document_rename,
	canonical_payload_digest,
	isolated_savepoint,
)


class BillingYear(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		end_date: DF.Date
		is_closed: DF.Check
		start_date: DF.Date
		year_name: DF.Int
	# end: auto-generated types

	_execution_issuer = object()
	before_rename = block_document_rename

	def before_insert(self):
		lock_calendar(exclusive=True)

	def check_if_latest(self):
		lock_calendar(exclusive=True)
		return super().check_if_latest()

	def on_trash(self):
		if self.is_closed or self.closure_snapshot or self.closure_preview:
			frappe.throw(_("A reviewed or closed billing year cannot be deleted."))

	def db_set(self, *args, **kwargs):
		frappe.throw(_("Use the billing year form to change the calendar."))

	def db_insert(self, *args, **kwargs):
		self._protect_state()
		return super().db_insert(*args, **kwargs)

	def db_update(self):
		if not self.get_doc_before_save():
			frappe.throw(_("Use the billing year form to change the calendar."))
		self._protect_state(consume=True)
		return super().db_update()

	def _protect_state(self, *, consume=False):
		previous = self.get_doc_before_save()
		if previous:
			if previous.is_closed or previous.closure_snapshot:
				frappe.throw(_("A closed billing year is immutable."))
			if any(self.has_value_changed(k) for k in ("start_date", "end_date", "year_name")):
				frappe.throw(_("Billing year boundaries cannot be changed."))
		if any(
			(self.get(k) or None) != ((previous.get(k) or None) if previous else None)
			for k in ("is_closed", "closed_at", "closed_by", "closure_snapshot", "closure_preview")
		):
			assert_execution_capability(self, action="close_year", consume=consume)

	def validate(self):
		self._protect_state()
		if getdate(self.end_date) < getdate(self.start_date):
			frappe.throw(_("End Date cannot be earlier than Start Date."))

		overlap = frappe.db.sql(
			"""
			SELECT name
			FROM `tabBilling Year`
			WHERE name != %s
			  AND start_date <= %s
			  AND end_date >= %s
			LIMIT 1 FOR UPDATE
			""",
			(self.name or "", self.end_date, self.start_date),
		)
		if overlap:
			frappe.throw(
				_("Billing Year validity period overlaps with existing Billing Year {0}.").format(
					overlap[0][0]
				)
			)


def get_billing_year_number(year_name: str | None) -> int | None:
	"""Owner lookup returning the numeric calendar year for a Billing Year identifier."""
	if not year_name:
		return None
	val = frappe.db.get_value("Billing Year", year_name, "year_name")
	return int(val) if val else None


def is_billing_year_closed(year_name: str | None, *, for_update: bool = False) -> bool:
	"""Owner check returning True when a Billing Year is closed."""
	if not year_name:
		return False
	return any(y.name == year_name and y.is_closed for y in lock_calendar(exclusive=for_update))


def open_year_filters():
	return {"is_closed": 0}


def calendar_scope():
	return frappe.get_all("Billing Year", fields=["name", "start_date", "end_date", "is_closed"])


def lock_calendar(*, exclusive=False):
	"""Stabilize topology before taking any cycle, contract or economic source locks."""
	clause = " FOR UPDATE" if exclusive else " LOCK IN SHARE MODE"
	frappe.db.sql("SELECT name FROM `tabDocType` WHERE name='Billing Year'" + clause)
	return frappe.db.sql(
		"SELECT name, start_date, end_date, is_closed FROM `tabBilling Year` ORDER BY name" + clause,
		as_dict=True,
	)


def resolve_period_scope(start, years, name=None):
	matches = [y for y in years if y.start_date <= getdate(start) <= y.end_date]
	if not matches:
		return "Missing", None
	if len(matches) != 1 or (name and matches[0].name != name):
		return "Conflict", None
	return ("Closed" if matches[0].is_closed else "Open"), matches[0].name


def resolve_open_year(target_date):
	status, name = resolve_period_scope(target_date, calendar_scope())
	return name if status == "Open" else None


def require_issuable_period(name, start):
	status, _name = resolve_period_scope(start, lock_calendar(), name)
	if status == "Closed":
		frappe.throw(_("Billing Year {0} is closed.").format(name))
	validate_open_service_interval(start, start)
	if not name or status != "Open":
		frappe.throw(_("No matching billing year covers the start of this period."))


def closed_interval(start, end):
	"""Only a continuous union of closed years can bridge a gap in ordinary billing."""
	cursor = getdate(start)
	from datetime import timedelta

	for year in sorted(lock_calendar(), key=lambda y: y.start_date):
		if year.start_date <= cursor <= year.end_date and year.is_closed:
			cursor = year.end_date + timedelta(days=1)
	return cursor > getdate(end)


def validate_open_service_interval(start, end=None):
	"""Protect closed years before acquiring contract locks for a dated service change."""
	lock_calendar()
	closed = frappe.db.sql(
		"""SELECT name FROM `tabBilling Year`
		   WHERE start_date <= %s AND end_date >= %s AND is_closed = 1
		   ORDER BY name LOCK IN SHARE MODE""",
		(end or "9999-12-31", start),
	)
	if not closed:
		# A final cycle can extend into the next calendar year.
		closed = frappe.db.sql(
			"""SELECT name FROM `tabBilling Year` WHERE is_closed=1 AND closure_snapshot IS NOT NULL
			AND end_date < %s AND JSON_VALUE(closure_snapshot,'$.summary.end') >= %s
			LIMIT 1 LOCK IN SHARE MODE""",
			(start, str(start)),
		)
	if closed:
		frappe.throw(_("Billing Year {0} is closed.").format(closed[0][0]))


def _evaluate(year, data):
	"""Decide coverage from complete owner projections, independently of Desk visibility."""
	blockers = []
	counts = Counter()
	totals = defaultdict(Decimal)
	breakdown = Counter()
	today = local_today()
	last = year.end_date
	periods = []
	exclusions = {p.get("regularization") for p in data["pairs"] if p.get("regularization")}
	seen = set()

	def block(reason, contract=None, period=None):
		blockers.append(dict(reason=reason, contract=contract, period=period))

	for period in data["periods"]:
		start, end = period["start_date"], period["end_date"]
		if period["scope"] == "Conflict" or (
			year.start_date <= start <= year.end_date and period["scope"] != "Open"
		):
			block(_("Inconsistent bill coverage"), period=start)
		if period["year"] != year.name:
			continue
		if not period["processed"]:
			block(_("Unprocessed billing cycle"), period=start)
		if today < period["earliest_billing_date"]:
			block(_("The billing window is still open."), period=start)
		last = max(last, end)
		periods.append(period)
	if today <= last:
		block(_("The coverage period has not ended."))
	for pair in data["pairs"]:
		contract, period, state = pair["contract"], pair["start"], pair["state"]
		if pair.get("issue") or state == "Pending":
			block(
				_("Conflicting billing evidence.") if pair.get("issue") else _("Missing monthly bill"),
				contract,
				period,
			)
		if pair["year"] == year.name:
			counts[state] += 1
			if pair.get("monthly_bill"):
				seen.add(pair["monthly_bill"])
	for bill in data["bills"]:
		if bill.fiscal_year != year.name and (
			not bill.start_date or not year.start_date <= bill.start_date <= last
		):
			continue
		if bill.docstatus == 0:
			block(_("Draft monthly bill"), bill.service_contract, bill.start_date)
		elif bill.docstatus == 1:
			if bill.name not in seen or bill.fiscal_year != year.name:
				block(_("Inconsistent bill coverage"), bill.service_contract, bill.start_date)
			breakdown[bill.breakdown] += 1
			for key, value in bill.amounts.items():
				totals[key] += Decimal(str(value))
		else:
			counts["Cancelled"] += 1
	for row in data["effects"]:
		if row.excluded and row.name not in exclusions:
			block(_("Conflicting billing evidence."), row.service_contract)
		if row.unresolved:
			block(_("Pending regularization"), row.service_contract)
		elif not row.draft:
			totals["adjustments"] += Decimal(str(row.delta or 0))
			totals["waivers"] += Decimal(str(row.waived_amount or 0))
	known = {key: totals[key] for key in ("gross", "discounts")}
	if breakdown["Partial"] or breakdown["Unavailable"]:
		totals["gross"] = totals["discounts"] = None
	summary = dict(
		version=2,
		breakdown=dict(counts=dict(breakdown), known=known if breakdown["Complete"] else None),
		year=year.name,
		start=year.start_date,
		end=last,
		currency=data["currency"],
		precision=data["precision"],
		periods=periods,
		counts=dict(counts),
		totals=dict(totals),
		contracts=len({p["contract"] for p in data["pairs"]}),
		blockers=len(blockers),
		digest=canonical_payload_digest(data),
	)
	return summary, blockers


def review_year(name, collect, *, revision=None, confirmed=False, offset=0):
	"""Prepare or consume one server review. The RPC adapter supplies the batch reader."""
	frappe.has_permission("Billing Year", "write", doc=name, throw=True)
	lock_calendar(exclusive=True)
	year = frappe.get_doc("Billing Year", name, for_update=True)
	year.check_permission("read")
	year.check_permission("write")
	if not year.has_permlevel_access_to("closure_preview", permission_type="write"):
		raise frappe.PermissionError
	actor = frappe.session.user
	if year.is_closed:
		seal = json.loads(year.closure_snapshot or "{}")
		if confirmed and revision and seal.get("revision") == revision and year.closed_by == actor:
			return seal
		frappe.throw(_("Billing Year {0} is closed.").format(name))
	summary, blockers = _evaluate(year, collect(year))
	if blockers and not confirmed:
		offset = max(cint(offset), 0)
		page = blockers[offset : offset + 40]
		keys = {r["contract"] for r in page if r["contract"]}
		visible = (
			set(
				frappe.get_list(
					"Service Contract",
					filters={"name": ["in", list(keys)]},
					pluck="name",
					limit_page_length=0,
				)
			)
			if keys and frappe.has_permission("Service Contract", "read")
			else set()
		)
		for item in page:
			if item["contract"] and item["contract"] not in visible:
				item.update(contract=None, reason=_("Restricted record"), period=None)
		return dict(summary=summary, issues=page)
	identity = dict(actor=actor, day=str(local_today()), fingerprint=canonical_payload_digest(summary))
	if confirmed:
		preview = json.loads(year.closure_preview or "{}")
		if blockers or not revision or preview != dict(identity, revision=revision):
			frappe.throw(_("Coverage changed. Review the billing year again."))
		year.is_closed = 1
		year.closed_at = local_now()
		year.closed_by = actor
		year.closure_preview = None
		result = dict(revision=revision, summary=summary)
		year.closure_snapshot = json.dumps(result, default=str, sort_keys=True)
	else:
		revision = frappe.generate_hash(length=32)
		year.closure_preview = json.dumps(dict(identity, revision=revision))
		result = dict(revision=revision, summary=summary)
	with (
		isolated_savepoint("billing_year_review"),
		authorized_execution_plan(
			year,
			operation="billing_year",
			action="close_year",
			issuer=year._execution_issuer,
		),
	):
		assert_execution_capability(year, action="close_year", start=True)
		year.save()
	return result
