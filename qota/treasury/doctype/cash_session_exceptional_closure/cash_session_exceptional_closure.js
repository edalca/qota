// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

function recalculate_exceptional_denominations(frm) {
	const precision = cint(frm.doc.currency_precision ?? 2);
	let total = 0;
	for (const row of frm.doc.closing_denominations || []) {
		const value = flt(row.denomination_value);
		const qty = cint(row.quantity);
		const subtotal = flt(value * qty, precision);
		if (flt(row.subtotal) !== subtotal) {
			frappe.model.set_value(row.doctype, row.name, "subtotal", subtotal);
		}
		total += subtotal;
	}
	if (frm.doc.closing_count_mode === "By Denomination") {
		frm.set_value("counted_closing_cash", flt(total, precision));
	}
	update_exceptional_difference(frm);
}

function update_exceptional_difference(frm) {
	const diff = flt(frm.doc.counted_closing_cash) - flt(frm.doc.expected_closing_cash);
	frm.set_value("closing_difference", flt(diff));
}

function load_exceptional_session_context(frm) {
	if (frm.doc.docstatus !== 0 || !frm.doc.cash_session) {
		return;
	}
	frappe.call({
		method: "qota.treasury.doctype.cash_session.cash_session.get_cash_session_closing_context",
		type: "GET",
		args: { session_name: frm.doc.cash_session },
		callback(r) {
			if (!r.message || !r.message.can_close_exceptional) {
				return;
			}
			const ctx = r.message;
			frm.set_value("enablement_cycle", ctx.enablement_cycle);
			frm.set_value("collection_point", ctx.collection_point);
			frm.set_value("original_collection_user", ctx.collection_user);
			frm.set_value("custodian_user", ctx.custodian_user);
			frm.set_value("currency", ctx.currency);
			frm.set_value("currency_precision", ctx.currency_precision);
			frm.set_value("closing_count_mode", ctx.closing_count_mode);
			frm.set_value("expected_closing_cash", flt(ctx.expected_closing_cash));
			const is_by_denom = ctx.closing_count_mode === "By Denomination";
			frm.set_df_property("counted_closing_cash", "read_only", is_by_denom ? 1 : 0);
			if (is_by_denom && !(frm.doc.closing_denominations || []).length) {
				frm.clear_table("closing_denominations");
				for (const denom of ctx.denominations || []) {
					const row = frm.add_child("closing_denominations");
					row.count_stage = "Closing";
					row.denomination = denom.name;
					row.denomination_type = denom.denomination_type;
					row.denomination_value = flt(denom.denomination_value);
					row.quantity = 0;
					row.subtotal = 0;
				}
				frm.refresh_field("closing_denominations");
				recalculate_exceptional_denominations(frm);
			} else if (!is_by_denom) {
				frm.clear_table("closing_denominations");
				frm.refresh_field("closing_denominations");
				if (!frm.doc.counted_closing_cash) {
					frm.set_value("counted_closing_cash", flt(ctx.expected_closing_cash));
				}
				update_exceptional_difference(frm);
			}
		},
	});
}

frappe.ui.form.on("Cash Session Exceptional Closure", {
	setup(frm) {
		frm.set_query("cash_session", () => ({
			filters: { docstatus: 1, status: "Open" },
		}));
		frm.set_query("denomination", "closing_denominations", () => ({
			filters: { is_active: 1 },
		}));
	},

	refresh(frm) {
		const is_draft = frm.doc.docstatus === 0;
		const is_by_denom = frm.doc.closing_count_mode === "By Denomination";
		frm.set_df_property("counted_closing_cash", "read_only", !is_draft || is_by_denom ? 1 : 0);
		if (is_draft && frm.doc.cash_session && !frm.doc.collection_point) {
			load_exceptional_session_context(frm);
		}
	},

	cash_session(frm) {
		load_exceptional_session_context(frm);
	},

	counted_closing_cash(frm) {
		update_exceptional_difference(frm);
	},
});

frappe.ui.form.on("Cash Count Denomination", {
	denomination(frm, cdt, cdn) {
		if (frm.doc.doctype !== "Cash Session Exceptional Closure") {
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
				frappe.model.set_value(cdt, cdn, "count_stage", "Closing");
				frappe.model.set_value(cdt, cdn, "denomination_type", res.denomination_type);
				frappe.model.set_value(cdt, cdn, "denomination_value", flt(res.denomination_value));
				recalculate_exceptional_denominations(frm);
			}
		);
	},

	quantity(frm) {
		if (frm.doc.doctype === "Cash Session Exceptional Closure") {
			recalculate_exceptional_denominations(frm);
		}
	},

	closing_denominations_remove(frm) {
		if (frm.doc.doctype === "Cash Session Exceptional Closure") {
			recalculate_exceptional_denominations(frm);
		}
	},
});
