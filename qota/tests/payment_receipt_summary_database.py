"""Receipt lifecycle and accounting summaries on the local database."""

import os
from calendar import month_name, monthrange
from contextlib import ExitStack
from datetime import date, timedelta
from decimal import Decimal
import unittest
from unittest.mock import patch

import frappe

from qota.collections.report.daily_collection.daily_collection import get_data as daily_collection

from qota.collections.doctype.advance_ledger_entry.advance_ledger_entry import (
    get_contract_advance_balance,
    record_advance_credit,
)
from qota.collections.doctype.payment_receipt.payment_receipt import (
    cancel_payment_receipt_with_reason,
    get_pending_balances,
    preview_payment_receipt,
)


class PaymentReceiptSummaryTests(unittest.TestCase):
    def setUp(self):
        frappe.set_user('Administrator')
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.addCleanup(frappe.db.rollback)
        self.stack.enter_context(patch.object(frappe.db, 'commit', lambda: None))
        cs = frappe.get_single('Collections Settings')
        cs.allow_partial_payments = 1
        cs.enable_change_calculation = 0
        cs.save(ignore_permissions=True)
        self.subscriber = self.insert('Subscriber', full_name='Ana Example', id_type='Passport',
            id_number='RECEIPT-SUMMARY-TEST', primary_phone='91234567',
            primary_phone_region='HN', primary_phone_national='91234567', primary_phone_e164='+50491234567')
        self.contract = 'SC-99999'
        frappe.get_doc(dict(doctype='Service Contract', name=self.contract, docstatus=1,
            subscriber=self.subscriber, status='Active', start_date='2026-01-01')).db_insert()
        self.year = '2026' if frappe.db.exists('Billing Year', '2026') else self.insert('Billing Year', name='2026', year_name='2026')
        original_single = frappe.get_single
        self.stack.enter_context(patch.object(frappe, 'get_single', side_effect=lambda dt:
            frappe._dict(default_currency='HNL') if dt == 'Billing Settings' else original_single(dt)))

    def insert(self, doctype, **values):
        import uuid
        name = values.pop('name', f'RECEIPT-TEST-{uuid.uuid4().hex[:8]}')
        doc = frappe.get_doc(dict(doctype=doctype, name=name, **values))
        doc.db_insert()
        return doc.name

    def debt(self, period, amount=160):
        month, year = map(int, period.split('-'))
        start, end = date(year, month, 1), date(year, month, monthrange(year, month)[1])
        bill = self.insert('Monthly Bill', service_contract=self.contract, docstatus=1,
            grand_total=amount, fiscal_month=month_name[month], fiscal_year=self.year,
            start_date=start, end_date=end, posting_date=start, status='Unpaid')
        return self.insert('Debt Ledger Entry', service_contract=self.contract, entry_type='Monthly Fee',
            billing_period=period, due_date=end + timedelta(days=1), amount=amount, outstanding_amount=amount,
            paid_amount=0, status='Unpaid', reference_doctype='Monthly Bill', reference_name=bill)

    def create_receipt(self, items, **values):
        doc = frappe.get_doc(dict(doctype='Payment Receipt', service_contract=self.contract,
            subscriber=self.subscriber, full_name='Ana Example', payment_date='2026-10-16',
            mode_of_payment='Cash', payment_items=items, **values))
        # Synthetic contracts omit unrelated linked premises fixtures.
        doc.flags.ignore_links = True
        doc.insert(ignore_permissions=True)
        return doc

    def advance_selection(self, amount):
        self.stack.enter_context(patch(
            'qota.collections.doctype.payment_receipt.payment_receipt._monthly_advance_projection',
            return_value={'periods': [{'billing_period': '11-2026', 'amount': amount}]},
        ))
        return dict(advance_deposit_amount=amount,
                    advance_estimated_periods=[dict(period='11-2026', estimated_amount=amount)])

    def item(self, debt, period, amount):
        return dict(payment_concept='Monthly Fee', debt_ledger_entry=debt, billing_period=period, amount=amount)

    def assert_accounting(self, doc, before, after, outstanding):
        self.assertEqual((doc.current_debt, doc.total_pending), (before, after))
        doc.submit(); doc.reload()
        self.assertEqual((doc.current_debt, doc.total_pending), (before, after))
        self.assertEqual(get_pending_balances(self.contract)['current_debt'], after)
        for debt, paid, pending in outstanding:
            row = frappe.get_doc('Debt Ledger Entry', debt)
            self.assertEqual((row.paid_amount, row.outstanding_amount), (paid, pending))
        self.assertEqual(frappe.db.get_value('Service Contract', self.contract, 'status'), 'Active')
        self.assertEqual(sum(i.amount for i in doc.payment_items if i.debt_ledger_entry), before - after)

    def test_backend_full_payment_multiple_periods_without_browser_totals(self):
        first, second = self.debt('08-2026'), self.debt('09-2026')
        doc = self.create_receipt([self.item(first, '08-2026', 160), self.item(second, '09-2026', 160)])
        self.assert_accounting(doc, 320, 0, [(first, 160, 0), (second, 160, 0)])

    def test_form_values_are_verified_and_stale_values_cannot_override_ledger(self):
        debt = self.debt('08-2026')
        form_debt = get_pending_balances(self.contract)['current_debt']
        doc = self.create_receipt([self.item(debt, '08-2026', 60)], current_debt=form_debt, total_pending=100)
        self.assertEqual((doc.current_debt, doc.total_pending), (160, 100))
        doc.current_debt = 9999; doc.total_pending = -9999; doc.save()
        self.assert_accounting(doc, 160, 100, [(debt, 60, 100)])

    def test_submit_refreshes_draft_snapshot_after_another_payment(self):
        debt = self.debt('08-2026')
        draft = self.create_receipt([self.item(debt, '08-2026', 60)])
        other = self.create_receipt([self.item(debt, '08-2026', 40)])
        other.submit()
        draft.submit(); draft.reload()
        self.assertEqual((draft.current_debt, draft.total_pending), (120, 60))
        self.assertEqual(get_pending_balances(self.contract)['current_debt'], 60)

    def test_monthly_period_fallback_is_included_before_submit(self):
        debt = self.debt('08-2026')
        doc = self.create_receipt([self.item(None, '08-2026', 100)])
        self.assertEqual(doc.payment_items[0].debt_ledger_entry, debt)
        self.assert_accounting(doc, 160, 60, [(debt, 100, 60)])

    def test_advance_without_debt_does_not_create_negative_pending(self):
        doc = self.create_receipt([], **self.advance_selection(160))
        self.assert_accounting(doc, 0, 0, [])
        self.assertEqual(float(get_contract_advance_balance(self.contract)), 160.0)
        self.assertEqual(doc.unallocated_amount, 160)
        debt = self.debt('11-2026')
        # Exercise the ledger lifecycle which consumes the saved FIFO advance from Advance Ledger Entry.
        frappe.get_doc('Debt Ledger Entry', debt).apply_advance_payments()
        self.assertEqual(float(get_contract_advance_balance(self.contract)), 0.0)
        self.assertEqual(get_pending_balances(self.contract)['current_debt'], 0)
        self.assertEqual((doc.current_debt, doc.total_pending), (0, 0))

    def test_mixed_debt_and_future_advance(self):
        debt = self.debt('10-2026')
        doc = self.create_receipt([self.item(debt, '10-2026', 160)], **self.advance_selection(160))
        self.assert_accounting(doc, 160, 0, [(debt, 160, 0)])
        self.assertEqual((doc.total_to_pay, doc.unallocated_amount), (320, 160))
        self.assertEqual(float(get_contract_advance_balance(self.contract)), 160.0)

    def test_legacy_surplus_inputs_cannot_create_a_new_credit(self):
        debt = self.insert('Debt Ledger Entry', service_contract=self.contract, entry_type='Other Fee',
            due_date='2026-10-01', amount=160, outstanding_amount=160, paid_amount=0, status='Unpaid',
            reference_doctype='Service Contract', reference_name=self.contract)
        doc = self.create_receipt(
            [dict(payment_concept='Other Fee', debt_ledger_entry=debt, amount=160)],
            current_debt=0,
            cash_received_amount=200,
            surplus_action='Retain as Advance',
            subscriber_surplus_authorization=1,
            advance_authorized_destination='Monthly Fee Only',
        )
        self.assert_accounting(doc, 160, 0, [(debt, 160, 0)])
        self.assertEqual((doc.net_cash_retained, doc.surplus_retained_amount), (160, 0))
        self.assertEqual(float(get_contract_advance_balance(self.contract)), 0.0)

    def test_cash_confirmation_validates_raw_input_and_stale_amount(self):
        debt = self.debt('08-2026', 400)
        doc = self.create_receipt([self.item(debt, '08-2026', 400)])
        self.assertEqual(preview_payment_receipt(doc.as_dict(), for_submission=True), {})
        frappe.db.set_single_value('Collections Settings', 'enable_change_calculation', 1)
        quote = preview_payment_receipt(doc.as_dict(), for_submission=True)
        self.assertEqual(Decimal(quote['required']), 400)
        self.assertEqual(doc.reload().cash_received_amount, 0)
        for required, received in [
            (None, None), ('399', '500'), ('400', '350'), ('400', '400.001'),
            ('400', '-1'), ('400', 'NaN'), ('400', '1e3'), ('400', '1000000000000'),
        ]:
            with self.subTest(required=required, received=received):
                draft = frappe.get_doc('Payment Receipt', doc.name)
                if required is not None:
                    draft.set('__cash_confirmation', dict(required=required, received=received))
                with self.assertRaises(frappe.ValidationError):
                    draft.submit()
                self.assertEqual(frappe.db.get_value('Payment Receipt', doc.name, 'docstatus'), 0)
                self.assertEqual(frappe.db.get_value('Debt Ledger Entry', debt, 'outstanding_amount'), 400)

        doc.set('__cash_confirmation', dict(required=quote['required'], received='500'))
        doc.submit().reload()
        self.assertEqual((doc.total_to_pay, doc.net_cash_retained, doc.cash_received_amount,
                          doc.change_returned_amount, doc.new_advance_total), (400, 400, 500, 100, 0))
        self.assertEqual(frappe.db.count('Advance Ledger Entry', {'reference_name': doc.name}), 0)
        daily = {row['name']: row for row in daily_collection({'from_date': doc.payment_date,
                                                              'to_date': doc.payment_date})}
        self.assertEqual(daily[doc.name]['net_cash_received'], 400)
        with self.assertRaisesRegex(frappe.ValidationError, 'No adjustment is needed'):
            frappe.get_doc(dict(doctype='Payment Receipt Adjustment', payment_receipt=doc.name,
                                discrepancy_cause='Subscriber Cash Delivery Difference',
                                actual_delivered_amount=400, reason='Verified net amount')).insert()
        cancel_payment_receipt_with_reason(doc.name, 'Synthetic cancellation', request_id=frappe.generate_hash(length=24))
        self.assertEqual((doc.reload().docstatus, doc.change_returned_amount), (2, 100))
        amendment = frappe.copy_doc(doc, ignore_no_copy=False)
        amendment.amended_from = doc.name
        amendment.docstatus = 0
        amendment.insert()
        self.assertEqual(amendment.change_returned_amount, 0)
        amendment.set('__cash_confirmation', dict(required='400', received='400'))
        amendment.submit().reload()
        self.assertEqual((amendment.total_to_pay, amendment.net_cash_retained,
                          amendment.cash_received_amount, amendment.change_returned_amount), (400, 400, 400, 0))

    def test_cash_quote_excludes_previous_application_and_includes_selected_deposit(self):
        debt = self.debt('08-2026', 400)
        deposit = self.create_receipt([], **self.advance_selection(150))
        deposit.submit()
        frappe.get_doc('Debt Ledger Entry', debt).apply_advance_payments()
        frappe.db.set_single_value('Collections Settings', 'enable_change_calculation', 1)
        doc = self.create_receipt([self.item(debt, '08-2026', 250)])
        self.assertEqual(Decimal(preview_payment_receipt(doc.as_dict(), for_submission=True)['required']), 250)
        doc.set('__cash_confirmation', dict(required='250', received='300'))
        doc.submit().reload()
        self.assertEqual((doc.total_to_pay, doc.net_cash_retained, doc.advance_applied_total,
                          doc.change_returned_amount), (250, 250, 0, 50))
        self.assertEqual(get_contract_advance_balance(self.contract), 0)

        debt = self.debt('09-2026', 400)
        doc = self.create_receipt([self.item(debt, '09-2026', 400)], **self.advance_selection(200))
        self.assertEqual(Decimal(preview_payment_receipt(doc.as_dict(), for_submission=True)['required']), 600)
        doc.set('__cash_confirmation', dict(required='600', received='1000'))
        doc.submit().reload()
        self.assertEqual((doc.total_to_pay, doc.net_cash_retained, doc.new_advance_total,
                          doc.change_returned_amount), (600, 600, 200, 400))
        lots = frappe.get_all('Advance Ledger Entry', filters={'reference_name': doc.name},
                              fields=['movement_type', 'amount'])
        self.assertEqual([(lot.movement_type, lot.amount) for lot in lots], [('Receipt Deposit', 200)])

    def test_historical_retained_advance_keeps_income_and_reverses(self):
        debt = self.debt('08-2026', 400)
        doc = self.create_receipt([self.item(debt, '08-2026', 400)]).submit()
        credit = record_advance_credit(self.contract, 20, 'Surplus Retained', 'Payment Receipt', doc.name).name
        # Represent a receipt and credit persisted under the previous policy.
        frappe.db.set_value('Payment Receipt', doc.name, {
            'total_to_pay': 400, 'net_cash_retained': 420, 'cash_received_amount': 420,
            'advance_deposit_amount': 0, 'surplus_amount': 20, 'surplus_retained_amount': 20,
            'surplus_action': 'Retain as Advance', 'subscriber_surplus_authorization': 1,
        })
        daily = {row['name']: row for row in daily_collection({'from_date': doc.payment_date,
                                                              'to_date': doc.payment_date})}
        self.assertEqual((daily[doc.name]['net_cash_received'], daily[doc.name]['new_advances_received']), (420, 20))
        cancel_payment_receipt_with_reason(doc.name, 'Reverse historical retained advance', request_id=frappe.generate_hash(length=24))
        self.assertEqual((doc.reload().docstatus, doc.surplus_retained_amount), (2, 20))
        self.assertEqual(get_contract_advance_balance(self.contract), 0)
        self.assertEqual(frappe.db.get_value('Advance Ledger Entry', credit, 'is_reversed'), 1)
        self.assertEqual(frappe.db.get_value('Debt Ledger Entry', debt, 'outstanding_amount'), 400)


def main():
    frappe.init(site='qota.localhost', sites_path='/home/frappe/frappe-bench/sites')
    os.chdir('/home/frappe/frappe-bench/sites'); frappe.connect(); frappe.set_user('Administrator')
    try:
        result = unittest.TextTestRunner(verbosity=2).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(PaymentReceiptSummaryTests))
        return 0 if result.wasSuccessful() else 1
    finally:
        frappe.db.rollback(); frappe.destroy()


if __name__ == '__main__':
    raise SystemExit(main())
