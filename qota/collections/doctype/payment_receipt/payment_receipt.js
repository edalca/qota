// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

const receipt_service = "qota.collections.doctype.payment_receipt.payment_receipt";
const receipt_actions = [
	"Add Monthly Advances",
	"Early Installment Payment",
	"Capital Payment",
	"Early Full Settlement",
];

frappe.ui.form.on("Payment Receipt", {
	setup(frm) {
		frm.set_query("service_contract", () => ({
			filters: { docstatus: 1, status: ["not in", ["Closed", "Cancelled"]] },
		}));
		frm.set_query("bank_deposit", () => ({
			filters: {
				docstatus: 1,
				status: "Confirmed",
				available_balance: [">", 0],
			},
		}));
		frm.set_query("pos_terminal", () => ({
			filters: { enabled: 1 },
		}));
		const grid = frm.get_field("payment_items").grid;
		grid.cannot_add_rows = true;
		const wrapper = $(frm.wrapper)[0];
		wrapper.addEventListener("click", event => {
			if (frm.doc.docstatus !== 0 ||
				!event.target.closest('[data-fieldname="payment_items"] .grid-remove-rows')) return;
			event.preventDefault();
			event.stopImmediatePropagation();
			remove_selected_receipt_rows(frm);
		}, true);
		wrapper.addEventListener("keydown", event => {
			if (event.key === "Tab" && !frm.doc.payment_items?.length) skip_empty_grid_tab_stop(frm);
		}, true);
		$(frm.wrapper).on("grid-row-render", (_event, row) => {
			if (row.grid === grid) row.toggle_editable("amount", can_edit_amount(frm, row.doc));
		});
	},

	async refresh(frm) {
		if (frm.doc.docstatus && frm.doc.__onload?.localized_location) {
			frm.fields_dict.premises_location.$wrapper.find(".control-value").text(frm.doc.__onload.localized_location);
		}
		if (frm.is_new()) {
			const doc = frm.doc;
			const route = frappe.get_route_str();
			if (frm.receipt_session_check?.doc !== doc) {
				const ready = frappe.require("/assets/qota/js/payment_receipt_cash_session.js")
					.then(() => window.qota_cash_session_helper.checkNewReceiptSession())
					.catch(() => ({ allowed: false }));
				frm.receipt_session_check = { doc, ready };
			}
			const check = frm.receipt_session_check;
			const { allowed, notice } = await check.ready;
			if (frm.receipt_session_check !== check) return;
			delete frm.receipt_session_check;
			if (frm.doc !== doc || frappe.get_route_str() !== route) return;
			if (!allowed) {
				await frappe.set_route("List", "Payment Receipt");
				if (notice) frappe.msgprint(notice);
				return;
			}
		}
		frm.receipt_loaded_contract = frm.doc.service_contract;
		collapse_grouped_rows(frm);
		render_operation_rows(frm);
		if (frm.doc.docstatus === 0 && await load_receipt_context(frm)) {
			await update_receipt_preview(frm);
		}
	},

	async service_contract(frm) {
		if (frm.doc.docstatus !== 0 || frm.receipt_reverting_contract) return;
		const contract = frm.doc.service_contract;
		const previous = frm.receipt_loaded_contract;
		if (previous && contract !== previous && has_prepared_actions(frm)) {
			const confirmed = await new Promise(resolve => frappe.confirm(
				__("Changing the service contract clears the prepared payment operations. Continue?"),
				() => resolve(true),
				() => resolve(false)
			));
			if (!confirmed) {
				frm.receipt_reverting_contract = true;
				try {
					await frm.set_value("service_contract", previous);
				} finally {
					frm.receipt_reverting_contract = false;
				}
				return;
			}
		}

		frm.receipt_loaded_contract = contract;
		frm.receipt_context = null;
		frm.clear_table("payment_items");
		frm.receipt_accepted_rows = [];
		frm.refresh_field("payment_items");
		skip_empty_grid_tab_stop(frm);
		await frm.set_value({
			subscriber: "",
			full_name: "",
			premises: "",
			premises_location: "",
			advance_estimated_periods: [],
			advance_deposit_amount: 0,
			pending_down_payment_amount: 0,
			available_advance_balance: 0,
			available_credit_balance: 0,
			requested_available_credit: 0,
			available_credit_applied: 0,
			remaining_available_credit: 0,
			unclassified_balance: 0,
			current_debt: 0,
			selected_obligations_total: 0,
			total_pending: 0,
			total_to_pay: 0,
			total_settled: 0,
			net_cash_retained: 0,
			advance_applied_total: 0,
			projected_late_surcharges_total: 0,
			new_advance_total: 0,
			remaining_advance_balance: 0,
			...empty_refinancing(),
		});
		const context = await load_receipt_context(frm);
		if (!context) return;
		const pending = context.pending_down_payment_refinancing;
		await update_receipt_preview(frm, {
			payment_items: context.payment_lines.map(debt => payment_row(debt, debt.amount)),
			...(pending && {
				refinancing_operation_type: "Down Payment Formalization",
				debt_refinancing: pending.name,
				refinancing_operation_amount: pending.down_payment,
			}),
		});
	},

	async payment_date(frm) {
		if (frm.doc.docstatus !== 0 || !frm.doc.service_contract) return;
		if (await load_receipt_context(frm)) await update_receipt_preview(frm);
	},
	requested_available_credit(frm) {
		if (frm.doc.available_credit_application === "Manual") return update_receipt_preview(frm);
	},
	mode_of_payment(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.service_contract) return update_receipt_preview(frm);
	},
	bank_deposit(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.service_contract) return update_receipt_preview(frm);
	},
	bank_deposit_amount(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.service_contract) return update_receipt_preview(frm);
	},
	pos_terminal(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.service_contract) return update_receipt_preview(frm);
	},
	card_amount(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.service_contract) return update_receipt_preview(frm);
	},

	async validate(frm) {
		if (frm.receipt_grid_change && !(await frm.receipt_grid_change)) frappe.validated = false;
	},

	async before_submit(frm) {
		delete frm.doc.__cash_confirmation;
		if (
			frm.doc.receipt_operation_type === "Credit Application" ||
			!["Cash", "Cash and Bank Deposit", "Cash and Card"].includes(frm.doc.mode_of_payment)
		) {
			return;
		}
		if (frm.receipt_cash_dialog_open) {
			frappe.validated = false;
			return;
		}
		frm.receipt_cash_dialog_open = true;
		try {
			if (frm.receipt_grid_change && !(await frm.receipt_grid_change)) {
				frappe.validated = false;
				return;
			}
			const draft = () => ({ ...frm.doc, payment_items: ordinary_rows(frm) });
			const receipt = draft();
			const snapshot = JSON.stringify(receipt);
			const { message } = await frappe.call({
				method: `${receipt_service}.preview_payment_receipt`,
				args: { receipt, for_submission: 1 },
				freeze: true,
			});
			if (!message?.required) return;
			const received = await confirm_cash_payment(message);
			if (received === null) {
				frappe.validated = false;
				return;
			}
			if (snapshot !== JSON.stringify(draft())) {
				frappe.validated = false;
				frappe.msgprint(__("The amount due changed. Review the receipt and confirm the cash payment again."));
				return;
			}
			frm.doc.__cash_confirmation = { required: message.required, received };
		} catch {
			frappe.validated = false;
		} finally {
			frm.receipt_cash_dialog_open = false;
		}
	},

	async before_cancel(frm) {
		frappe.validated = false;

		let treasuryEnabled = false;
		let defaultPoint = frm.doc.collection_point || "";
		try {
			const { message } = await frappe.call({
				method: "qota.treasury.doctype.cash_session.cash_session.get_operator_cash_session_status",
				type: "GET",
			});
			treasuryEnabled = Boolean(message?.treasury_enabled);
			if (message?.session?.collection_point) {
				defaultPoint = message.session.collection_point;
			}
		} catch {
			treasuryEnabled = false;
		}

		const isCreditApp = frm.doc.receipt_operation_type === "Credit Application";
		const cashAmt = isCreditApp ? 0 : flt(frm.doc.cash_portion_total || frm.doc.net_cash_retained);
		const cardAmt = isCreditApp ? 0 : flt(frm.doc.card_amount);
		const isHistoricalBank =
			Boolean(frm.doc.is_historical_migrated) &&
			["Bank Transfer", "Check"].includes(frm.doc.legacy_mode_of_payment || "") &&
			flt(frm.doc.non_cash_portion_total) > 0;

		const fields = [
			{ fieldtype: "Small Text", fieldname: "reason", label: __("Cancellation Reason"), reqd: 1 },
		];

		if (cashAmt > 0) {
			fields.push({
				fieldtype: "Select",
				fieldname: "cash_cancellation_disposition",
				label: __("Cash Cancellation Disposition"),
				options: "Cash Refund\nConvert to Available Credit",
				default: "Cash Refund",
				reqd: 1,
			});
			if (treasuryEnabled) {
				fields.push(
					{
						fieldtype: "Select",
						fieldname: "refund_source_type",
						label: __("Refund Source Type"),
						options: "Collection Point\nTreasury Account",
						default: defaultPoint ? "Collection Point" : "Treasury Account",
						depends_on: "eval:doc.cash_cancellation_disposition === 'Cash Refund'",
						mandatory_depends_on: "eval:doc.cash_cancellation_disposition === 'Cash Refund'",
					},
					{
						fieldtype: "Dynamic Link",
						fieldname: "refund_source_name",
						label: __("Refund Source"),
						options: "refund_source_type",
						default: defaultPoint || "",
						depends_on: "eval:doc.cash_cancellation_disposition === 'Cash Refund'",
						mandatory_depends_on: "eval:doc.cash_cancellation_disposition === 'Cash Refund'",
					}
				);
			}
		}

		if (cardAmt > 0) {
			fields.push(
				{
					fieldtype: "Select",
					fieldname: "card_cancellation_disposition",
					label: __("Card Cancellation Disposition"),
					options: "POS Reversal\nConvert to Available Credit",
					default: "POS Reversal",
					reqd: 1,
				},
				{
					fieldtype: "Data",
					fieldname: "card_reversal_reference",
					label: __("POS Reversal Reference"),
					depends_on: "eval:doc.card_cancellation_disposition === 'POS Reversal'",
					mandatory_depends_on: "eval:doc.card_cancellation_disposition === 'POS Reversal'",
				}
			);
		}

		if (isHistoricalBank) {
			fields.push(
				{
					fieldtype: "Select",
					fieldname: "historical_bank_disposition",
					label: __("Historical Bank Disposition"),
					options: "Bank Refund\nConvert to Available Credit",
					default: "Convert to Available Credit",
					reqd: 1,
				},
				{
					fieldtype: "Link",
					fieldname: "refund_bank_account",
					label: __("Refund Bank Account"),
					options: "Bank Account",
					depends_on: "eval:doc.historical_bank_disposition === 'Bank Refund'",
					mandatory_depends_on: "eval:doc.historical_bank_disposition === 'Bank Refund'",
				},
				{
					fieldtype: "Data",
					fieldname: "historical_refund_reference",
					label: __("Historical Refund Reference"),
					depends_on: "eval:doc.historical_bank_disposition === 'Bank Refund'",
					mandatory_depends_on: "eval:doc.historical_bank_disposition === 'Bank Refund'",
				},
				{
					fieldtype: "Date",
					fieldname: "historical_refund_date",
					label: __("Historical Refund Date"),
					default: frappe.datetime.get_today(),
					depends_on: "eval:doc.historical_bank_disposition === 'Bank Refund'",
					mandatory_depends_on: "eval:doc.historical_bank_disposition === 'Bank Refund'",
				},
				{
					fieldtype: "Attach",
					fieldname: "historical_refund_attachment",
					label: __("Historical Refund Attachment"),
					depends_on: "eval:doc.historical_bank_disposition === 'Bank Refund'",
					mandatory_depends_on: "eval:doc.historical_bank_disposition === 'Bank Refund'",
				}
			);
		}

		return new Promise(resolve => {
			let accepted = false;
			const dialog = new frappe.ui.Dialog({
				title: __("Cancel Payment Receipt"),
				fields,
				primary_action_label: __("Confirm Cancellation"),
				async primary_action(values) {
					const reason = (values.reason || "").trim();
					if (!reason) {
						frappe.msgprint(__("Cancellation Reason is required."));
						return;
					}
					accepted = true;
					dialog.hide();
					try {
						await frappe.call({
							method: `${receipt_service}.cancel_payment_receipt_with_reason`,
							args: {
								receipt_name: frm.doc.name,
								expected_modified: frm.doc.modified,
								request_id: `DESK-CANCEL:${frm.doc.name}:${frm.doc.modified}`,
								cancellation_reason: reason,
								cash_cancellation_disposition: values.cash_cancellation_disposition || null,
								refund_source_type: values.refund_source_type || null,
								refund_source_name: values.refund_source_name || null,
								card_cancellation_disposition: values.card_cancellation_disposition || null,
								card_reversal_reference: values.card_reversal_reference || null,
								historical_bank_disposition: values.historical_bank_disposition || null,
								refund_bank_account: values.refund_bank_account || null,
								historical_refund_reference: values.historical_refund_reference || null,
								historical_refund_date: values.historical_refund_date || null,
								historical_refund_attachment: values.historical_refund_attachment || null,
							},
							freeze: true,
						});
						await frm.reload_doc();
					} finally {
						frappe.validated = false;
						resolve();
					}
				},
				onhide() {
					if (!accepted) resolve();
				},
			});
			dialog.show();
		});
	},
});

