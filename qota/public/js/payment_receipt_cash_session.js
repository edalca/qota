// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

(() => {
	const CASH_SESSION_API = "qota.treasury.doctype.cash_session.cash_session";

	function denominationLabel(row, currency, precision) {
		const kind = { Bill: __("Bill"), Coin: __("Coin") }[row.denomination_type];
		const amount = format_currency(row.denomination_value, currency, precision);
		return kind ? `${kind} (${amount})` : amount;
	}

	async function fetchOperatorSessionStatus() {
		const { message } = await frappe.call({
			method: `${CASH_SESSION_API}.get_operator_cash_session_status`,
			type: "GET",
		});
		return message;
	}

	async function showOpenCashSessionDialog(statusInfo) {
		const points = statusInfo.available_points || [];
		if (!points.length) {
			frappe.msgprint({
				title: __("Cash Session Required"),
				indicator: "orange",
				message: statusInfo.reason || __("No authorized Collection Point is ready to open a Cash Session."),
			});
			return false;
		}

		const pointOptions = points.map((p) => ({
			value: p.name,
			label: `${p.name} — ${p.point_name}`,
		}));
		const defaultPoint = points[0].name;

		const { message } = await frappe.call({
			method: `${CASH_SESSION_API}.get_cash_session_opening_context`,
			type: "GET",
			args: { collection_point: defaultPoint },
		});
		return new Promise((resolve) => renderOpeningDialog(pointOptions, defaultPoint, message, resolve));
	}

	function renderOpeningDialog(pointOptions, selectedPoint, currentCtx, finish) {
		let continuing = false;

		const buildFields = (ctx) => {
			const isDenom = ctx.opening_count_mode === "By Denomination";
			const precision = ctx.currency_precision ?? 2;
			const fields = [
				{
					fieldname: "collection_point",
					fieldtype: "Select",
					label: __("Collection Point"),
					options: pointOptions,
					default: ctx.collection_point || selectedPoint,
					reqd: 1,
				},
				{
					fieldname: "expected_opening_cash",
					fieldtype: "Currency",
					label: __("Expected Opening Cash"),
					default: flt(ctx.expected_opening_cash),
					precision,
					read_only: 1,
				},
			];

			if (isDenom) {
				(ctx.denominations || []).forEach((d, idx) => {
					fields.push({
						fieldname: `denom_${idx}`,
						fieldtype: "Int",
						label: denominationLabel(d, ctx.currency, precision),
						default: 0,
					});
				});
				fields.push({
					fieldname: "counted_opening_cash",
					fieldtype: "Currency",
					label: __("Counted Opening Cash"),
					default: 0,
					precision,
					read_only: 1,
				});
			} else {
				fields.push({
					fieldname: "counted_opening_cash",
					fieldtype: "Currency",
					label: __("Counted Opening Cash"),
					default: flt(ctx.expected_opening_cash),
					precision,
					reqd: 1,
				});
			}

			fields.push(
				{
					fieldname: "opening_difference",
					fieldtype: "Currency",
					label: __("Opening Difference"),
					default: isDenom ? -flt(ctx.expected_opening_cash) : 0,
					precision,
					read_only: 1,
				},
				{
					fieldname: "opening_difference_reason",
					fieldtype: "Small Text",
					label: __("Difference Reason (Required if Difference != 0)"),
				},
				{
					fieldname: "notes",
					fieldtype: "Small Text",
					label: __("Notes"),
				}
			);
			return fields;
		};

		const dialog = new frappe.ui.Dialog({
			title: __("Open Cash Session"),
			fields: buildFields(currentCtx),
			onhide() {
				if (!continuing) finish(false);
			},
			primary_action_label: __("Open Session"),
			primary_action(values) {
				const isDenom = currentCtx.opening_count_mode === "By Denomination";
				let denomPayload = null;
				let countedVal = flt(values.counted_opening_cash);
				if (isDenom) {
					const rows = [];
					let sum = 0;
					(currentCtx.denominations || []).forEach((d, idx) => {
						const qty = cint(values[`denom_${idx}`] || 0);
						sum += qty * flt(d.denomination_value);
						rows.push({ denomination: d.name, quantity: qty });
					});
					countedVal = sum;
					denomPayload = JSON.stringify(rows);
				}
				const diff = flt(countedVal - flt(currentCtx.expected_opening_cash), currentCtx.currency_precision ?? 2);
				if (Math.abs(diff) > 0 && !(values.opening_difference_reason || "").trim()) {
					frappe.msgprint(__("Provide a Difference Reason when counted cash differs from expected cash."));
					return;
				}
				dialog.get_primary_btn().prop("disabled", true);
				frappe.call({
					method: `${CASH_SESSION_API}.open_cash_session`,
					type: "POST",
					args: {
						collection_point: values.collection_point,
						counted_opening_cash: countedVal,
						opening_denominations: denomPayload,
						opening_difference_reason: values.opening_difference_reason || "",
						notes: values.notes || "",
					},
					freeze: true,
					freeze_message: __("Opening Cash Session..."),
					callback(res) {
						if (!res.exc && res.message) {
							continuing = true;
							dialog.hide();
							frappe.show_alert({
								message: __("Cash Session {0} opened.", [res.message.name]),
								indicator: "green",
							});
							finish(true);
						}
					},
					always() {
						dialog.get_primary_btn().prop("disabled", false);
					},
				});
			},
		});

		const shown = new Promise((resolve) => dialog.$wrapper.one("shown.bs.modal", resolve));
		const wireCalculations = () => {
			const isDenom = currentCtx.opening_count_mode === "By Denomination";
			const precision = currentCtx.currency_precision ?? 2;
			const recompute = () => {
				let counted = flt(dialog.get_value("counted_opening_cash"));
				if (isDenom) {
					counted = 0;
					(currentCtx.denominations || []).forEach((d, idx) => {
						counted += cint(dialog.get_value(`denom_${idx}`) || 0) * flt(d.denomination_value);
					});
					dialog.set_value("counted_opening_cash", flt(counted, precision));
				}
				const diff = flt(counted - flt(currentCtx.expected_opening_cash), precision);
				dialog.set_value("opening_difference", diff);
			};

			if (isDenom) {
				(currentCtx.denominations || []).forEach((_d, idx) => {
					const f = dialog.get_field(`denom_${idx}`);
					if (f && f.$input) f.$input.on("input change", recompute);
				});
			} else {
				const f = dialog.get_field("counted_opening_cash");
				if (f && f.$input) f.$input.on("input change", recompute);
			}

			const cpField = dialog.get_field("collection_point");
			if (cpField && cpField.$input) {
				cpField.$input.on("change", async () => {
					await shown;
					const chosen = dialog.get_value("collection_point");
					if (continuing || !dialog.$wrapper.hasClass("show") ||
						!chosen || chosen === currentCtx.collection_point) return;
					continuing = true;
					const hidden = new Promise((resolve) => dialog.$wrapper.one("hidden.bs.modal", resolve));
					dialog.hide();
					await hidden;
					try {
						const { message } = await frappe.call({
							method: `${CASH_SESSION_API}.get_cash_session_opening_context`,
							type: "GET",
							args: { collection_point: chosen },
						});
						renderOpeningDialog(pointOptions, chosen, message, finish);
					} catch {
						finish(false);
					}
				});
			}
		};

		dialog.show();
		wireCalculations();
	}

	async function showCloseCashSessionDialog(sessionName, staleNotice) {
		const { message: ctx } = await frappe.call({
			method: `${CASH_SESSION_API}.get_cash_session_closing_context`,
			type: "GET",
			args: { session_name: sessionName },
		});
		return new Promise((finish) => {
			if (!ctx.can_close_ordinary) {
				frappe.msgprint(__("You are not authorized to close Cash Session {0}.", [sessionName]));
				finish(false);
				return;
			}
			let closed = false;
			const isDenom = ctx.closing_count_mode === "By Denomination";
			const precision = ctx.currency_precision ?? 2;
			const fields = [];

			if (staleNotice) {
				fields.push({
					fieldname: "stale_info",
					fieldtype: "Small Text",
					label: __("Daily Validity Notice"),
					default: staleNotice,
					read_only: 1,
				});
			}

			fields.push(
				{
					fieldname: "session_label",
					fieldtype: "Data",
					label: __("Cash Session"),
					default: `${ctx.session_name} (${ctx.collection_point})`,
					read_only: 1,
				},
				{
					fieldname: "expected_closing_cash",
					fieldtype: "Currency",
					label: __("Expected Closing Cash"),
					default: flt(ctx.expected_closing_cash),
					precision,
					read_only: 1,
				}
			);

			if (isDenom) {
				(ctx.denominations || []).forEach((d, idx) => {
					fields.push({
						fieldname: `denom_${idx}`,
						fieldtype: "Int",
						label: denominationLabel(d, ctx.currency, precision),
						default: 0,
					});
				});
				fields.push({
					fieldname: "counted_closing_cash",
					fieldtype: "Currency",
					label: __("Counted Closing Cash"),
					default: 0,
					precision,
					read_only: 1,
				});
			} else {
				fields.push({
					fieldname: "counted_closing_cash",
					fieldtype: "Currency",
					label: __("Counted Closing Cash"),
					default: flt(ctx.expected_closing_cash),
					precision,
					reqd: 1,
				});
			}

			fields.push(
				{
					fieldname: "closing_difference",
					fieldtype: "Currency",
					label: __("Closing Difference"),
					default: isDenom ? -flt(ctx.expected_closing_cash) : 0,
					precision,
					read_only: 1,
				},
				{
					fieldname: "closing_difference_reason",
					fieldtype: "Small Text",
					label: __("Difference Reason (Required if Difference != 0)"),
				},
				{
					fieldname: "notes",
					fieldtype: "Small Text",
					label: __("Closing Notes"),
				}
			);

			const dialog = new frappe.ui.Dialog({
				title: __("Close Cash Session {0}", [sessionName]),
				fields,
				onhide() {
					if (!closed) finish(false);
				},
				primary_action_label: __("Close Session"),
				primary_action(values) {
					let denomPayload = null;
					let countedVal = flt(values.counted_closing_cash);
					if (isDenom) {
						const rows = [];
						let sum = 0;
						(ctx.denominations || []).forEach((d, idx) => {
							const qty = cint(values[`denom_${idx}`] || 0);
							sum += qty * flt(d.denomination_value);
							rows.push({ denomination: d.name, quantity: qty });
						});
						countedVal = sum;
						denomPayload = JSON.stringify(rows);
					}
					const diff = flt(countedVal - flt(ctx.expected_closing_cash), precision);
					if (Math.abs(diff) > 0 && !(values.closing_difference_reason || "").trim()) {
						frappe.msgprint(__("Provide a Difference Reason when counted cash differs from expected cash."));
						return;
					}
					dialog.get_primary_btn().prop("disabled", true);
					frappe.call({
						method: `${CASH_SESSION_API}.close_session`,
						type: "POST",
						args: {
							session_name: sessionName,
							counted_closing_cash: countedVal,
							closing_denominations: denomPayload,
							closing_difference_reason: values.closing_difference_reason || "",
							notes: values.notes || "",
						},
						freeze: true,
						freeze_message: __("Closing Cash Session..."),
						callback(res) {
							if (!res.exc && res.message) {
								closed = true;
								dialog.hide();
								frappe.show_alert({
									message: __("Cash Session {0} closed.", [sessionName]),
									indicator: "green",
								});
								finish(true);
							}
						},
						always() {
							dialog.get_primary_btn().prop("disabled", false);
						},
					});
				},
			});

			dialog.show();

			const recompute = () => {
				let counted = flt(dialog.get_value("counted_closing_cash"));
				if (isDenom) {
					counted = 0;
					(ctx.denominations || []).forEach((d, idx) => {
						counted += cint(dialog.get_value(`denom_${idx}`) || 0) * flt(d.denomination_value);
					});
					dialog.set_value("counted_closing_cash", flt(counted, precision));
				}
				dialog.set_value("closing_difference", flt(counted - flt(ctx.expected_closing_cash), precision));
			};

			if (isDenom) {
				(ctx.denominations || []).forEach((_d, idx) => {
					const f = dialog.get_field(`denom_${idx}`);
					if (f && f.$input) f.$input.on("input change", recompute);
				});
			} else {
				const f = dialog.get_field("counted_closing_cash");
				if (f && f.$input) f.$input.on("input change", recompute);
			}
		});
	}

	async function checkNewReceiptSession() {
		const status = await fetchOperatorSessionStatus();
		if (status.state === "disabled" || status.state === "open_valid") return { allowed: true };

		let message = status.reason;
		if (status.state === "open_stale" && status.session) {
			message = __(
				"Cash Session {0} at {1} was opened on {2} (prior to today {3}). Close that session with a real cash count and open a new session for today before recording payments.",
				[
					status.session.name,
					status.session.collection_point,
					status.session.opened_date,
					status.institutional_today,
				]
			);
		} else if (status.state === "none") {
			message = __("You do not have an open Cash Session. To record a payment receipt, use the Open Cash Session button.");
		}

		return {
			allowed: false,
			notice: {
				title: __("Cash Session Required"),
				indicator: "blue",
				message: message || __("An active current-day Cash Session is required to record payments."),
			},
		};
	}

	window.qota_cash_session_helper = {
		fetchOperatorSessionStatus,
		showOpenCashSessionDialog,
		showCloseCashSessionDialog,
		checkNewReceiptSession,
	};
})();
