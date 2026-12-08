// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

frappe.provide("qota.treasury");

qota.treasury.render_monitor = function (root_element) {
	const root = root_element.querySelector(".qota-treasury-monitor");
	const title = root.querySelector("h2");
	const status = root.querySelector("[role=status]");
	const grid = root.querySelector(".qota-treasury-monitor-grid");
	const pending = __("Loading...");
	title.textContent = __("Treasury Monitor");
	status.textContent = pending;

	const cards = [
		["available_collection_points", "money"],
		["available_main_cash", "money"],
		["available_bank_accounts", "money"],
		["reserved_for_transfers", "money"],
		["pending_advances", "money"],
		["reserved_cash", "money"],
		["pending_shortages", "money"],
		["pending_surpluses", "money", "impaired_reserves"],
		["pending_transfers", "count"],
		["open_sessions", "count"],
		["pending_verifications", "count", "pending_verification_amount"],
		["overdue_advances", "money", "overdue_advance_count"],
	];

	function render(data) {
		title.textContent = data.title;
		status.textContent = data.message || data.enablement_cycle || "";
		const fragment = document.createDocumentFragment();
		const format = (value, kind) => kind === "money"
			? format_currency(value, data.currency, data.currency_precision)
			: new Intl.NumberFormat().format(value);

		for (const [name, kind, secondary] of cards) {
			if (!Object.hasOwn(data.metrics, name)) continue;

			const card = document.createElement("article");
			card.className = "qota-treasury-monitor-card";
			const label = document.createElement("h3");
			label.textContent = data.labels[name];
			const number = document.createElement("p");
			number.className = "qota-treasury-monitor-value";
			number.textContent = format(data.metrics[name], kind);
			card.append(label, number);

			if (secondary && Object.hasOwn(data.metrics, secondary)) {
				const supplemental = document.createElement("small");
				const secondaryKind = secondary === "overdue_advance_count" ? "count" : "money";
				supplemental.textContent = `${data.labels[secondary]} · ${format(data.metrics[secondary], secondaryKind)}`;
				card.appendChild(supplemental);
			}

			if (name === "open_sessions" && data.open_sessions_action) {
				const button = document.createElement("button");
				button.type = "button";
				button.className = "btn btn-default btn-xs";
				button.textContent = data.open_sessions_action;
				button.onclick = () => {
					frappe.route_options = { status: "Open" };
					frappe.set_route("List", "Cash Session");
				};
				card.appendChild(button);
			}

			fragment.appendChild(card);
		}

		grid.replaceChildren(fragment);
		if (!data.message && !grid.childElementCount) {
			status.textContent = __("No Treasury data available with your permissions.");
		}
	}

	frappe.call({
		method: "qota.treasury.report.monitor.get_treasury_monitor",
		type: "GET",
	}).then(({ message }) => render(message)).catch(() => {
		status.textContent = __("Treasury data could not be loaded.");
	});
};