function empty_refinancing() {
	return {
		refinancing_operation_type: "None",
		debt_refinancing: "",
		refinancing_operation_amount: 0,
		capital_recalculation_mode: "",
		early_installments: [],
	};
}

frappe.ui.form.on("Payment Receipt Item", {
	amount: queue_receipt_grid_change,
	payment_items_remove: queue_receipt_grid_change,
	form_render(frm, cdt, cdn) {
		const row = frm.get_field("payment_items").grid.grid_rows_by_docname[cdn];
		row?.toggle_editable("amount", can_edit_amount(frm, locals[cdt][cdn]));
	},
});

function has_prepared_actions(frm) {
	return flt(frm.doc.advance_deposit_amount) ||
		!["None", "Down Payment Formalization"].includes(frm.doc.refinancing_operation_type || "None");
}

function can_edit_amount(frm, row) {
	const can_partially_settle = Boolean(
		frm.receipt_context?.allow_partial_payments ||
		flt(frm.receipt_context?.available_credit_balance) > 0
	);
	return Boolean(
		frm.doc.docstatus === 0 &&
		(row?.debt_ledger_entry || row?.monthly_bill_group || row?.regularization_group) &&
		can_partially_settle
	);
}

async function load_receipt_context(frm) {
	const contract = frm.doc.service_contract;
	const evaluation_date = frm.doc.payment_date;
	for (const action of receipt_actions) frm.remove_custom_button(__(action), __("Actions"));
	if (!contract) return;
	const request = await frappe.call({
		method: `${receipt_service}.get_receipt_context`,
		args: { contract, evaluation_date },
	});
	if (frm.doc.service_contract !== contract || frm.doc.payment_date !== evaluation_date ||
		frm.doc.docstatus !== 0 || !request.message) return;
	const context = request.message;
	frm.receipt_context = context;
	const can_edit = Boolean(context.allow_partial_payments || flt(context.available_credit_balance) > 0);
	frm.get_field("payment_items").grid.update_docfield_property("amount", "read_only", Number(!can_edit));
	await frm.set_value({
		subscriber: context.contract?.subscriber,
		full_name: context.contract?.full_name,
		premises: context.contract?.premises,
		available_advance_balance: context.available_advance_balance,
		available_credit_balance: context.available_credit_balance,
		available_credit_application: context.available_credit_application,
		unclassified_balance: context.unclassified_balance,
		pending_down_payment_amount: context.pending_down_payment_refinancing?.down_payment || 0,
		premises_location: context.contract?.location || "",
	});
	frm.add_custom_button(__("Add Monthly Advances"), () => add_monthly_advances(frm), __("Actions"));

	if (context.future_installments.length) {
		frm.add_custom_button(__("Early Installment Payment"), () => early_installments(frm), __("Actions"));
	}
	if (context.active_refinancing?.unissued_principal && context.settlement_quote) {
		frm.add_custom_button(__("Capital Payment"), () => capital_payment(frm), __("Actions"));
	}
	if (context.settlement_quote?.unissued_total) {
		frm.add_custom_button(__("Early Full Settlement"), () => full_settlement(frm), __("Actions"));
	}
	return context;
}

