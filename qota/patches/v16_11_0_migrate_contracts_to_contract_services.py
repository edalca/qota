"""Expand legacy contracts and recurring fee definitions into Contract Services."""

import unicodedata
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, get_datetime, getdate

from qota.patches.v16_11_0_legacy_history import (
	get_source_context,
	pending,
	require,
	update_source_context,
)
from qota.setup import ensure_weekdays


def source_settings() -> dict:
	return get_source_context()


def fee_key(value) -> str:
	normal = unicodedata.normalize("NFKD", " ".join((value or "").split()))
	return "".join(c for c in normal if not unicodedata.combining(c)).lower()


def fee_rows():
	if not frappe.db.has_table("Service Rate Additional Fee"):
		return []
	return frappe.db.sql(
		"""
		SELECT r.name AS rate, r.service_category, r.effective_from, r.creation,
		       f.description, f.amount, f.allow_discounts, f.idx
		FROM `tabService Rate` r
		JOIN `tabService Rate Additional Fee` f ON f.parent = r.name
		WHERE r.docstatus = 1
		  AND TRIM(COALESCE(f.description, '')) != ''
		ORDER BY r.effective_from, r.creation, f.idx
		""",
		as_dict=True,
	)


def service_catalog() -> dict:
	names = frappe.get_all("Service Type", fields=["name", "service_name"])
	return {row.service_name: row.name for row in names}


def _cistern_label() -> str:
	lang = (frappe.db.get_single_value("System Settings", "language") or "").strip().lower()
	return _("With Cistern", lang=lang)


def _legacy_reasons():
	"""Only project documented reasons. The legacy orders retain their original labels."""
	kinds = set(frappe.get_all("Service Suspension", pluck="suspension_type", distinct=True))
	lang = frappe.db.get_single_value("System Settings", "language") or "en"
	result = {}
	for kind, label, fine in (
		("Subscriber Request", _("Subscriber Request", lang=lang), 0),
		("Infraction", _("Infraction", lang=lang), 1),
	):
		if kind not in kinds and not (fine and "By Fine" in kinds):
			continue
		name = frappe.db.get_value("Suspension Reason", {"reason_name": label}, "name")
		if name:
			require(cint(frappe.db.get_value("Suspension Reason", name, "requires_unpaid_fine")) == fine,
				"Conflicting historical administrative reason.")
		else:
			name = frappe.get_doc({
				"doctype": "Suspension Reason", "reason_name": label,
				"enabled": 1, "requires_unpaid_fine": fine,
			}).insert().name
		result[kind] = name
	return result


def earliest_historical_date():
	candidates = []
	for table, column in (
		("Service Contract", "start_date"),
		("Service Rate", "effective_from"),
		("Service Suspension", "effective_date"),
		("Service Suspension", "posting_date"),
		("Connection Bill", "posting_date"),
		("Monthly Bill", "start_date"),
	):
		if not frappe.db.has_table(table) or not frappe.db.has_column(table, column):
			continue
		val = frappe.db.sql(f"SELECT MIN(`{column}`) FROM `tab{table}` WHERE `{column}` IS NOT NULL")[0][0]
		if val:
			candidates.append(getdate(val))
	return min(candidates) if candidates else getdate()


def _load_contract_events():
	"""Read source history once, before changing any contract."""
	events = defaultdict(list)
	for doctype, columns, order in (
		(
			"Service Suspension",
			"executed_date, effective_date, final_reading, suspension_type",
			"COALESCE(effective_date, executed_date)",
		),
		("Service Reconnection", "execution_date, initial_reading, service_suspension", "execution_date"),
	):
		if frappe.db.has_table(doctype):
			for row in frappe.db.sql(
				f"""SELECT service_contract, name, {columns}, creation, owner FROM `tab{doctype}`
				WHERE docstatus = 1 AND status = 'Executed'
				ORDER BY service_contract, {order}, creation, name""",
				as_dict=True,
			):
				events[row.service_contract, doctype].append(row)
	if frappe.db.has_table("Service Contract Log"):
		for contract, change in frappe.db.sql(
			"""SELECT DISTINCT service_contract, change_type FROM `tabService Contract Log`
			WHERE change_type IN ('Cistern Update', 'Billing Basis Change')"""
		):
			events[contract, "changes"].append(change)
	return events


