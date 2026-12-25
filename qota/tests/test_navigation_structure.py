"""Verify the shipped Desk navigation and ownership of its visible entries."""
import json
import re
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]

def load(path):
    return json.loads((ROOT / path).read_text())

class NavigationStructureTest(unittest.TestCase):
    def test_dock_points_to_one_module_sidebar(self):
        dock = load('dock/qota/qota.json')
        self.assertEqual([r['link_to'] for r in dock['items']],
                         ['Collection', 'Billing', 'Service Management', 'Treasury'])
        sidebar = load('service_management/sidebar/service_management/service_management.json')
        self.assertEqual((sidebar['name'], sidebar['module']), ('Service Management', 'Service Management'))
        treasury_sidebar = load('treasury/sidebar/treasury/treasury.json')
        self.assertEqual((treasury_sidebar['name'], treasury_sidebar['module']), ('Treasury', 'Treasury'))

    def test_dock_sidebar_and_sprite_icon_coherence(self):
        dock = load('dock/qota/qota.json')
        sprite = (ROOT / 'public/icons/icons.svg').read_text()
        symbol_ids = set(re.findall(r'<symbol\b[^>]*\bid="icon-([^"]+)"', sprite))
        self.assertNotIn('<mask', sprite)
        self.assertNotIn('<clipPath', sprite)
        self.assertNotIn('<defs', sprite)
        self.assertIn('treasury-safe-duotone', symbol_ids)
        sidebars = {
            load(p)['name']: load(p)
            for p in sorted(ROOT.glob('*/sidebar/*/*.json'))
        }
        for item in dock['items']:
            self.assertEqual(item['link_type'], 'Sidebar')
            self.assertIn(item['link_to'], sidebars)
            sidebar = sidebars[item['link_to']]
            self.assertEqual(sidebar['header_icon'], item['icon'])
            self.assertIn(item['icon'], symbol_ids)

    def test_sections_and_operational_ownership(self):
        doc = load('service_management/sidebar/service_management/service_management.json')
        sections = {'root': []}
        current = 'root'
        for row in doc['items']:
            if row['type'] == 'Section Break':
                current = row['label']
                sections[current] = []
            elif row['type'] == 'Link':
                sections[current].append(row['link_to'])
        self.assertEqual(sections['root'], ['Service Management', 'Subscriber', 'Premises', 'Service Contract'])
        self.assertEqual(sections['Operations'], ['Service Status Cycle', 'Service Incident Report', 'Meter Reading'])
        self.assertEqual(sections['Services'], ['Service Type', 'Service Category', 'Service Rate', 'Suspension Reason', 'Service Charge Type', 'Service Charge Rate'])
        self.assertEqual(sections['Benefits'], ['Discount Rule', 'Benefit Discount'])
        self.assertNotIn('Contract Service', sum(sections.values(), []))
        billing = load('billing/sidebar/billing/billing.json')
        roots = [r['link_to'] for r in billing['items'] if r['type'] == 'Link' and not r.get('child')]
        self.assertEqual(roots, ['Billing', 'Monthly Bill', 'Billing Regularization', 'Historical Debt Balance', 'Connection Bill', 'Service Charge'])
        self.assertNotIn('Billing Continuity Monitor', [r['label'] for r in billing['items']])
        collection = load('collections/sidebar/collection/collection.json')
        collection_roots = [r['link_to'] for r in collection['items'] if r['type'] == 'Link' and not r.get('child')]
        self.assertEqual(
            collection_roots,
            [
                'Collection', 'Payment Receipt', 'Bank Deposit', 'Bank Deposit Refund',
                'Debt Refinancing', 'Debt Ledger Entry', 'Payment Receipt Adjustment',
            ],
        )
        treasury = load('treasury/sidebar/treasury/treasury.json')
        treasury_sections = {'root': []}
        current = 'root'
        for row in treasury['items']:
            if row['type'] == 'Section Break':
                current = row['label']
                treasury_sections[current] = []
            elif row['type'] == 'Link':
                treasury_sections[current].append(row['link_to'])
        self.assertEqual(
            treasury_sections['root'],
            ['Treasury', 'Cash Session', 'Treasury Account', 'Income Receipt', 'Expense Receipt'],
        )
        self.assertEqual(
            treasury_sections['Operations'],
            [
                'Treasury Opening Balance', 'Cash Session Exceptional Closure', 'Treasury Ledger Entry',
                'Treasury Enablement Cycle', 'Treasury Transfer', 'Fund Advance', 'Fund Settlement',
            ],
        )
        self.assertEqual(
            treasury_sections['Reconciliation'],
            [
                'Treasury Reconciliation Item', 'Treasury Reconciliation Operation',
                'Treasury Account Reconciliation', 'Treasury Period Lock',
            ],
        )
        self.assertEqual(
            treasury_sections['Reports'],
            [
                'Treasury Account Statement', 'Collection Point Statement', 'Cash Session Summary',
                'Income and Expenses', 'Treasury Fund Status', 'Pending Fund Advances',
                'Treasury Reconciliation Status', 'Treasury Transfer History',
            ],
        )
        self.assertEqual(
            treasury_sections['Settings'],
            ['Treasury Beneficiary', 'Currency Denomination', 'Income Category', 'Expense Category', 'Treasury Settings'],
        )

    def test_billing_workspace_contains_continuity_block(self):
        workspace = load('billing/workspace/billing/billing.json')
        self.assertEqual(workspace['name'], 'Billing')
        self.assertEqual([r['custom_block_name'] for r in workspace['custom_blocks']], ['Billing Continuity Monitor'])
        content = json.loads(workspace['content'])
        self.assertEqual([r['data']['custom_block_name'] for r in content if r['type'] == 'custom_block'], ['Billing Continuity Monitor'])

    def test_each_dock_sidebar_lands_on_its_home_workspace(self):
        fixtures = {row['name'] for row in load('fixtures/custom_html_block.json')}
        for path in ROOT.glob('*/sidebar/*/*.json'):
            sidebar = load(path)
            first = sidebar['items'][0]
            self.assertEqual(
                (first['label'], first['icon'], first['link_type'], first['link_to']),
                ('Home', 'house', 'Workspace', sidebar['name']),
            )
            workspace = load(path.relative_to(ROOT).as_posix().replace('/sidebar/', '/workspace/'))
            self.assertEqual((workspace['name'], workspace['module']), (sidebar['name'], sidebar['module']))
            for block in workspace['custom_blocks']:
                self.assertIn(block['custom_block_name'], fixtures)

    def test_treasury_workspace_contains_monitor(self):
        workspace = load('treasury/workspace/treasury/treasury.json')
        self.assertEqual(workspace['name'], 'Treasury')
        self.assertEqual([r['custom_block_name'] for r in workspace['custom_blocks']], ['Treasury Monitor'])
        content = json.loads(workspace['content'])
        self.assertEqual(
            [r['data']['custom_block_name'] for r in content if r['type'] == 'custom_block'],
            ['Treasury Monitor'],
        )
        monitor = next(r for r in load('fixtures/custom_html_block.json') if r['name'] == 'Treasury Monitor')
        self.assertIn('/assets/qota/js/treasury_monitor.js', monitor['script'])
