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
# jinja = {
# 	"methods": "qota.utils.jinja_methods",
# 	"filters": "qota.utils.jinja_filters"
# }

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

extend_doctype_class = {
	"Billing Settings": ["qota.treasury.doctype.treasury_settings.treasury_settings.InstitutionalCurrencySettings"],
	"System Settings": ["qota.treasury.doctype.treasury_settings.treasury_settings.InstitutionalCurrencySettings"],
}

doc_events = {
	"Billing Settings": {
		"validate": "qota.treasury.doctype.treasury_settings.treasury_settings.validate_currency_configuration_change",
	},
	"System Settings": {
		"validate": "qota.treasury.doctype.treasury_settings.treasury_settings.validate_currency_configuration_change",
	},
	"Service Rate": {
		"on_submit": "qota.billing.doctype.billing_regularization.billing_regularization.on_service_rate_submit",
	},
	"Monthly Bill": {
		"before_cancel": "qota.billing.regularization_workflow.validate_bill_cancellation",
	},
	"Payment Receipt": {
		"on_submit": "qota.collections.doctype.payment_verification.payment_verification.on_payment_receipt_submit",
	},
	"Debt Ledger Entry": {
		"before_automatic_advance_settlement": [
			"qota.billing.doctype.service_charge.service_charge.on_automatic_monthly_advance_settlement",
		],
		"after_insert": [
			"qota.service_management.doctype.service_status_cycle.service_status_cycle.on_debt_ledger_entry_changed",
		],
		"on_update": [
			"qota.service_management.doctype.service_status_cycle.service_status_cycle.on_debt_ledger_entry_changed",
			"qota.collections.doctype.debt_refinancing.debt_refinancing.sync_refinancing_on_dle_update",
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
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "qota.event.get_events"
# }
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
# before_request = ["qota.utils.before_request"]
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
never_skip_patches = ['qota.patches.v16_10_0_collapse_suspension_reason', 'qota.patches.v16_7_0_fix_monthly_bill_status_from_debt_ledger', 'qota.patches.v16_9_0_backfill_reconnection_service_contract', 'qota.patches.v16_9_0_backfill_connection_bill_status', 'qota.patches.v16_9_0_backfill_service_reconnection_status', 'qota.patches.v16_10_0_release_monthly_advances_applied_to_other_charges', 'qota.patches.v16_10_0_record_refinanced_debts']