def _reconstruct_contract_history(contract: dict, is_primary: bool, observed_at, history):
	"""Reconstruct accredited Contract Service History strictly from dated evidence."""
	c_name = contract["name"]
	start_dt = getdate(contract["start_date"])
	c_status = contract["status"]
	ambiguous_reasons: list[str] = []
	suspensions = history[c_name, "Service Suspension"]
	reconnections = history[c_name, "Service Reconnection"]

	events: list[tuple] = []
	unaccredited: list[dict] = []
	pairs = {r.service_suspension: r for r in reconnections if r.service_suspension}
	closed_pairs: set[str] = set()

	for order in suspensions:
		reconnection = pairs.get(order.name)
		if not reconnection or not reconnection.execution_date or not order.executed_date:
			continue
		susp_date = getdate(order.effective_date or order.executed_date)
		exec_date = getdate(order.executed_date)
		reconn_date = getdate(reconnection.execution_date)
		if reconn_date < susp_date or reconn_date < exec_date:
			closed_pairs.add(order.name)
			if order.creation <= reconnection.creation:
				notes = (
					"Reported reconnection date precedes technical suspension date. "
					"Documentary order preserved without imputing an interruption."
				)
				for event, status, source, when in (
					("Suspension", "Suspended", order, getdate(order.executed_date)),
					("Reconnection", "Active", reconnection, reconn_date),
				):
					unaccredited.append(
						{
							"event_type": event,
							"operational_status": status,
							"is_accredited": 0,
							"effective_from": when,
							"effective_to": when,
							"actor": source.owner,
							"recorded_at": source.creation,
							"reference_doctype": f"Service {event}",
							"reference_name": source.name,
							"notes": notes,
						}
					)
			else:
				ambiguous_reasons.append(
					_(
						"Contradictory documentary sequence between Service Suspension {0} and Service Reconnection {1}."
					).format(order.name, reconnection.name)
				)
		elif reconn_date == susp_date and order.creation > reconnection.creation:
			closed_pairs.add(order.name)
			ambiguous_reasons.append(
				_(
					"Contradictory documentary sequence between same-day Service Suspension {0} and Service Reconnection {1}."
				).format(order.name, reconnection.name)
			)

	for s in suspensions:
		if s.name in closed_pairs:
			continue
		if not s.executed_date:
			ambiguous_reasons.append(_("Executed Service Suspension {0} lacks executed_date.").format(s.name))
			continue
		events.append((getdate(s.effective_date or s.executed_date), 0, "Suspension", s))

	for r in reconnections:
		if r.service_suspension in closed_pairs:
			continue
		if not r.execution_date:
			ambiguous_reasons.append(
				_("Executed Service Reconnection {0} lacks execution_date.").format(r.name)
			)
			continue
		events.append((getdate(r.execution_date), 1, "Reconnection", r))

	events.sort(key=lambda item: (item[0], item[1]))

	rows: list[dict] = [
		{
			"sequence_no": 1,
			"event_type": "Activation",
			"operational_status": "Active",
			"is_accredited": 1,
			"effective_from": start_dt,
			"effective_to": None,
			"reference_doctype": "Service Contract",
			"reference_name": c_name,
			"meter_reading": 0,
			"notes": _("Migrated initial service activation."),
		}
	]
	current_status = "Active"

	for ev_date, _order, kind, doc_row in events:
		last_open = rows[-1]
		last_start = getdate(last_open["effective_from"])
		if ev_date < last_start:
			ambiguous_reasons.append(
				_("{0} {1} date ({2}) precedes previous interval start ({3}).").format(
					kind, doc_row.name, ev_date, last_start
				)
			)
			continue

		if kind == "Suspension":
			if current_status != "Active":
				ambiguous_reasons.append(
					_("Suspension {0} occurred while service was already {1}.").format(
						doc_row.name, current_status
					)
				)
				continue
			last_open["effective_to"] = add_days(ev_date, -1) if last_start < ev_date else ev_date
			rows.append(
				{
					"sequence_no": len(rows) + 1,
					"event_type": "Suspension",
					"operational_status": "Suspended",
					"is_accredited": 1,
					"effective_from": ev_date,
					"effective_to": None,
					"reference_doctype": "Service Suspension",
					"reference_name": doc_row.name,
					"recorded_at": doc_row.creation,
					"actor": doc_row.owner,
					"meter_reading": flt(doc_row.final_reading) if is_primary else 0,
					"notes": _("Migrated executed suspension ({0}).").format(doc_row.suspension_type or ""),
				}
			)
			current_status = "Suspended"

		elif kind == "Reconnection":
			if current_status != "Suspended" or last_open["reference_name"] != doc_row.service_suspension:
				ambiguous_reasons.append(
					_("Reconnection {0} occurred without an open executed suspension.").format(doc_row.name)
				)
				continue
			last_open["effective_to"] = add_days(ev_date, -1) if last_start < ev_date else ev_date
			rows.append(
				{
					"sequence_no": len(rows) + 1,
					"event_type": "Reconnection",
					"operational_status": "Active",
					"is_accredited": 1,
					"effective_from": ev_date,
					"effective_to": None,
					"reference_doctype": "Service Reconnection",
					"reference_name": doc_row.name,
					"recorded_at": doc_row.creation,
					"actor": doc_row.owner,
					"meter_reading": flt(doc_row.initial_reading) if is_primary else 0,
					"notes": _("Migrated executed reconnection."),
				}
			)
			current_status = "Active"

	if is_primary:
		if "Cistern Update" in history[c_name, "changes"]:
			ambiguous_reasons.append(
				_("Legacy Cistern Update log exists; verify historical category transition effective date.")
			)
		if "Billing Basis Change" in history[c_name, "changes"]:
			ambiguous_reasons.append(
				_(
					"Legacy Billing Basis Change log exists; verify historical modality transition effective date."
				)
			)

	if c_status == "Suspended" and current_status != "Suspended":
		ambiguous_reasons.append(
			_("Contract status is Suspended without a matching open Executed Service Suspension.")
		)
		current_status = "Suspended"
		rows.append(
			{
				"sequence_no": len(rows) + 1,
				"event_type": "Historical Ambiguity",
				"operational_status": "Unknown",
				"is_accredited": 0,
				"effective_from": getdate(contract["suspended_since"])
				if contract.get("suspended_since")
				else None,
				"effective_to": None,
				"reference_doctype": "Service Contract",
				"reference_name": c_name,
				"notes": _("Legacy Suspended status lacks executed suspension evidence."),
			}
		)

	if c_status == "Closed":
		end_dt = getdate(contract["end_date"]) if contract.get("end_date") else None
		last_start = getdate(rows[-1]["effective_from"]) if rows[-1].get("effective_from") else start_dt
		if not end_dt or end_dt < last_start:
			# A dated closure followed by an order contradicts that part of the
			# timeline only. Keep the orders as evidence, never as billable days.
			conflict_start = end_dt if end_dt and end_dt >= start_dt and not ambiguous_reasons else None
			if conflict_start:
				for row in rows:
					if getdate(row["effective_from"]) >= conflict_start:
						row["is_accredited"] = 0
						row["effective_to"] = row["effective_from"]
					elif not row["effective_to"] or getdate(row["effective_to"]) >= conflict_start:
						row["effective_to"] = add_days(conflict_start, -1)
			ambiguous_reasons.append(
				_("Closed contract {0} is missing a valid End Date >= {1}.").format(c_name, last_start)
			)
			rows.append(
				{
					"sequence_no": len(rows) + 1,
					"event_type": "Historical Ambiguity",
					"operational_status": "Unknown",
					"is_accredited": 0,
					"effective_from": conflict_start,
					"effective_to": last_start if conflict_start else None,
					"reference_doctype": "Service Contract",
					"reference_name": c_name,
					"notes": _("Missing or invalid historical termination date."),
				}
			)
		else:
			if rows[-1].get("effective_from"):
				rows[-1]["effective_to"] = (
					add_days(end_dt, -1) if getdate(rows[-1]["effective_from"]) < end_dt else end_dt
				)
			rows.append(
				{
					"sequence_no": len(rows) + 1,
					"event_type": "Termination",
					"operational_status": "Terminated",
					"is_accredited": 1,
					"effective_from": end_dt,
					"effective_to": None,
					"reference_doctype": "Service Contract",
					"reference_name": c_name,
					"notes": _("Migrated contract termination / cancellation."),
				}
			)
		current_status = "Terminated"
	elif ambiguous_reasons and rows[-1]["event_type"] != "Historical Ambiguity":
		rows.append(
			{
				"sequence_no": len(rows) + 1,
				"event_type": "Historical Ambiguity",
				"operational_status": "Unknown",
				"is_accredited": 0,
				"effective_from": None,
				"effective_to": None,
				"reference_doctype": "Service Contract",
				"reference_name": c_name,
				"notes": " | ".join(ambiguous_reasons),
			}
		)

	if c_status in ("Active", "Suspended") and rows[-1]["event_type"] == "Historical Ambiguity":
		uncertain = rows[-1]
		last = next(row for row in reversed(rows) if row["is_accredited"])
		observed_date = getdate(observed_at)
		# The legacy header and the dated operational evidence agree as of observation.
		if (
			last["operational_status"] == c_status
			and contract["billing_basis"] in ("Flat Rate", "Metered")
			and getdate(last["effective_from"]) <= observed_date
			and (not uncertain["effective_from"] or uncertain["effective_from"] < observed_date)
		):
			uncertain["effective_to"] = add_days(observed_date, -1)
			last["effective_to"] = max(getdate(last["effective_from"]), uncertain["effective_to"])
			rows.append(
				{
					"sequence_no": len(rows) + 1,
					"event_type": "State Verification",
					"operational_status": c_status,
					"is_accredited": 1,
					"effective_from": observed_date,
					"effective_to": None,
					"reference_doctype": "Service Contract",
					"reference_name": c_name,
					"actor": frappe.session.user,
					"recorded_at": observed_at,
				}
			)

	for item in unaccredited:
		item["sequence_no"] = len(rows) + 1
		rows.append(item)

	return current_status, rows, bool(ambiguous_reasons), " | ".join(ambiguous_reasons)


