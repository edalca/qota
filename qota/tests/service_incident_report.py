"""Exercise the native service incident lifecycle on an isolated Qota site."""

from contextlib import ExitStack
from datetime import datetime
import unittest
import uuid
from unittest.mock import patch

import frappe
from frappe.utils import get_datetime

from qota import setup
from qota.service_management.doctype.service_incident_report import service_incident_report as incidents


DOCTYPE = "Service Incident Report"
DESCRIPTION = "Equipment stopped working"
STAMP = datetime(2026, 11, 20, 15, 4, 5)


class ServiceIncidentReportTests(unittest.TestCase):
    def setUp(self):
        frappe.set_user("Administrator")
        frappe.db.rollback()
        stack = self.enterContext(ExitStack())
        stack.enter_context(patch.object(frappe.db, "commit", lambda *args, **kwargs: None))
        self.addCleanup(self._restore)
        self.prefix = "INCIDENT-TEST-" + uuid.uuid4().hex[:10]
        frappe.local.lang = "en"
        self.contract = self._fixture("Service Contract", "contract")
        self.service_type = self._fixture("Service Type", "lighting", service_name="Street lighting")
        self.service = self._fixture(
            "Contract Service", "lighting-service", service_contract=self.contract, service_type=self.service_type
        )

    def _restore(self):
        frappe.set_user("Administrator")
        frappe.db.rollback()

    def _fixture(self, doctype, suffix, **fields):
        doc = frappe.get_doc(dict(doctype=doctype, name=f"{self.prefix}-{suffix}", **fields))
        doc.db_insert()
        return doc.name

    def _insert(self):
        return incidents.create_service_incident_report(self.contract, self.service, DESCRIPTION)

    def _user(self, roles=()):
        return frappe.get_doc(dict(
            doctype="User",
            email=f"{self.prefix.lower()}-{uuid.uuid4().hex[:6]}@example.com",
            first_name="Incident Test",
            user_type="System User",
            send_welcome_email=0,
            roles=[dict(role=role) for role in roles],
        )).insert(ignore_permissions=True).name

    def test_permissions_leave_manual_create_and_delete_disabled(self):
        meta = frappe.get_meta(DOCTYPE)
        permission = next(row for row in meta.permissions if row.role == "System Manager")
        self.assertEqual(tuple(int(permission.get(field) or 0) for field in ("read", "write", "create", "delete")),
                         (1, 1, 0, 0))
        self.assertEqual(meta.allow_rename, 0)
        self.assertNotIn(incidents.create_service_incident_report, frappe.whitelisted)

    def test_desk_create_is_rejected_and_technical_create_remains_available(self):
        manager = self._user(["System Manager"])
        frappe.set_user(manager)
        values = dict(
            doctype=DOCTYPE, service_contract=self.contract, contract_service=self.service,
            description=DESCRIPTION, reported_at=STAMP, status="Pending",
        )
        with self.assertRaises(frappe.PermissionError):
            frappe.get_doc(values).insert()

        frappe.set_user("Administrator")
        manual = frappe.get_doc(values)
        with self.assertRaisesRegex(frappe.PermissionError, "authorized service incident creation"):
            manual.insert(ignore_permissions=True)
        manual.flags.incident_creation_authorization = True
        with self.assertRaises(frappe.PermissionError):
            manual.db_insert()

        frappe.set_user(manager)
        with patch.object(incidents, "now_datetime", return_value=STAMP):
            doc = self._insert()
        stored = frappe.get_doc(DOCTYPE, doc.name)
        self.assertIs(type(stored), incidents.ServiceIncidentReport)
        self.assertEqual(stored.owner, manager)
        self.assertEqual(stored.status, "Pending")
        self.assertEqual(get_datetime(stored.reported_at), STAMP)
        self.assertFalse(stored.seen_by)
        self.assertFalse(stored.seen_at)
        with self.assertRaises(frappe.PermissionError):
            stored.delete()

        plain = self._user()
        frappe.set_user(plain)
        frappe.local.lang = "en"
        with self.assertRaises(frappe.PermissionError):
            self._insert()
        stored.status = "Seen"
        with self.assertRaises(frappe.PermissionError):
            stored.save(ignore_permissions=True)
        with self.assertRaises(frappe.PermissionError):
            stored.db_update()

        frappe.set_user("Guest")
        frappe.local.lang = "en"
        with self.assertRaisesRegex(frappe.PermissionError, "Authentication required"):
            self._insert()
        with self.assertRaisesRegex(frappe.PermissionError, "Authentication required"):
            stored.db_update()
        self.assertEqual(frappe.db.get_value(DOCTYPE, stored.name, "status"), "Pending")

        frappe.set_user(manager)
        stored.reload()
        stored.status = "Seen"
        stored.save()
        self.assertEqual(stored.seen_by, manager)
        self.assertTrue(stored.seen_at)

    def test_reports_accept_different_service_types_and_reject_a_cross_contract_link(self):
        other_contract = self._fixture("Service Contract", "other-contract")
        other_type = self._fixture("Service Type", "waste", service_name="Waste collection")
        other_service = self._fixture(
            "Contract Service", "waste-service", service_contract=other_contract, service_type=other_type
        )
        lighting = self._insert()
        waste = incidents.create_service_incident_report(other_contract, other_service, "Scheduled pickup missed")
        self.assertEqual((lighting.service_contract, lighting.contract_service), (self.contract, self.service))
        self.assertEqual((waste.service_contract, waste.contract_service), (other_contract, other_service))
        with self.assertRaisesRegex(frappe.ValidationError, "must belong to the specified Service Contract"):
            incidents.create_service_incident_report(self.contract, other_service, DESCRIPTION)
        self.assertEqual(frappe.db.count(DOCTYPE, {"service_contract": self.contract}), 1)
        with self.assertRaises(frappe.LinkValidationError):
            incidents.create_service_incident_report(self.contract, self.prefix + "-missing", DESCRIPTION)

    def test_invalid_report_data_is_rejected_at_persistence(self):
        for description in ("tiny", "a" * 4001, "valid text\x01"):
            with self.subTest(length=len(description)):
                with self.assertRaisesRegex(frappe.ValidationError, "between 5 and 4000"):
                    incidents.create_service_incident_report(self.contract, self.service, description)
        with self.assertRaises(frappe.MandatoryError):
            incidents.create_service_incident_report(self.contract, self.service, " \n\t")
        for values in (dict(status="Seen"), dict(seen_by="Administrator"), dict(seen_at=STAMP)):
            with self.subTest(fields=tuple(values)):
                doc = frappe.new_doc(DOCTYPE)
                doc.update(values)
                with patch.object(frappe, "new_doc", return_value=doc):
                    with self.assertRaisesRegex(frappe.ValidationError, "must start as Pending"):
                        self._insert()
        self.assertEqual(frappe.db.count(DOCTYPE, {"service_contract": self.contract}), 0)

    def test_content_stays_immutable_and_seen_records_the_server_actor(self):
        doc = self._insert()
        for values in (dict(description="Changed description"), dict(service_contract="elsewhere"),
                       dict(contract_service="elsewhere"), dict(reported_at=STAMP)):
            modified = frappe.get_doc(DOCTYPE, doc.name)
            modified.update(values)
            with self.assertRaisesRegex(frappe.ValidationError, "immutable"):
                modified.db_update()
        with self.assertRaisesRegex(frappe.ValidationError, "immutable"):
            doc.before_rename()
        with self.assertRaisesRegex(frappe.PermissionError, "cannot be deleted"):
            doc.delete(ignore_permissions=True)

        doc.status, doc.seen_by, doc.seen_at = "Seen", "Guest", datetime(2000, 1, 1)
        with patch.object(incidents, "now_datetime", return_value=STAMP):
            doc.save()
        doc.reload()
        self.assertEqual(doc.description, DESCRIPTION)
        self.assertEqual(doc.seen_by, "Administrator")
        self.assertEqual(get_datetime(doc.seen_at), STAMP)

    def test_reverse_and_repeated_acknowledgment_keep_the_first_actor_and_time(self):
        first = self._insert()
        stale = frappe.get_doc(DOCTYPE, first.name)
        first.status = "Seen"
        with patch.object(incidents, "now_datetime", return_value=STAMP):
            first.save()

        second_manager = self._user(["System Manager"])
        frappe.set_user(second_manager)
        frappe.local.lang = "en"
        stale.status, stale.seen_by, stale.seen_at = "Seen", second_manager, datetime(2000, 1, 1)
        stale.db_update()
        stale.reload()
        self.assertEqual(stale.seen_by, "Administrator")
        self.assertEqual(get_datetime(stale.seen_at), STAMP)
        stale.status = "Pending"
        with self.assertRaisesRegex(frappe.ValidationError, "only be marked as Seen"):
            stale.save()
        self.assertEqual(frappe.db.get_value(DOCTYPE, stale.name, "status"), "Seen")

    def test_navigation_places_the_link_inside_operations_once(self):
        self._set_root_link()
        before = self._other_items()
        setup.ensure_navigation()
        sidebar = frappe.get_doc("Sidebar", "Service Management")
        links = [row for row in sidebar.items if row.link_to == "Service Incident Report"]
        self.assertEqual(len(links), 1)
        self.assertTrue(setup._incident_link_matches(links[0]))
        labels = [row.label for row in sidebar.items]
        self.assertLess(labels.index("Operations"), labels.index("Service Incident Report"))
        self.assertLess(labels.index("Service Status Cycle"), labels.index("Service Incident Report"))
        self.assertLess(labels.index("Service Incident Report"), labels.index("Reports"))
        self.assertEqual(self._other_items(), before)

        self._settle_dock_title()
        with patch.object(setup, "_save_navigation") as save:
            setup.ensure_navigation()
        self.assertFalse(save.called)

        for row in list(sidebar.items):
            if row.link_to == "Service Incident Report":
                sidebar.remove(row)
        setup._save_navigation(sidebar)
        setup.ensure_navigation()
        sidebar = frappe.get_doc("Sidebar", "Service Management")
        links = [row for row in sidebar.items if row.link_to == "Service Incident Report"]
        self.assertEqual(len(links), 1)
        self.assertTrue(setup._incident_link_matches(links[0]))
        labels = [row.label for row in sidebar.items]
        self.assertLess(labels.index("Service Incident Report"), labels.index("Reports"))

        sidebar.append("items", dict(setup.SERVICE_INCIDENT_REPORT_LINK))
        setup._save_navigation(sidebar)
        setup.ensure_navigation()
        sidebar = frappe.get_doc("Sidebar", "Service Management")
        self.assertEqual(sum(row.link_to == "Service Incident Report" for row in sidebar.items), 1)

        for row in list(sidebar.items):
            if row.label == "Operations" or row.link_to == "Service Incident Report":
                sidebar.remove(row)
        setup._save_navigation(sidebar)
        setup.ensure_navigation()
        sidebar = frappe.get_doc("Sidebar", "Service Management")
        self.assertFalse(any(row.label == "Operations" for row in sidebar.items))
        self.assertFalse(any(row.link_to == "Service Incident Report" for row in sidebar.items))

    def _set_root_link(self):
        sidebar = frappe.get_doc("Sidebar", "Service Management")
        for row in list(sidebar.items):
            if row.link_to == "Service Incident Report":
                sidebar.remove(row)
        sidebar.append("items", dict(
            type="Link",
            label="Service Incident Report",
            link_type="DocType",
            link_to="Service Incident Report",
            child=0,
            indent=0,
            icon="clipboard",
            open_in_new_tab=1,
        ))
        setup._save_navigation(sidebar)

    def _other_items(self):
        sidebar = frappe.get_doc("Sidebar", "Service Management")
        return [
            (row.type, row.label, row.link_to, int(row.child or 0))
            for row in sidebar.items
            if row.link_to != "Service Incident Report"
        ]

    def _settle_dock_title(self):
        dock = frappe.get_doc("Dock", "qota")
        for row in dock.items:
            if row.link_type == "Sidebar" and row.link_to == "Service Management":
                row.title = "Service Management"
        setup._save_navigation(dock)
