// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

function recalculate_opening_session_denominations(frm) {
	const precision = cint(frm.doc.currency_precision ?? 2);
	let total = 0;
	for (const row of frm.doc.opening_denominations || []) {
		const value = flt(row.denomination_value);
		const qty = cint(row.quantity);
		const subtotal = flt(value * qty, precision);
		if (flt(row.subtotal) !== subtotal) {
			frappe.model.set_value(row.doctype, row.name, "subtotal", subtotal);
		}
		total += subtotal;
	}
	if (frm.doc.opening_count_mode === "By Denomination") {
		frm.set_value("counted_opening_cash", flt(total, precision));
	}
	update_opening_difference(frm);
}

function update_opening_difference(frm) {
	const diff = flt(frm.doc.counted_opening_cash) - flt(frm.doc.expected_opening_cash);
	frm.set_value("opening_difference", flt(diff));
}

function open_closure_dialog(frm, is_exceptional) {
	frappe.call({
		method: "qota.treasury.doctype.cash_session.cash_session.get_cash_session_closing_context",
		type: "GET",
		args: { session_name: frm.doc.name },
		callback(r) {
			if (!r.message) {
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
							fieldtype: "Data",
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

			fields.push({
				fieldname: "counted_closing_cash",
				fieldtype: "Currency",
				label: __("Counted Closing Cash"),
				precision: ctx.currency_precision,
				reqd: is_by_denom ? 0 : 1,
				read_only: is_by_denom ? 1 : 0,
				default: is_by_denom ? 0 : flt(ctx.expected_closing_cash),
			});

			if (is_exceptional) {
				fields.push({
					fieldname: "exceptional_closure_reason",
					fieldtype: "Small Text",
					label: __("Exceptional Closure Reason"),
					reqd: 1,
				});
			}

			fields.push(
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
				title: is_exceptional ? __("Exceptional Cash Session Closure") : __("Close Cash Session"),
				fields,
				primary_action_label: is_exceptional ? __("Confirm Exceptional Closure") : __("Close Session"),
				primary_action(values) {
					const rows_payload = is_by_denom
						? (values.closing_denominations || []).map(({ denomination, quantity }) => ({
							denomination,
							quantity,
						}))
						: null;

					const method = is_exceptional
						? "qota.treasury.doctype.cash_session.cash_session.close_session_exceptionally"
						: "qota.treasury.doctype.cash_session.cash_session.close_session";
					const args = {
						session_name: frm.doc.name,
						counted_closing_cash: is_by_denom ? null : values.counted_closing_cash,
						closing_denominations: rows_payload ? JSON.stringify(rows_payload) : null,
						closing_difference_reason: values.closing_difference_reason || null,
						notes: values.notes || null,
					};
					if (is_exceptional) {
						args.exceptional_closure_reason = values.exceptional_closure_reason;
					}

					frappe.call({
						method,
						type: "POST",
						args,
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
	setup(frm) {
		frm.set_query("collection_point", () => ({
			filters: { enabled: 1 },
		}));
		frm.set_query("denomination", "opening_denominations", () => ({
			filters: { is_active: 1 },
		}));
	},

	refresh(frm) {
		const is_draft = frm.doc.docstatus === 0;
		const is_by_denom = frm.doc.opening_count_mode === "By Denomination";
		frm.set_df_property("counted_opening_cash", "read_only", !is_draft || is_by_denom ? 1 : 0);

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
							open_closure_dialog(frm, false);
						});
					}
					if (r.message.can_close_exceptional) {
						frm.add_custom_button(__("Exceptional Closure"), () => {
							open_closure_dialog(frm, true);
						});
					}
				},
			});
		}
	},

	collection_point(frm) {
		if (frm.doc.docstatus !== 0 || !frm.doc.collection_point) {
			return;
		}
		frappe.call({
			method: "qota.treasury.doctype.cash_session.cash_session.get_cash_session_opening_context",
			type: "GET",
			args: { collection_point: frm.doc.collection_point },
			callback(r) {
				if (!r.message) {
					return;
				}
				const ctx = r.message;
				frm.set_value("enablement_cycle", ctx.enablement_cycle);
				frm.set_value("collection_user", ctx.collection_user);
				frm.set_value("currency", ctx.currency);
				frm.set_value("currency_precision", ctx.currency_precision);
				frm.set_value("opening_count_mode", ctx.opening_count_mode);
				frm.set_value("expected_opening_cash", flt(ctx.expected_opening_cash));
				frm.set_df_property(
					"counted_opening_cash",
					"read_only",
					ctx.opening_count_mode === "By Denomination" ? 1 : 0
				);
				if (ctx.opening_count_mode === "By Denomination") {
					frm.clear_table("opening_denominations");
					for (const denom of ctx.denominations || []) {
						const row = frm.add_child("opening_denominations");
						row.count_stage = "Opening";
						row.denomination = denom.name;
						row.denomination_type = denom.denomination_type;
						row.denomination_value = flt(denom.denomination_value);
						row.quantity = 0;
						row.subtotal = 0;
					}
					frm.refresh_field("opening_denominations");
					recalculate_opening_session_denominations(frm);
				} else {
					frm.clear_table("opening_denominations");
					frm.refresh_field("opening_denominations");
					frm.set_value("counted_opening_cash", flt(ctx.expected_opening_cash));
					update_opening_difference(frm);
				}
			},
		});
	},

	counted_opening_cash(frm) {
		update_opening_difference(frm);
	},
});

frappe.ui.form.on("Cash Count Denomination", {
	denomination(frm, cdt, cdn) {
		if (frm.doc.doctype !== "Cash Session") {
			return;
		}
		const row = locals[cdt][cdn];
		if (!row || !row.denomination) {
			return;
		}
		frappe.db.get_value(
			"Currency Denomination",
			row.denomination,
			["denomination_type", "denomination_value"],
			(res) => {
				if (!res) {
					return;
				}
				frappe.model.set_value(cdt, cdn, "count_stage", "Opening");
				frappe.model.set_value(cdt, cdn, "denomination_type", res.denomination_type);
				frappe.model.set_value(cdt, cdn, "denomination_value", flt(res.denomination_value));
				recalculate_opening_session_denominations(frm);
			}
		);
	},

	quantity(frm) {
		if (frm.doc.doctype === "Cash Session") {
			recalculate_opening_session_denominations(frm);
		}
	},

	opening_denominations_remove(frm) {
		if (frm.doc.doctype === "Cash Session") {
			recalculate_opening_session_denominations(frm);
		}
	},
});
