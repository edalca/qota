// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

function update_total(frm) {
	if (!frm.doc.use_breakdown || frm.doc.docstatus) return;
	const total = (frm.doc.items || []).reduce((sum, item) => sum + flt(item.amount), 0);
	return frm.set_value("total_amount", flt(total, frm.doc.currency_precision ?? precision("total_amount", frm.doc)));
}

async function show_prior_documents(frm) {
	const { service_contract: contract, historical_debt_through_date: through_date } = frm.doc;
	frm.set_df_property("justification", "description", "");
	if (!contract || !through_date || frm.doc.docstatus) return;
	const rows = await frappe.xcall(
		"qota.billing.doctype.historical_debt_balance.historical_debt_balance.get_prior_documents",
		{ contract, through_date }
	);
	if (contract !== frm.doc.service_contract || through_date !== frm.doc.historical_debt_through_date) return;
	const links = rows.map((row) => {
		const link = frappe.utils.get_form_link(row.doctype, row.name, true);
		return [__(row.doctype), link, frappe.datetime.str_to_user(row.date), format_currency(row.amount)].join(" · ");
	});
	frm.set_df_property("justification", "description", [
		__("Check the original records and explain why this is additional debt. Only recent visible matches are shown."),
		...links,
	].join("<br>"));
}

frappe.ui.form.on("Historical Debt Balance", {
	setup(frm) {
		frm.set_query("service_contract", () => ({ filters: { docstatus: 1, status: ["not in", ["Cancelled", "Closed"]] } }));
	},
	refresh(frm) {
		if (frm.doc.docstatus === 1 && frm.perm[0]?.cancel) {
			frm.page.clear_secondary_action();
			frm.add_custom_button(__("Cancel Balance"), () => {
				frappe.prompt({ fieldname: "reason", fieldtype: "Small Text", label: __("Cancellation Reason"), reqd: 1 },
					async ({ reason }) => {
						await frm.call("cancel_balance", { reason });
						await frm.reload_doc();
					}, __("Cancel Balance"), __("Cancel Balance"));
			});
		}
		if (!frm.doc.docstatus) return show_prior_documents(frm);
	},
	service_contract: show_prior_documents,
	historical_debt_through_date: show_prior_documents,
	use_breakdown(frm) {
		if (!frm.doc.use_breakdown && frm.doc.items?.length) {
			frappe.confirm(__("Remove all items and keep their total?"), () => {
				frm.clear_table("items");
				frm.refresh_field("items");
			}, () => frm.set_value("use_breakdown", 1));
		} else {
			return update_total(frm);
		}
	},
});

frappe.ui.form.on("Historical Debt Balance Item", {
	amount: update_total,
	items_add: update_total,
	items_remove: update_total,
});
