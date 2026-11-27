# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import (
    flt,
    today,
    getdate,
    get_datetime,
    add_months,
    format_date,
    nowdate,
    add_days
)
from datetime import date

from qota.governance.contract_closure import get_currency_quantum, to_decimal


class PaymentReceipt(Document):
    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF
        from qota.billing.doctype.payment_receipt_item.payment_receipt_item import PaymentReceiptItem

        amended_from: DF.Link | None
        current_debt: DF.Currency
        edit_posting_date: DF.Check
        full_name: DF.Data | None
        mode_of_payment: DF.Literal["Cash", "Bank Transfer", "Check", "Credit Card"]
        payment_date: DF.Datetime
        payment_items: DF.Table[PaymentReceiptItem]
        premises: DF.Link | None
        reference_no: DF.Data | None
        remarks: DF.SmallText | None
        service_contract: DF.Link
        status: DF.Literal["Draft", "Paid", "Cancelled"]
        subscriber: DF.Link | None
        total_pending: DF.Currency
        total_to_pay: DF.Currency
        unallocated_amount: DF.Currency
    # end: auto-generated types

    def validate(self):
        self.calculate_totals()
        self.status_update()
        self.validate_payment_sequence()
        self.validate_reconnection_fee_eligibility()

    def validate_payment_sequence(self):
        """
        Ensures that no billing periods are skipped.
        Exception (P04/P05): newer Monthly Fee bills covering Active services may be paid even if
        older Monthly Fee bills are captured in an open executed suspension of another service.
        """
        from frappe.utils import add_months

        selected_items = [
            d for d in self.payment_items if (
                d.payment_concept == "Monthly Fee"
            )
        ]

        if not selected_items:
            return

        def parse_period(p_str):
            parts = p_str.split('-')
            return date(int(parts[1]), int(parts[0]), 1)

        selected_items.sort(key=lambda x: parse_period(x.billing_period))

        exempt_dle_rows = frappe.db.sql(
            """
            SELECT DISTINCT ob.debt_ledger_entry
            FROM `tabService Status Cycle Obligation` ob
            INNER JOIN `tabService Status Cycle` ssc ON ssc.name = ob.parent
            WHERE ssc.service_contract = %s
              AND ssc.docstatus = 1
              AND ssc.status IN ('Suspension Executed', 'Pending Reconnection Payment', 'Reconnection Scheduled')
            """,
            (self.service_contract,),
            pluck="debt_ledger_entry",
        )
        exempt_dle_ids = set(exempt_dle_rows or [])
        active_services = set(
            frappe.get_all(
                "Contract Service",
                filters={"service_contract": self.service_contract, "status": "Active"},
                pluck="name",
            )
            or []
        )

        # Only apply the suspension chronological exception when the contract still has an Active service
        # and at least one selected Monthly Fee bill covers an Active service (or no item breakdown blocks it).
        applies_exception = False
        if exempt_dle_ids and active_services:
            selected_dles = [d.debt_ledger_entry for d in selected_items if d.debt_ledger_entry]
            if not selected_dles:
                selected_dles = frappe.get_all(
                    "Debt Ledger Entry",
                    filters={
                        "service_contract": self.service_contract,
                        "entry_type": "Monthly Fee",
                        "billing_period": ["in", [d.billing_period for d in selected_items]],
                        "docstatus": ["!=", 2],
                    },
                    pluck="name",
                )
            for dle_name in selected_dles:
                if dle_name in exempt_dle_ids:
                    continue
                mb_name = frappe.db.get_value("Debt Ledger Entry", dle_name, "reference_name")
                if mb_name:
                    mb_items = frappe.get_all(
                        "Monthly Bill Item",
                        filters={"parent": mb_name},
                        fields=["contract_service", "amount"],
                    )
                    if not mb_items:
                        applies_exception = True
                        break
                    bill_services = {
                        row.contract_service
                        for row in mb_items
                        if row.contract_service and flt(row.amount or 0) > 0
                    }
                    if bill_services and (bill_services & active_services):
                        applies_exception = True
                        break

        pending_filters = {
            "service_contract": self.service_contract,
            "entry_type": "Monthly Fee",
            "outstanding_amount": [">", 0],
            "docstatus": ["!=", 2],
        }
        if applies_exception:
            pending_filters["name"] = ["not in", list(exempt_dle_ids)]

        oldest_pending_debt = frappe.db.get_value(
            "Debt Ledger Entry",
            pending_filters,
            "billing_period",
            order_by="due_date asc",
        )

        if oldest_pending_debt:
            first_selected = selected_items[0].billing_period
            if (
                parse_period(first_selected) >
                parse_period(oldest_pending_debt)
            ):
                frappe.throw(
                    _(
                        "You cannot skip pending debts. Please include {0} "
                        "before adding future months.")
                    .format(frappe.bold(oldest_pending_debt))
                )

        exempt_periods = set()
        if applies_exception and exempt_dle_ids:
            exempt_periods = set(
                frappe.get_all(
                    "Debt Ledger Entry",
                    filters={"name": ["in", list(exempt_dle_ids)]},
                    pluck="billing_period",
                )
                or []
            )

        for i in range(len(selected_items) - 1):
            curr_date = parse_period(selected_items[i].billing_period)
            next_date = parse_period(selected_items[i+1].billing_period)

            if next_date != add_months(curr_date, 1):
                if applies_exception:
                    cursor = add_months(curr_date, 1)
                    non_exempt_gap = False
                    while cursor < next_date:
                        p_str = f"{cursor.month:02d}-{cursor.year}"
                        if p_str not in exempt_periods:
                            non_exempt_gap = True
                            break
                        cursor = add_months(cursor, 1)
                    if not non_exempt_gap:
                        continue
                frappe.throw(
                    _(
                        "Sequence error: There is a gap between {0} and {1}. "
                        "Payments must be sequential.")
                    .format(frappe.bold(selected_items[i].billing_period),
                            frappe.bold(selected_items[i+1].billing_period))
                )

    def validate_reconnection_fee_eligibility(self):
        """
        Validate eligibility before paying a Reconnection Fee.
        For Service Status Cycle, require only that the cycle's captured obligations are paid or included.
        For legacy Service Reconnection, require all contract non-refinancing debts be covered.
        """
        reconn_items = [
            d for d in self.payment_items if d.payment_concept == "Reconnection Fee"
        ]
        if not reconn_items:
            return

        covered_dle_ids = {
            d.debt_ledger_entry
            for d in self.payment_items
            if d.debt_ledger_entry
        }

        has_legacy_reconn = False
        for item in reconn_items:
            if not item.debt_ledger_entry:
                continue
            ref = frappe.db.get_value(
                "Debt Ledger Entry",
                item.debt_ledger_entry,
                ["reference_doctype", "reference_name"],
                as_dict=True,
            )
            if not ref or ref.reference_doctype != "Service Status Cycle":
                has_legacy_reconn = True
                continue
            captured_names = frappe.get_all(
                "Service Status Cycle Obligation",
                filters={"parent": ref.reference_name},
                pluck="debt_ledger_entry",
            )
            if captured_names:
                quantum, _precision = get_currency_quantum()
                allocations = {}
                for row in self.payment_items:
                    if row.debt_ledger_entry in captured_names:
                        allocated = allocations.get(row.debt_ledger_entry, 0)
                        allocations[row.debt_ledger_entry] = allocated + to_decimal(row.amount, quantum)
                pending_captured = frappe.get_all(
                    "Debt Ledger Entry",
                    filters={
                        "name": ["in", captured_names],
                        "outstanding_amount": [">", 0],
                        "docstatus": ["!=", 2],
                    },
                    fields=["name", "entry_type", "billing_period", "outstanding_amount"],
                    order_by="due_date asc",
                )
                pending_captured = [
                    d for d in pending_captured
                    if to_decimal(d.outstanding_amount, quantum) > allocations.get(d.name, 0)
                ]
                if pending_captured:
                    details = ", ".join(
                        f"{d.billing_period or d.entry_type} ({frappe.utils.fmt_money(d.outstanding_amount)})"
                        for d in pending_captured[:5]
                    )
                    frappe.throw(
                        _(
                            "Cannot pay the Reconnection Fee while captured obligations of {0} remain unpaid: {1}."
                        ).format(ref.reference_name, frappe.bold(details))
                    )

        if not has_legacy_reconn:
            return

        exempt_types = ("Refinancing Installment", "Refinancing Down Payment")
        pending = frappe.get_all(
            "Debt Ledger Entry",
            filters={
                "service_contract": self.service_contract,
                "outstanding_amount": [">", 0],
                "entry_type": ["not in", list(exempt_types)],
                "docstatus": ["!=", 2],
                "name": ["not in", list(covered_dle_ids)] if covered_dle_ids else ["!=", ""],
            },
            fields=["name", "entry_type", "billing_period", "outstanding_amount"],
            order_by="due_date asc",
        )

        if pending:
            details = ", ".join(
                f"{d.billing_period or d.entry_type} ({frappe.utils.fmt_money(d.outstanding_amount)})"
                for d in pending[:5]
            )
            frappe.throw(
                _(
                    "Cannot pay the Reconnection Fee while there are outstanding debts "
                    "not included in this receipt: {0}. "
                    "Include all pending debts in this payment or create a Debt Refinancing first."
                ).format(frappe.bold(details))
            )

    def before_submit(self):
        for item in self.payment_items:
            item.balance = item.amount

    def on_submit(self):
        self.process_ledger_updates(cancel=False)

    def on_cancel(self):
        self.process_ledger_updates(cancel=True)

    def status_update(self):
        if self.docstatus == 0:
            self.status = "Draft"
        elif self.docstatus == 1:
            self.status = "Paid"
        elif self.docstatus == 2:
            self.status = "Cancelled"

    def process_ledger_updates(self, cancel=False):
        # Match the cycle and refinancing lock order before taking any obligation lock.
        frappe.db.get_value("Service Contract", self.service_contract, "name", for_update=True)
        for item in self.payment_items:
            if not cancel and flt(item.balance) == 0:
                item.balance = item.amount

            if not cancel:
                previous_debt = item.debt_ledger_entry
                self.resolve_item_debt(item)
                if item.debt_ledger_entry != previous_debt:
                    item.db_set("debt_ledger_entry", item.debt_ledger_entry)

            if item.debt_ledger_entry:
                frappe.db.sql(
                    "SELECT name FROM `tabDebt Ledger Entry` WHERE name = %s FOR UPDATE",
                    (item.debt_ledger_entry,),
                )
                debt = frappe.get_doc("Debt Ledger Entry", item.debt_ledger_entry)
                quantum, _precision = get_currency_quantum()
                if cancel:
                    applied_in_this_item = to_decimal(item.amount, quantum) - to_decimal(item.balance, quantum)
                    if applied_in_this_item > 0:
                        paid_dec = to_decimal(debt.paid_amount, quantum)
                        adv_dec = to_decimal(debt.advance_applied_amount, quantum)
                        if get_datetime(self.creation) < get_datetime(debt.creation) and adv_dec >= applied_in_this_item:
                            debt.advance_applied_amount = float(adv_dec - applied_in_this_item)
                        elif paid_dec >= applied_in_this_item:
                            debt.paid_amount = float(paid_dec - applied_in_this_item)
                        else:
                            from_paid = min(paid_dec, applied_in_this_item)
                            rem = applied_in_this_item - from_paid
                            debt.paid_amount = float(paid_dec - from_paid)
                            debt.advance_applied_amount = float(max(to_decimal(0, quantum), adv_dec - rem))
                    item.balance = item.amount
                else:
                    amount_to_apply = payment_application(item.balance, debt.outstanding_amount)
                    if amount_to_apply <= 0:
                        continue
                    apply_dec = to_decimal(amount_to_apply, quantum)
                    debt.paid_amount = float(to_decimal(debt.paid_amount, quantum) + apply_dec)
                    item.balance = float(to_decimal(item.balance, quantum) - apply_dec)

                if not cancel:
                    debt.flags._settlement_trigger = {
                        "doctype": "Payment Receipt",
                        "name": self.name,
                    }
                debt.flags._authorized_ledger_write = True
                debt.flags.ignore_validate_update_after_submit = True
                debt.save(ignore_permissions=True)

                item.db_set("balance", item.balance)

        refresh_receipt_unallocated(self.name)

    def resolve_item_debt(self, item):
        """Use the monthly-period fallback before summarizing or applying."""
        if (not item.debt_ledger_entry and item.billing_period
                and item.payment_concept == "Monthly Fee"):
            item.debt_ledger_entry = frappe.db.get_value(
                "Debt Ledger Entry",
                {
                    "service_contract": self.service_contract,
                    "billing_period": item.billing_period,
                    "entry_type": "Monthly Fee",
                    "docstatus": ["!=", 2],
                    "outstanding_amount": [">", 0],
                },
                "name",
            )

    def calculate_totals(self):
        """Snapshot pending ledger debt before this receipt's accounting effects.

        Browser totals are a preview only. Re-read at draft validation and submit;
        submitted summaries are not live contract balances. Project only what
        the ledger processor can consume. Advances do not reduce pending debt.
        """
        pending = get_pending_balances(self.service_contract)
        self.current_debt = pending["current_debt"]
        remaining = {d["debt_id"]: flt(d["amount"]) for d in pending["debts"]}
        total_to_pay = unallocated_amount = applied_amount = 0.0
        for item in self.payment_items or []:
            self.resolve_item_debt(item)
            total_to_pay += flt(item.amount)
            if not item.debt_ledger_entry:
                unallocated_amount += flt(item.amount)
            else:
                outstanding = remaining.get(item.debt_ledger_entry, 0.0)
                applied = payment_application(item.amount, outstanding)
                remaining[item.debt_ledger_entry] = outstanding - applied
                applied_amount += applied

        self.total_to_pay = total_to_pay
        self.unallocated_amount = unallocated_amount
        self.total_pending = flt(self.current_debt) - applied_amount

    @frappe.whitelist(methods=["GET", "POST"])
    @staticmethod
    def get_next_billing_advances(
        contract_name,
        qty=12,
        ignore_existing=False
    ):
        """
        Calculate billing periods for advances or full cycle (Talonario).

        Periods already billed are skipped (those debts load as pending).
        Periods already prepaid are skipped unless the current tariff is
        higher than the amount already paid; in that case only the
        shortfall is offered so a rate increase can be collected without
        generating future monthly bills.
        """
        from qota.billing.utils import get_monthly_billing_breakdown

        frappe.has_permission("Service Contract", "read", doc=contract_name, throw=True)
        contract = frappe.get_doc("Service Contract", contract_name)
        settings = frappe.get_single("Billing Settings")
        start_day = int(settings.cycle_start_day or 1)

        month_names = [
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December"
        ]
        contract_start = getdate(contract.start_date)
        reactivation_dt = (getdate(contract.reactivation_date)
                           if contract.reactivation_date else None)
        effective_start_date = (reactivation_dt
                                if reactivation_dt and
                                reactivation_dt > contract_start
                                else contract_start)

        billed_periods = set()
        prepaid_by_period = {}
        if not ignore_existing:
            billed_periods = _get_monthly_fee_billed_periods(contract_name)
            prepaid_by_period = _get_prepaid_monthly_fees(contract_name)

        open_years = frappe.get_all(
            "Billing Year",
            filters={"is_closed": 0},
            fields=["name", "year_name"]
        )
        open_years_map = {int(y.year_name): y.name for y in open_years}

        if not open_years_map:
            return []

        min_year = min(open_years_map.keys())
        max_year = max(open_years_map.keys())
        if ignore_existing:
            current_date = date(min_year, 1, 1)
        else:
            start_year = max(effective_start_date.year, min_year)
            current_date = date(start_year, effective_start_date.month, 1)

        quantum, precision = get_currency_quantum()
        advances = []
        today_date = nowdate()

        while len(advances) < int(qty) and current_date.year <= max_year:
            y_num = current_date.year
            m_num = current_date.month
            period_id = current_date.strftime("%m-%Y")

            fiscal_year_link = open_years_map.get(y_num)
            if not fiscal_year_link:
                current_date = add_months(current_date, 1)
                continue

            if not ignore_existing and period_id in billed_periods:
                current_date = add_months(current_date, 1)
                continue

            month_str = month_names[m_num - 1]
            p_start = date(y_num, m_num, start_day)
            p_end = add_days(add_months(p_start, 1), -1)

            breakdown = get_monthly_billing_breakdown(
                contract_name=contract_name,
                billing_month=month_str,
                billing_year=fiscal_year_link,
                start_date=p_start,
                end_date=p_end
            )

            current_rate = flt(breakdown.get("total_to_bill", 0))
            prepaid = flt(prepaid_by_period.get(period_id, 0))
            is_rate_adjustment = False
            amount = current_rate
            details = list(breakdown.get("detailed_items") or [])
            description = _("Advance Payment: {0}").format(
                format_date(current_date, "MMMM YYYY")
            )

            if not ignore_existing and prepaid > 0:
                shortfall = float(to_decimal(current_rate, quantum) - to_decimal(prepaid, quantum))
                if shortfall <= 0:
                    current_date = add_months(current_date, 1)
                    continue
                is_rate_adjustment = True
                amount = shortfall
                details.append({
                    "description": _("Already prepaid"),
                    "amount": -prepaid,
                })
                description = _("Rate difference: {0}").format(
                    format_date(current_date, "MMMM YYYY")
                )

            advances.append({
                "billing_period": period_id,
                "month_num": m_num,
                "month_label": f"{_(month_str)} {y_num}",
                "year": y_num,
                "due_date": today_date,
                "amount": amount,
                "discount_amount":
                flt(breakdown.get("discount_amount", 0)),
                "description": description,
                "billing_details": details,
                "currency_precision": precision,
                "is_rate_adjustment": is_rate_adjustment,
            })

            current_date = add_months(current_date, 1)

        return advances


