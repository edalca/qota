"""Preserve legacy reports and verify historical migration before retiring metadata."""

import json

import frappe
from frappe.model.document import Document
from frappe.utils import getdate

from qota.billing.doctype.billing_settings.billing_settings import get_currency_quantum
from qota.common.money import to_decimal
from qota.patches.v16_11_0_legacy_history import (
	AUDIT_FIELDS,
	clear_legacy_migration_state,
	get_source_context,
	pending,
	require,
)
from qota.service_management.doctype.contract_service.contract_service import (
	ServiceHistoryIssueError,
	active_service_days,
)

_MODULE_RENAMES = {
	"Governance": "Service Management",
	"Expenditures": "Treasury",
}

_RELOCATED_METADATA = (
	("Print Format", "Payment Receipt", "collections", "print_format", "payment_receipt", "Collections"),
	(
		"Print Format",
		"Debt Refinancing Agreement",
		"collections",
		"print_format",
		"debt_refinancing_agreement",
		"Collections",
	),
	(
		"Report",
		"Delinquent Subscribers",
		"service_management",
		"report",
		"delinquent_subscribers",
		"Service Management",
	),
	("Number Card", "Advance Payments", "collections", "number_card", "advance_payments", "Collections"),
	(
		"Number Card",
		"Active Contracts",
		"service_management",
		"number_card",
		"active_contracts",
		"Service Management",
	),
	(
		"Number Card",
		"Executed Service Suspensions",
		"service_management",
		"number_card",
		"executed_service_suspensions",
		"Service Management",
	),
	(
		"Number Card",
		"Service Suspension Scheduler",
		"service_management",
		"number_card",
		"service_suspension_scheduler",
		"Service Management",
	),
)


def _incident_service(report, primary_service):
	"""Corroborate the reported contract with the primary subscription in force."""
	if not primary_service or report.docstatus != 0 or not report.creation:
		return None
	try:
		contracts = json.loads(report.contracts_json or "[]")
	except TypeError, ValueError:
		return None
	if not isinstance(contracts, list) or len(contracts) != 1 or not isinstance(contracts[0], str):
		return None
	subscriptions = frappe.get_all(
		"Contract Service",
		filters={"service_contract": contracts[0], "service_type": primary_service},
		pluck="name",
	)
	if len(subscriptions) != 1:
		return None
	service = frappe.get_doc("Contract Service", subscriptions[0])
	on_date = getdate(report.creation)
	try:
		return service if active_service_days(service, on_date, on_date) else None
	except ServiceHistoryIssueError:
		return None


def _migrate_water_issue_reports():
	source_type = "Water Issue Report"
	if not frappe.db.has_table(source_type) or not frappe.db.count(source_type):
		return
	archive_type = "Archived Water Issue Report"
	incident_type = "Service Incident Report"
	reference_fields = ("conversation_session", "conversation_turn", "process_execution", "bot_flow")
	primary_service = get_source_context().get("primary_service_type")
	rows = frappe.db.sql(
		"""SELECT name, creation, modified, owner, modified_by, docstatus, status,
			location, description, contracts_json, seen_by, seen_at,
			conversation_session, conversation_turn, process_execution, bot_flow
		FROM `tabWater Issue Report` ORDER BY name""",
		as_dict=True,
	)
	for row in rows:
		require(
			not frappe.db.exists(archive_type, row.name), f"Archived report identity collision: {row.name}"
		)
		audit = {field: row[field] for field in AUDIT_FIELDS}
		content = dict(
			status=row.status,
			reported_at=row.creation,
			description=row.description,
			seen_by=row.seen_by,
			seen_at=row.seen_at,
		)
		incident = None
		supports_acknowledgment = (row.status == "Pending" and not (row.seen_by or row.seen_at)) or (
			row.status == "Seen" and row.seen_at and row.seen_by and frappe.db.exists("User", row.seen_by)
		)
		valid_description = (
			isinstance(row.description, str)
			and 5 <= len(row.description.strip()) <= 4000
			and all(ord(char) >= 32 or char in "\n\r\t" for char in row.description)
		)
		if (
			supports_acknowledgment
			and valid_description
			and (service := _incident_service(row, primary_service))
		):
			require(
				not frappe.db.exists(incident_type, row.name),
				f"Service incident identity collision: {row.name}",
			)
			incident = frappe.get_doc(
				dict(
					doctype=incident_type,
					name=row.name,
					service_contract=service.service_contract,
					contract_service=service.name,
					**content,
					**audit,
				)
			)
			# Preserve the original acknowledgment without invoking the live creation or notification flow.
			Document.db_insert(incident)
		archive = frappe.get_doc(
			dict(
				doctype=archive_type,
				name=row.name,
				location=row.location,
				reported_contracts=row.contracts_json,
				source_references=json.dumps(
					{field: row[field] for field in reference_fields}, ensure_ascii=False
				),
				service_incident_report=incident.name if incident else None,
				**content,
				**audit,
			)
		)
		Document.db_insert(archive)

		# Rebind native audit records and attachments without saving or moving the underlying files.
		for doctype, type_field, name_field in (
			("File", "attached_to_doctype", "attached_to_name"),
			("Version", "ref_doctype", "docname"),
			("Comment", "reference_doctype", "reference_name"),
		):
			frappe.db.set_value(
				doctype,
				{type_field: source_type, name_field: row.name},
				type_field,
				archive_type,
				update_modified=False,
			)


