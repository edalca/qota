// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

const opening_context_method =
	"qota.treasury.doctype.treasury_opening_balance.treasury_opening_balance.get_opening_balance_context";
const denomination_requests = new WeakMap();

function show_opening_precision(frm, precision) {
	const field_precision = String(precision);
	frm.set_df_property("opening_amount", "precision", field_precision);
	const grid = frm.fields_dict.denominations.grid;
	grid.update_docfield_property("denomination_value", "precision", field_precision);
	grid.update_docfield_property("subtotal", "precision", field_precision);
}

function recalculate_opening_denominations(frm) {
	const context = frm.opening_count_context;
	if (context?.count_mode !== "By Denomination") {
		return;
	}
	const precision = context.currency_precision;
	let total = 0;
	for (const row of frm.doc.denominations || []) {
		const subtotal = flt(flt(row.denomination_value) * cint(row.quantity), precision);
		if (flt(row.subtotal) !== subtotal) {
			frappe.model.set_value(row.doctype, row.name, "subtotal", subtotal);
		}
		total += subtotal;
	}
	return frm.set_value("opening_amount", flt(total, precision));
}

async function sync_opening_count_context(frm) {
	const doc = frm.doc;
	const request = Symbol();
	frm.opening_context_request = request;
	frm.opening_count_context = null;
	frm.set_df_property("opening_amount", "read_only", 1);

	if (doc.docstatus !== 0 || !frm.has_perm("create") || !doc.target_type || !doc.target_name) {
		if (doc.currency_precision != null) {
			show_opening_precision(frm, doc.currency_precision);
		}
		return;
	}
	const { target_type, target_name } = doc;
	const is_current = () =>
		frm.doc === doc &&
		frm.opening_context_request === request &&
		doc.target_type === target_type &&
		doc.target_name === target_name;
	const { message: context } = await frappe.call({
		method: opening_context_method,
		type: "GET",
		args: { target_type, target_name },
	});
	if (!is_current()) {
		return;
	}
	if (doc.enablement_cycle && doc.enablement_cycle !== context.enablement_cycle) {
		show_opening_precision(frm, doc.currency_precision);
		return;
	}
	show_opening_precision(frm, context.currency_precision);
	await frm.set_value("currency", context.currency);
	if (!is_current()) {
		return;
	}
	await frm.set_value("count_mode", context.count_mode);
	if (!is_current()) {
		return;
	}
	frm.opening_count_context = context;
	frm.set_df_property("opening_amount", "read_only", context.count_mode === "By Denomination");
	return recalculate_opening_denominations(frm);
}

frappe.ui.form.on("Treasury Opening Balance", {
	setup(frm) {
		frm.set_query("denomination", "denominations", () => ({
			filters: { is_active: 1, currency: frm.opening_count_context?.currency || frm.doc.currency },
		}));
	},

	refresh(frm) {
		return sync_opening_count_context(frm);
	},

	target_type(frm) {
		frm.opening_count_context = null;
		frm.opening_context_request = null;
		frm.set_df_property("opening_amount", "read_only", 1);
		return frm.set_value({ target_name: "", count_mode: "" });
	},

	target_name(frm) {
		return sync_opening_count_context(frm);
	},
});

frappe.ui.form.on("Cash Count Denomination", {
	async denomination(frm, cdt, cdn) {
		const doc = frm.doc;
		const row = locals[cdt][cdn];
		if (!row) {
			return;
		}
		const denomination = row.denomination;
		const request = Symbol();
		denomination_requests.set(row, request);
		const { message: fields } = denomination
			? await frappe.db.get_value(
				"Currency Denomination", denomination, ["denomination_type", "denomination_value"]
			)
			: {};
		if (
			frm.doc !== doc ||
			!doc.denominations.includes(row) ||
			denomination_requests.get(row) !== request ||
			row.denomination !== denomination
		) {
			return;
		}
		await frappe.model.set_value(cdt, cdn, {
			count_stage: "Opening Balance",
			denomination_type: fields?.denomination_type || "",
			denomination_value: fields?.denomination_value || 0,
		});
		return recalculate_opening_denominations(frm);
	},

	quantity(frm) {
		return recalculate_opening_denominations(frm);
	},

	denominations_remove(frm) {
		return recalculate_opening_denominations(frm);
	},
});
