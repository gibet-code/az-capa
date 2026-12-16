from __future__ import annotations

import unittest
from datetime import datetime, timezone

from storage.scheduler_state_store import SchedulerStateStore
from tests.storage._fake_table import FakeTable


def _at(hour: int = 6, minute: int = 0) -> datetime:
    return datetime(2026, 9, 2, hour, minute, tzinfo=timezone.utc)


class SchedulerStateStoreTests(unittest.TestCase):
    def _store(self) -> tuple[SchedulerStateStore, FakeTable]:
        store = SchedulerStateStore(lambda: "SchedulerRunState")
        table = FakeTable()
        store._table = lambda: table
        return store, table

    def test_claim_creates_row_and_reads_busy(self):
        store, _ = self._store()

        self.assertTrue(store.try_claim("cr_usage", "cr_usage", "refresh", "scheduled", _at()))

        state = store.get("cr_usage")
        self.assertIsNotNone(state["activeInstanceId"])
        self.assertTrue(state["activeInstanceId"].startswith("pending:"))
        self.assertEqual("refresh", state["activeAction"])
        self.assertEqual("scheduled", state["lastTrigger"])
        self.assertEqual(_at(), state["lastDispatchedAt"])

    def test_second_claim_while_active_loses(self):
        store, _ = self._store()
        self.assertTrue(store.try_claim("cr_usage", "cr_usage", "refresh", "scheduled", _at()))

        self.assertFalse(store.try_claim("cr_usage", "cr_usage", "refresh", "manual", _at(7)))

    def test_claim_on_idle_existing_row_wins(self):
        store, _ = self._store()
        store.try_claim("cr_usage", "cr_usage", "refresh", "scheduled", _at())
        store.set_active_instance("cr_usage", "inst-1")
        store.close_run("cr_usage", "completed", _at(6, 12))

        self.assertTrue(store.try_claim("cr_usage", "cr_usage", "refresh", "manual", _at(7)))
        self.assertEqual("manual", store.get("cr_usage")["lastTrigger"])

    def test_concurrent_claim_on_idle_row_loses_on_etag(self):
        store, table = self._store()
        store.try_claim("cr_usage", "cr_usage", "refresh", "scheduled", _at())
        store.close_run("cr_usage", "completed", _at(6, 12))

        # Simulate another writer changing the row between our read and write.
        original_update = table.update_entity

        def racing_update(entity, *args, **kwargs):
            table.rows[("state", "cr_usage")]["ActiveInstanceId"] = "pending:other"
            table._bump(("state", "cr_usage"))
            return original_update(entity, *args, **kwargs)

        table.update_entity = racing_update
        self.assertFalse(store.try_claim("cr_usage", "cr_usage", "refresh", "manual", _at(7)))

    def test_set_active_instance_fills_real_id(self):
        store, _ = self._store()
        store.try_claim("cr_usage", "cr_usage", "refresh", "scheduled", _at())

        store.set_active_instance("cr_usage", "inst-42")

        self.assertEqual("inst-42", store.get("cr_usage")["activeInstanceId"])

    def test_release_claim_clears_active(self):
        store, _ = self._store()
        store.try_claim("cr_usage", "cr_usage", "refresh", "scheduled", _at())

        store.release_claim("cr_usage")

        state = store.get("cr_usage")
        self.assertIsNone(state["activeInstanceId"])
        self.assertIsNone(state["activeAction"])
        self.assertEqual(_at(), state["lastDispatchedAt"])

    def test_close_run_records_outcome_and_clears_active(self):
        store, _ = self._store()
        store.try_claim("cr_usage", "cr_usage", "refresh", "scheduled", _at())
        store.set_active_instance("cr_usage", "inst-1")

        store.close_run("cr_usage", "partial", _at(6, 15))

        state = store.get("cr_usage")
        self.assertIsNone(state["activeInstanceId"])
        self.assertEqual("partial", state["lastOutcome"])
        self.assertEqual(_at(6, 15), state["lastCompletedAt"])

    def test_list_returns_only_state_rows(self):
        store, _ = self._store()
        store.try_claim("cr_usage", "cr_usage", "refresh", "scheduled", _at())
        store.try_claim("vm_usage", "vm_usage", "refresh", "scheduled", _at())
        store.record_tick(_at(6, 5))
        store.try_claim_operation("cost_details", "cost_details", "pending:one", _at())

        pipelines = {row["pipeline"] for row in store.list()}
        self.assertEqual({"cr_usage", "vm_usage"}, pipelines)

    def test_operation_gate_rejects_another_pipeline_and_wrong_owner(self):
        store, _ = self._store()
        self.assertTrue(store.try_claim_operation("cost_details", "cost_details", "pending:one", _at()))
        self.assertFalse(store.try_claim_operation("cost_details", "future_builder", "pending:two", _at()))
        self.assertFalse(store.release_operation("cost_details", "future_builder", "pending:one"))
        self.assertFalse(store.release_operation("cost_details", "cost_details", "pending:two"))
        self.assertTrue(store.set_operation_instance("cost_details", "cost_details", "pending:one", "inst-1"))
        self.assertFalse(store.release_operation("cost_details", "cost_details", "pending:one"))
        self.assertTrue(store.release_operation("cost_details", "cost_details", "inst-1"))
        self.assertTrue(store.try_claim_operation("cost_details", "future_builder", "pending:two", _at(7)))
        self.assertFalse(store.release_operation("cost_details", "cost_details", "inst-1"))
        self.assertEqual("future_builder", store.get_operation("cost_details")["pipeline"])

    def test_concurrent_operation_insert_has_one_winner(self):
        store, table = self._store()
        original_create = table.create_entity

        def racing_create(entity):
            original_create({**entity, "Pipeline": "future_builder", "ActiveInstanceId": "pending:winner"})
            return original_create(entity)

        table.create_entity = racing_create
        self.assertFalse(store.try_claim_operation("cost_details", "cost_details", "pending:loser", _at()))
        self.assertEqual("pending:winner", store.get_operation("cost_details")["activeInstanceId"])

    def test_concurrent_idle_operation_claim_has_one_winner(self):
        store, table = self._store()
        store.try_claim_operation("cost_details", "cost_details", "inst-1", _at())
        store.release_operation("cost_details", "cost_details", "inst-1")
        original_update = table.update_entity

        def racing_update(entity, **kwargs):
            table.rows[("operation", "cost_details")]["ActiveInstanceId"] = "pending:winner"
            table._bump(("operation", "cost_details"))
            return original_update(entity, **kwargs)

        table.update_entity = racing_update
        self.assertFalse(store.try_claim_operation("cost_details", "cost_details", "pending:loser", _at()))
        self.assertEqual("pending:winner", store.get_operation("cost_details")["activeInstanceId"])

    def test_concurrent_operation_release_does_not_erase_new_owner(self):
        store, table = self._store()
        store.try_claim_operation("cost_details", "cost_details", "inst-1", _at())
        original_update = table.update_entity

        def racing_update(entity, **kwargs):
            table.rows[("operation", "cost_details")]["ActiveInstanceId"] = "inst-2"
            table._bump(("operation", "cost_details"))
            return original_update(entity, **kwargs)

        table.update_entity = racing_update
        self.assertFalse(store.release_operation("cost_details", "cost_details", "inst-1"))
        self.assertEqual("inst-2", store.get_operation("cost_details")["activeInstanceId"])

    def test_expected_instance_guards_pipeline_release_and_completion(self):
        store, _ = self._store()
        store.try_claim("cost_details", "cost_details", "flush", "manual", _at(), claim_id="pending:one")
        store.release_claim("cost_details", expected_instance_id="pending:two")
        self.assertEqual("pending:one", store.get("cost_details")["activeInstanceId"])
        store.set_active_instance("cost_details", "inst-1", expected_instance_id="pending:one")
        store.close_run("cost_details", "failed", _at(), expected_instance_id="inst-older")
        self.assertEqual("inst-1", store.get("cost_details")["activeInstanceId"])
        store.close_run("cost_details", "completed", _at(), expected_instance_id="inst-1")
        self.assertIsNone(store.get("cost_details")["activeInstanceId"])

    def test_markers_round_trip_and_merge(self):
        store, _ = self._store()
        store.record_tick(_at(6, 5))
        store.record_tick(_at(6, 10), pruned_at=_at(6, 10))
        store.record_tick(_at(6, 15))

        marker = store.get_marker()
        self.assertEqual(_at(6, 15), marker["lastTickAt"])
        self.assertEqual(_at(6, 10), marker["lastPrunedAt"])


if __name__ == "__main__":
    unittest.main()