function ordinary_rows(frm) {
	return (frm.doc.payment_items || []).filter(row => !row.__receipt_operation);
}

function collapse_grouped_rows(frm) {
	const rows = frm.doc.payment_items || [];
	if (!rows.some(row => (row.monthly_bill_group || row.regularization_group) && row.debt_ledger_entry)) return;
	const bill_groups = new Map();
	const reg_groups = new Map();
	const reg_periods = new Map();
	frm.doc.payment_items = rows.filter(row => {
		const bill = row.monthly_bill_group;
		if (bill && row.debt_ledger_entry) {
			const existing = bill_groups.get(bill);
			if (existing) {
				for (const field of ["amount", "original_outstanding", "cash_portion", "available_credit_portion"]) {
					existing[field] = flt(existing[field]) + flt(row[field]);
				}
				return false;
			}
			bill_groups.set(bill, row);
			row.debt_ledger_entry = "";
			row.regularization_group = "";
			row.payment_concept = "Monthly Fee";
			row.description = bill;
			return true;
		}
		const reg = row.regularization_group;
		if (reg && row.debt_ledger_entry) {
			const existing = reg_groups.get(reg);
			if (existing) {
				for (const field of ["amount", "original_outstanding", "cash_portion", "available_credit_portion"]) {
					existing[field] = flt(existing[field]) + flt(row[field]);
				}
				if (row.billing_period) reg_periods.get(reg).push(row.billing_period);
				return false;
			}
			reg_groups.set(reg, row);
			reg_periods.set(reg, row.billing_period ? [row.billing_period] : []);
			row.debt_ledger_entry = "";
			row.payment_concept = "Regularization Adjustment";
			row.description = __("Billing Adjustment {0}", [reg]);
			return true;
		}
		return true;
	});
	for (const [reg, row] of reg_groups.entries()) {
		const periods = [...new Set(reg_periods.get(reg) || [])];
		if (periods.length > 1) {
			row.billing_period = `${periods[0]} .. ${periods[periods.length - 1]}`;
		} else if (periods.length === 1) {
			row.billing_period = periods[0];
		}
	}
	frm.refresh_field("payment_items");
}

