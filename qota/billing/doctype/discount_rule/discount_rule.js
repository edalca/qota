// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Discount Rule", {
	onload: function (frm) {
		frm.set_query("service_category", function () {
			const filters = {};
			if (frm.doc.service_type) {
				filters.service_type = frm.doc.service_type;
			}
			return { filters };
		});
	},

	refresh: function (frm) {
		frm.trigger("toggle_fields");
	},

	application_scope: function (frm) {
		if (frm.doc.application_scope === "General") {
			frm.set_value("service_type", "");
			frm.set_value("service_category", "");
		}
		frm.trigger("toggle_fields");
	},

	service_category: function (frm) {
		if (frm.doc.service_category && !frm.doc.service_type) {
			frappe.db.get_value("Service Category", frm.doc.service_category, "service_type").then((r) => {
				if (r.message && r.message.service_type) {
					frm.set_value("service_type", r.message.service_type);
				}
			});
		}
	},

	condition_type: function (frm) {
		if (frm.doc.condition_type !== "Age") {
			frm.set_value("minimum_age", 0);
			frm.set_value("maximum_age", 0);
		}
		frm.trigger("toggle_fields");
	},

	discount_type: function (frm) {
		if (frm.doc.discount_type === "Fixed Amount") {
			frm.set_value("discount_percentage", 0);
		} else {
			frm.set_value("fixed_amount", 0);
		}
		frm.trigger("toggle_fields");
	},

	toggle_fields: function (frm) {
		const is_age = frm.doc.condition_type === "Age";
		frm.set_df_property("minimum_age", "reqd", is_age ? 1 : 0);

		const is_fixed = frm.doc.discount_type === "Fixed Amount";
		frm.set_df_property("fixed_amount", "reqd", is_fixed ? 1 : 0);
		frm.set_df_property("discount_percentage", "reqd", is_fixed ? 0 : 1);
		frm.refresh_fields();
	},
});
