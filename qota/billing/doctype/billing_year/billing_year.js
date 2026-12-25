// Copyright (c) 2026, Edwin Carrillo and contributors
// For license information, please see license.txt

function summary_html(summary) {
	const fmt = (field) => {
		const amount = summary.totals[field];
		if (amount === null) {
			const known = summary.breakdown?.known;
			return known
				? __("Partial information ({0})", [format_currency(known[field], summary.currency, summary.precision)])
				: __("Not available");
		}
		return format_currency(amount ?? 0, summary.currency, summary.precision);
	};
	const counts = summary.breakdown?.counts || {};
	const missing = (counts.Unavailable || 0) + (counts.Partial || 0);
	return [
		__("Coverage through {0}", [frappe.datetime.str_to_user(summary.end)]),
		__("Periods examined: {0}", [summary.periods.length]),
		__("Contracts examined: {0}", [summary.contracts]),
		__("Bills: {0}", [summary.counts.Billed || 0]),
		__("Excluded periods: {0}", [summary.counts.Excluded || 0]),
		__("Periods without charge: {0}", [summary.counts["Resolved Without Charge"] || 0]),
		...(missing ? [__("Bills without a complete breakdown: {0}", [missing])] : []),
		__("Gross Services Total") + " · " + fmt("gross"),
		__("Service Total") + " · " + fmt("net"),
		__("Discounts") + " · " + fmt("discounts"),
		__("Refinancing Installments") + " · " + fmt("installments"),
		__("Adjustments") + " · " + fmt("adjustments"),
		__("Waivers") + " · " + fmt("waivers"),
	].join("<br>");
}

async function review_year(frm, offset = 0) {
	const name = frm.doc.name;
	const { summary, issues, revision } = await frappe.xcall("qota.billing.utils.review_billing_year", { name, offset });
	const dialog = new frappe.ui.Dialog({ title: __("Close Billing Year") + " · " + name, fields: [
		{ fieldname: "result", fieldtype: "HTML" },
	] });
	const result = dialog.fields_dict.result.$wrapper.html(summary_html(summary));
	if (summary.blockers) {
		$("<h5 class='text-danger mt-3'>").text(__("Blocking issues: {0}", [summary.blockers])).appendTo(result);
		for (const issue of issues) {
			const row = $("<p>").text([issue.period, issue.reason].filter(Boolean).join(" · ") + " ").appendTo(result);
			if (issue.contract) row.append(frappe.utils.get_form_link("Service Contract", issue.contract, true));
		}
		if (offset + issues.length < summary.blockers) {
			dialog.set_primary_action(__("Next"), () => {
				dialog.hide();
				review_year(frm, offset + issues.length);
			});
		}
	} else {
		await frm.reload_doc();
		dialog.set_primary_action(__("Close Billing Year"), () => {
			frappe.confirm(__("Permanently close billing year {0}? This cannot be undone.", [name]), async () => {
				await frappe.xcall("qota.billing.utils.close_billing_year", { name, revision, confirmed: 1 });
				dialog.hide();
				await frm.reload_doc();
			});
		});
	}
	dialog.show();
}

frappe.ui.form.on("Billing Year", {
	refresh(frm) {
		if (frm.is_new()) return;
		if (frm.doc.is_closed) {
			frm.disable_save();
			frm.set_intro(frm.doc.closed_at ? __("Closed") : __("Legacy closure without formal evidence."), "blue");
			if (frm.doc.closure_snapshot) {
				frm.add_custom_button(__("Closure Snapshot"), () => {
					frappe.msgprint(summary_html(JSON.parse(frm.doc.closure_snapshot).summary));
				});
			}
		} else if (!frm.is_dirty() && frm.perm[0]?.write && frm.perm[1]?.write) {
			frm.add_custom_button(__("Close Billing Year"), () => review_year(frm));
		}
	},
});
