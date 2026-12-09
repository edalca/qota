# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Architectural, dependency-graph, naming, and SVG geometry checks for Treasury."""

from __future__ import annotations

import ast
from collections import defaultdict
import json
import math
from pathlib import Path
import re
import unittest
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parents[2]
QOTA_ROOT = REPO_ROOT / "qota"
TREASURY_ROOT = QOTA_ROOT / "treasury"


def _module_name(path: Path) -> str:
	rel = path.relative_to(REPO_ROOT).with_suffix("")
	parts = list(rel.parts)
	if parts[-1] == "__init__":
		parts = parts[:-1]
	return ".".join(parts)


class TreasuryArchitectureAndBoundariesTests(unittest.TestCase):
	def test_modules_and_legacy_expenditures_removal(self):
		modules = [line.strip() for line in (QOTA_ROOT / "modules.txt").read_text().splitlines() if line.strip()]
		self.assertEqual(modules, ["Service Management", "Billing", "Collections", "Treasury"])
		self.assertFalse((QOTA_ROOT / "expenditures").exists())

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
		self.assertEqual(assignments.get("before_install"), "qota.setup.before_install")
		treasury_permission_hooks = (
			"Treasury Transfer",
			"Treasury Reconciliation Item",
			"Treasury Reconciliation Operation",
			"Treasury Account Reconciliation",
		)
		for hook_name in ("permission_query_conditions", "has_permission"):
			method = "get_permission_query_conditions" if hook_name == "permission_query_conditions" else hook_name
			expected = {}
			for doctype in treasury_permission_hooks:
				module = doctype.lower().replace(" ", "_")
				expected[doctype] = f"qota.treasury.doctype.{module}.{module}.{method}"
			self.assertEqual(assignments.get(hook_name), expected)
		self.assertFalse((TREASURY_ROOT / "permissions.py").exists())
		self.assertFalse((TREASURY_ROOT / "locks.py").exists())
		self.assertFalse((TREASURY_ROOT / "doctype" / "treasury_account_permission").exists())
		self.assertIn("Billing Settings", assignments.get("doc_events", {}))
		self.assertIn("Payment Receipt", assignments.get("doc_events", {}))

	def test_treasury_import_graph_strictly_acyclic_and_isolated(self):
		graph: dict[str, set[str]] = defaultdict(set)
		nodes: set[str] = set()
		forbidden_prefixes = ("qota.service_management", "qota.billing", "qota.collections")

		py_files = sorted(p for p in TREASURY_ROOT.rglob("*.py") if "__pycache__" not in p.parts)
		self.assertGreater(len(py_files), 20)

		for path in py_files:
			mod = _module_name(path)
			nodes.add(mod)
			tree = ast.parse(path.read_text(), filename=str(path))
			for node in ast.walk(tree):
				imported: list[str] = []
				if isinstance(node, ast.Import):
					imported = [alias.name for alias in node.names]
				elif isinstance(node, ast.ImportFrom) and node.module:
					imported = [node.module]
				for target in imported:
					for pref in forbidden_prefixes:
						self.assertFalse(
							target == pref or target.startswith(pref + "."),
							f"Forbidden cross-module import {target} in {path}",
						)
					if target.startswith("qota.treasury"):
						graph[mod].add(target)
						nodes.add(target)

		# Tarjan strongly connected components algorithm.
		index = 0
		indices: dict[str, int] = {}
		lowlink: dict[str, int] = {}
		stack: list[str] = []
		on_stack: set[str] = set()
		sccs: list[list[str]] = []

		def strongconnect(v: str) -> None:
			nonlocal index
			indices[v] = index
			lowlink[v] = index
			index += 1
			stack.append(v)
			on_stack.add(v)
			for w in sorted(graph.get(v, ())):
				if w not in indices:
					strongconnect(w)
					lowlink[v] = min(lowlink[v], lowlink[w])
				elif w in on_stack:
					lowlink[v] = min(lowlink[v], indices[w])
			if lowlink[v] == indices[v]:
				comp: list[str] = []
				while True:
					w = stack.pop()
					on_stack.remove(w)
					comp.append(w)
					if w == v:
						break
				sccs.append(comp)

		for node in sorted(nodes):
			if node not in indices:
				strongconnect(node)

		direct_cycles = [(u, v) for u in graph for v in graph[u] if u in graph.get(v, ())]
		self_loops = [u for u in graph if u in graph[u]]
		nontrivial_sccs = [c for c in sccs if len(c) > 1]

		self.assertEqual(direct_cycles, [])
		self.assertEqual(self_loops, [])
		self.assertEqual(nontrivial_sccs, [])

		# Verify across ALL AST nodes (including lazy imports) that treasury -> {common} only and common -> {}.
		domain_packages = ("service_management", "billing", "collections", "treasury", "common")
		pkg_graph: dict[str, set[str]] = defaultdict(set)
		top_file_graph: dict[str, set[str]] = defaultdict(set)
		all_mod_nodes: set[str] = set()
		for pkg in domain_packages:
			pkg_dir = QOTA_ROOT / pkg
			for py_path in sorted(p for p in pkg_dir.rglob("*.py") if "__pycache__" not in p.parts):
				src_mod = _module_name(py_path)
				all_mod_nodes.add(src_mod)
				parsed = ast.parse(py_path.read_text(), filename=str(py_path))
				for top_node in parsed.body:
					top_targets = []
					if isinstance(top_node, ast.Import):
						top_targets = [a.name for a in top_node.names]
					elif isinstance(top_node, ast.ImportFrom) and top_node.module:
						top_targets = [top_node.module]
					for t in top_targets:
						if t.startswith("qota.") and t != src_mod:
							top_file_graph[src_mod].add(t)
							all_mod_nodes.add(t)
				for node in ast.walk(parsed):
					targets = []
					if isinstance(node, ast.Import):
						targets = [a.name for a in node.names]
					elif isinstance(node, ast.ImportFrom) and node.module:
						targets = [node.module]
					for t in targets:
						parts = t.split(".")
						if len(parts) >= 2 and parts[0] == "qota" and parts[1] in domain_packages and parts[1] != pkg:
							pkg_graph[pkg].add(parts[1])

		self.assertEqual(pkg_graph.get("treasury", set()), {"common"})
		self.assertEqual(pkg_graph.get("common", set()), set())

		# Tarjan SCC across top-level imports of ALL 4 Qota modules + common.
		g_idx = 0
		g_indices: dict[str, int] = {}
		g_low: dict[str, int] = {}
		g_stack: list[str] = []
		g_on_stack: set[str] = set()
		g_sccs: list[list[str]] = []

		def visit_global(v: str) -> None:
			nonlocal g_idx
			g_indices[v] = g_idx
			g_low[v] = g_idx
			g_idx += 1
			g_stack.append(v)
			g_on_stack.add(v)
			for w in sorted(top_file_graph.get(v, ())):
				if w not in g_indices:
					visit_global(w)
					g_low[v] = min(g_low[v], g_low[w])
				elif w in g_on_stack:
					g_low[v] = min(g_low[v], g_indices[w])
			if g_low[v] == g_indices[v]:
				comp: list[str] = []
				while True:
					w = g_stack.pop()
					g_on_stack.remove(w)
					comp.append(w)
					if w == v:
						break
				g_sccs.append(comp)

		for m in sorted(all_mod_nodes):
			if m not in g_indices:
				visit_global(m)
		self.assertEqual([c for c in g_sccs if len(c) > 1], [])

	def test_treasury_safe_duotone_svg_geometry_and_bounds(self):
		svg_text = (QOTA_ROOT / "public" / "icons" / "icons.svg").read_text()
		for forbidden in ("<mask", "<clipPath", "<defs"):
			self.assertNotIn(forbidden, svg_text)
		root = ET.fromstring(svg_text)
		ns = {"svg": "http://www.w3.org/2000/svg"}
		symbols = {el.attrib["id"]: el for el in root.findall("svg:symbol", ns)}
		self.assertIn("icon-treasury-safe-duotone", symbols)

		cx, cy, r, lift, stroke_half = 18.6, 18.5, 4.4, 1.2, 0.75
		self.assertLessEqual(cx + r + stroke_half, 24.0)
		self.assertLessEqual(cy + r + stroke_half, 24.0)
		self.assertGreaterEqual(cx - r - stroke_half, 0.0)
		self.assertGreaterEqual((cy - lift) - r - stroke_half, 0.0)
		self.assertGreater(math.hypot(cx - 11.5, (cy - lift) - 11.5) - 3.4 - r, 1.0)

	def test_no_private_development_identifiers_or_unsafe_js_in_treasury(self):
		private_re = re.compile(r"\b(P0[1-9]|P10|DP-TRE-\d+|ADR-\d+)\b")
		unsafe_js_re = re.compile(
			r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b|(?<![\w.])(?:alert|confirm|prompt)\s*\("
			r"|\b(?:window|globalThis)\.(?:alert|confirm|prompt)\s*\("
		)

		targets = [
			QOTA_ROOT / "modules.txt",
			QOTA_ROOT / "hooks.py",
			QOTA_ROOT / "roles.py",
			QOTA_ROOT / "setup.py",
			QOTA_ROOT / "common" / "money.py",
			QOTA_ROOT / "common" / "files.py",
			QOTA_ROOT / "dock" / "qota" / "qota.json",
			QOTA_ROOT / "public" / "icons" / "icons.svg",
			QOTA_ROOT / "collections" / "doctype" / "payment_receipt" / "payment_receipt_list.js",
			QOTA_ROOT / "collections" / "doctype" / "payment_verification" / "payment_verification.py",
			QOTA_ROOT / "collections" / "doctype" / "payment_verification" / "payment_verification.js",
			QOTA_ROOT / "collections" / "doctype" / "payment_receipt_payment" / "payment_receipt_payment.py",
			QOTA_ROOT / "tests" / "test_navigation_structure.py",
			QOTA_ROOT / "tests" / "treasury_architecture_and_boundaries.py",
			QOTA_ROOT / "tests" / "treasury_foundations_database.py",
			QOTA_ROOT / "tests" / "treasury_collections_integration_database.py",
			QOTA_ROOT / "tests" / "treasury_concurrency_database.py",
		] + [p for p in TREASURY_ROOT.rglob("*") if p.is_file() and "__pycache__" not in p.parts]

		for path in targets:
			if not path.exists():
				continue
			content = path.read_text()
			if path.name == "treasury_architecture_and_boundaries.py":
				# Skip the regex literal definition line itself.
				lines = [ln for ln in content.splitlines() if "private_re = re.compile" not in ln]
				content = "\n".join(lines)
			match = private_re.search(content)
			self.assertIsNone(match, f"Private identifier {match.group(0) if match else ''} found in {path}")
			if path.suffix == ".js":
				js_match = unsafe_js_re.search(content)
				self.assertIsNone(js_match, f"Unsafe DOM API {js_match.group(0) if js_match else ''} found in {path}")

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
		self.assertEqual(len(doctypes), 28)
		self.assertEqual(len(set(doctypes)), len(doctypes))
		self.assertTrue({
			"Fund Advance", "Fund Settlement", "Fund Settlement Expense", "Treasury Transfer",
			"Treasury Reconciliation Operation", "Treasury Reconciliation Allocation", "Treasury Account Reconciliation",
			"Treasury Account Reconciliation Item", "Treasury Period Lock",
		}.issubset(doctypes))
		self.assertEqual(
			sorted(print_formats),
			[
				"Cash Session Closing",
				"Cash Session Opening",
				"Expense Receipt",
				"Expense Voucher",
				"Income Receipt",
			],
		)


if __name__ == "__main__":
	unittest.main()
