# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Child table assigning Collection Users to Restricted Access Collection Points."""


from qota.common.transactions import (
	ProtectedChild,
	block_child_row_trash,
	block_direct_child_write,
	block_document_rename,
)


class CollectionPointAssignment(ProtectedChild):
	def validate(self):
		block_direct_child_write(self)

	def on_trash(self):
		block_child_row_trash(self)

	def before_rename(self, old=None, new=None, merge=False):
		block_document_rename(self, old, new, merge=merge)

	def before_update_after_submit(self):
		block_direct_child_write(self)
