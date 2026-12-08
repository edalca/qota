// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.listview_settings["Fund Advance"] = {
	add_fields: ["status", "pending_amount"],
	get_indicator(doc) {
		const colors = { "Pending Settlement": "orange", "Partially Settled": "blue", Settled: "green" };
		const color = colors[doc.status];
		if (color) return [__(doc.status), color, `status,=,${doc.status}`];
	},
};
