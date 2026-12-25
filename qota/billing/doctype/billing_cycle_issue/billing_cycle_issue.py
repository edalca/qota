# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

from __future__ import annotations

from contextlib import contextmanager

import frappe
from frappe import _

from qota.common.transactions import ProtectedChild, block_direct_child_write, block_document_rename

_AUTHORIZED_REPLACE_PARENTS: set[str] = set()


@contextmanager
def authorize_cycle_issue_replacement(cycle_name: str):
	"""Private context authorizing Billing Cycle to replace its diagnostic issues."""
	_AUTHORIZED_REPLACE_PARENTS.add(cycle_name)
	try:
		yield
	finally:
		_AUTHORIZED_REPLACE_PARENTS.discard(cycle_name)


class BillingCycleIssue(ProtectedChild):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
	# end: auto-generated types

	def on_trash(self):
		if self.parent not in _AUTHORIZED_REPLACE_PARENTS:
			frappe.throw(
				_("Direct deletion of Billing Cycle Issue rows is not permitted."),
				frappe.PermissionError,
			)

	def before_rename(self, old, new, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def validate(self):
		block_direct_child_write(self)

	def before_update_after_submit(self):
		block_direct_child_write(self)
