# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""RPC adapter delegating controlled historical telephone region backfill to Subscriber."""

import frappe

from qota.service_management.doctype.subscriber.subscriber import (
	PHONE_REGION_ASSIGNMENT_NOTICE as NOTICE,
	apply_default_phone_region_backfill,
	preview_default_phone_region_backfill,
)


@frappe.whitelist(methods=["POST"])
def preview_assignment():
	return preview_default_phone_region_backfill()


@frappe.whitelist(methods=["POST"])
def apply_assignment(token, confirmed=False):
	return apply_default_phone_region_backfill(token, confirmed=confirmed)
