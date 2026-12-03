// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.listview_settings["Expense Voucher"] = {
	onload(listview) {
		listview.can_create = false;
		listview.page.clear_primary_action();
	},
	refresh(listview) {
		listview.page.clear_primary_action();
	},
};
