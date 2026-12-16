from __future__ import annotations

import copy
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from azure.core.exceptions import HttpResponseError

from storage.cost_details_config_store import CostDetailsConfigConflictError, CostDetailsConfigStore
from storage.scheduler_config_store import SchedulerConfigStore
from tests.storage._fake_table import FakeTable

SOURCE = {"sourceId": "example-source", "scope": "/providers/microsoft.billing/billingaccounts/example",
          "agreementType": "EnterpriseAgreement", "accountName": "Example", "displayName": "Example"}
NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)
WHO = {"objectId": "example-admin"}


class TransactionTable(FakeTable):
    def submit_transaction(self, operations):
        saved = copy.deepcopy((self.rows, self._etags, self._seq))
        try:
            for operation in operations:
                action, entity, *options = operation
                kwargs = options[0] if options else {}
                if action == "delete":
                    self.delete_entity(entity["PartitionKey"], entity["RowKey"], **kwargs)
                else:
                    getattr(self, action + "_entity")(entity, **kwargs)
        except Exception:
            self.rows, self._etags, self._seq = saved
            raise


class CostDetailsConfigStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = CostDetailsConfigStore()
        self.table = TransactionTable()
        self.store._table = lambda: self.table

    def toggle(self, enabled, revision):
        return self.store.patch(SOURCE, enabled=enabled, expected_revision=revision, updated_by=WHO, updated_at=NOW)

    def test_disabling_last_source_preserves_revision_and_audit(self):
        self.assertEqual({"revision": 0, "sources": [], "updatedAt": None}, self.store.read())
        self.toggle(True, 0)
        self.assertEqual([SOURCE], self.store.enabled_sources())
        self.toggle(False, 1)
        self.assertEqual([], self.store.enabled_sources())
        self.assertEqual(2, self.store.get()["revision"])
        row = self.table.rows[("cost_details_sources", "!revision")]
        self.assertEqual(WHO, json.loads(row["UpdatedBy"]))
        self.assertFalse(row["Enabled"])
        self.assertEqual(3, self.toggle(True, 2)["revision"])

    def test_stale_revision_and_concurrent_write_do_not_change_sources(self):
        self.toggle(True, 0)
        with self.assertRaises(CostDetailsConfigConflictError):
            self.toggle(False, 0)
        original = self.table.submit_transaction

        def racing(operations):
            self.table._bump(("cost_details_sources", "!revision"))
            return original(operations)

        with patch.object(self.table, "submit_transaction", side_effect=racing):
            with self.assertRaises(CostDetailsConfigConflictError):
                self.toggle(False, 1)
        self.assertEqual([SOURCE], self.store.enabled_sources())
        self.assertEqual(1, self.store.get()["revision"])

    def test_failed_source_write_rolls_back_revision_and_audit(self):
        error = HttpResponseError("Unavailable")
        error.status_code = 503
        with patch.object(self.table, "upsert_entity", side_effect=error):
            with self.assertRaises(HttpResponseError):
                self.toggle(True, 0)
        self.assertEqual(0, self.store.get()["revision"])
        self.assertEqual([], self.store.enabled_sources())

    def test_scheduler_reset_does_not_reset_sources_or_revision(self):
        self.toggle(True, 0)
        scheduler = SchedulerConfigStore()
        scheduler._table = lambda: self.table
        self.table.create_entity({"PartitionKey": "config", "RowKey": "cost_details"})
        self.assertEqual(1, scheduler.clear())
        self.assertEqual([SOURCE], self.store.enabled_sources())
        self.assertEqual(1, self.store.get()["revision"])

    def test_read_retries_when_revision_changes_across_query_pages(self):
        self.toggle(True, 0)
        query = self.table.query_entities
        count = 0

        def racing(query_filter):
            nonlocal count
            count += 1
            rows = query(query_filter)
            if count == 1:
                self.table.rows[("cost_details_sources", "!revision")]["Revision"] = 2
                self.table._bump(("cost_details_sources", "!revision"))
            return rows

        with patch.object(self.table, "query_entities", side_effect=racing):
            self.assertEqual(2, self.store.read()["revision"])
        self.assertEqual(2, count)