function skip_empty_grid_tab_stop(frm) {
	// The native placeholder has no row for the grid's keyboard editor to open.
	frm.get_field("payment_items").grid.wrapper
		?.find('.grid-row:not([data-name]) [tabindex="0"]')
		.attr("tabindex", "-1");
}

function render_operation_rows(
	frm,
	quoted_installments = frm.doc.early_installments || [],
	late_surcharge_lines = JSON.parse(frm.doc.late_surcharge_breakdown || "[]"),
) {
	const operations = [];
	function add(key, payment_concept, amount, values) {
		operations.push({ __receipt_operation: key, payment_concept, amount, ...values });
	}
	for (const charge of late_surcharge_lines) {
		add(`late:${charge.bill}`, "Late Payment Surcharge", charge.amount, { billing_period: charge.period });
	}
	for (const row of frm.doc.advance_estimated_periods || []) {
		if (flt(row.estimated_amount) <= 0) continue;
		const month = moment(row.period, "MM-YYYY", true).format("MMMM YYYY");
		add(`month:${row.period}`, "Monthly Advance", row.estimated_amount, {
			billing_period: row.period,
			description: month,
		});
	}

	if (frm.doc.docstatus) {
		const estimated = operations.filter(row => row.payment_concept === "Monthly Advance")
			.reduce((total, row) => total + flt(row.amount), 0);
		const historical = flt(frm.doc.advance_deposit_amount) - estimated;
		if (historical > 0) add("historical-deposit", "Monthly Advance", historical, { description: __("Free-Amount Advance") });
	}

	const operation = frm.doc.refinancing_operation_type;
	if (operation === "Early Installment Payment") {
		for (const row of quoted_installments) {
			add(`installment:${row.installment_number}`, operation, row.early_payable_amount, {
				billing_period: row.scheduled_generation_date ? moment(row.scheduled_generation_date).format("MM-YYYY") : "",
				description: __("Installment {0}", [row.installment_number]),
			});
		}
	} else if (operation && operation !== "None") {
		add("refinancing", operation === "Down Payment Formalization" ? "Down Payment" : operation,
			frm.doc.refinancing_operation_amount, { description: frm.doc.debt_refinancing });
	}
	const shown = (frm.doc.payment_items || []).filter(row => row.__receipt_operation);
	if (shown.length !== operations.length || operations.some((values, index) =>
		Object.entries(values).some(([field, value]) => shown[index]?.[field] !== value)
	)) {
		const ordinary = ordinary_rows(frm);
		for (const row of shown) frappe.model.clear_doc(row.doctype, row.name);
		frm.doc.payment_items = ordinary;
		for (const values of operations) {
			const row = frappe.model.get_new_doc("Payment Receipt Item", frm.doc, "payment_items");
			Object.assign(row, values);
		}
		frm.doc.payment_items.forEach((row, index) => { row.idx = index + 1; });
		frm.refresh_field("payment_items");
	}
	skip_empty_grid_tab_stop(frm);
	frm.receipt_accepted_rows = (frm.doc.payment_items || []).map(row => ({ ...row }));
}

