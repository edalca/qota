"""Historical identity and release inventory contracts without a database."""

import importlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.modules.patch_handler import PatchError
from qota import migration_identity
from qota.hooks import never_skip_patches

ROOT = Path(__file__).resolve().parents[1]
PATCHES = [line for line in (ROOT / 'patches.txt').read_text().splitlines() if line.startswith('qota.')]
HISTORICAL = [name for name in PATCHES if not name.startswith('qota.patches.v16_11_0_')]
UPGRADE = ['qota.patches.v16_11_0_' + suffix for suffix in (
    'capture_legacy_history',
    'migrate_contracts_to_contract_services',
    'migrate_rates_cisterns_and_discounts',
    'migrate_collections_payments_advances_and_refinancings',
    'migrate_non_recurring_charges_and_service_orders',
    'migrate_historical_billing',
    'reapply_released_monthly_advances',
    'migrate_expense_vouchers',
    'verify_historical_migration',
)]
RELEASE_16_10_0_PATCHES = {
    'collapse_suspension_reason',
    'record_refinanced_debts',
    'release_monthly_advances_applied_to_other_charges',
}


class PatchIdentityTests(unittest.TestCase):
    def test_registry_and_original_identities(self):
        self.assertEqual(len(HISTORICAL), 7)
        for name in HISTORICAL:
            module = importlib.import_module(name)
            self.assertTrue(callable(module.execute))
            original = 'qota.patches.' + name.rsplit('.', 1)[1].split('_', 3)[3]
            for rows, completion in (([], None), ([frappe._dict(name='log', skipped=0, traceback=None)], 'log')):
                with self.subTest(name=name, rows=rows), patch.object(frappe, 'get_all', return_value=rows), \
                    patch.object(migration_identity, 'executed', return_value=completion):
                    self.assertEqual(migration_identity.historical_completion(original), bool(rows))
            with patch.object(migration_identity.frappe, 'get_all', return_value=[frappe._dict(name='log',skipped=0,traceback='')]), \
                patch.object(migration_identity, 'executed', return_value='log'), \
                patch.object(module, '_migrate', side_effect=AssertionError('Historical body repeated')):
                module.execute()
        self.assertNotIn('x_x', '\n'.join(PATCHES))
        self.assertEqual(PATCHES, never_skip_patches)

    def test_upgrade_order_and_protected_execution(self):
        lines = (ROOT / 'patches.txt').read_text().splitlines()
        self.assertEqual([line for line in lines if line], [
            '[pre_model_sync]', HISTORICAL[0], UPGRADE[0],
            '[post_model_sync]', *HISTORICAL[1:], *UPGRADE[1:],
        ])
        self.assertEqual(len(set(PATCHES)), 16)
        for name in UPGRADE:
            self.assertTrue(callable(importlib.import_module(name).execute))
        for helper in ('legacy_history', 'advance_release'):
            module = importlib.import_module('qota.patches.v16_11_0_' + helper)
            self.assertFalse(hasattr(module, 'execute'))
            self.assertNotIn(module.__name__, PATCHES)

    def test_no_legacy_work_without_capture(self):
        for name in UPGRADE[1:]:
            module = importlib.import_module(name)
            with self.subTest(name=name), patch.object(module, 'pending', return_value=False), \
                    patch.object(frappe, 'db', None):
                module.execute()

    def test_other_cutover_cannot_reuse_history(self):
        capture = importlib.import_module(UPGRADE[0])
        with patch.object(frappe, 'get_all', return_value=['qota.patches.other_capture_legacy_history']):
            with self.assertRaises(PatchError):
                capture.execute()

    def test_protected_release_evidence(self):
        path = ROOT / 'collections/doctype/payment_receipt_item/payment_receipt_item.json'
        fields = {f['fieldname']: f for f in json.loads(path.read_text())['fields']}
        ref = fields['legacy_advance_release_from']
        amount = fields['legacy_advance_released_amount']
        self.assertEqual((ref['fieldtype'], ref['options']), ('Link', 'Debt Ledger Entry'))
        self.assertEqual(amount['fieldtype'], 'Currency')
        for field in (ref, amount):
            self.assertTrue(all(field[key] for key in ('read_only', 'hidden', 'no_copy')))

    def test_new_receipt_cannot_claim_migrated_advance(self):
        from qota.collections.doctype.payment_receipt.payment_receipt import PaymentReceipt

        for values in (dict(legacy_advance_release_from="unverified"), dict(legacy_advance_released_amount=1)):
            receipt = frappe._dict(payment_items=[frappe._dict(values)], is_new=lambda: True,
                                   get_doc_before_save=lambda: None)
            with self.subTest(values=values), self.assertRaises(frappe.ValidationError):
                PaymentReceipt._validate_historical_markers(receipt)

    def test_skipped_traceback_duplicate_and_incomplete_logs_stop(self):
        clean=frappe._dict(name='clean',skipped=0,traceback='')
        cases=[([frappe._dict(name='skip',skipped=1,traceback='failure')],'skip'),
            ([frappe._dict(name='bad',skipped=0,traceback='failure')],'bad'),
            ([clean,clean],'clean'), ([frappe._dict(name='null',skipped=None,traceback='')],None), ([clean],None)]
        for rows,executed in cases:
            with self.subTest(rows=rows),patch.object(frappe,'get_all',return_value=rows), \
                patch.object(migration_identity,'executed',return_value=executed):
                with self.assertRaisesRegex(PatchError,'HistoricalPatchLogAmbiguous'):
                    migration_identity.historical_completion('qota.patches.example')

    def test_successful_retry_recognizes_older_skipped_history(self):
        from datetime import datetime, timedelta
        first=datetime(2026,1,1)
        skipped=frappe._dict(name='skip',skipped=1,traceback='failure',creation=first)
        clean=frappe._dict(name='success',skipped=0,traceback='',creation=first+timedelta(days=1))
        with patch.object(frappe,'get_all',return_value=[skipped,clean]),patch.object(migration_identity,'executed',return_value='success'):
            self.assertTrue(migration_identity.historical_completion('qota.patches.example'))
        clean.creation=first-timedelta(days=1)
        with patch.object(frappe,'get_all',return_value=[skipped,clean]),patch.object(migration_identity,'executed',return_value='success'):
            with self.assertRaises(PatchError):migration_identity.historical_completion('qota.patches.example')

    def test_release_versions_and_historical_git_creation(self):
        import subprocess
        self.assertEqual(
            {name.split('v16_10_0_', 1)[1] for name in PATCHES if '.v16_10_0_' in name},
            RELEASE_16_10_0_PATCHES,
        )
        for name in HISTORICAL:
            stem=name.rsplit('.',1)[1];original=stem.split('_',3)[3]
            if original in RELEASE_16_10_0_PATCHES:
                continue
            commit=subprocess.check_output(['git','log','--diff-filter=A','--format=%H','--',f'qota/patches/{original}.py'],cwd=ROOT.parent,text=True).strip()
            version=subprocess.check_output(['git','show',commit+':qota/__init__.py'],cwd=ROOT.parent,text=True)
            self.assertIn('"'+'.'.join(stem.split('_')[0:3]).removeprefix('v')+'"',version)


if __name__ == '__main__':
    unittest.main()