def _fee_periods(revisions, key, start, end):
	"""Intersect a recurring component's dated tariff membership with the contract."""
	open_from = None
	for day, components in sorted(revisions.items()):
		if end and day >= end:
			break
		if key in components:
			if open_from is None:
				open_from = max(day, start)
		elif open_from is not None:
			if open_from < day:
				yield open_from, day
			open_from = None
	if open_from is not None:
		yield open_from, None


def _component_history(rows, start, withdrawal):
	"""Clip the contractual evidence, keeping the source of an interruption in progress."""
	result = []
	for row in rows:
		first, last = row.get("effective_from"), row.get("effective_to")
		if (last and last < start) or (withdrawal and first and first >= withdrawal):
			continue
		entry = dict(row)
		if first:
			entry["effective_from"] = max(start, getdate(first))
		if withdrawal and (not last or last >= withdrawal):
			entry["effective_to"] = add_days(withdrawal, -1)
		result.append(entry)
	if withdrawal:
		result.append({
			"event_type": "Termination", "operational_status": "Terminated",
			"is_accredited": 1, "effective_from": withdrawal, "effective_to": None,
			"reference_doctype": "Service Contract", "reference_name": rows[0]["reference_name"],
		})
	for index, entry in enumerate(result, 1):
		entry["sequence_no"] = index
	return result