async function update_receipt_preview(frm, change = {}) {
	const contract = frm.doc.service_contract;
	const evaluation_date = frm.doc.payment_date;
	if (!contract || frm.doc.docstatus !== 0) return false;
	const generation = (frm.receipt_preview_generation || 0) + 1;
	frm.receipt_preview_generation = generation;
	try {
		const { message } = await frappe.call({
			method: `${receipt_service}.preview_payment_receipt`,
			args: {
				receipt: {
					...frm.doc, name: frm.is_new() ? null : frm.doc.name,
					payment_items: ordinary_rows(frm), ...change,
				},
			},
			freeze: true,
		});
		if (generation !== frm.receipt_preview_generation || contract !== frm.doc.service_contract ||
			evaluation_date !== frm.doc.payment_date || !message) return false;
		const { quoted_installments, late_surcharge_lines, ...totals } = message;
		await frm.set_value({ ...change, ...totals });
		render_operation_rows(frm, quoted_installments, late_surcharge_lines);
		return true;
	} catch {
		return false;
	}
}

function remove_selected_receipt_rows(frm) {
	if (frm.receipt_grid_change) return;
	const selected = new Set(frm.get_selected().payment_items || []);
	if (!selected.size) return;
	const removed = new Set((frm.doc.payment_items || [])
		.filter(row => selected.has(row.name) && row.__receipt_operation)
		.map(row => row.__receipt_operation));
	const change = removed_operations(frm, removed);
	if (!change) return;
	const payment_items = ordinary_rows(frm).filter(row => !selected.has(row.name));
	// Check the whole selection before the grid removes any individual row.
	frm.receipt_grid_change = update_receipt_preview(frm, { ...change, payment_items })
		.finally(() => { frm.receipt_grid_change = null; });
}

function queue_receipt_grid_change(frm) {
	if (frm.doc.docstatus !== 0 || !frm.doc.service_contract || frm.receipt_grid_change) return;
	const contract = frm.doc.service_contract;
	const docname = frm.doc.name;
	frm.receipt_grid_change = new Promise(resolve => setTimeout(resolve)).then(async () => {
		if (contract !== frm.doc.service_contract || docname !== frm.doc.name) return false;
		const previous = frm.receipt_accepted_rows || [];
		const removed = new Set(previous.filter(row => row.__receipt_operation).map(row => row.__receipt_operation));
		for (const row of frm.doc.payment_items || []) removed.delete(row.__receipt_operation);
		const change = removed_operations(frm, removed);
		if (change && await update_receipt_preview(frm, change)) return true;
		if (contract === frm.doc.service_contract && docname === frm.doc.name) {
			const restored = previous.map(row => ({ ...row }));
			for (const row of restored) locals[row.doctype][row.name] = row;
			frm.doc.payment_items = restored;
			frm.refresh_field("payment_items");
			skip_empty_grid_tab_stop(frm);
		}
		return false;
	}).finally(() => { frm.receipt_grid_change = null; });
}

