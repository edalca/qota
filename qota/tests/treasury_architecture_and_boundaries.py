# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Product configuration, hooks, SVG icon, and Treasury schema contract tests."""

from __future__ import annotations

import ast
import json
import math
import re
from importlib import import_module
from pathlib import Path
import unittest
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parents[2]
QOTA_ROOT = REPO_ROOT / "qota"
TREASURY_ROOT = QOTA_ROOT / "treasury"


class TreasuryArchitectureAndBoundariesTests(unittest.TestCase):
	def test_modules_and_legacy_expenditures_removal(self):
		modules = [line.strip() for line in (QOTA_ROOT / "modules.txt").read_text().splitlines() if line.strip()]
		self.assertTrue({"Service Management", "Billing", "Collections", "Treasury"}.issubset(modules))
		self.assertNotIn("Expenditures", modules)

	def test_hooks_declares_no_required_apps_and_native_authorization_hooks(self):
		hooks_src = (QOTA_ROOT / "hooks.py").read_text()
		tree = ast.parse(hooks_src)
		target_keys = {"required_apps", "before_install", "permission_query_conditions", "has_permission", "doc_events"}
		assignments = {}
		for node in tree.body:
			if (
				isinstance(node, ast.Assign)
				and len(node.targets) == 1
				and isinstance(node.targets[0], ast.Name)
				and node.targets[0].id in target_keys
			):
				assignments[node.targets[0].id] = ast.literal_eval(node.value)
		self.assertEqual(assignments.get("required_apps"), [])
		def resolve(path):
			module, method = path.rsplit(".", 1)
			return getattr(import_module(module), method)

		self.assertTrue(callable(resolve(assignments["before_install"])))
		treasury_permission_hooks = (
			"Treasury Transfer",
			"Treasury Reconciliation Item",
			"Treasury Reconciliation Operation",
			"Treasury Account Reconciliation",
		)
		for hook_name in ("permission_query_conditions", "has_permission"):
			for doctype in treasury_permission_hooks:
				self.assertTrue(callable(resolve(assignments[hook_name][doctype])))
			self.assertNotIn("Treasury Account Permission", assignments[hook_name])
		self.assertIn("Billing Settings", assignments.get("doc_events", {}))
		self.assertIn("Bank Account", assignments.get("doc_events", {}))
		self.assertIn("Bank Deposit", assignments.get("doc_events", {}))

	def test_treasury_safe_duotone_svg_geometry_and_bounds(self):
		svg_text = (QOTA_ROOT / "public" / "icons" / "icons.svg").read_text()
		for forbidden in ("<mask", "<clipPath", "<defs"):
			self.assertNotIn(forbidden, svg_text)
		root = ET.fromstring(svg_text)
		ns = {"svg": "http://www.w3.org/2000/svg"}
		symbols = {el.attrib["id"]: el for el in root.findall("svg:symbol", ns)}
		self.assertIn("icon-treasury-safe-duotone", symbols)

		symbol = symbols["icon-treasury-safe-duotone"]
		x, y, width, height = map(float, symbol.attrib["viewBox"].split())

		def geometry(part):
			circle = symbol.find(f"svg:g[@class='qota-treasury-safe-{part}']/svg:circle", ns)
			return tuple(float(circle.attrib[k]) for k in ("cx", "cy", "r"))

		cx, cy, r = geometry("coin")
		dx, dy, dial_radius = geometry("dial")
		lift = float(re.search(r"\.qota-treasury-safe-coin\s*\{\s*transform: translateY.*?\* -([\d.]+)px", svg_text)[1])
		padding = float(symbol.get("stroke-width", "1.5")) / 2
		self.assertGreater(min(lift, r, dial_radius), 0)
		for center in (cy, cy - lift):
			self.assertGreaterEqual(cx - r - padding, x)
			self.assertLessEqual(cx + r + padding, x + width)
			self.assertGreaterEqual(center - r - padding, y)
			self.assertLessEqual(center + r + padding, y + height)
			self.assertGreater(math.hypot(cx - dx, center - dy) - dial_radius - r, 1.0)

	def test_all_treasury_doctypes_and_print_formats_valid_json(self):
		json_files = sorted(p for p in TREASURY_ROOT.rglob("*.json") if "__pycache__" not in p.parts)
		doctypes = []
		print_formats = []
		for path in json_files:
			data = json.loads(path.read_text())
			self.assertEqual(data.get("module"), "Treasury")
			if data.get("doctype") == "DocType":
				doctypes.append(data["name"])
			elif data.get("doctype") == "Print Format":
				print_formats.append(data["name"])
		self.assertNotIn("Treasury Account Permission", doctypes)
		self.assertEqual(len(set(doctypes)), len(doctypes))
		self.assertTrue({
			"Fund Advance", "Fund Settlement", "Fund Settlement Expense", "Treasury Transfer",
			"Treasury Reconciliation Operation", "Treasury Reconciliation Allocation", "Treasury Account Reconciliation",
			"Treasury Account Reconciliation Item", "Treasury Period Lock",
		}.issubset(doctypes))
		self.assertTrue(
			{
				"Cash Session Closing",
				"Cash Session Opening",
				"Expense Receipt",
				"Expense Voucher",
				"Income Receipt",
			}.issubset(print_formats),
		)


if __name__ == "__main__":
	unittest.main()
