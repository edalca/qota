# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Post-migration setup for Qota."""


def after_migrate():
	"""Provision catalogs and reconcile legacy permissions and bank identities."""
	from qota.collections.doctype.bank_account.bank_account import synchronize_bank_identities
	from qota.roles import restore_legacy_role_defaults
	from qota.setup import after_install

	after_install()
	synchronize_bank_identities()
	restore_legacy_role_defaults()