function removed_operations(frm, removed) {
	const change = {};
	if ([...removed].some(key => key.startsWith("month:"))) {
		const periods = frm.doc.advance_estimated_periods || [];
		const first_removed = periods.findIndex(row => removed.has(`month:${row.period}`));
		if (first_removed >= 0 && periods.slice(first_removed).some(row => !removed.has(`month:${row.period}`))) {
			frappe.msgprint(__("Remove later periods before removing an earlier monthly advance."));
			return null;
		}
		const keep = first_removed === -1 ? periods : periods.slice(0, first_removed);
		change.advance_estimated_periods = keep;
		change.advance_deposit_amount = keep.reduce((sum, row) => sum + flt(row.estimated_amount), 0);
	}
	const early = frm.doc.early_installments || [];
	const first_removed = early.findIndex(row => removed.has(`installment:${row.installment_number}`));
	if (first_removed >= 0 && early.slice(first_removed).some(row => !removed.has(`installment:${row.installment_number}`))) {
		frappe.msgprint(__("Early installments must be selected sequentially starting from the next pending installment."));
		return null;
	}
	if (removed.has("refinancing") || first_removed === 0) {
		Object.assign(change, empty_refinancing());
	} else if (first_removed > 0) {
		change.early_installments = early.slice(0, first_removed);
	}
	return change;
}

function table_field(fieldname, fields, data) {
	return {
		fieldname, fieldtype: "Table", fields, data,
		cannot_add_rows: true, cannot_delete_rows: true, in_place_edit: true,
	};
}

function update_selection_total(dialog, table) {
	const rows = dialog.fields_dict[table].grid.get_data();
	return dialog.set_value("selection_total", rows.reduce((sum, row) => sum + (row.include ? flt(row.amount) : 0), 0));
}

function payment_row(debt, amount) {
	return {
		debt_ledger_entry: debt.debt_id,
		monthly_bill_group: debt.monthly_bill_group,
		regularization_group: debt.regularization_group,
		payment_concept: debt.payment_concept,
		billing_period: debt.billing_period,
		due_date: debt.due_date,
		description: !debt.debt_id && debt.monthly_bill_group ? debt.monthly_bill_group : debt.description,
		original_outstanding: debt.amount,
		amount,
	};
}

async function add_monthly_advances(frm) {
	const contract = frm.doc.service_contract;
	const evaluation_date = frm.doc.payment_date;
	const { message } = await frappe.call({
		method: `${receipt_service}.get_monthly_advance_periods`,
		args: { contract_name: contract, evaluation_date },
	});
	if (frm.doc.service_contract !== contract || frm.doc.payment_date !== evaluation_date || !message) return;
	const { periods, status } = message;
	const selected = new Set((frm.doc.advance_estimated_periods || []).map(row => row.period));
	const status_message = {
		no_periods: __("There are no eligible future billing periods."),
		no_services: __("Monthly advances cannot be estimated because this contract has no configured Contract Services."),
		incomplete: __("Billing information is incomplete for estimating one or more future periods."),
	}[status];
	if (!periods.length && !selected.size && !flt(frm.doc.advance_deposit_amount)) {
		frappe.msgprint(status_message);
		return;
	}
	const dialog = new frappe.ui.Dialog({
		title: __("Select Months to Advance"),
		fields: [
			{fieldname: "months", fieldtype: "HTML"},
			{fieldname: "selection_total", fieldtype: "Currency", label: __("Total Monthly Advance"), read_only: 1},
		],
		primary_action_label: __("Apply Changes"),
		async primary_action() {
			if (frm.doc.service_contract !== contract || frm.doc.payment_date !== evaluation_date) return dialog.hide();
			const rows = periods.filter((_row, index) => checks[index].checked);
			const amount = rows.reduce((sum, row) => sum + flt(row.amount), 0);
			if (await update_receipt_preview(frm, {
				advance_deposit_amount: amount,
				advance_estimated_periods: rows.map(row => ({ period: row.billing_period, estimated_amount: row.amount })),
			})) dialog.hide();
		},
	});
	const escape = frappe.utils.escape_html;
	const wrapper = dialog.get_field("months").$wrapper;
	wrapper.html(`
		${status_message ? `<p>${escape(status_message)}</p>` : ""}
		<div style="max-height: 400px; overflow-y: auto">
			<table class="table table-condensed">
				<thead><tr><th></th><th>${__("Period")}</th><th class="text-right">${__("Estimated Amount")}</th></tr></thead>
				<tbody>${periods.map(row => `
					<tr>
						<td><input type="checkbox" class="month-check" aria-label="${escape(row.month_label)}"
							${selected.has(row.billing_period) ? "checked" : ""}></td>
						<td><strong>${escape(row.billing_period)}</strong><br>
							<span class="text-muted">${escape(row.month_label)}</span></td>
						<td class="text-right">${format_currency(row.amount)}</td>
					</tr>`).join("")}
				</tbody>
			</table>
		</div>
		<p class="text-muted small">${__("Months must be selected in sequential order.")}</p>
		<p class="text-muted small">${__("Period estimates do not reserve future invoices or rates.")}</p>
	`);
	const checks = [...wrapper.find(".month-check")];
	function show_total() {
		dialog.set_value("selection_total", periods.reduce(
			(sum, row, index) => sum + (checks[index].checked ? flt(row.amount) : 0), 0
		));
	}
	wrapper.on("change", ".month-check", function () {
		const index = checks.indexOf(this);
		checks.forEach((check, i) => {
			if (this.checked && i < index) check.checked = true;
			if (!this.checked && i > index) check.checked = false;
		});
		show_total();
	});
	wrapper.on("click", "tbody tr", function (event) {
		if (event.target.tagName !== "INPUT") $(this).find("input").trigger("click");
	});
	dialog.show();
	show_total();
}