def _ensure_service_type(
	service_name: str,
	*,
	policy_effective_from,
	allow_discounts: int,
	is_suspendable: int,
	allows_fines: int,
	requires_connection_charge: int,
	administrative_reasons=(),
	min_overdue_monthly_count: int = 2,
	min_overdue_monthly_amount: float = 0.0,
	grace_period_days: int = 0,
) -> tuple[str, bool]:
	existing = frappe.db.get_value("Service Type", {"service_name": service_name}, "name")
	if existing:
		return existing, False

	doc = frappe.get_doc(
		{
			"doctype": "Service Type",
			"service_name": service_name,
			"is_active": 1,
			"policy_effective_from": policy_effective_from,
			"allowed_billing_modalities": "Both" if is_suspendable else "Flat Rate Only",
			"allow_discounts": cint(allow_discounts),
			"incomplete_period_policy": "Full Charge",
			"incomplete_period_threshold_days": 0,
			"is_suspendable": cint(is_suspendable),
			"allow_suspension_for_arrears": cint(is_suspendable),
			"allowed_reasons": [{"administrative_reason": name} for name in administrative_reasons],
			"min_overdue_monthly_count": cint(min_overdue_monthly_count),
			"min_overdue_monthly_amount": flt(min_overdue_monthly_amount),
			"grace_period_days": cint(grace_period_days),
			"requires_technical_cut": cint(is_suspendable),
			"requires_technical_reconnection": cint(is_suspendable),
			"allows_fines": cint(allows_fines),
			"requires_connection_charge": cint(requires_connection_charge),
		}
	)
	doc.flags._initial_policy_reason = _(
		"Initial service type policy established during contract service migration."
	)
	doc.insert(ignore_permissions=True)
	return doc.name, True


