app_name = "qota"
app_title = "Qota"
app_publisher = "Edwin Carrillo"
app_description = "Service administration and billing system"
app_icon = "fa fa-th"
app_color = "#00a8b5"
app_email = "edwinalonso162@hotmail.com"
app_license = "mit"
app_logo_url = "/assets/qota/logo.svg"

# Apps
# ------------------

required_apps = []

# Each item in the list will be shown as an app in the apps page
add_to_apps_screen = [
	{
		"name": app_name,
		"logo": app_logo_url,
		"title": "Qota",
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/qota/css/qota.css"
app_include_js = ["qota.bundle.js", "/assets/qota/js/dock_labels.js", "/assets/qota/js/phone_capture.js"]

# include js, css files in header of web template
# web_include_css = "/assets/qota/css/qota.css"
# web_include_js = "/assets/qota/js/qota.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "qota/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	"Service Type": "public/js/service_policy_weekdays.js",
	"Service Type Policy Revision": "public/js/service_policy_weekdays.js",
}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
app_include_icons = [
    "/assets/qota/icons/icons.svg"
]

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

website_context = {
    "favicon": "/assets/qota/favicon.svg",
    "splash_image": "/assets/qota/logo.svg",
}

# automatically load and sync documents of this doctype from downstream apps
# importable_doctypes = [doctype_1]

# Jinja
# ----------

# add methods and filters to jinja environment
jinja = {
	"methods": [
		"qota.billing.doctype.monthly_bill.monthly_bill.get_annual_payment_print_projection",
		"qota.collections.doctype.debt_ledger_entry.debt_ledger_entry.get_delinquency_statement",
		"qota.collections.doctype.payment_receipt.payment_receipt.get_coupon_book_advances",
	],
}

# Installation
# ------------

before_install = "qota.setup.before_install"
after_install = "qota.setup.after_install"
after_migrate = "qota.install.after_migrate"

# Uninstallation
# ------------

# before_uninstall = "qota.uninstall.before_uninstall"
# after_uninstall = "qota.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "qota.utils.before_app_install"
# after_app_install = "qota.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "qota.utils.before_app_uninstall"
# after_app_uninstall = "qota.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "qota.notifications.get_notification_config"

# Permissions
# -----------
# Native DocPerm, permlevel, User Permission, and Workflow govern authorization.
permission_query_conditions = {
	"Treasury Transfer": "qota.treasury.doctype.treasury_transfer.treasury_transfer.get_permission_query_conditions",
	"Treasury Reconciliation Item": "qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item.get_permission_query_conditions",
	"Treasury Reconciliation Operation": "qota.treasury.doctype.treasury_reconciliation_operation.treasury_reconciliation_operation.get_permission_query_conditions",
	"Treasury Account Reconciliation": "qota.treasury.doctype.treasury_account_reconciliation.treasury_account_reconciliation.get_permission_query_conditions",
}
has_permission = {
	"Treasury Transfer": "qota.treasury.doctype.treasury_transfer.treasury_transfer.has_permission",
	"Treasury Reconciliation Item": "qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item.has_permission",
	"Treasury Reconciliation Operation": "qota.treasury.doctype.treasury_reconciliation_operation.treasury_reconciliation_operation.has_permission",
	"Treasury Account Reconciliation": "qota.treasury.doctype.treasury_account_reconciliation.treasury_account_reconciliation.has_permission",
}

# Document Events
# ---------------
# Hook on document methods and events

protected_evidence_checks = ["qota.treasury.doctype.expense_receipt.expense_receipt.protect_rejection_evidence"]

extend_doctype_class = {
	"Workflow": ["qota.treasury.doctype.expense_receipt.expense_receipt.ExpenseWorkflowDefaults"],
	"File": ["qota.billing.doctype.historical_debt_balance.historical_debt_balance.HistoricalEvidenceFile"],
	"Billing Settings": ["qota.treasury.doctype.treasury_settings.treasury_settings.InstitutionalCurrencySettings"],
	"System Settings": ["qota.treasury.doctype.treasury_settings.treasury_settings.InstitutionalCurrencySettings"],
}

doc_events = {
	"Comment": {"on_trash": "qota.treasury.doctype.expense_receipt.expense_receipt.protect_rejection_history"},
	"Custom Field": {"on_trash": "qota.treasury.doctype.expense_receipt.expense_receipt.on_custom_field_trash"},
	"Workflow Action": {"on_trash": "qota.treasury.doctype.expense_receipt.expense_receipt.protect_rejection_history"},
	"Version": {"on_trash": "qota.treasury.doctype.expense_receipt.expense_receipt.protect_rejection_history"},
	"Billing Settings": {
		"validate": [
			"qota.billing.doctype.billing_settings.billing_settings.validate_currency_coherence_on_save",
			"qota.treasury.doctype.treasury_settings.treasury_settings.validate_currency_configuration_change",
		],
	},
	"System Settings": {
		"validate": [
			"qota.billing.doctype.billing_settings.billing_settings.validate_currency_coherence_on_save",
			"qota.treasury.doctype.treasury_settings.treasury_settings.validate_currency_configuration_change",
		],
	},
	"Service Contract": {
		"on_submit": "qota.service_management.doctype.contract_service.contract_service.on_service_contract_submit",
		"before_cancel": "qota.service_management.doctype.contract_service.contract_service.on_service_contract_before_cancel",
		"evaluate_closure_gates": [
			"qota.service_management.doctype.contract_service.contract_service.evaluate_closure_gate_services",
			"qota.billing.doctype.billing_cycle.billing_cycle.evaluate_closure_gate_accrued_periods",
			"qota.service_management.doctype.service_status_cycle.service_status_cycle.evaluate_closure_gate_operational_orders",
			"qota.collections.doctype.debt_ledger_entry.debt_ledger_entry.evaluate_closure_gate_obligations",
			"qota.collections.doctype.advance_ledger_entry.advance_ledger_entry.evaluate_closure_gate_advances",
			"qota.collections.doctype.debt_refinancing.debt_refinancing.evaluate_closure_gate_refinancings",
			"qota.collections.doctype.payment_receipt.payment_receipt.evaluate_closure_gate_receipt_advances",
		],
	},
	"Contract Service": {
		"validate_service_reconnection": "qota.billing.doctype.billing_cycle.billing_cycle.validate_service_reconnection",
		"validate_service_termination": [
			"qota.service_management.doctype.service_status_cycle.service_status_cycle.on_contract_service_termination_validation",
			"qota.collections.doctype.debt_ledger_entry.debt_ledger_entry.on_contract_service_termination_validation",
			"qota.collections.doctype.debt_refinancing.debt_refinancing.on_contract_service_termination_validation",
			"qota.billing.doctype.meter_reading.meter_reading.on_contract_service_termination_validation",
		],
		"on_service_terminating": [
			"qota.service_management.doctype.service_status_cycle.service_status_cycle.on_contract_service_terminating",
		],
	},
	"Service Rate": {
		"on_submit": "qota.billing.doctype.billing_regularization.billing_regularization.on_service_rate_submit",
	},
	"Monthly Bill": {
		"before_submit": "qota.collections.doctype.debt_refinancing.debt_refinancing.issue_bill_installments",
		"validate": "qota.billing.doctype.billing_cycle.billing_cycle.validate_issuance_sequence",
		"validate_regularization_dependencies": [
			"qota.service_management.doctype.service_status_cycle.service_status_cycle.on_regularization_dependency_validation",
			"qota.collections.doctype.debt_refinancing.debt_refinancing.on_regularization_dependency_validation",
			"qota.collections.doctype.payment_receipt.payment_receipt.on_regularization_dependency_validation",
		],
		"before_cancel": "qota.billing.doctype.billing_regularization.billing_regularization.validate_bill_cancellation",
	},
	"Billing Regularization": {
		"validate_regularization_dependencies": [
			"qota.service_management.doctype.service_status_cycle.service_status_cycle.on_regularization_dependency_validation",
			"qota.collections.doctype.debt_refinancing.debt_refinancing.on_regularization_dependency_validation",
			"qota.collections.doctype.payment_receipt.payment_receipt.on_regularization_dependency_validation",
		],
	},
	"POS Terminal": {
		"validate_identity_change": "qota.collections.doctype.payment_receipt.payment_receipt.on_pos_terminal_identity_change",
		"validate_trash": "qota.collections.doctype.payment_receipt.payment_receipt.on_pos_terminal_trash",
	},
	"Payment Receipt": {
		"validate_settlement_reversal": "qota.billing.doctype.billing_regularization.billing_regularization.on_settlement_reversal",
	},
	"Debt Ledger Entry": {
		"validate_debt_void": "qota.collections.doctype.payment_receipt.payment_receipt.validate_debt_void",
		"before_automatic_advance_settlement": [
			"qota.billing.doctype.service_charge.service_charge.on_automatic_monthly_advance_settlement",
		],
		"on_debt_effect": [
			"qota.billing.doctype.monthly_bill.monthly_bill.on_debt_effect",
			"qota.billing.doctype.connection_bill.connection_bill.on_debt_effect",
			"qota.billing.doctype.service_charge.service_charge.on_debt_effect",
			"qota.billing.doctype.service_fine.service_fine.on_debt_effect",
			"qota.service_management.doctype.service_reconnection.service_reconnection.on_debt_effect",
			"qota.service_management.doctype.service_status_cycle.service_status_cycle.on_reconnection_debt_effect",
			"qota.service_management.doctype.service_status_cycle.service_status_cycle.on_debt_ledger_entry_changed",
			"qota.collections.doctype.debt_refinancing.debt_refinancing.sync_refinancing_on_dle_update",
		],
	},
	"Treasury Account": {
		"validate_disable": [
			"qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item.on_container_disable_validation",
			"qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry.on_container_disable_validation",
		],
	},
	"Bank Account": {
		"validate_disable": [
			"qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item.on_container_disable_validation",
			"qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry.on_container_disable_validation",
			"qota.collections.doctype.bank_deposit.bank_deposit.on_bank_account_disable_validation",
		],
		"on_trash": [
			"qota.treasury.doctype.treasury_opening_balance.treasury_opening_balance.on_bank_account_trash",
			"qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry.on_bank_account_trash",
			"qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item.on_bank_account_trash",
			"qota.treasury.doctype.income_receipt.income_receipt.on_bank_account_trash",
			"qota.treasury.doctype.expense_receipt.expense_receipt.on_bank_account_trash",
			"qota.treasury.doctype.treasury_transfer.treasury_transfer.on_bank_account_trash",
			"qota.treasury.doctype.treasury_reconciliation_operation.treasury_reconciliation_operation.on_bank_account_trash",
			"qota.treasury.doctype.treasury_account_reconciliation.treasury_account_reconciliation.on_bank_account_trash",
			"qota.collections.doctype.advance_operation.advance_operation.on_bank_account_trash",
			"qota.collections.doctype.pos_terminal.pos_terminal.on_bank_account_trash",
			"qota.collections.doctype.bank_deposit.bank_deposit.on_bank_account_trash",
			"qota.collections.doctype.bank_deposit_refund.bank_deposit_refund.on_bank_account_trash",
		],
	},
	"Collection User": {
		"validate_disable": [
			"qota.treasury.doctype.cash_session.cash_session.on_collection_user_disable_validation",
		],
		"on_trash": [
			"qota.collections.doctype.collection_point.collection_point.on_collection_user_trash",
			"qota.treasury.doctype.cash_session.cash_session.on_collection_user_trash",
			"qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item.on_collection_user_trash",
		],
	},
	"Collection Point": {
		"validate_point_state": [
			"qota.treasury.doctype.cash_session.cash_session.on_collection_point_state_validation",
		],
		"on_trash": [
			"qota.treasury.doctype.treasury_opening_balance.treasury_opening_balance.on_collection_point_trash",
			"qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry.on_collection_point_trash",
			"qota.treasury.doctype.cash_session.cash_session.on_collection_point_trash",
			"qota.treasury.doctype.cash_session_exceptional_closure.cash_session_exceptional_closure.on_collection_point_trash",
			"qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item.on_collection_point_trash",
		],
	},
	"Cash Session": {
		"validate_session_closure": [
			"qota.treasury.doctype.treasury_transfer.treasury_transfer.on_cash_session_closure_validation",
		],
	},
	"Bank Deposit": {
		"validate_bank_reference": [
			"qota.treasury.doctype.income_receipt.income_receipt.on_bank_deposit_validate_reference",
		],
	},
	"Treasury Settings": {
		"before_deactivation_account_locks": [
			"qota.treasury.doctype.cash_session.cash_session.on_before_treasury_disable_account_locks",
		],
		"validate_treasury_transition": [
			"qota.treasury.doctype.income_receipt.income_receipt.on_treasury_transition_validation",
			"qota.collections.doctype.advance_operation.advance_operation.on_treasury_transition_validation",
			"qota.collections.doctype.payment_receipt.payment_receipt.on_treasury_transition_validation",
			"qota.collections.doctype.bank_deposit_refund.bank_deposit_refund.on_treasury_transition_validation",
			"qota.collections.doctype.bank_deposit.bank_deposit.on_treasury_transition_validation",
			"qota.treasury.doctype.cash_session.cash_session.on_treasury_transition_validation",
			"qota.treasury.doctype.treasury_reconciliation_item.treasury_reconciliation_item.on_treasury_transition_validation",
			"qota.treasury.doctype.treasury_reconciliation_operation.treasury_reconciliation_operation.on_treasury_transition_validation",
			"qota.treasury.doctype.treasury_account_reconciliation.treasury_account_reconciliation.on_treasury_transition_validation",
			"qota.treasury.doctype.fund_advance.fund_advance.on_treasury_transition_validation",
			"qota.treasury.doctype.expense_receipt.expense_receipt.on_treasury_transition_validation",
			"qota.treasury.doctype.fund_settlement.fund_settlement.on_treasury_transition_validation",
			"qota.treasury.doctype.treasury_transfer.treasury_transfer.on_treasury_transition_validation",
			"qota.treasury.doctype.treasury_ledger_entry.treasury_ledger_entry.on_treasury_transition_validation",
		],
	},
}

# Scheduled Tasks
# ---------------

scheduler_events = {
	"daily": [
		"qota.collections.doctype.debt_refinancing.debt_refinancing.run_scheduled_refinancing_maintenance",
	],
	"weekly": [
		"qota.billing.tasks.run_monthly_billing_cycle",
	],
}

# Testing
# -------

# before_tests = "qota.install.before_tests"

# Extend DocType Class
# ------------------------------
#
# Specify custom mixins to extend the standard doctype controller.
# extend_doctype_class = {
# 	"Task": "qota.custom.task.CustomTaskMixin"
# }

# Overriding Methods
# ------------------------------
#
override_whitelisted_methods = {
	"frappe.client.delete": "qota.desk_routing.delete",
	"frappe.client.set_value": "qota.desk_routing.set_value",
	"frappe.client.insert": "qota.desk_routing.insert",
	"frappe.client.insert_many": "qota.desk_routing.insert_many",
	"frappe.desk.form.save.savedocs": "qota.desk_routing.savedocs",
	"frappe.desk.form.save.cancel": "qota.desk_routing.cancel",
	"frappe.model.workflow.bulk_workflow_approval": "qota.desk_routing.bulk_workflow_approval",
	"frappe.model.workflow.apply_workflow": "qota.desk_routing.apply_workflow",
	"qota.service_management.doctype.service_contract.service_contract.add_contract_service": "qota.service_management.doctype.contract_service.contract_service.add_contract_service",
	"qota.service_management.doctype.service_contract.service_contract.change_contract_category": "qota.service_management.doctype.contract_service.contract_service.change_contract_category",
	"qota.service_management.doctype.service_contract.service_contract.bulk_category_service": "qota.service_management.doctype.contract_service.contract_service.bulk_category_service",
	"qota.service_management.doctype.service_contract.service_contract.terminate_service": "qota.service_management.doctype.contract_service.contract_service.terminate_service",
	"qota.service_management.doctype.service_contract.service_contract.get_contract_services_overview": "qota.service_management.doctype.contract_service.contract_service.get_contract_services_overview",
	"qota.billing.doctype.billing_settings.billing_settings.preview_cycle_start_day_change": "qota.billing.doctype.billing_cycle.billing_cycle.preview_cycle_start_day_change",
	"qota.billing.doctype.billing_settings.billing_settings.change_cycle_start_day": "qota.billing.doctype.billing_cycle.billing_cycle.change_cycle_start_day",
	"qota.treasury.doctype.cash_session.cash_session.close_session_exceptionally": "qota.treasury.doctype.cash_session_exceptional_closure.cash_session_exceptional_closure.close_session_exceptionally",
}
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "qota.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
before_request = ["qota.desk_routing.before_request"]
# after_request = ["qota.utils.after_request"]

# Job Events
# ----------
# before_job = ["qota.utils.before_job"]
# after_job = ["qota.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"qota.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

fixtures = [
    "Custom HTML Block",
]
# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []

# Financial ambiguity must stop migration even with --skip-failing.
never_skip_patches = [
	"qota.patches.v16_10_0_collapse_suspension_reason",
	"qota.patches.v16_11_0_capture_legacy_history",
	"qota.patches.v16_7_0_fix_monthly_bill_status_from_debt_ledger",
	"qota.patches.v16_9_0_backfill_reconnection_service_contract",
	"qota.patches.v16_9_0_backfill_connection_bill_status",
	"qota.patches.v16_9_0_backfill_service_reconnection_status",
	"qota.patches.v16_10_0_release_monthly_advances_applied_to_other_charges",
	"qota.patches.v16_10_0_record_refinanced_debts",
	"qota.patches.v16_11_0_migrate_contracts_to_contract_services",
	"qota.patches.v16_11_0_migrate_rates_cisterns_and_discounts",
	"qota.patches.v16_11_0_migrate_collections_payments_advances_and_refinancings",
	"qota.patches.v16_11_0_migrate_non_recurring_charges_and_service_orders",
	"qota.patches.v16_11_0_migrate_historical_billing",
	"qota.patches.v16_11_0_reapply_released_monthly_advances",
	"qota.patches.v16_11_0_migrate_expense_vouchers",
	"qota.patches.v16_11_0_verify_historical_migration",
]