@frappe.whitelist(methods=["GET", "POST"])
def get_coupon_book_advances(contract_name):
    return PaymentReceipt.get_next_billing_advances(contract_name, qty=12, ignore_existing=True)


def payment_application(amount, outstanding):
    """Return the amount this receipt item can apply to a pending debt."""
    return max(0.0, min(flt(amount), flt(outstanding)))


def refresh_receipt_unallocated(receipt_name):
    """Set the receipt header to the amount not yet linked to a debt.

    Advances keep a balance until the monthly bill exists. Once that bill
    consumes the line, the header must drop the same amount.
    """
    if not receipt_name:
        return

    unallocated = frappe.db.sql(
        """
        SELECT COALESCE(SUM(amount), 0)
        FROM `tabPayment Receipt Item`
        WHERE parent = %s
          AND (debt_ledger_entry IS NULL OR debt_ledger_entry = '')
        """,
        receipt_name,
    )[0][0]
    frappe.db.set_value(
        "Payment Receipt",
        receipt_name,
        "unallocated_amount",
        flt(unallocated),
        update_modified=False,
    )


def _get_monthly_fee_billed_periods(contract_name):
    """Return billing periods that already have a Monthly Fee ledger entry."""
    return set(
        frappe.get_all(
            "Debt Ledger Entry",
            filters={
                "service_contract": contract_name,
                "entry_type": "Monthly Fee",
                "docstatus": ["!=", 2],
            },
            pluck="billing_period",
        )
    )