def _ensure_service_category(category_name, members):
	existing = frappe.db.get_value("Service Category", {"service_name": category_name}, "name")
	category = (
		frappe.get_doc("Service Category", existing) if existing else frappe.new_doc("Service Category")
	)
	if not existing:
		category.service_name = category_name
		category.description = _("Migrated service category.")
		category.is_active = 1
	category.set("members", [{"service_type": service, "billing_basis": basis} for service, basis in members])
	category.save(ignore_permissions=True)
	return category.name


def _resolve_cistern_category_name(
	base_category: str, single_base: bool, label: str, used_names: set[str]
) -> str:
	# Preserve a matching identity. Never merge two unrelated legacy categories.
	keys = {fee_key(name) for name in used_names}
	if single_base and fee_key(label) not in keys:
		used_names.add(label)
		return label
	candidate = f"{base_category} - {label}"
	if fee_key(candidate) not in keys:
		used_names.add(candidate)
		return candidate
	suffix = 2
	while fee_key(f"{candidate} ({suffix})") in keys:
		suffix += 1
	final_name = f"{candidate} ({suffix})"
	used_names.add(final_name)
	return final_name


def execute():
	if not pending():
		return
	config = source_settings()
	main_name = (config.get("water_service_label") or "").strip()
	has_data = any(
		frappe.db.has_table(dt) and frappe.db.count(dt)
		for dt in ("Service Contract", "Service Category", "Service Rate")
	)
	if not has_data and not main_name:
		return
	require(main_name, "Historical primary service label is unspecified.")

	ensure_weekdays()

	earliest_date = earliest_historical_date()
	category_allow_discounts = config.get("category_allow_discounts") or {}
	main_allow_discounts = (
		0
		if category_allow_discounts and all(not cint(val) for val in category_allow_discounts.values())
		else 1
	)
	reasons = _legacy_reasons()
	main, _created = _ensure_service_type(
		main_name,
		administrative_reasons=reasons.values(),
		policy_effective_from=earliest_date,
		allow_discounts=main_allow_discounts,
		is_suspendable=1,
		allows_fines=1,
		requires_connection_charge=int(flt(config.get("default_connection_fee")) > 0),
		min_overdue_monthly_count=max(cint(config.get("suspension_months_limit") or 2), 1),
		min_overdue_monthly_amount=max(flt(config.get("min_debt_for_suspension") or 0), 0.0),
		grace_period_days=max(cint(config.get("grace_period") or 0), 0),
	)

	existing_cistern_map = dict(config.get("cistern_map") or {})
	existing_cistern_names = set(existing_cistern_map.values())
	all_categories = set(frappe.get_all("Service Category", pluck="name"))
	legacy_categories = sorted(
		config.get("legacy_base_categories") or (all_categories - existing_cistern_names)
	)
	legacy_category_set = set(legacy_categories)

	fees = fee_rows()
	extras_by_category = defaultdict(set)
	fees_by_key = defaultdict(list)
	for row in fees:
		key = fee_key(row.description)
		if not key:
			continue
		extras_by_category[row.service_category].add(key)
		fees_by_key[key].append(row)

	main_key = fee_key(main_name)
	extra_services = dict(config.get("extra_services") or {})
	extra_ids = {}
	used_titles = {main_name}
	for key in sorted(fees_by_key):
		key_rows = fees_by_key[key]
		if key in extra_services and frappe.db.exists("Service Type", extra_services[key]["service_type"]):
			extra_ids[key] = extra_services[key]["service_type"]
			used_titles.add(extra_services[key]["title"])
			continue
		latest_row = max(key_rows, key=lambda r: (getdate(r.effective_from), r.creation, cint(r.idx)))
		title = " ".join((latest_row.description or "").split())
		if fee_key(title) == main_key or title in used_titles:
			title = f"{title} ({_('Additional')})"
		used_titles.add(title)

		policy_start = min(getdate(r.effective_from) for r in key_rows)
		initial_allow = max(
			cint(r.allow_discounts) for r in key_rows if getdate(r.effective_from) == policy_start
		)
		st, _created = _ensure_service_type(
			title,
			policy_effective_from=policy_start,
			allow_discounts=initial_allow,
			is_suspendable=0,
			allows_fines=0,
			requires_connection_charge=0,
		)
		extra_ids[key] = st
		extra_services[key] = {"title": title, "service_type": st}

	contracts = frappe.db.sql(
		"""
		SELECT name, subscriber, premises, creation, owner, service_category, start_date, end_date,
		       status, docstatus, billing_basis, has_cistern, suspended_since, meter_id, start_reading
		FROM `tabService Contract`
		ORDER BY creation, name
		""",
		as_dict=True,
	)

	fee_keys = defaultdict(set)
	for fee in fees:
		fee_keys[fee.rate].add(fee_key(fee.description))
	revisions = defaultdict(dict)
	rate_bases = defaultdict(set)
	cistern_fee_categories = set()
	for r in frappe.db.sql(
		"""
		SELECT name, effective_from, service_category, billing_basis, cistern_fee, docstatus
		FROM `tabService Rate`
		WHERE name NOT LIKE 'SVT-MIG-%'
		""",
		as_dict=True,
	):
		if r.service_category:
			if cint(r.docstatus) == 1:
				require(r.effective_from, f"Missing historical tariff date on {r.name}.")
				timeline = revisions[r.service_category, r.billing_basis]
				day = getdate(r.effective_from)
				require(timeline.setdefault(day, fee_keys[r.name]) == fee_keys[r.name],
					f"Conflicting recurring components on {r.name}.")
			if r.billing_basis:
				rate_bases[r.service_category].add(r.billing_basis)
			if cint(r.docstatus) == 1 and r.billing_basis == "Flat Rate" and flt(r.cistern_fee) > 0:
				cistern_fee_categories.add(r.service_category)

	contract_bases = defaultdict(set)
	cistern_contract_categories = set()
	observed_at = get_datetime(config["receipt_cutoff"])
	events = _load_contract_events()
	require(
		not frappe.db.count("Contract Service"), "Unexpected contracted services before historical expansion."
	)
	for c in contracts:
		if c.service_category:
			if c.billing_basis:
				contract_bases[c.service_category].add(c.billing_basis)
			if cint(c.has_cistern) == 1 and c.billing_basis == "Flat Rate":
				cistern_contract_categories.add(c.service_category)

	has_cistern_discount_rules = bool(
		frappe.db.has_table("Discount Rule")
		and frappe.db.has_column("Discount Rule", "requires_cistern")
		and frappe.db.exists("Discount Rule", {"requires_cistern": ["in", ["Yes", "No"]]})
	)

	cistern_bases = sorted(
		base
		for base in legacy_categories
		if base in cistern_fee_categories
		or (
			base in cistern_contract_categories
			and (bool(cistern_fee_categories) or has_cistern_discount_rules)
		)
		or base in existing_cistern_map
	)

	def composition(category):
		bases = rate_bases[category] | contract_bases[category]
		main_basis = "Metered" if bases == {"Metered"} else "Flat Rate"
		return [
			(main, main_basis),
			*((extra_ids[key], "Flat Rate") for key in sorted(extras_by_category[category])),
		]

	# An unused equivalent label can be reused. Categories with their own
	# contracts, rates or discounts have independent economic identities.
	label = _cistern_label()
	languages = ("en", "es")
	labels = {label, *(_("With Cistern", lang=language) for language in languages)}
	for base in cistern_bases:
		if base in existing_cistern_map:
			continue
		aliases = {fee_key(f"{base} - {text}") for text in labels}
		if len(cistern_bases) == 1:
			aliases.update(fee_key(text) for text in labels)
		matches = [
			name for name in legacy_categories if name != base and fee_key(name) in aliases
			and name not in contract_bases and name not in rate_bases
			and not frappe.db.exists("Discount Rule", {"service_category": name})
		]
		require(len(matches) <= 1, "Ambiguous historical cistern categories.")
		if matches:
			existing_cistern_map[base] = matches[0]
			legacy_categories.remove(matches[0])

	for category in legacy_categories:
		_ensure_service_category(category, composition(category))

	cistern_map = dict(existing_cistern_map)
	used_category_names = set(all_categories) | set(cistern_map.values())
	for base in cistern_bases:
		if base not in cistern_map:
			cistern_map[base] = _resolve_cistern_category_name(
				base, len(cistern_bases) == 1, label, used_category_names
			)
		_ensure_service_category(cistern_map[base], composition(base))

	update_source_context(
		primary_service_type=main,
		legacy_reasons=reasons,
		legacy_base_categories=legacy_categories,
		cistern_map=cistern_map,
		extra_services=extra_services,
	)

	for c in contracts:
		require(c.start_date and c.service_category, f"Incomplete legacy Service Contract {c.name}.")
		source_category = c.service_category
		if source_category in existing_cistern_names:
			base_category = next(
				(base for base, target in cistern_map.items() if target == source_category),
				source_category,
			)
		else:
			require(
				source_category in legacy_category_set,
				f"Unknown legacy Service Category '{source_category}' on contract {c.name}.",
			)
			base_category = source_category

		category = (
			cistern_map[base_category]
			if cint(c.has_cistern) == 1 and c.billing_basis == "Flat Rate" and base_category in cistern_map
			else base_category
		)

		if cint(c.docstatus) == 0:
			frappe.db.set_value(
				"Service Contract",
				c.name,
				{"status": "Draft", "service_category": category},
				update_modified=False,
			)
			continue

		if cint(c.docstatus) == 2:
			frappe.db.set_value(
				"Service Contract",
				c.name,
				{"status": "Cancelled", "service_category": category},
				update_modified=False,
			)
			continue

		contract_status = "Active" if c.status == "Suspended" else c.status
		frappe.db.set_value(
			"Service Contract",
			c.name,
			{"service_category": category, "status": contract_status},
			update_modified=False,
		)

		plans = [(main, c.start_date, None)]
		for key in sorted(extras_by_category[base_category]):
			for start, withdrawal in _fee_periods(
				revisions[base_category, c.billing_basis], key, c.start_date, c.end_date
			):
				plans.append((extra_ids[key], start, withdrawal))
		for service_type, start, withdrawal in plans:
			is_primary = service_type == main
			status, history, ambiguous, notes = _reconstruct_contract_history(
				c, is_primary, observed_at, events
			)
			if not is_primary:
				history = _component_history(history, start, withdrawal)
				if withdrawal:
					status = "Terminated"
				if not any(row["event_type"] == "Historical Ambiguity" for row in history):
					ambiguous, notes = False, None
			basis = (c.billing_basis or "Flat Rate") if is_primary else "Flat Rate"
			service = frappe.get_doc(
				{
					"doctype": "Contract Service",
					"service_contract": c.name,
					"service_type": service_type,
					"service_category": category,
					"billing_basis": basis,
					"status": status,
					"start_date": start,
					"activation_date": start,
					"end_date": (withdrawal or c.end_date) if status == "Terminated" else None,
					"meter_id": c.meter_id if basis == "Metered" else None,
					"initial_reading": c.start_reading if basis == "Metered" else 0,
					"has_ambiguous_history": int(ambiguous),
					"ambiguity_notes": notes,
				}
			)
			for row in history:
				service.append(
					"plan_history",
					{
						"service_category": category,
						"billing_basis": basis,
						"actor": c.owner,
						"recorded_at": c.creation,
						**row,
					},
				)
			service.flags._contract_assignment = True
			service.flags._migration_mode = True
			service.insert(ignore_permissions=True)
