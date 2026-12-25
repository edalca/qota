// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

qota.home.collections = function (root) {
	const { element, group, section, button, route, icon, metric, grid, number, money, get, runSection } = qota.home;
	const list = (doctype, filters) => route("List", doctype, filters);
	const shell = group("qota-home-sections");
	root.replaceChildren(shell);
	const header = qota.home.mount(root, "Collection", refresh);

	function render(data) {
		const { metrics: values, reports, today, month_start: monthStart } = data;
		header.context(__("Period {0}", [qota.home.month(monthStart)]));
		function report(name, filters) {
			return reports.includes(name) ? route("query-report", name, filters) : null;
		}
		const paid = { docstatus: 1, status: "Paid" };
		const daily = (from) => report("Daily Collection", { from_date: from, to_date: today }) ||
			list("Payment Receipt", { ...paid, payment_date: ["between", [from, today]] });
		const debt = { docstatus: ["!=", 2], outstanding_amount: [">", 0] };
		const aging = report("Aging Report", { to_date: today });
		const overdue = list("Debt Ledger Entry", { ...debt, due_date: ["<", today] });
		const activeRefinancings = { docstatus: 1, status: "Active" };
		const refinancing = list("Debt Refinancing", activeRefinancings);
		const m = (key, title, glyph, action, tone, options = {}) =>
			metric(title, money(data, values[key]), { glyph, action, tone, ...options });

		const collections = section(__("Collections Received"));
		collections.append(grid(3,
			m("today", __("Collected Today"), "banknote", daily(today), "good", { featured: true }),
			m("month", __("Collected This Month"), "calendar-days", daily(monthStart), "info"),
			m("receivable", __("Total Receivable"), "coins", aging || list("Debt Ledger Entry", debt), null, { featured: true }),
		));

		const portfolio = section(__("Receivables Portfolio"));
		portfolio.append(grid(3,
			m("historical_debt", __("Historical Debt"), "history", aging, "info"),
			m("current_debt", __("Not Yet Due"), "files", aging, "info"),
			m("overdue_debt", __("Overdue Debt"), "triangle-alert", overdue, values.overdue_debt > 0 ? "alert" : null),
			m("refinanced_principal", __("Outstanding Refinanced Principal"), "refresh-cw", refinancing, "info",
				{ detail: __("Issued and unissued principal") }),
		));

		const balances = section(__("Subscriber Advances"),
			frappe.model.can_read("Advance Operation") && button(__("Advance Operations"), list("Advance Operation")));
		const lots = { entry_kind: "Credit", is_reversed: 0, movement_type: ["!=", "Reversal"], remaining_amount: [">", 0] };
		balances.append(grid(2,
			m("monthly_advances", __("Available Monthly Advances"), "layers",
				report("Advance Payments") || list("Advance Ledger Entry", lots), "info"),
			m("available_credit", __("Available Credit"), "wallet",
				report("Advances and Surpluses") || list("Advance Ledger Entry", { ...lots, balance_type: "Available Credit" }), "info"),
		));

		const operations = section(__("Pending Operations"));
		const table = element("table", "qota-home-table qota-home-operation-table");
		table.setAttribute("aria-label", __("Pending Operations"));
		const heading = table.createTHead().insertRow();
		for (const [label, css] of [
			[__("Operation"), ""], [__("Quantity"), "qota-home-amount"], [__("Operation Amount"), "qota-home-amount"],
		]) {
			const column = element("th", css, label);
			column.scope = "col";
			heading.append(column);
		}
		const rows = table.createTBody();
		appendOperation(__("Bank Deposits Pending Verification"), "landmark", "warning", "pending_bank_deposits",
			"pending_bank_deposit_amount", "Bank Deposit", { docstatus: 1, status: "Pending Verification" });
		appendOperation(__("Active Refinancings"), "refresh-cw", "info", "active_refinancings",
			"refinanced_principal", "Debt Refinancing", activeRefinancings);
		appendOperation(__("Overdue Installments"), "calendar-clock", values.overdue_installments > 0 ? "alert" : "warning",
			"overdue_installments", "overdue_installment_amount", "Debt Ledger Entry", {
				...debt, due_date: ["<", today], entry_type: "Refinancing Installment",
			});
		operations.append(group("qota-home-operation-scroll", table));
		shell.replaceChildren(collections, portfolio, balances, operations, qota.home.notes());

		function appendOperation(label, glyph, tone, quantity, amount, doctype, filters) {
			const row = rows.insertRow();
			const title = element("th", "qota-home-operation-name");
			title.scope = "row";
			const name = element(values[quantity] == null ? "span" : "a", "", label);
			if (values[quantity] != null) {
				name.href = frappe.utils.generate_route({ type: "DocType", name: doctype,
					doc_view: "List", route_options: filters });
				name.addEventListener("click", (event) => {
					if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
					event.preventDefault();
					list(doctype, filters)();
				});
			}
			title.append(group("qota-home-operation-label", icon(glyph, tone), name));
			row.append(title);
			const count = row.insertCell();
			count.className = "qota-home-amount";
			count.textContent = number(values[quantity]) ?? __("Unavailable");
			const value = row.insertCell();
			value.className = "qota-home-amount";
			value.textContent = money(data, values[amount]) ?? __("Unavailable");
		}
	}

	function refresh() {
		header.busy(true);
		shell.replaceChildren();
		runSection(shell, __("Collections data could not be loaded."), () => get("qota.collections.home.get_home"), render)
			.finally(() => header.busy(false));
	}
	refresh();
};
