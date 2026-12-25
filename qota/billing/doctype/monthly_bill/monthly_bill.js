// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

frappe.ui.form.on("Monthly Bill", {
	onload(frm) {
		const descriptions = frappe.meta.get_docfield("Monthly Bill Item", "description");
		descriptions.formatter = (value, df, options, row) => {
			const parent = row?.parent ? frappe.get_doc(row.parenttype, row.parent) : null;
			const localized = parent?.__onload?.installment_descriptions?.[row?.name];
			return frappe.form.formatters.SmallText(localized ?? value);
		};
		for (const field of ["charge_mode", "billing_basis", "rate_scope"]) {
			frappe.meta.get_docfield("Monthly Bill Item", field).formatter = (value) =>
				frappe.utils.escape_html(value ? __(value) : "");
		}
		frm.set_query("service_contract", function () {
			return {
				query: "qota.service_management.doctype.service_contract.service_contract.service_contract_query",
				filters: { docstatus: 1, status: ["in", ["Active", "Suspended"]] },
			};
		});
		frm.set_query("billing_cycle", function () {
			return { filters: { docstatus: ["!=", 2] } };
		});
	},

	refresh(frm) {
		const status = frm.doc.__onload?.breakdown_status;
		const incomplete = frm.doc.docstatus && status && status !== "Complete";
		const fields = [
			"gross_services_total", "service_discounts_total", "net_services_subtotal",
			"general_eligible_base", "general_pct_discount_amount", "general_fixed_discount_amount",
		];
		frm.toggle_display(fields, !incomplete);
		const grid = frm.fields_dict.items.grid;
		for (const field of ["gross_amount", "service_discount_amount"]) {
			grid.update_docfield_property(field, "hidden", incomplete ? 1 : 0);
		}
		frm.set_df_property("grand_total", "description", incomplete
			? (status === "Partial" ? __("Partial historical breakdown. The recorded service total is preserved.")
				: __("Historical breakdown unavailable. The recorded service total is preserved."))
			: "");
		if (incomplete) {
			frm.set_intro(status === "Partial"
				? __("Partial historical breakdown. The recorded service total is preserved.")
				: __("Historical breakdown unavailable. The recorded service total is preserved."), "orange");
		}
		const currency = frm.doc.__onload?.billing_currency;
		if (currency) {
			frm.doc.__billing_currency = currency;
			for (const field of [...fields, "grand_total", "installment_total", "consolidated_total"]) {
				frm.set_df_property(field, "options", "__billing_currency");
			}
			for (const field of ["amount", "gross_amount", "service_discount_amount"]) {
				grid.update_docfield_property(field, "options", "__billing_currency");
			}
		}
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
		if (frm.doc.docstatus === 0 && frm.doc.service_contract) {
			frm.add_custom_button(
				__("Calculate Breakdown"),
				() => {
					frm.save();
				},
				__("Actions"),
			);
		}
		if (frm.doc.docstatus === 1 && frappe.model.can_create("Billing Regularization")) {
			frappe.call({
				method: "qota.billing.doctype.billing_regularization.billing_regularization.contextual_actions",
				args: { doctype: frm.doctype, name: frm.doc.name },
			}).then(({ message }) => {
				for (const mode of message || []) {
					frm.add_custom_button(__(mode), () => frappe.new_doc("Billing Regularization", {
						mode, monthly_bill: frm.doc.name, service_contract: frm.doc.service_contract,
					}), __("Actions"));
				}
			});
		}
	},

	billing_cycle(frm) {
		if (!frm.doc.billing_cycle) return;
		frappe.db
			.get_value("Billing Cycle", frm.doc.billing_cycle, [
				"start_date",
				"end_date",
				"fiscal_year",
				"fiscal_month",
			])
			.then((r) => {
				if (r.message) {
					frm.set_value("fiscal_year", r.message.fiscal_year);
					frm.set_value("fiscal_month", r.message.fiscal_month);
					frm.set_value("start_date", r.message.start_date);
					frm.set_value("end_date", r.message.end_date);
				}
			});
	},

	fiscal_month(frm) {
		if (!frm.doc.billing_cycle) set_service_period(frm);
	},

	fiscal_year(frm) {
		if (!frm.doc.billing_cycle) set_service_period(frm);
	},

	premises(frm) {
		if (window.qota && qota.utils && qota.utils.set_premises_description) {
			qota.utils.set_premises_description(frm);
		}
	},
});

async function set_service_period(frm) {
	const { fiscal_year, fiscal_month } = frm.doc;
	if (!fiscal_year || !fiscal_month) return;
	const { message } = await frappe.call({
		method: "qota.billing.doctype.billing_cycle.billing_cycle.get_period_defaults",
		args: { fiscal_year, fiscal_month },
		type: "GET",
	});
	if (message && frm.doc.fiscal_year === fiscal_year && frm.doc.fiscal_month === fiscal_month) {
		await frm.set_value({ start_date: message.start_date, end_date: message.end_date });
	}
}
