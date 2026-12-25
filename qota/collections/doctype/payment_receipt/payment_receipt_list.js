// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

(() => {
	const DOCTYPE = "Payment Receipt";
	const SUMMARY_METHOD =
		"qota.collections.doctype.payment_receipt.payment_receipt.get_payment_receipt_list_summary";
	const CASH_SESSION_SCRIPT = "/assets/qota/js/payment_receipt_cash_session.js";
	const STATUS_FILTERS = {
		paid: [[DOCTYPE, "docstatus", "=", "1"], [DOCTYPE, "status", "=", "Paid"]],
		drafts: [[DOCTYPE, "docstatus", "=", "0"]],
		credit_applications: [
			[DOCTYPE, "docstatus", "=", "1"],
			[DOCTYPE, "status", "=", "Paid"],
			[DOCTYPE, "receipt_operation_type", "=", "Credit Application"],
		],
	};

	const cashSessionHelper = async () => {
		await frappe.require(CASH_SESSION_SCRIPT);
		return window.qota_cash_session_helper;
	};

	function filterKey(filter) {
		const [doctype, field, operator, value] = filter;
		const normalized = Array.isArray(value) ? value.map(String) : String(value);
		return JSON.stringify([doctype, field, operator, normalized]);
	}

	function keepFiltersInDialog(listview) {
		const { filter_area: area, page } = listview;
		const saved = area.get_standard_filters();
		for (const [fieldname, field] of Object.entries(page.fields_dict)) {
			if (!field.$wrapper.closest(".standard-filter-section").length) continue;
			field.$wrapper.remove();
			delete page.fields_dict[fieldname];
		}
		page.page_form.addClass("qota-receipt-filter-bar");
		// Restore saved list filters into the native filter dialog.
		area.set(saved);
	}

	class ReceiptListSummary {
		constructor(listview) {
			this.listview = listview;
			this.active = "count";
			this.quickFilters = new Map();
			this.request = 0;
			this.sessionRequest = 0;
			this.route = frappe.get_route_str();

			this.$panel = $('<section class="qota-receipt-summary">').insertBefore(listview.page.page_form);
			this.$cards = $('<div class="qota-receipt-cards" hidden>').appendTo(this.$panel);
			this.$session = $('<div class="qota-receipt-session" hidden>').appendTo(this.$panel);
			const $toolbar = $('<div class="qota-receipt-toolbar">').insertBefore(listview.page.page_form);
			this.$quick = $('<div class="qota-receipt-quick" role="group">')
				.attr("aria-label", __("Quick Filters"))
				.appendTo($toolbar);
			$toolbar.append(listview.page.page_form);
			this.buttons = {};
			for (const [key, label] of [
				["count", __("All Receipts")], ["paid", __("Paid Receipts")], ["drafts", __("Drafts")],
				["credit_applications", __("Credit Applications")], ["today", __("Today")],
			]) {
				const $button = $('<button type="button" class="btn btn-default btn-sm">')
					.append($("<span>").text(label))
					.on("click", () => this.applyQuickFilter(key))
					.appendTo(this.$quick);
				this.buttons[key] = { $button, $count: $('<span class="text-muted">').appendTo($button) };
			}
			this.renderQuickFilters();
		}

		dayFilters(field) {
			if (!this.today) return [];
			return [[DOCTYPE, field, "Between", [this.today, this.today]]];
		}

		getQuickFilter(key) {
			if (key === "today") return this.dayFilters("creation");
			if (key === "collected") return [...STATUS_FILTERS.paid, ...this.dayFilters("payment_date")];
			return STATUS_FILTERS[key] || [];
		}

		async applyQuickFilter(key) {
			if (this.applying || (!this.today && ["today", "collected"].includes(key))) return;
			const area = this.listview.filter_area;
			const native = area.filter_list;
			this.applying = true;
			area.trigger_refresh = false;
			try {
				for (const [filter, original] of this.quickFilters) {
					if (filter.field && filterKey(filter.get_value()) === original) filter.remove();
				}
				native.update_filters();
				const filters = this.getQuickFilter(key);
				const present = new Set(this.listview.get_filters_for_args().map(filterKey));
				const before = new Set(native.filters);
				await native.add_filters(filters.filter((filter) => !present.has(filterKey(filter))));
				this.quickFilters = new Map(
					native.filters.filter((filter) => filter.field && !before.has(filter))
						.map((filter) => [filter, filterKey(filter.get_value())])
				);
				this.active = key;
				this.renderQuickFilters();
			} finally {
				area.trigger_refresh = true;
				this.applying = false;
				area.refresh_list_view();
			}
		}

		renderQuickFilters(counts) {
			for (const [key, { $button, $count }] of Object.entries(this.buttons)) {
				const active = this.active === key || (key === "paid" && this.active === "collected");
				$button.toggleClass("btn-secondary", active).attr("aria-pressed", String(active));
				if (counts) $count.text(counts[key] == null ? "" : cint(counts[key]).toLocaleString());
			}
		}

		async refresh(forceDaily = false) {
			if (frappe.get_route_str() !== this.route) return;
			const filters = this.listview.get_filters_for_args();
			const filterKeys = new Set(filters.map(filterKey));
			const owned = new Set();
			for (const [filter, original] of this.quickFilters) {
				if (filter.field && filterKey(filter.get_value()) === original) owned.add(original);
			}
			if (!this.getQuickFilter(this.active).every((filter) => filterKeys.has(filterKey(filter)))) {
				this.active = "count";
			}
			this.renderQuickFilters();
			const args = JSON.parse(this.listview.last_args || "{}").args;
			const filterSignature = JSON.stringify(filters);
			const filtersChanged = filterSignature !== this.filterSignature;
			const orderChanged = this.order && args?.order_by !== this.order;
			this.order = args?.order_by;
			this.filterSignature = filterSignature;
			const baseFilters = filters.filter((filter) => !owned.has(filterKey(filter)));
			const baseSignature = JSON.stringify(baseFilters);
			this.requestedBase = baseSignature;
			const includeDaily = forceDaily || this.refreshOnReturn || !this.today ||
				(!filtersChanged && !args?.start && !orderChanged);
			if (!includeDaily && baseSignature === this.baseSignature) return;
			if (includeDaily) this.refreshSession();
			const request = ++this.request;
			try {
				const { message } = await frappe.call({
					method: SUMMARY_METHOD,
					args: {
						filters: baseSignature,
						include_daily: includeDaily ? 1 : 0,
					},
				});
				if (request !== this.request || this.requestedBase !== baseSignature ||
					frappe.get_route_str() !== this.route) return;
				this.today = message.today;
				this.currency = message.currency;
				this.precision = message.precision;
				this.baseSignature = baseSignature;
				if (message.daily) {
					this.refreshOnReturn = false;
					this.renderDaily(message.daily);
				}
				this.renderQuickFilters(message.quick_counts);
			} catch {
				if (request === this.request && frappe.get_route_str() === this.route) {
					this.renderQuickFilters({});
				}
			}
		}

		money(value) {
			return value == null ? "—" : format_currency(value, this.currency, this.precision);
		}

		card(label, icon, color, entry, quickFilter) {
			const $card = $(quickFilter ? '<button type="button">' : $("<div>"))
				.addClass("qota-receipt-card");
			if (quickFilter) $card.on("click", () => this.applyQuickFilter(quickFilter));
			const $heading = $('<span class="qota-receipt-card-label">').appendTo($card);
			$('<span class="qota-receipt-icon" aria-hidden="true">')
				.addClass(color)
				.html(frappe.utils.icon(icon, "sm"))
				.appendTo($heading);
			$("<span>").text(label).appendTo($heading);
			$('<strong class="qota-receipt-value">')
				.text(entry?.amount === undefined ? (entry?.count?.toLocaleString() ?? "—") : this.money(entry.amount))
				.appendTo($card);
			if (entry?.amount !== undefined && entry.count != null) {
				$('<span class="text-muted">')
					.text(entry.count === 1 ? __("{0} receipt", [1]) : __("{0} receipts", [entry.count.toLocaleString()]))
					.appendTo($card);
			}
			return $card;
		}

		renderDaily(data) {
			const signature = JSON.stringify([this.currency, this.precision, data]);
			if (signature === this.dailySignature) return;
			this.dailySignature = signature;
			const cards = [
				this.card(__("Collected Today"), "wallet", "green", data.total, "collected"),
				this.card(__("Cash"), "banknote", "green", data.cash),
				this.card(__("Bank Deposits"), "landmark", "blue", data.bank),
				this.card(__("Card"), "credit-card", "blue", data.card),
			];
			if (data.credit_application?.count) {
				cards.push(
					this.card(__("Credit Applications"), "repeat", "blue", data.credit_application, "credit_applications")
				);
			}
			cards.push(this.card(__("Receipts Today"), "receipt", "blue", { count: data.registered_count }, "today"));
			this.$cards.empty().append(cards).prop("hidden", false);
			this.resize();
		}

		async refreshSession() {
			const request = ++this.sessionRequest;
			try {
				const helper = await cashSessionHelper();
				const status = await helper.fetchOperatorSessionStatus();
				if (request !== this.sessionRequest || frappe.get_route_str() !== this.route) return;
				this.renderSession(status, helper);
			} catch {
				// The native Add flow still validates cash session readiness independently.
			}
		}

		renderSession(status, helper) {
			const signature = JSON.stringify(status);
			if (signature === this.sessionSignature) return;
			this.sessionSignature = signature;
			const { state, session } = status;
			this.$session.empty().prop("hidden", state === "disabled");
			if (state === "disabled") {
				this.resize();
				return;
			}
			const active = state === "open_valid";
			const stale = state === "open_stale";
			this.$session.toggleClass("qota-receipt-session-active", active);
			$('<span aria-hidden="true">')
				.html(frappe.utils.icon(active ? "lock-open" : "circle-alert", "sm"))
				.appendTo(this.$session);
			const $copy = $("<div>").appendTo(this.$session);
			$("<strong>").text(
				active ? __("Active Cash Session") : __("No Cash Session Is Open")
			).appendTo($copy);
			const notice = stale ? __(
				"Cash Session {0} was opened on {1}. Close it with a real count before opening today's session.",
				[session.name, frappe.datetime.str_to_user(session.opened_date)]
			) : "";
			const description = active
				? __("{0} · Opened {1} · Operator {2}", [
					session.collection_point_name,
					frappe.datetime.str_to_user(session.opened_at),
					frappe.session.user_fullname || frappe.session.user,
				])
				: notice || status.reason || __("To record new payment receipts, open a Cash Session.");
			$('<div class="text-muted">').text(description).appendTo($copy);
			if (this.listview.can_create && (active || stale || state === "none")) {
				const label = active ? __("Close Cash Session") :
					stale ? __("Close Previous Cash Session") : __("Open Cash Session");
				const $action = $('<button type="button" class="btn btn-default btn-sm">')
					.toggleClass("btn-primary", state === "none")
					.toggleClass("btn-default", state !== "none")
					.text(label)
					.on("click", async () => {
						$action.prop("disabled", true);
						try {
							const changed = session
								? await helper.showCloseCashSessionDialog(session.name, notice)
								: await helper.showOpenCashSessionDialog(status);
							if (changed) await this.refresh(true);
						} finally {
							$action.prop("disabled", false);
						}
					})
					.appendTo(this.$session);
			}
			this.resize();
		}

		resize() {
			if (this.listview.$result.is(":visible")) this.listview.set_result_height();
		}
	}

	frappe.listview_settings[DOCTYPE] = {
		add_fields: ["status", "receipt_operation_type", "mode_of_payment", "payment_date", "total_to_pay", "cash_session"],
		hide_name_filter: true,

		get_indicator(doc) {
			if (doc.status === "Paid" && doc.receipt_operation_type === "Credit Application") {
				return [__("Credit Application"), "blue", "receipt_operation_type,=,Credit Application"];
			}
			if (doc.status === "Paid") return [__("Paid"), "green", "status,=,Paid"];
			if (doc.status === "Cancelled" || doc.docstatus === 2) {
				return [__("Cancelled", null, "Payment Receipt"), "red", "status,=,Cancelled"];
			}
			return [__("Draft"), "orange", "status,=,Draft"];
		},

		onload(listview) {
			frappe.require("/assets/qota/css/payment_receipt_list.css");
			keepFiltersInDialog(listview);
			const summary = new ReceiptListSummary(listview);
			listview.receipt_summary = summary;
			frappe.router.on("change", () => {
				if (frappe.get_route_str() === summary.route) return;
				// The native list throttles identical refreshes for three seconds.
				listview.last_args = null;
				summary.refreshOnReturn = true;
			});
			if (!listview.can_create) return;
			const makeNewDoc = listview.make_new_doc.bind(listview);
			let checkingSession = false;
			listview.make_new_doc = async (...args) => {
				if (checkingSession) return;
				checkingSession = true;
				const route = frappe.get_route_str();
				try {
					const helper = await cashSessionHelper();
					const { allowed, notice } = await helper.checkNewReceiptSession();
					if (frappe.get_route_str() !== route) return;
					if (allowed) return await makeNewDoc(...args);
					frappe.msgprint(notice);
				} finally {
					checkingSession = false;
					if (frappe.get_route_str() === route) listview.receipt_summary.refreshSession();
				}
			};
		},

		refresh(listview) {
			listview.receipt_summary?.refresh();
		},
	};
})();
