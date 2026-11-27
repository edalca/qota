# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_months, getdate, flt, today

from qota.collections.doctype.debt_ledger_entry.debt_ledger_entry import make_debt_ledger_entry
from qota.governance.contract_closure import get_currency_quantum, to_decimal


class DebtRefinancing(Document):
    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF
        from qota.billing.doctype.amortization_schedule_item.amortization_schedule_item import AmortizationScheduleItem

        amended_from: DF.Link | None
        amortization_schedule: DF.Table[AmortizationScheduleItem]
        current_total_debt: DF.Currency
        down_payment: DF.Currency
        installments: DF.Int
        monthly_installment_amount: DF.Currency
        new_financed_debt: DF.Currency
        posting_date: DF.Date
        premises: DF.Link | None
        service_contract: DF.Link
        start_payment_date: DF.Date
        subscriber: DF.Data | None
    # end: auto-generated types

    def validate(self):
        self.fetch_debt_internal()
        self.calculate_schedule()

    def fetch_debt_internal(self):
        """Refresh the current debt balance from the ledger."""
        if self.service_contract:
            self.current_total_debt = get_contract_balance(self.service_contract)

    def calculate_schedule(self):
        """Build the amortization schedule based on the current debt and installment settings."""
        if flt(self.down_payment) < 0:
            frappe.throw(_("Down payment cannot be negative."))

        if self.current_total_debt <= 0:
            frappe.throw(_("This contract has no debt to refinance."))

        if self.down_payment >= self.current_total_debt:
            frappe.throw(_("Down payment covers the entire debt. Please use a Payment Receipt instead."))

        if self.installments < 1:
            frappe.throw(_("Installments must be at least 1."))

        quantum, _precision = get_currency_quantum()
        financed = to_decimal(self.current_total_debt, quantum) - to_decimal(self.down_payment, quantum)
        self.new_financed_debt = financed
        monthly_payment = to_decimal(financed / self.installments, quantum)
        self.monthly_installment_amount = monthly_payment
        self.amortization_schedule = []
        start_date = getdate(self.start_payment_date)
        current_balance = financed

        if financed < quantum * self.installments:
            frappe.throw(_("Each installment must be at least one monetary unit of precision."))
        for i in range(self.installments):
            remaining = self.installments - i - 1
            amount = min(monthly_payment, current_balance - quantum * remaining) if remaining else current_balance

            self.append("amortization_schedule", {
                "due_date": add_months(start_date, i),
                "amount": amount,
                "status": "Pending"
            })
            current_balance -= amount

    def on_submit(self):
        """
        1. Zero out all existing outstanding DLEs for this contract.
        2. Create a DLE for the down payment (due immediately) if applicable.
        3. Create one DLE per installment with each installment's due date.
        """
        # 1. Zero out existing eligible outstanding debt entries under lock (exclude Reconnection Fee)
        frappe.db.sql(
            "SELECT name FROM `tabService Contract` WHERE name = %s FOR UPDATE",
            (self.service_contract,),
        )
        existing_dles = frappe.db.sql(
            """
            SELECT name, amount, outstanding_amount, entry_type, billing_period,
                   reference_doctype, reference_name
            FROM `tabDebt Ledger Entry`
            WHERE service_contract = %s
              AND status IN ('Unpaid', 'Partially Paid')
              AND entry_type != 'Reconnection Fee'
              AND docstatus != 2
            ORDER BY name ASC
            FOR UPDATE
            """,
            (self.service_contract,),
            as_dict=True,
        )
        _record_settled_debts(self.name, existing_dles)
        quantum, _precision = get_currency_quantum()
        for dle in existing_dles:
            dle_doc = frappe.get_doc("Debt Ledger Entry", dle.name)
            dle_doc.refinanced_amount = float(
                to_decimal(dle_doc.refinanced_amount, quantum)
                + to_decimal(dle_doc.outstanding_amount, quantum)
            )
            dle_doc.flags._authorized_ledger_write = True
            dle_doc.flags._settlement_trigger = {
                "doctype": "Debt Refinancing",
                "name": self.name,
            }
            dle_doc.save(ignore_permissions=True)

        # 2. Down payment DLE (due immediately)
        if flt(self.down_payment) > 0:
            make_debt_ledger_entry(
                contract_name=self.service_contract,
                entry_type="Refinancing Down Payment",
                amount=flt(self.down_payment),
                ref_dt=self.doctype,
                ref_dn=self.name,
                description=_("Refinancing Down Payment — {0}").format(self.name),
                reference_date=today(),
                skip_duplicate_check=True,
            )

        # 3. One DLE per installment
        for row in self.amortization_schedule:
            due = getdate(row.due_date)
            make_debt_ledger_entry(
                contract_name=self.service_contract,
                entry_type="Refinancing Installment",
                amount=flt(row.amount),
                ref_dt=self.doctype,
                ref_dn=self.name,
                description=_("Refinancing Installment — {0}").format(self.name),
                fiscal_month=due.month,
                fiscal_year=due.year,
                reference_date=str(row.due_date),
                skip_duplicate_check=True,
            )

        frappe.msgprint(_("Debt refinanced successfully. Down payment and installments are now active in the ledger."), indicator="green")


def _record_settled_debts(refinancing_name, debts):
    """Store each outstanding debt this refinancing cancels."""
    idx = 1
    for debt in debts:
        settled = flt(debt.outstanding_amount)
        if settled <= 0:
            continue
        row = frappe.new_doc("Refinancing Settled Debt")
        row.parent = refinancing_name
        row.parentfield = "settled_debts"
        row.parenttype = "Debt Refinancing"
        row.idx = idx
        row.debt_ledger_entry = debt.name
        row.entry_type = debt.entry_type
        row.billing_period = debt.billing_period
        row.settled_amount = settled
        row.reference_doctype = debt.reference_doctype
        row.reference_name = debt.reference_name
        from frappe.model.naming import set_new_name

        set_new_name(row)
        row.db_insert()
        idx += 1


@frappe.whitelist(methods=["GET", "POST"])
def get_current_debt(contract_id):
    """Return the current outstanding balance for the given contract."""
    frappe.has_permission("Service Contract", "read", doc=contract_id, throw=True)
    return get_contract_balance(contract_id)


def get_contract_balance(contract_id):
    """Query the ledger and return the total refinancable outstanding balance for a contract."""
    balance = frappe.db.sql("""
        SELECT COALESCE(SUM(outstanding_amount), 0)
        FROM `tabDebt Ledger Entry`
        WHERE service_contract = %s
          AND outstanding_amount > 0
          AND entry_type != 'Reconnection Fee'
          AND docstatus != 2
    """, (contract_id,))
    return flt(balance[0][0]) if balance else 0.0
