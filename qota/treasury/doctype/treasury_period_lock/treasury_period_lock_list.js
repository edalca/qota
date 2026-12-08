// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.listview_settings["Treasury Period Lock"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		if (doc.status === "Active") return [__("Active"), "orange", "status,=,Active"];
		if (doc.status === "Released") return [__("Released"), "gray", "status,=,Released"];
	},
};
