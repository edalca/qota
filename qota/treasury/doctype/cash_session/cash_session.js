// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

function open_ordinary_closure_dialog(frm) {
	frappe.call({
		method: "qota.treasury.doctype.cash_session.cash_session.get_cash_session_closing_context",
		type: "GET",
		args: { session_name: frm.doc.name },
		callback(r) {
			if (!r.message || !r.message.can_close_ordinary) {
				return;
			}
			const ctx = r.message;
			const is_by_denom = ctx.closing_count_mode === "By Denomination";
			const fields = [
				{
					fieldname: "expected_closing_cash",
					fieldtype: "Currency",
					label: __("Expected Closing Cash"),
					default: flt(ctx.expected_closing_cash),
					precision: ctx.currency_precision,
					read_only: 1,
				},
			];

			if (is_by_denom) {
				const initial_rows = (ctx.denominations || []).map((d) => ({
					denomination: d.name,
					denomination_type: d.denomination_type,
					denomination_value: flt(d.denomination_value),
					quantity: 0,
					subtotal: 0,
				}));
				fields.push({
					fieldname: "closing_denominations",
					fieldtype: "Table",
					label: __("Closing Denominations"),
					cannot_add_rows: false,
					in_place_edit: true,
					data: initial_rows,
					fields: [
						{
							fieldname: "denomination",
							fieldtype: "Link",
							options: "Currency Denomination",
							label: __("Denomination"),
							in_list_view: 1,
							reqd: 1,
						},
						{
							fieldname: "denomination_type",
							fieldtype: "Select",
							options: "Bill\nCoin",
							label: __("Type"),
							in_list_view: 1,
							read_only: 1,
						},
						{
							fieldname: "denomination_value",
							fieldtype: "Currency",
							label: __("Value"),
							in_list_view: 1,
							read_only: 1,
						},
						{
							fieldname: "quantity",
							fieldtype: "Int",
							label: __("Quantity"),
							in_list_view: 1,
							reqd: 1,
							default: 0,
						},
						{
							fieldname: "subtotal",
							fieldtype: "Currency",
							label: __("Subtotal"),
							in_list_view: 1,
							read_only: 1,
						},
					],
				});
			}

			fields.push(
				{
					fieldname: "counted_closing_cash",
					fieldtype: "Currency",
					label: __("Counted Closing Cash"),
					precision: ctx.currency_precision,
					reqd: is_by_denom ? 0 : 1,
					read_only: is_by_denom ? 1 : 0,
					default: is_by_denom ? 0 : flt(ctx.expected_closing_cash),
				},
				{
					fieldname: "closing_difference_reason",
					fieldtype: "Small Text",
					label: __("Closing Difference Reason"),
				},
				{
					fieldname: "notes",
					fieldtype: "Small Text",
					label: __("Notes"),
					default: frm.doc.notes || "",
				}
			);

			const dialog = new frappe.ui.Dialog({
				title: __("Close Cash Session"),
				fields,
				primary_action_label: __("Close Session"),
				primary_action(values) {
					const rows_payload = is_by_denom
						? (values.closing_denominations || []).map(({ denomination, quantity }) => ({
							denomination,
							quantity,
						}))
						: null;

					frappe.call({
						method: "qota.treasury.doctype.cash_session.cash_session.close_session",
						type: "POST",
						args: {
							session_name: frm.doc.name,
							counted_closing_cash: is_by_denom ? null : values.counted_closing_cash,
							closing_denominations: rows_payload ? JSON.stringify(rows_payload) : null,
							closing_difference_reason: values.closing_difference_reason || null,
							notes: values.notes || null,
						},
						freeze: true,
						callback() {
							dialog.hide();
							frm.reload_doc();
						},
					});
				},
			});

			dialog.show();
		},
	});
}

frappe.ui.form.on("Cash Session", {
	refresh(frm) {
		frm.disable_save();

		if (frm.doc.docstatus === 1 && frm.doc.status === "Open") {
			frappe.call({
				method: "qota.treasury.doctype.cash_session.cash_session.get_cash_session_closing_context",
				type: "GET",
				args: { session_name: frm.doc.name },
				callback(r) {
					if (!r.message) {
						return;
					}
					if (r.message.can_close_ordinary) {
						frm.add_custom_button(__("Close Session"), () => {
							open_ordinary_closure_dialog(frm);
						});
					}
					if (r.message.can_close_exceptional) {
						frm.add_custom_button(__("Exceptional Closure"), () => {
							frappe.new_doc("Cash Session Exceptional Closure", {
								cash_session: frm.doc.name,
							});
						});
					}
				},
			});
		}
	},
});
