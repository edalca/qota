// Copyright (c) 2026, Edwin Carrillo and Contributors
// For license information, please see license.txt

frappe.provide("qota.home");

(() => {
	const count = new Intl.NumberFormat();
	const percent = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 2 });
	const assetVersion = frappe.boot.developer_mode || window.dev_server ? Date.now() : window._version_number;
	let headerOwner;

	function element(tag, className, text) {
		const node = document.createElement(tag);
		if (className) node.className = className;
		if (text != null) node.textContent = text;
		return node;
	}

	function group(className, ...children) {
		const node = element("div", className);
		node.append(...children.filter(Boolean));
		return node;
	}

	function button(label, action, className = "btn btn-default btn-sm") {
		const node = element("button", className, label);
		node.type = "button";
		node.onclick = action;
		return node;
	}

	function section(title, action, className = "qota-home-section") {
		const node = element("section", className);
		const heading = group("qota-home-heading", element("h3", "", title), action);
		node.append(heading);
		return node;
	}

	function route(type, name, filters) {
		return () => {
			frappe.route_options = filters || {};
			frappe.set_route(type, name);
		};
	}

	function status(parent, text = "") {
		const node = element("p", "qota-home-status", text);
		node.setAttribute("role", "status");
		parent.append(node);
		return node;
	}

	function mount(root, workspace, refresh, leave) {
		const shadow = root.getRootNode();
		if (!shadow.querySelector("link[data-qota-home]")) {
			const css = element("link");
			css.rel = "stylesheet";
			css.href = `/assets/qota/css/module_home.css?v=${encodeURIComponent(assetVersion)}`;
			css.dataset.qotaHome = "";
			shadow.append(css);
		}
		if (shadow.host) shadow.host.classList.add("qota-home-host");
		if (!document.getElementById("qota-home-layout")) {
			const css = element("style");
			css.id = "qota-home-layout";
			css.textContent = `
				.layout-main:has(.qota-home-host) { max-width: none !important; }
				@media (max-width: 575px) {
					.qota-home-page .title-area:has(.page-indicator-pill:not(.hide)) {
						display: grid;
						gap: 1px;
						justify-items: start;
						overflow: visible;
					}
					.qota-home-page .page-title .page-indicator-pill:not(.hide) {
						display: inline-flex;
						min-width: 0;
						height: auto;
						min-height: 16px;
						margin: 0;
						padding-block: 1px;
						white-space: normal;
						line-height: 1.15;
					}
				}`;
			document.head.append(css);
		}

		const page = frappe.workspace.page;
		headerOwner?.leave?.();
		const owner = { page, workspace, leave };
		headerOwner = owner;
		page.page_head.addClass("qota-home-page");
		page.set_title(__(workspace));
		const action = page.set_secondary_action(__("Refresh"), refresh, "refresh-cw", __("Loading..."));
		action.attr("aria-label", __("Refresh"));
		page.clear_indicator();

		return {
			busy(value) {
				if (headerOwner === owner) action.prop("disabled", value);
			},
			context(text, tone = "gray") {
				if (headerOwner !== owner) return;
				if (!text) {
					page.clear_indicator();
					return;
				}
				page.set_indicator(frappe.utils.escape_html(text), tone);
				if (frappe.is_mobile()) page.indicator.text(text);
			},
		};
	}

	frappe.router.on("change", () => {
		if (!headerOwner) return;
		const [kind, name] = frappe.get_route();
		if (kind === "Workspaces" && name === headerOwner.workspace) return;
		headerOwner.leave?.();
		headerOwner.page.clear_secondary_action();
		headerOwner.page.btn_secondary.prop("disabled", false);
		headerOwner.page.clear_indicator();
		headerOwner.page.page_head.removeClass("qota-home-page");
		headerOwner = null;
	});

	function icon(name, tone) {
		const node = element("span", "qota-home-icon");
		if (tone) node.dataset.tone = tone;
		const svgNS = "http://www.w3.org/2000/svg";
		const svg = document.createElementNS(svgNS, "svg");
		svg.setAttribute("class", "icon icon-sm");
		svg.setAttribute("aria-hidden", "true");
		const symbol = document.createElementNS(svgNS, "use");
		const safeName = String(name || "").replace(/[^a-zA-Z0-9_-]/g, "");
		symbol.setAttribute("href", `/assets/frappe/icons/lucide.svg#icon-${safeName}`);
		svg.appendChild(symbol);
		node.appendChild(svg);
		node.setAttribute("aria-hidden", "true");
		return node;
	}

	function metric(label, value, { glyph, tone, action, detail, featured } = {}) {
		const classes = ["qota-home-metric", featured && "featured", action && "linked"].filter(Boolean);
		const node = action && value != null ? button(null, action, classes.join(" ")) : element("div", classes.join(" "));
		if (glyph) node.append(icon(glyph, tone));
		const title = element("span", "qota-home-label", label);
		const amount = element("strong", "qota-home-value", value ?? __("Unavailable"));
		if (value == null) amount.classList.add("unavailable");
		const text = group("qota-home-metric-text", title, amount, detail && element("small", "qota-home-detail", detail));
		node.append(text);
		return node;
	}

	function grid(columns, ...children) {
		const node = group("qota-home-grid", ...children);
		node.style.setProperty("--home-columns", columns);
		return node;
	}

	function notes() {
		return element("p", "qota-home-scope", __("Figures reflect records you can access."));
	}

	function number(value) {
		return value == null ? null : count.format(value);
	}

	function percentage(value) {
		return value == null ? null : percent.format(value);
	}

	function money(data, value) {
		return value == null ? null : format_currency(value, data.currency, data.currency_precision);
	}

	function month(value) {
		return frappe.datetime.str_to_obj(value).toLocaleDateString(frappe.boot.lang, { month: "long", year: "numeric" });
	}

	function get(method, args) {
		return frappe.xcall(method, args, "GET");
	}

	function runSection(parent, error, query, render) {
		parent.setAttribute("aria-busy", "true");
		const state = status(parent, __("Loading..."));
		return query().then((result) => {
			state.remove();
			render(result);
		}).catch(() => {
			state.textContent = error;
		}).finally(() => parent.setAttribute("aria-busy", "false"));
	}

	Object.assign(qota.home, {
		element, group, button, section, route, status, mount, icon, metric, grid, notes, number, percentage, money, month,
		get, runSection,
	});
})();