function early_installments(frm) {
	const selected = new Set((frm.doc.early_installments || []).map(row => row.installment_number));
	const data = frm.receipt_context.future_installments.map(row => ({ ...row, include: Number(selected.has(row.installment_number)) }));
	const dialog = new frappe.ui.Dialog({
		title: __("Early Installment Payment"),
		size: "large",
		fields: [table_field("installments", [
			{fieldname:"include", fieldtype:"Check", label:__("Select"), in_list_view:1, columns:1, onchange() {
				update_selection_total(dialog, "installments");
			}},
			{fieldname:"installment_number", fieldtype:"Int", label:__("Installment No."), in_list_view:1, read_only:1, columns:1},
			{fieldname:"scheduled_date", fieldtype:"Date", label:__("Scheduled Date"), in_list_view:1, read_only:1, columns:2},
			{fieldname:"due_date", fieldtype:"Date", label:__("Due Date"), in_list_view:1, read_only:1, columns:2},
			{fieldname:"principal", fieldtype:"Currency", label:__("Principal"), in_list_view:1, read_only:1, columns:1},
			{fieldname:"interest", fieldtype:"Currency", label:__("Interest"), in_list_view:1, read_only:1, columns:1},
			{fieldname:"amount", fieldtype:"Currency", label:__("Amount"), in_list_view:1, read_only:1, columns:2},
		], data), {
			fieldname:"selection_total", fieldtype:"Currency", label:__("Total Early Installment Payment"), read_only:1,
			default:data.reduce((total,row) => total + (row.include ? flt(row.amount) : 0), 0),
		}],
		primary_action_label: __("Add to Receipt"),
		async primary_action(values) {
			const rows = (values.installments || []).filter(row => row.include);
			if (!rows.length || rows.some((row,index) => row.installment_number !== data[index].installment_number)) {
				frappe.msgprint(__("Early installments must be selected sequentially starting from the next pending installment."));
				return;
			}
			if (await prepare_refinancing(frm, "Early Installment Payment", {
				early_installments: rows.map(row => ({ installment_number: row.installment_number })),
			})) dialog.hide();
		},
	});
	dialog.show();
}

function capital_payment(frm) {
	const contract = frm.doc.service_contract;
	const outstanding = frm.receipt_context.active_refinancing.unissued_principal;
	let quote_sequence = 0;
	async function preview() {
		const sequence = ++quote_sequence;
		const amount = flt(dialog.get_value("amount"));
		const mode = dialog.get_value("mode");
		await dialog.set_values({
			projected_principal: null, projected_installments: null,
			projected_installment_amount: null, projected_final_due_date: null,
		});
		if (amount <= 0 || amount >= outstanding || !mode || frm.doc.service_contract !== contract) return;
		const { message } = await frappe.call({
			method: `${receipt_service}.preview_receipt_capital_payment`,
			args: { contract, amount, mode, evaluation_date: frm.doc.payment_date },
		});
		if (sequence === quote_sequence && message) await dialog.set_values(message);
	}
	const dialog = new frappe.ui.Dialog({
		title: __("Capital Payment"),
		fields: [
			{fieldname:"principal", fieldtype:"Currency", label:__("Unissued Refinancing Principal"), read_only:1, default:outstanding},
			{fieldname:"amount", fieldtype:"Currency", label:__("Capital Payment"), reqd:1, onchange:preview},
			{fieldname:"mode", fieldtype:"Select", label:__("Capital Recalculation Mode"), options:["Reduce Term","Reduce Installment"], default:"Reduce Term", reqd:1, onchange:preview},
			{fieldname:"projected_principal", fieldtype:"Currency", label:__("Projected Remaining Principal"), read_only:1},
			{fieldname:"projected_installments", fieldtype:"Int", label:__("Projected Remaining Installments"), read_only:1},
			{fieldname:"projected_installment_amount", fieldtype:"Currency", label:__("Projected Next Installment Amount"), read_only:1},
			{fieldname:"projected_final_due_date", fieldtype:"Date", label:__("Projected Final Due Date"), read_only:1},
		],
		primary_action_label: __("Add to Receipt"),
		async primary_action(values) {
			if (frm.doc.service_contract !== contract) return dialog.hide();
			if (values.amount <= 0 || values.amount >= outstanding) {
				frappe.msgprint(__("The capital payment must be positive and below the unissued principal."));
				return;
			}
			if (await prepare_refinancing(frm, "Capital Payment", {
				refinancing_operation_amount: values.amount, capital_recalculation_mode: values.mode,
			})) dialog.hide();
		},
	});
	dialog.show();
}