def _get_prepaid_monthly_fees(contract_name):
    """Return {billing_period: total paid} from submitted Monthly Fee items."""
    rows = frappe.db.sql(
        """
        SELECT pri.billing_period, SUM(pri.amount) AS total_prepaid
        FROM `tabPayment Receipt Item` pri
        JOIN `tabPayment Receipt` pr ON pri.parent = pr.name
        WHERE pr.service_contract = %s
          AND pri.payment_concept = 'Monthly Fee'
          AND pr.docstatus = 1
          AND pri.billing_period IS NOT NULL
        GROUP BY pri.billing_period
        """,
        (contract_name,),
        as_dict=True,
    )
    return {row.billing_period: flt(row.total_prepaid) for row in rows}


@frappe.whitelist(methods=["GET", "POST"])
def get_pending_balances(contract):
    """
    Fetches existing debts and determines mandatory status based on due dates.
    """
    frappe.has_permission("Service Contract", "read", doc=contract, throw=True)
    debts = frappe.get_all(
        "Debt Ledger Entry",
        filters={
            "service_contract": contract,
            "outstanding_amount": [">", 0],
            "docstatus": ["!=", 2]
        },
        fields=["name as debt_id",
                "entry_type as payment_concept",
                "outstanding_amount as amount",
                "due_date",
                "description",
                "billing_period"],
        order_by="creation asc"
    )

    current_date = getdate(today())
    for d in debts:
        d['days_diff'] = (
            frappe.utils.date_diff(d['due_date'], current_date)
            if d['due_date'] else 0
        )

    return {
        "debts": debts,
        "current_debt": sum(flt(d['amount']) for d in debts)
    }