def _propagate_block_modules():
	"""Ensure users blocked from legacy modules are also blocked from their replacements."""
	if not frappe.db.has_table("Block Module"):
		return
	for old_mod, new_mod in _MODULE_RENAMES.items():
		rows = frappe.db.sql(
			"""
			SELECT parent, parenttype, parentfield
			FROM `tabBlock Module`
			WHERE module = %s
			ORDER BY name
			""",
			(old_mod,),
			as_dict=True,
		)
		for row in rows:
			exists = frappe.db.exists(
				"Block Module",
				{
					"parent": row.parent,
					"parenttype": row.parenttype,
					"parentfield": row.parentfield,
					"module": new_mod,
				},
			)
			if not exists:
				doc = frappe.new_doc("Block Module")
				doc.update(
					{
						"parent": row.parent,
						"parenttype": row.parenttype,
						"parentfield": row.parentfield,
						"module": new_mod,
					}
				)
				doc.db_insert()


def _reload_relocated_metadata():
	from qota.setup import sync_legacy_expense_print_format, sync_legacy_service_outputs

	sync_legacy_expense_print_format()
	sync_legacy_service_outputs()

	for doctype, docname, module_pkg, folder, fname, target_module in _RELOCATED_METADATA:
		current_module = frappe.db.get_value(doctype, docname, "module")
		if current_module and current_module != target_module:
			frappe.reload_doc(module_pkg, folder, fname, force=True, reset_permissions=False)