function full_settlement(frm) {
	const summary = frm.receipt_context.settlement_quote;
	const emitted = frm.receipt_context.refinancing_installment_debts || [];
	const emitted_total = emitted.reduce((total, row) => total + flt(row.amount), 0);
	const dialog = new frappe.ui.Dialog({
		title: __("Early Full Settlement"),
		fields: [
			{fieldname:"emitted", fieldtype:"Currency", label:__("Pending Emitted Installments"), read_only:1, default:emitted_total},
			{fieldname:"principal", fieldtype:"Currency", label:__("Unissued Refinancing Principal"), read_only:1, default:summary.unissued_principal},
			{fieldname:"interest", fieldtype:"Currency", label:__("Accrued Refinancing Interest"), read_only:1, default:summary.accrued_interest},
			{fieldname:"non_capitalized", fieldtype:"Currency", label:__("Non-Capitalized Interest"), read_only:1, default:summary.non_capitalized_interest},
			{fieldname:"future", fieldtype:"Currency", label:__("Excluded Future Interest"), read_only:1, default:summary.excluded_future_interest},
			{fieldname:"total", fieldtype:"Currency", label:__("Total Settlement"), read_only:1, default:summary.unissued_total + emitted_total},
		],
		primary_action_label: __("Add to Receipt"),
		async primary_action() {
			const old = new Map(ordinary_rows(frm).map(row => [row.debt_ledger_entry || row.monthly_bill_group || row.regularization_group, row]));
			for (const debt of emitted) old.set(debt.debt_id, payment_row(debt, debt.amount));
			if (await prepare_refinancing(frm, "Early Full Settlement", { payment_items: [...old.values()] })) dialog.hide();
		},
	});
	dialog.show();
}

async function prepare_refinancing(frm, operation, values) {
	if (frm.doc.refinancing_operation_type === "Down Payment Formalization") {
		frappe.msgprint(__("Remove the selected down payment before preparing a refinancing operation."));
		return false;
	}
	if ((frm.doc.refinancing_operation_type || "None") !== "None" &&
		frm.doc.refinancing_operation_type !== operation &&
		!(await new Promise(resolve => frappe.confirm(
			__("Replace the prepared refinancing operation?"),
			() => resolve(true), () => resolve(false)
		)))) return false;
	return update_receipt_preview(frm, {
		...empty_refinancing(),
		refinancing_operation_type: operation,
		debt_refinancing: frm.receipt_context.active_refinancing.name,
		...values,
	});
}

function confirm_cash_payment({ required, precision }) {
	const units = value => BigInt(value.replace(".", ""));
	const required_units = units(required);
	const scale = 10 ** precision;

	return new Promise(resolve => {
		let received = null;
		const currency = { fieldtype: "Currency", precision };
		const dialog = new frappe.ui.Dialog({
			title: __("Confirm Cash Payment"),
			fields: [
				{ ...currency, fieldname: "required", label: __("Total Amount Due"), read_only: 1, default: Number(required) },
				{ ...currency, fieldname: "received", label: __("Amount Received"), default: Number(required) },
				{ ...currency, fieldname: "change", label: __("Change to Return"), read_only: 1, default: 0 },
				{ fieldtype: "HTML", fieldname: "cash_feedback" },
			],
			primary_action_label: __("Confirm Payment"),
			primary_action() {
				if (received === null || units(received) < required_units) return;
				resolve(received);
				dialog.hide();
			},
			secondary_action_label: __("Cancel"),
			secondary_action() { dialog.hide(); },
			on_page_show() { update(); },
			onhide() { resolve(null); },
		});

		const input = dialog.get_field("received");
		const format = input.get_number_format();
		const feedback = $('<div class="text-danger" role="status"></div>');
		dialog.get_field("cash_feedback").$wrapper.append(feedback);

		const update = () => {
			received = parse_cash_input(input.$input.val(), precision, format);
			const difference = received === null ? 0n : units(received) - required_units;
			dialog.set_value("change", difference > 0n ? Number(difference) / scale : 0);
			feedback.text(received === null
				? __("Enter a valid nonnegative amount using at most {0} decimal places.", [precision])
				: difference < 0n
					? __("Amount Short: {0}", [format_number(Number(-difference) / scale, format, precision)])
					: "");
			dialog.get_primary_btn().prop("disabled", received === null || difference < 0n);
		};
		// Keep the raw monetary input for strict precision checks instead of
		// Frappe's permissive arithmetic parser and automatic rounding on blur.
		input.$input.off("change").on("input", update);
		dialog.show();
		update();
	});
}

function parse_cash_input(value, precision, format) {
	const { decimal_str, group_sep } = get_number_format_info(format);
	const separator = decimal_str || (group_sep === "." ? "," : ".");
	const [whole, fraction = "", extra] = value.trim().split(separator);
	const digits = group_sep ? whole.split(group_sep).join("") : whole;
	if (extra !== undefined || !/^[0-9]{1,12}$/.test(digits) ||
		!/^[0-9]*$/.test(fraction) || fraction.length > precision) return null;
	if (whole !== digits && format_number(Number(digits), format, 0) !== whole) return null;
	return precision ? `${digits}.${fraction.padEnd(precision, "0")}` : digits;
}
