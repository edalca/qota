// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.provide("qota.service_policy_weekdays");

(() => {
	const weekday_ui = qota.service_policy_weekdays;
	if (weekday_ui.order_options) return;

	const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
	const policy_fields = ["allowed_suspension_weekdays", "allowed_reconnection_weekdays"];
	const order = (day) => {
		const index = weekdays.indexOf(day);
		return index < 0 ? weekdays.length : index;
	};

	weekday_ui.order_options = (control) => {
		control.df.only_select = true;
		control.awesomplete.sort = (a, b) => order(a.value) - order(b.value);
	};

	for (const doctype of ["Service Type", "Service Type Policy Revision"]) {
		frappe.ui.form.on(doctype, {
			setup() {
				for (const field of policy_fields) {
					const df = frappe.meta.get_docfield(doctype, field);
					df.on_make = weekday_ui.order_options;
					// Frappe formats read-only Table MultiSelect fields as raw arrays by default.
					df.formatter = (rows) =>
						(rows || []).map((row) => frappe.utils.escape_html(__(row.weekday))).join(", ");
				}
			},
			refresh(frm) {
				for (const field of policy_fields) {
					const control = frm.fields_dict[field];
					control.df.on_make = weekday_ui.order_options;
					if (control.awesomplete) weekday_ui.order_options(control);
				}
			},
		});
	}
})();