def execute():
	if not pending():
		return

	_migrate_water_issue_reports()
	_propagate_block_modules()
	_reload_relocated_metadata()

	category_issues = frappe.db.sql(
		"""
		SELECT contract.name FROM `tabService Contract` contract
		LEFT JOIN `tabService Category` category ON category.name = contract.service_category
		WHERE category.name IS NULL
		UNION ALL
		SELECT service.name FROM `tabContract Service` service
		JOIN `tabService Contract` contract ON contract.name = service.service_contract
		WHERE service.service_category != contract.service_category
		UNION ALL
		SELECT member.parent FROM `tabService Category Member` member
		GROUP BY member.parent, member.service_type HAVING COUNT(*) > 1
		UNION ALL
		SELECT rate.name FROM `tabService Rate` rate
		LEFT JOIN `tabService Category Member` member
		  ON member.parent = rate.service_category AND member.service_type = rate.service_type
		WHERE rate.docstatus = 1 AND rate.rate_scope = 'Standard' AND member.name IS NULL
		"""
	)
	require(not category_issues, "Migrated category, composition, or standard pricing does not reconcile.")

	# One operational continuation per open service and one economic source per order.
	if frappe.db.has_table("Service Suspension"):
		require(not frappe.db.sql(
			"""SELECT h.parent FROM `tabContract Service History` h
			   JOIN `tabContract Service` s ON s.name = h.parent
			   LEFT JOIN `tabService Status Cycle` c ON c.contract_service = s.name
			     AND c.service_contract = s.service_contract AND c.source_legacy_suspension = h.reference_name
			     AND c.docstatus = 1
			   WHERE h.reference_doctype = 'Service Suspension' AND h.is_accredited = 1
			     AND h.effective_to IS NULL
			   GROUP BY h.parent, s.status HAVING s.status != 'Suspended' OR COUNT(c.name) != 1"""
		), "Unreconciled historical suspension coverage.")
		require(not frappe.db.sql(
			"""SELECT source_legacy_suspension FROM `tabService Status Cycle`
			   WHERE source_legacy_suspension IS NOT NULL
			   GROUP BY source_legacy_suspension
			   HAVING COUNT(NULLIF(source_legacy_reconnection, '')) > 1
			      OR COUNT(NULLIF(reconnection_dle, '')) > 1"""
		), "Duplicate historical reconnection attribution.")

	debt_types = {
		"Monthly Bill",
		"Connection Bill",
		"Service Charge",
		"Service Status Cycle",
		"Debt Refinancing",
	}
	references = frappe.db.sql(
		"""
		SELECT reference_doctype, reference_name, service_contract,
		       docstatus, amount, outstanding_amount, paid_amount, advance_applied_amount,
		       refinanced_amount, waived_amount, adjustment_credit_amount
		FROM `tabDebt Ledger Entry`
		WHERE docstatus <> 2
		""",
		as_dict=True,
	)
	origins = {
		doctype: {
			row.name: row for row in frappe.get_all(doctype, fields=["name", "docstatus", "service_contract"])
		}
		for doctype in debt_types
	}
	quantum, _ = get_currency_quantum()
	origin_keys = set()
	for row in references:
		if row.reference_doctype != "Debt Refinancing":
			key = (row.reference_doctype, row.reference_name)
			require(
				key not in origin_keys, "More than one active obligation references the same source document."
			)
			origin_keys.add(key)
		source = origins.get(row.reference_doctype, {}).get(row.reference_name)
		require(
			source and source.docstatus == 1 and source.service_contract == row.service_contract,
			"Active obligation lacks a compatible submitted source document.",
		)
		require(
			to_decimal(row.amount, quantum)
			== sum(
				to_decimal(value, quantum)
				for value in (
					row.outstanding_amount,
					row.paid_amount,
					row.advance_applied_amount,
					row.refinanced_amount,
					row.waived_amount,
					row.adjustment_credit_amount,
				)
			),
			"Active obligation settlement components do not reconcile.",
		)

	duplicate_balances = frappe.db.sql(
		"""
		SELECT 1 FROM `tabAdvance Ledger Entry` a
		JOIN `tabPayment Receipt Item` i ON i.name = a.origin_item
		WHERE a.entry_kind = 'Credit' AND i.balance > 0
		LIMIT 1
		"""
	)
	require(not duplicate_balances, "A migrated advance still appears in the legacy available balance.")

	orphaned_exclusions = frappe.db.sql(
		"""
		SELECT 1 FROM `tabBilling Regularization Item` i
		LEFT JOIN `tabBilling Regularization` p ON p.name = i.parent
		WHERE i.result = 'Processed' AND (p.name IS NULL OR p.docstatus <> 1)
		LIMIT 1
		"""
	)
	require(not orphaned_exclusions, "An executed billing regularization item lacks a submitted parent.")

	if frappe.db.has_table("Meter Reading"):
		unlinked_readings = frappe.db.sql(
			"""
			SELECT r.name
			FROM `tabMeter Reading` r
			JOIN `tabService Contract` c ON c.name = r.service_contract
			WHERE r.docstatus = 1
			  AND c.docstatus = 1
			  AND COALESCE(r.contract_service, '') = ''
			LIMIT 1
			"""
		)
		require(not unlinked_readings, "Submitted historical Meter Reading lacks a linked Contract Service.")

	if frappe.db.has_table("Expense Voucher"):
		require(
			frappe.db.count("Expense Voucher")
			== frappe.db.count("Expense Receipt", {"is_historical_migrated": 1}),
			"Historical Expense Voucher count does not reconcile with migrated Expense Receipts.",
		)
		voucher_paid_sum = to_decimal(
			frappe.db.sql("SELECT COALESCE(SUM(amount), 0) FROM `tabExpense Voucher` WHERE docstatus = 1")[0][
				0
			],
			quantum,
		)
		receipt_paid_sum = to_decimal(
			frappe.db.sql(
				"""
				SELECT COALESCE(SUM(amount), 0)
				FROM `tabExpense Receipt`
				WHERE is_historical_migrated = 1 AND docstatus = 1
				"""
			)[0][0],
			quantum,
		)
		require(
			voucher_paid_sum == receipt_paid_sum,
			"Submitted Expense Voucher total does not reconcile with migrated Expense Receipts.",
		)

	if frappe.db.has_table("Treasury Ledger Entry"):
		require(
			not frappe.db.count("Treasury Ledger Entry"),
			"Historical migration must not generate retroactive Treasury Ledger Entry records.",
		)

	require(
		not frappe.db.sql("""
		SELECT 1 FROM `tabPayment Receipt`
		WHERE docstatus IN (1, 2) AND (
			COALESCE(is_historical_migrated, 0) != 1 OR legacy_origin_evidence IS NULL
			OR legacy_accreditation_verified = 1 OR COALESCE(bank_deposit, '') != ''
			OR COALESCE(pos_terminal, '') != ''
			OR total_to_pay != cash_portion_total + non_cash_portion_total
			OR (docstatus = 1 AND total_to_pay != total_settled + new_advance_total)
		) LIMIT 1
	"""),
		"Historical receipt tender or evidence does not reconcile.",
	)
	require(
		not frappe.db.sql("""
		SELECT 1 FROM `tabAdvance Ledger Entry` a
		LEFT JOIN `tabPayment Receipt` r ON r.name = a.origin_payment_receipt
		WHERE a.entry_kind = 'Credit' AND (r.name IS NULL OR r.docstatus != 1
			OR r.service_contract != a.service_contract OR a.remaining_amount < 0
			OR a.remaining_amount > a.amount OR (r.mode_of_payment = 'Card' AND a.cash_refund_prohibited != 1))
		LIMIT 1
	"""),
		"Historical advance provenance does not reconcile.",
	)
	clear_legacy_migration_state()
