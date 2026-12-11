// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

frappe.provide("qota.treasury");

qota.treasury.render_monitor = function (root) {
	const { element, group, button, route } = qota.home;
	const list = (doctype, filters) => route("List", doctype, filters);
	const section = (title, action) => qota.home.section(title, action, "tm-section");
	const count = new Intl.NumberFormat();
	const percentage = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2, style: "percent" });
	const header = qota.home.mount(root, "Treasury", load);
	const sections = element("div", "tm-sections");
	root.replaceChildren();
	const status = qota.home.status(root, __("Loading..."));
	root.append(sections);

	function render(data) {
		const state = data.enabled ? __("Treasury Enabled") : __("Treasury Disabled");
		const cycleLabel = data.enablement_cycle && __("Cycle {0}", [data.enablement_cycle]);
		header.context([state, cycleLabel].filter(Boolean).join(" · "), data.enabled ? "green" : "gray");
		const { metrics, labels } = data;
		const cycle = { enablement_cycle: data.enablement_cycle };
		const money = (value) => format_currency(value, data.currency, data.currency_precision);
		const has = (key) => Object.hasOwn(metrics, key);
		const fragment = document.createDocumentFragment();

		function metric(key, { label = labels[key], isCount, secondary, action, attention } = {}) {
			if (!has(key)) return null;
			const node = action ? button(null, action, "tm-metric tm-link") : element("div", "tm-metric");
			node.append(
				element("span", "tm-label", label),
				element("strong", "tm-value" + (attention && Number(metrics[key]) > 0 ? " tm-alert" : ""),
					isCount ? count.format(metrics[key]) : money(metrics[key]))
			);
			if (secondary) node.append(element("small", "tm-secondary", secondary));
			return node;
		}

		if (has("total_available")) {
			const viewMovements = list("Treasury Ledger Entry", cycle);
			const availability = section(__("Funds Availability"), button(__("View Movements"), viewMovements));
			availability.append(group(
				"tm-availability",
				metric("total_available"), metric("available_collection_points"),
				metric("available_main_cash"), metric("available_bank_accounts")
			));
			fragment.append(availability);
		}

		const viewPending = list("Fund Advance", { ...cycle, docstatus: 1, pending_amount: [">", 0] });
		const operations = group(
			"tm-operations",
			metric("pending_transfers", {
				isCount: true, attention: true,
				action: list("Treasury Transfer", { ...cycle, status: "Pending Receipt" }),
			}),
			metric("open_sessions", { isCount: true, action: list("Cash Session", { ...cycle, status: "Open" }) }),
			metric("pending_verifications", {
				isCount: true, attention: true,
				secondary: Number(metrics.pending_verification_amount) > 0
					? money(metrics.pending_verification_amount) : null,
				action: list("Payment Verification", { status: "Pending" }),
			}),
			metric("reserved_cash", {
				action: list("Treasury Ledger Entry", {
					...cycle,
					movement_type: ["in", [
						"Combined Payment Cash Reserve", "Combined Payment Reserve Release", "Combined Rejection Reserve Release",
						"Receipt Cancellation Custodial Hold", "Custodial Reapplication Release", "Custodial Refund",
					]],
				}),
			}),
			metric("reserved_for_transfers", {
				action: has("pending_transfers")
					? list("Treasury Transfer", { ...cycle, status: "Pending Receipt" })
					: list("Treasury Ledger Entry", { ...cycle, transfer_reserve_delta: ["!=", 0] }),
			}),
			metric("pending_advances", { label: __("Pending Fund Advances"), action: viewPending })
		);
		if (operations.childElementCount) {
			const pending = section(__("Pending Operations"));
			pending.append(operations);
			fragment.append(pending);
		}

		if (has("pending_advances")) {
			const advances = section(__("Fund Advances"), button(__("View Fund Advances"), viewPending));
			advances.append(
				group("tm-summary tm-advance-summary",
					metric("pending_advances", { label: __("Total Pending Settlement") }),
					metric("overdue_advances", { attention: true,
						secondary: metrics.overdue_advance_count > 0
							? __("{0} overdue fund advances", [count.format(metrics.overdue_advance_count)]) : null,
					})),
				element("h4", "", __("Capacity by Cash Origin")),
				capacityTable(data.capacity, money),
				element("p", "tm-note", __(
					"Capacity is the maximum outstanding amount each cash origin may hold. It differs from available cash."
				))
			);
			fragment.append(advances);
		}

		if (has("pending_shortages") || has("impaired_reserves")) {
			const action = has("pending_shortages")
				? button(__("View Reconciliations"), list("Treasury Reconciliation Item", cycle)) : null;
			const reconciliation = section(__("Reconciliation"), action);
			const state = data.reconciliation_clear
				? element("span", "tm-badge tm-good", __("No Pending Differences"))
				: data.reconciliation_pending
					? element("span", "tm-badge tm-attention", __("Pending Reconciliation")) : null;
			reconciliation.append(group(
				"tm-summary tm-reconciliation",
				metric("pending_shortages", { attention: true }), metric("pending_surpluses", { attention: true }),
				metric("impaired_reserves", { attention: true }), state
			));
			fragment.append(reconciliation);
		}
		if (fragment.childElementCount) fragment.append(qota.home.notes());
		sections.replaceChildren(fragment);
		status.textContent = data.message
			|| (!sections.childElementCount ? __("No Treasury data available with your permissions.") : "");
	}

	function capacityTable(origins, money) {
		if (!origins.length) return element("p", "tm-note", __("No cash origins with configured or outstanding fund advances."));
		const scroll = element("div", "tm-table-scroll");
		scroll.tabIndex = 0;
		scroll.setAttribute("role", "region");
		scroll.setAttribute("aria-label", __("Capacity by Cash Origin"));
		const table = element("table", "tm-table");
		const head = table.createTHead().insertRow();
		for (const label of [
			__("Origin"), __("Authorized Limit"), __("Outstanding Balance"), __("Remaining Capacity"), __("Utilization"),
		]) {
			const column = element("th", "", label);
			column.scope = "col";
			head.append(column);
		}
		const body = table.createTBody();
		for (const origin of origins) {
			const row = body.insertRow();
			const name = element("a", "", origin.label);
			name.href = frappe.utils.get_form_link(origin.doctype, origin.name);
			const originCell = row.insertCell();
			originCell.append(name);
			for (const [applies, label, type] of [
				[!origin.enabled, __("Disabled"), ""],
				[origin.over_limit, __("Limit Exceeded"), "tm-attention"],
				[origin.no_capacity && !origin.over_limit, __("No Capacity"), ""],
			]) {
				if (applies) originCell.append(element("span", "tm-badge " + type, label));
			}
			for (const value of [origin.limit, origin.outstanding, origin.remaining]) {
				row.insertCell().textContent = value == null ? "—" : money(value);
			}
			const utilization = row.insertCell();
			if (origin.utilization == null) {
				utilization.textContent = "—";
				continue;
			}
			const progress = element("progress", origin.over_limit ? "tm-attention" : "");
			progress.max = 100;
			progress.value = Number(origin.utilization);
			progress.setAttribute("aria-label", __("Utilization"));
			const percent = percentage.format(Number(origin.utilization) / 100);
			const label = origin.over_limit && percent === percentage.format(1) ? "> " + percent : percent;
			progress.setAttribute("aria-valuetext", label);
			utilization.append(group("tm-utilization", element("span", "", label), progress));
		}
		scroll.append(table);
		return scroll;
	}

	async function load() {
		header.busy(true);
		status.textContent = __("Loading...");
		root.setAttribute("aria-busy", "true");
		try {
			const { message } = await frappe.call({
				method: "qota.treasury.report.monitor.get_treasury_monitor",
				type: "GET",
			});
			render(message);
		} catch {
			sections.replaceChildren();
			header.context(null);
			status.textContent = __("Treasury data could not be loaded.");
		} finally {
			root.setAttribute("aria-busy", "false");
			header.busy(false);
		}
	}

	load();
};
