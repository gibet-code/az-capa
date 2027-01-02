from __future__ import annotations

import asyncio
from dataclasses import replace
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from core import settings
from services.data_collection import registry
from services.data_collection.dispatcher import (
    ConfigUpdateError,
    DataCollectionDispatcher,
    OperationOwnershipError,
    RunStatus,
    normalize_progress,
)
from storage.scheduler_config_store import SchedulerConfigStore
from storage.scheduler_history_store import SchedulerHistoryStore
from storage.scheduler_state_store import SchedulerStateStore
from tests.storage._fake_table import FakeTable

_NOW = datetime(2026, 9, 2, 8, 0, tzinfo=timezone.utc)


class FakeFeatureService:
    def __init__(self, enabled: set[str] | None = None) -> None:
        self.enabled = enabled or {"odcr", "allocation_events"}
        self.calls = 0

    def enabled_ids(self) -> frozenset[str]:
        self.calls += 1
        return frozenset(self.enabled)


class FakeDurableClient:
    def __init__(self) -> None:
        self.started: list[tuple[str, str]] = []
        self.statuses: dict[str, RunStatus] = {}
        self.fail_orchestrators: set[str] = set()

    async def start_new(self, orchestrator: str, instance_id: str, client_input: dict | None = None) -> None:
        if orchestrator in self.fail_orchestrators:
            raise RuntimeError(f"start_new failed for {orchestrator}")
        self.started.append((orchestrator, instance_id))
        self.statuses.setdefault(instance_id, RunStatus("Running"))

    async def get_status(self, instance_id: str) -> RunStatus | None:
        return self.statuses.get(instance_id)

    def started_orchestrators(self) -> set[str]:
        return {orchestrator for orchestrator, _ in self.started}


class DispatcherTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.state = SchedulerStateStore(lambda: "SchedulerRunState")
        state_table = FakeTable()
        self.state._table = lambda: state_table
        self.history = SchedulerHistoryStore(lambda: "SchedulerRunHistory")
        history_table = FakeTable()
        self.history._table = lambda: history_table
        self.config = SchedulerConfigStore(lambda: "SchedulerConfig")
        config_table = FakeTable()
        self.config._table = lambda: config_table
        self.client = FakeDurableClient()
        self.features = FakeFeatureService()
        self.now = _NOW
        self.dispatcher = DataCollectionDispatcher(
            state_store=self.state,
            history_store=self.history,
            config_store=self.config,
            feature_service=self.features,
            clock=lambda: self.now,
        )

    def _disable(self, pipeline_id: str) -> None:
        self.config.patch(
            pipeline_id,
            enabled=False,
            frequency_seconds=registry.get(pipeline_id).default_frequency_seconds,
            anchor_seconds=registry.get(pipeline_id).default_anchor_seconds,
            expected_revision=None,
            updated_by={"objectId": "admin"},
            updated_at=self.now,
        )


class StartTests(DispatcherTestBase):
    async def test_projection_manual_refresh_when_disabled_without_features_uses_shared_gate_and_history(self):
        self.features.enabled = set()
        self._disable("cost_details_projection")
        scheduled = await self.dispatcher.start(self.client, "cost_details_projection", "refresh", "scheduled")
        self.assertEqual("disabled", scheduled.status)
        first = await self.dispatcher.start(self.client, "cost_details_projection", "refresh", "manual")
        self.assertEqual("started", first.status)
        self.assertEqual(0, self.features.calls)
        for action in ("refresh", "flush"):
            self.assertEqual("busy", (await self.dispatcher.start(
                self.client, "cost_details", action, "manual",
            )).status)
        self.assertEqual("busy", (await self.dispatcher.start(
            self.client, "cost_details_projection", "flush", "manual",
        )).status)
        self.dispatcher.record_outcome("cost_details_projection", first.instance_id, "completed", {
            "progress": {"complete": 1.0, "label": "Projection completed"},
        })
        history = await self.dispatcher.run_history(self.client, "cost_details_projection")
        self.assertEqual("completed", history["runs"][0]["status"])
        self.assertEqual(1.0, history["runs"][0]["progress"]["complete"])
        second = await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
        self.assertEqual("started", second.status)
        self.assertEqual("busy", (await self.dispatcher.start(
            self.client, "cost_details_projection", "refresh", "manual",
        )).status)

    async def test_start_records_state_and_history(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")

        self.assertEqual("started", result.status)
        self.assertEqual(1, len(self.client.started))
        state = self.state.get("cr_usage")
        self.assertEqual(result.instance_id, state["activeInstanceId"])
        self.assertEqual("manual", state["lastTrigger"])
        run = self.history.list_by_pipeline("cr_usage")[0]
        self.assertEqual("running", run["status"])
        self.assertEqual(result.instance_id, run["instanceId"])

    async def test_second_start_is_busy(self):
        await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")

        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")

        self.assertEqual("busy", result.status)
        self.assertEqual(1, len(self.client.started))

    async def test_lost_claim_returns_busy_without_start(self):
        # Force the atomic claim to lose (simulating a concurrent winner).
        self.state.try_claim = lambda *args, **kwargs: False

        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")

        self.assertEqual("busy", result.status)
        self.assertEqual([], self.client.started)

    async def test_start_new_failure_releases_claim(self):
        self.client.fail_orchestrators.add("cr_usage_refresh_orchestrator")

        with self.assertRaises(RuntimeError):
            await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")

        # Scope must not be wedged busy after a failed launch.
        self.assertIsNone(self.state.get("cr_usage")["activeInstanceId"])
        self.assertEqual([], self.history.list_by_pipeline("cr_usage"))

    async def test_scheduled_refresh_skipped_when_disabled(self):
        self._disable("cr_usage")

        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "scheduled")

        self.assertEqual("disabled", result.status)
        self.assertEqual([], self.client.started)

    async def test_manual_refresh_allowed_when_disabled(self):
        self._disable("cr_usage")

        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")

        self.assertEqual("started", result.status)

    async def test_refresh_not_started_when_no_enabled_feature_requires_it(self):
        self.features.enabled = {"odcr"}

        result = await self.dispatcher.start(self.client, "activity_log", "refresh", "manual")

        self.assertEqual("not_required", result.status)
        self.assertEqual([], self.client.started)

    async def test_flush_allowed_when_no_enabled_feature_requires_collector(self):
        self.features.enabled = {"odcr"}

        result = await self.dispatcher.start(self.client, "activity_log", "flush", "manual")

        self.assertEqual("started", result.status)

    async def test_always_required_collector_does_not_read_feature_state(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")

        self.assertEqual("started", result.status)
        self.assertEqual(0, self.features.calls)

    async def test_collector_with_multiple_dependencies_uses_any_enabled_feature(self):
        descriptor = replace(
            registry.get("activity_log"),
            required_by_features=("odcr", "allocation_events"),
        )
        self.features.enabled = {"odcr"}

        self.assertTrue(self.dispatcher.collector_required(descriptor))

    def test_empty_feature_dependency_is_never_required_without_feature_read(self):
        descriptor = replace(registry.get("activity_log"), required_by_features=())

        self.assertFalse(self.dispatcher.collector_required(descriptor))
        self.assertEqual(0, self.features.calls)

    async def test_flush_on_non_flush_pipeline_raises(self):
        with self.assertRaises(ValueError):
            await self.dispatcher.start(self.client, "subscription_reference", "flush", "manual")

    async def test_start_unknown_pipeline_raises_keyerror(self):
        with self.assertRaises(KeyError):
            await self.dispatcher.start(self.client, "nope", "refresh", "manual")


class ScopeBusyTests(DispatcherTestBase):
    async def test_idle_scope_not_busy(self):
        self.assertFalse(await self.dispatcher.scope_busy(self.client, "cr_usage"))

    async def test_claim_whose_run_never_appears_is_busy_then_released(self):
        # The process can stop between the claim and the launch.
        for pipeline in ("cr_usage", "cost_details"):
            with self.subTest(pipeline=pipeline):
                self.state.try_claim(pipeline, pipeline, "refresh", "manual", self.now, "lost")
                if pipeline == "cost_details":
                    self.state.try_claim_operation("cost_details", pipeline, "lost", self.now)
                self.assertEqual("busy", (await self.dispatcher.start(self.client, pipeline, "refresh", "manual")).status)
                self.now += timedelta(minutes=5)
                self.assertEqual(
                    "started", (await self.dispatcher.start(self.client, pipeline, "refresh", "manual")).status,
                )

    async def test_run_is_matched_to_its_claim_when_recording_the_launch_fails(self):
        with mock.patch.object(self.history, "open_row", side_effect=RuntimeError("storage unavailable")):
            with self.assertRaises(RuntimeError):
                await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
        _, instance_id = self.client.started[0]
        self.dispatcher.assert_operation_owner("cost_details", instance_id)
        self.dispatcher.record_outcome("cost_details", instance_id, "completed")
        self.assertFalse(await self.dispatcher.scope_busy(self.client, "cost_details"))

    async def test_running_instance_is_busy(self):
        await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.assertTrue(await self.dispatcher.scope_busy(self.client, "cr_usage"))

    async def test_terminal_instance_self_heals(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.client.statuses[result.instance_id] = RunStatus("Completed", output={"upserted": 3})

        busy = await self.dispatcher.scope_busy(self.client, "cr_usage")

        self.assertFalse(busy)
        self.assertIsNone(self.state.get("cr_usage")["activeInstanceId"])
        run = self.history.list_by_pipeline("cr_usage")[0]
        self.assertEqual("completed", run["status"])
        self.assertEqual({"upserted": 3}, run["summary"])

    async def test_missing_status_self_heals_as_failed(self):
        await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.client.statuses.clear()  # instance vanished (worker crash)
        self.now += timedelta(minutes=5)

        busy = await self.dispatcher.scope_busy(self.client, "cr_usage")

        self.assertFalse(busy)
        self.assertEqual("failed", self.state.get("cr_usage")["lastOutcome"])


class OperationGateTests(DispatcherTestBase):
    async def test_targeted_and_full_flush_share_start_and_history(self):
        for operation_input in (None, {}, {"targets": ["ea-example", "other/2026-11"]}):
            with self.subTest(operation_input=operation_input):
                with mock.patch.object(
                    self.client, "start_new", wraps=self.client.start_new,
                ) as start:
                    result = await self.dispatcher.start(
                        self.client, "cost_details", "flush", "manual",
                        operation_input=operation_input,
                    )
                start.assert_awaited_once_with(
                    "cost_details_flush_orchestrator", result.instance_id,
                    {"operationInput": operation_input} if operation_input else {},
                )
                self.assertEqual("started", result.status)
                self.assertEqual(result.instance_id, self.state.get_operation("cost_details")["activeInstanceId"])
                self.assertEqual("flush", self.history.list_by_pipeline("cost_details")[0]["action"])
                self.dispatcher.record_outcome("cost_details", result.instance_id, "completed")

    async def test_invalid_operation_input_rejected_before_claim_or_launch(self):
        cases = [
            ("cost_details", "flush", []),
            ("cost_details", "flush", {"targets": []}),
            ("cost_details", "flush", {"targets": [""]}),
            ("cost_details", "flush", {"targets": "ea-example"}),
            ("cost_details", "flush", {"targets": [123]}),
            ("cost_details", "flush", {"targets": ["ea-example"], "extra": True}),
            ("cost_details", "refresh", {"targets": ["ea-example"]}),
            ("cr_usage", "flush", {"targets": ["ea-example"]}),
        ]
        for pipeline, action, operation_input in cases:
            with self.subTest(operation_input=operation_input, pipeline=pipeline, action=action):
                with self.assertRaises(ValueError):
                    await self.dispatcher.start(
                        self.client, pipeline, action, "manual", operation_input=operation_input,
                    )
        self.assertEqual([], self.state.list())
        self.assertIsNone(self.state.get_operation("cost_details"))
        self.assertEqual([], self.client.started)

    async def test_concurrent_shared_gate_contenders_and_unrelated_pipeline(self):
        # A future consumer opts in through metadata, without changing its pipeline claim.
        consumer = replace(registry.get("activity_log"), operation_gate_key="cost_details")
        entered = asyncio.Event()
        proceed = asyncio.Event()
        start_new = self.client.start_new

        async def blocking_start(orchestrator, instance_id, client_input=None):
            if orchestrator == "cost_details_refresh_orchestrator":
                entered.set()
                await proceed.wait()
            return await start_new(orchestrator, instance_id, client_input)

        with mock.patch.dict(registry._BY_ID, {"activity_log": consumer}):
            with mock.patch.object(self.client, "start_new", side_effect=blocking_start):
                pending = asyncio.create_task(
                    self.dispatcher.start(self.client, "cost_details", "refresh", "manual"),
                )
                try:
                    await entered.wait()
                    for action, trigger in (("refresh", "manual"), ("refresh", "scheduled"), ("flush", "manual")):
                        result = await self.dispatcher.start(self.client, "activity_log", action, trigger)
                        self.assertEqual("busy", result.status)
                    same = await self.dispatcher.start(self.client, "cost_details", "flush", "manual")
                    self.assertEqual("busy", same.status)
                    unrelated = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
                    self.assertEqual("started", unrelated.status)
                finally:
                    proceed.set()
                    first = await pending
            self.dispatcher.record_outcome("cost_details", first.instance_id, "completed")
            second = await self.dispatcher.start(self.client, "activity_log", "refresh", "manual")
            self.assertEqual("started", second.status)
            self.assertEqual("activity_log", self.state.get_operation("cost_details")["pipeline"])
            self.assertEqual(second.instance_id, self.state.get("activity_log")["activeInstanceId"])

    async def test_failed_launch_releases_both_claims(self):
        self.client.fail_orchestrators.add("cost_details_flush_orchestrator")
        with self.assertRaises(RuntimeError):
            await self.dispatcher.start(self.client, "cost_details", "flush", "manual")
        self.assertIsNone(self.state.get("cost_details")["activeInstanceId"])
        self.assertIsNone(self.state.get_operation("cost_details")["activeInstanceId"])
        self.assertEqual([], self.history.list_by_pipeline("cost_details"))

    async def test_lost_pipeline_claim_releases_shared_gate(self):
        with mock.patch.object(self.state, "try_claim", return_value=False):
            result = await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
        self.assertEqual("busy", result.status)
        self.assertIsNone(self.state.get_operation("cost_details")["activeInstanceId"])
        self.assertEqual([], self.client.started)

    async def test_lost_atomic_gate_claim_never_claims_pipeline_or_starts(self):
        with mock.patch.object(self.state, "try_claim_operation", return_value=False):
            result = await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
        self.assertEqual("busy", result.status)
        self.assertIsNone(self.state.get("cost_details"))
        self.assertEqual([], self.client.started)

    async def test_terminal_or_missing_owner_recovers_for_another_pipeline(self):
        consumer = replace(registry.get("activity_log"), operation_gate_key="cost_details")
        with mock.patch.dict(registry._BY_ID, {"activity_log": consumer}):
            for terminal in ("Completed", "Failed", "Terminated", "Canceled", None):
                with self.subTest(terminal=terminal):
                    first = await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
                    if terminal is None:
                        del self.client.statuses[first.instance_id]
                        self.now += timedelta(minutes=5)
                    else:
                        self.client.statuses[first.instance_id] = RunStatus(terminal)
                    second = await self.dispatcher.start(self.client, "activity_log", "flush", "manual")
                    self.assertEqual("started", second.status)
                    self.assertIsNone(self.state.get("cost_details")["activeInstanceId"])
                    self.dispatcher.record_outcome("activity_log", second.instance_id, "completed")

    async def test_delayed_completion_does_not_clear_new_run_or_gate(self):
        first = await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
        self.dispatcher.record_outcome("cost_details", first.instance_id, "completed")
        second = await self.dispatcher.start(self.client, "cost_details", "flush", "manual")
        self.dispatcher.record_outcome("cost_details", first.instance_id, "failed")
        self.assertEqual(second.instance_id, self.state.get("cost_details")["activeInstanceId"])
        self.assertEqual(second.instance_id, self.state.get_operation("cost_details")["activeInstanceId"])
        self.dispatcher._reconcile_terminal("cost_details", first.instance_id, RunStatus("Terminated"))
        self.assertEqual(second.instance_id, self.state.get_operation("cost_details")["activeInstanceId"])

    async def test_ownership_assertion_rejects_late_activity_after_recovery(self):
        first = await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
        self.dispatcher.assert_operation_owner("cost_details", first.instance_id)
        self.client.statuses[first.instance_id] = RunStatus("Terminated")
        second = await self.dispatcher.start(self.client, "cost_details", "flush", "manual")
        with self.assertRaises(OperationOwnershipError):
            self.dispatcher.assert_operation_owner("cost_details", first.instance_id)
        self.dispatcher.assert_operation_owner("cost_details", second.instance_id)
        self.dispatcher.record_outcome("cost_details", second.instance_id, "completed")
        with self.assertRaises(OperationOwnershipError):
            self.dispatcher.assert_operation_owner("cost_details", second.instance_id)

    async def test_ownership_assertion_requires_matching_pipeline_and_shared_gate(self):
        result = await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
        self.state.release_operation("cost_details", "cost_details", result.instance_id)
        with self.assertRaises(OperationOwnershipError):
            self.dispatcher.assert_operation_owner("cost_details", result.instance_id)
        self.state.try_claim_operation("cost_details", "future_builder", result.instance_id, self.now)
        with self.assertRaises(OperationOwnershipError):
            self.dispatcher.assert_operation_owner("cost_details", result.instance_id)

    def test_ownership_assertion_rejects_unclaimed_runs(self):
        self.state.try_claim("cost_details", "cost_details", "flush", "manual", self.now, "one")
        self.state.try_claim_operation("cost_details", "cost_details", "one", self.now)
        for instance_id in ("", "inst-other"):
            with self.subTest(instance_id=instance_id):
                with self.assertRaises(OperationOwnershipError):
                    self.dispatcher.assert_operation_owner("cost_details", instance_id)

    async def test_tick_recovers_orphan_gate_when_pipeline_state_already_closed(self):
        result = await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
        self.state.close_run("cost_details", result.instance_id, "failed", self.now)
        self.client.statuses[result.instance_id] = RunStatus("Terminated")
        with mock.patch.object(registry, "all_descriptors", return_value=(registry.get("cost_details"),)):
            await self.dispatcher.tick(self.client)
        self.assertIsNone(self.state.get_operation("cost_details")["activeInstanceId"])


class TickTests(DispatcherTestBase):
    async def test_cold_start_dispatches_all_due_in_priority_order(self):
        await self.dispatcher.tick(self.client)

        started = self.client.started_orchestrators()
        # One cost_management pipeline yields to the other within a tick.
        self.assertIn("zone_mapping_refresh_orchestrator", started)
        self.assertIn("subscription_reference_refresh_orchestrator", started)
        # Subscription Reference (lowest priority) warms first.
        self.assertEqual("subscription_reference_refresh_orchestrator", self.client.started[0][0])

    async def test_tick_does_not_attempt_activity_log_when_feature_is_disabled(self):
        self.features.enabled = {"odcr"}

        await self.dispatcher.tick(self.client)

        self.assertNotIn("activity_log_refresh_orchestrator", self.client.started_orchestrators())

    async def test_cost_management_group_serialized_to_one_per_tick(self):
        await self.dispatcher.tick(self.client)

        started = self.client.started_orchestrators()
        cost_started = {
            "cr_usage_refresh_orchestrator",
            "cost_details_refresh_orchestrator",
        } & started
        self.assertEqual(1, len(cost_started))
        # cr_usage has the lower priority number, so it wins.
        self.assertIn("cr_usage_refresh_orchestrator", started)
        self.assertNotIn("cost_details_refresh_orchestrator", started)

    async def test_disabled_pipeline_not_dispatched(self):
        self._disable("activity_log")

        await self.dispatcher.tick(self.client)

        self.assertNotIn(
            "activity_log_refresh_orchestrator", self.client.started_orchestrators()
        )

    async def test_not_due_pipeline_skipped(self):
        # Mark cr_usage as already dispatched this slot.
        self.state.try_claim("cr_usage", "cr_usage", "refresh", "scheduled", self.now, "inst-1")
        self.state.close_run("cr_usage", "inst-1", "completed", self.now)

        await self.dispatcher.tick(self.client)

        self.assertNotIn("cr_usage_refresh_orchestrator", self.client.started_orchestrators())

    async def test_reconcile_closes_orphaned_terminal_run(self):
        result = await self.dispatcher.start(self.client, "activity_log", "refresh", "manual")
        # The run died after starting; only Durable knows it finished.
        self.client.statuses[result.instance_id] = RunStatus("Failed")
        self.now = _NOW + timedelta(minutes=5)

        await self.dispatcher.tick(self.client)

        state = self.state.get("activity_log")
        self.assertIsNone(state["activeInstanceId"])
        self.assertEqual("failed", state["lastOutcome"])
        self.assertEqual("failed", self.history.list_by_pipeline("activity_log")[0]["status"])

    async def test_reconcile_keeps_a_claim_that_is_just_starting(self):
        self.state.try_claim("cr_usage", "cr_usage", "refresh", "manual", self.now, "starting")

        await self.dispatcher.tick(self.client)

        self.assertEqual("starting", self.state.get("cr_usage")["activeInstanceId"])

    async def test_active_group_member_blocks_dispatch(self):
        # cr_usage already running blocks cost_details (same contention group) this tick.
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.assertEqual("started", result.status)

        await self.dispatcher.tick(self.client)

        self.assertNotIn("cost_details_refresh_orchestrator", self.client.started_orchestrators())

    async def test_heartbeat_recorded_each_tick(self):
        await self.dispatcher.tick(self.client)
        self.assertEqual(self.now, self.state.get_marker()["lastTickAt"])

    async def test_maintenance_tasks_share_an_orchestrator_told_which_task_to_run(self):
        with mock.patch.object(self.client, "start_new", wraps=self.client.start_new) as start:
            await self.dispatcher.tick(self.client)
        inputs = [call.args[2] for call in start.await_args_list if call.args[0] == "maintenance_orchestrator"]
        self.assertEqual([{"task": "expired_plans", "trigger": "scheduled"},
                          {"task": "run_history", "trigger": "scheduled"}], inputs)

    async def test_one_pipeline_failure_does_not_abort_tick(self):
        # Fault isolation: a failing pipeline must not stop the others or the heartbeat.
        self.client.fail_orchestrators.add("compute_skus_refresh_orchestrator")

        await self.dispatcher.tick(self.client)

        started = self.client.started_orchestrators()
        self.assertNotIn("compute_skus_refresh_orchestrator", started)
        self.assertIn("subscription_reference_refresh_orchestrator", started)
        self.assertIn("activity_log_refresh_orchestrator", started)
        self.assertEqual(self.now, self.state.get_marker()["lastTickAt"])
        # The failed launch released its claim rather than wedging the scope.
        self.assertIsNone(self.state.get("compute_skus")["activeInstanceId"])


class DispatchCapTests(DispatcherTestBase):
    async def test_cap_limits_starts_per_tick_in_priority_order(self):
        with mock.patch.object(settings, "data_collection_max_dispatch_per_tick", return_value=2):
            await self.dispatcher.tick(self.client)

        self.assertEqual(2, len(self.client.started))
        self.assertEqual(
            [
                "subscription_reference_refresh_orchestrator",
                "location_reference_refresh_orchestrator",
            ],
            [orchestrator for orchestrator, _ in self.client.started],
        )

    async def test_capped_pipelines_dispatch_on_next_tick(self):
        with mock.patch.object(settings, "data_collection_max_dispatch_per_tick", return_value=2):
            await self.dispatcher.tick(self.client)
            self.assertNotIn(
                "compute_skus_refresh_orchestrator", self.client.started_orchestrators()
            )

            self.now = _NOW + timedelta(minutes=1)
            await self.dispatcher.tick(self.client)

        # Already-running catalogues stay busy/not-due, so the freed slots go to the next batch.
        self.assertIn("compute_skus_refresh_orchestrator", self.client.started_orchestrators())

    async def test_zero_cap_means_unlimited(self):
        with mock.patch.object(settings, "data_collection_max_dispatch_per_tick", return_value=0):
            await self.dispatcher.tick(self.client)

        # More than any small cap would allow — the whole due set launches at once.
        self.assertGreater(len(self.client.started), 2)

    async def test_heartbeat_still_recorded_when_capped(self):
        with mock.patch.object(settings, "data_collection_max_dispatch_per_tick", return_value=1):
            await self.dispatcher.tick(self.client)
        self.assertEqual(self.now, self.state.get_marker()["lastTickAt"])


class RecordOutcomeTests(DispatcherTestBase):
    async def test_record_outcome_closes_run(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")

        self.dispatcher.record_outcome(
            "cr_usage", result.instance_id, "completed", {"upserted": 10}
        )

        state = self.state.get("cr_usage")
        self.assertIsNone(state["activeInstanceId"])
        self.assertEqual("completed", state["lastOutcome"])
        run = self.history.list_by_pipeline("cr_usage")[0]
        self.assertEqual("completed", run["status"])
        self.assertEqual({"upserted": 10}, run["summary"])


class DependencyTests(DispatcherTestBase):
    PARENT, DEPENDENT = "cost_details", "cost_details_projection"

    async def asyncSetUp(self):
        # Nothing is due: every pipeline started in the current slot.
        for descriptor in registry.all_descriptors():
            self.state.try_claim(descriptor.id, descriptor.scope, "refresh", "scheduled", self.now, "old")
            self.state.close_run(descriptor.id, "old", "completed", self.now)
        self._later()

    def _later(self, **delta) -> None:
        self.now += timedelta(**(delta or {"minutes": 1}))

    async def _run(self, pipeline_id: str, action: str = "refresh", outcome: str = "completed") -> None:
        result = await self.dispatcher.start(self.client, pipeline_id, action, "manual")
        self.assertEqual("started", result.status)
        self._later()
        self._end(pipeline_id, outcome)

    def _end(self, pipeline_id: str, outcome: str = "completed") -> None:
        self.dispatcher.record_outcome(pipeline_id, self.state.get(pipeline_id)["activeInstanceId"], outcome)

    def _running(self, *pipeline_ids: str) -> list[str]:
        return [name for name in pipeline_ids or registry.ids() if self.state.get(name)["activeInstanceId"]]

    async def test_dependent_starts_whatever_the_result_of_its_parent(self):
        for action, outcome in (("refresh", "completed"), ("refresh", "partial"), ("refresh", "failed"),
                                ("refresh", "no_work"), ("flush", "completed")):
            with self.subTest(action=action, outcome=outcome):
                await self._run(self.PARENT, action, outcome)
                with mock.patch.object(self.client, "start_new", wraps=self.client.start_new) as start:
                    await self.dispatcher.start_waiting(self.client)
                self.assertEqual([self.DEPENDENT], self._running())
                self.assertEqual({"trigger": "scheduled"}, start.await_args.args[2])
                self.assertEqual("dependency", self.history.list_by_pipeline(self.DEPENDENT)[0]["trigger"])
                self._later()
                self._end(self.DEPENDENT)
                # Its own end, or recording the parent's end again, starts nothing.
                await self.dispatcher.start_waiting(self.client)
                self.assertEqual([], self._running())
                self._later()

    async def test_dependent_waits_while_its_parent_runs_again(self):
        await self._run(self.PARENT)
        await self.dispatcher.start(self.client, self.PARENT, "refresh", "manual")
        await self.dispatcher.start_waiting(self.client)
        self.assertEqual([self.PARENT], self._running())
        self._later()
        self._end(self.PARENT)
        await self.dispatcher.start_waiting(self.client)
        self.assertEqual([self.DEPENDENT], self._running())

    async def test_tick_starts_the_dependent_of_a_run_that_never_reported_its_end(self):
        result = await self.dispatcher.start(self.client, self.PARENT, "refresh", "manual")
        self.client.statuses[result.instance_id] = RunStatus("Terminated")
        self._later()
        await self.dispatcher.tick(self.client)
        self.assertEqual([self.DEPENDENT], self._running())

    async def test_tick_tries_again_after_a_failed_launch(self):
        await self._run(self.PARENT)
        orchestrator = registry.get(self.DEPENDENT).refresh_orchestrator
        self.client.fail_orchestrators.add(orchestrator)
        before = self.state.get(self.DEPENDENT)
        with self.assertLogs("services.data_collection.dispatcher", "ERROR"):
            await self.dispatcher.start_waiting(self.client)
        self.assertEqual(before, self.state.get(self.DEPENDENT))
        self.assertIsNone(self.state.get_operation("cost_details")["activeInstanceId"])
        self.client.fail_orchestrators.clear()
        self._later()
        await self.dispatcher.tick(self.client)
        self.assertEqual([self.DEPENDENT], self._running())

    async def test_failed_manual_launch_keeps_a_dependent_waiting(self):
        await self._run(self.PARENT)
        self.client.fail_orchestrators.add(registry.get(self.DEPENDENT).refresh_orchestrator)
        with self.assertRaises(RuntimeError):
            await self.dispatcher.start(self.client, self.DEPENDENT, "refresh", "manual")
        self.client.fail_orchestrators.clear()
        self._later()
        await self.dispatcher.tick(self.client)
        self.assertEqual([self.DEPENDENT], self._running())

    async def test_unreadable_state_does_not_fail_the_run_that_ended(self):
        await self._run(self.PARENT)
        with mock.patch.object(self.state, "get", side_effect=OSError("storage down")), \
                self.assertLogs("services.data_collection.dispatcher", "ERROR"):
            await self.dispatcher.start_waiting(self.client)
        await self.dispatcher.start_waiting(self.client)
        self.assertEqual([self.DEPENDENT], self._running())

    async def test_failed_launch_on_the_backup_schedule_waits_for_the_next_slot(self):
        self._later(hours=1)
        self.client.fail_orchestrators.add(registry.get(self.DEPENDENT).refresh_orchestrator)
        with self.assertLogs("services.data_collection.dispatcher", "ERROR"):
            await self.dispatcher.tick(self.client)
        self.client.fail_orchestrators.clear()
        self._later()
        await self.dispatcher.tick(self.client)
        self.assertEqual([], self._running(self.DEPENDENT))
        self._later(hours=1)
        await self.dispatcher.tick(self.client)
        self.assertEqual([self.DEPENDENT], self._running(self.DEPENDENT))
        self.assertEqual("scheduled", self.state.get(self.DEPENDENT)["lastTrigger"])

    async def test_disabled_or_unneeded_dependent_is_not_started(self):
        await self._run(self.PARENT)
        unneeded = replace(registry.get(self.DEPENDENT), required_by_features=())
        others = [d for d in registry.all_descriptors() if d.id != self.DEPENDENT]
        with mock.patch.object(registry, "all_descriptors", return_value=(*others, unneeded)):
            await self.dispatcher.start_waiting(self.client)
        self._disable(self.DEPENDENT)
        await self.dispatcher.start_waiting(self.client)
        self.assertEqual([], self._running())

    async def test_dependents_sharing_a_gate_run_one_after_the_other(self):
        second = replace(registry.get("vm_meters"), depends_on=self.PARENT, operation_gate_key="cost_details")
        others = [d for d in registry.all_descriptors() if d.id != "vm_meters"]
        with mock.patch.dict(registry._BY_ID, {"vm_meters": second}), \
                mock.patch.object(registry, "all_descriptors", return_value=(*others, second)):
            await self._run(self.PARENT)
            await self.dispatcher.start_waiting(self.client)
            self.assertEqual([self.DEPENDENT], self._running(self.DEPENDENT, "vm_meters"))
            self._later()
            self._end(self.DEPENDENT)
            await self.dispatcher.start_waiting(self.client)
            self.assertEqual(["vm_meters"], self._running(self.DEPENDENT, "vm_meters"))

    async def test_dependent_waits_for_its_contention_group(self):
        grouped = replace(registry.get(self.DEPENDENT), contention_group="cost_management")
        others = [d for d in registry.all_descriptors() if d.id != self.DEPENDENT]
        with mock.patch.object(registry, "all_descriptors", return_value=(*others, grouped)):
            await self._run(self.PARENT)
            await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
            await self.dispatcher.start_waiting(self.client)
            self.assertEqual(["cr_usage"], self._running("cr_usage", self.DEPENDENT))
            self._later()
            self._end("cr_usage")
            await self.dispatcher.start_waiting(self.client)
            self.assertEqual([self.DEPENDENT], self._running("cr_usage", self.DEPENDENT))


class EffectiveConfigTests(DispatcherTestBase):
    def test_defaults_when_no_row(self):
        descriptor = registry.get("cr_usage")
        config = self.dispatcher.effective_config(descriptor)
        self.assertEqual(descriptor.default_enabled, config.enabled)
        self.assertEqual(descriptor.default_frequency_seconds, config.frequency_seconds)
        self.assertEqual(descriptor.default_anchor_seconds, config.anchor_seconds)
        self.assertEqual(0, config.revision)

    def test_config_row_overrides_defaults(self):
        self.config.patch(
            "cr_usage",
            enabled=False,
            frequency_seconds=3600,
            anchor_seconds=0,
            expected_revision=None,
            updated_by={"objectId": "admin"},
            updated_at=self.now,
        )
        config = self.dispatcher.effective_config(registry.get("cr_usage"))
        self.assertFalse(config.enabled)
        self.assertEqual(3600, config.frequency_seconds)
        self.assertEqual(1, config.revision)


class NotificationsTests(DispatcherTestBase):
    async def test_running_run_surfaces_with_live_progress(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.client.statuses[result.instance_id] = RunStatus(
            "Running", custom_status={"completedSubscriptions": 2, "totalSubscriptions": 5, "percentCompleted": 40}
        )

        items = await self.dispatcher.notifications(self.client, self.now - timedelta(days=7))

        self.assertEqual(1, len(items))
        item = items[0]
        self.assertTrue(item["isRunning"])
        self.assertEqual("Running", item["runtimeStatus"])
        self.assertEqual("cr_usage", item["kind"])
        self.assertEqual("CR usage", item["section"])
        self.assertEqual("Refresh", item["operation"])
        self.assertEqual(40, item["progress"]["percentCompleted"])
        self.assertIsNotNone(item["startedSinceSeconds"])

    async def test_terminal_run_within_window_is_listed(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.dispatcher.record_outcome("cr_usage", result.instance_id, "completed", {"upserted": 9})

        items = await self.dispatcher.notifications(self.client, self.now - timedelta(days=7))

        self.assertEqual(1, len(items))
        item = items[0]
        self.assertFalse(item["isRunning"])
        self.assertEqual("Completed", item["runtimeStatus"])
        self.assertEqual(0, item["durationSeconds"])
        self.assertIsNotNone(item["completedOn"])

    async def test_scheduled_run_without_work_is_not_listed(self):
        for trigger in ("scheduled", "dependency", "manual"):
            result = await self.dispatcher.start(self.client, "cr_usage", "refresh", trigger)
            self.dispatcher.record_outcome("cr_usage", result.instance_id, "no_work")

        items = await self.dispatcher.notifications(self.client, self.now - timedelta(days=7))

        self.assertEqual([result.instance_id], [item["instanceId"] for item in items])

    async def test_scheduled_maintenance_is_listed_only_when_it_fails(self):
        for trigger, outcome in (("scheduled", "completed"), ("scheduled", "failed"), ("manual", "completed")):
            result = await self.dispatcher.start(self.client, "expired_plans", "refresh", trigger)
            running = await self.dispatcher.notifications(self.client, self.now - timedelta(days=7))
            self.assertEqual(trigger == "manual", any(item["isRunning"] for item in running))
            self.dispatcher.record_outcome("expired_plans", result.instance_id, outcome)

        items = await self.dispatcher.notifications(self.client, self.now - timedelta(days=7))

        self.assertEqual({"Failed", "Completed"}, {item["runtimeStatus"] for item in items})
        self.assertEqual(["Expired capacity plans — Run"] * 2, [item["label"] for item in items])

    async def test_failed_outcome_maps_to_failed_runtime(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.dispatcher.record_outcome("cr_usage", result.instance_id, "failed", {"error": "boom"})

        items = await self.dispatcher.notifications(self.client, self.now - timedelta(days=7))

        self.assertEqual("Failed", items[0]["runtimeStatus"])

    async def test_running_row_with_dead_instance_self_heals(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        # Instance vanished from the hub (e.g., purged/crashed) → status None.
        self.client.statuses.pop(result.instance_id)

        items = await self.dispatcher.notifications(self.client, self.now - timedelta(days=7))

        self.assertEqual(1, len(items))
        self.assertFalse(items[0]["isRunning"])
        self.assertIsNone(self.state.get("cr_usage")["activeInstanceId"])
        self.assertEqual("failed", self.history.list_by_pipeline("cr_usage")[0]["status"])

    async def test_long_running_run_outside_window_still_shows(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")

        # A window that starts after this run began must not hide the running run.
        items = await self.dispatcher.notifications(self.client, self.now + timedelta(days=1))

        self.assertEqual(1, len(items))
        self.assertTrue(items[0]["isRunning"])


class DeleteRunTests(DispatcherTestBase):
    async def test_delete_missing_run_returns_not_found(self):
        self.assertEqual("not_found", await self.dispatcher.delete_run(self.client, "nope"))

    async def test_delete_running_run_is_refused(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")

        outcome = await self.dispatcher.delete_run(self.client, result.instance_id)

        self.assertEqual("running", outcome)
        self.assertEqual(1, len(self.history.list_by_pipeline("cr_usage")))

    async def test_delete_terminal_run_removes_row(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.dispatcher.record_outcome("cr_usage", result.instance_id, "completed")

        outcome = await self.dispatcher.delete_run(self.client, result.instance_id)

        self.assertEqual("deleted", outcome)
        self.assertEqual([], self.history.list_by_pipeline("cr_usage"))

    async def test_clear_terminal_runs_keeps_running(self):
        done = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.dispatcher.record_outcome("cr_usage", done.instance_id, "completed")
        await self.dispatcher.start(self.client, "zone_mapping", "refresh", "manual")

        deleted = self.dispatcher.clear_terminal_runs()

        self.assertEqual(1, deleted)
        self.assertEqual([], self.history.list_by_pipeline("cr_usage"))
        self.assertEqual(1, len(self.history.list_by_pipeline("zone_mapping")))


class ListPipelinesTests(DispatcherTestBase):
    async def test_lists_every_pipeline_with_registry_defaults(self):
        pipelines = await self.dispatcher.list_pipelines(self.client)

        self.assertEqual(len(registry.all_descriptors()), len(pipelines))
        first = pipelines[0]
        # Subscription Reference has the lowest priority, so it leads the list.
        self.assertEqual("subscription_reference", first["id"])
        self.assertFalse(first["canDisable"])
        self.assertTrue(first["enabled"])
        self.assertFalse(first["running"])
        self.assertIsNone(first["nextDueAt"])
        self.assertIsNone(first["lastDispatchedAt"])

    async def test_running_pipeline_reports_live_progress(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.client.statuses[result.instance_id] = RunStatus(
            "Running", custom_status={"complete": 0.5, "label": "halfway"}
        )

        pipelines = await self.dispatcher.list_pipelines(self.client)
        cr = next(p for p in pipelines if p["id"] == "cr_usage")

        self.assertTrue(cr["running"])
        self.assertEqual({"complete": 0.5, "label": "halfway"}, cr["progress"])

    async def test_next_due_uses_grid_after_off_anchor_manual_dispatch(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.dispatcher.record_outcome("cr_usage", result.instance_id, "completed")

        pipelines = await self.dispatcher.list_pipelines(self.client)
        cr = next(p for p in pipelines if p["id"] == "cr_usage")

        expected = (self.now + timedelta(days=1)).replace(hour=6, minute=30).isoformat()
        self.assertFalse(cr["running"])
        self.assertEqual("completed", cr["lastOutcome"])
        self.assertEqual(expected, cr["nextDueAt"])

    async def test_next_due_null_when_disabled(self):
        self._disable("activity_log")

        pipelines = await self.dispatcher.list_pipelines(self.client)
        activity = next(p for p in pipelines if p["id"] == "activity_log")

        self.assertFalse(activity["enabled"])
        self.assertIsNone(activity["nextDueAt"])

    async def test_next_due_stays_null_for_manual_only_and_unneeded_collectors(self):
        self.features.enabled = {"odcr"}
        self.dispatcher.update_config(
            "cr_usage", enabled=True, frequency_seconds=0, anchor_seconds=0,
            expected_revision=None, updated_by={"objectId": "admin"},
        )
        for pipeline_id in ("cr_usage", "activity_log"):
            result = await self.dispatcher.start(self.client, pipeline_id, "flush", "manual")
            self.dispatcher.record_outcome(pipeline_id, result.instance_id, "completed")
        pipelines = await self.dispatcher.list_pipelines(self.client)
        for pipeline_id in ("cr_usage", "activity_log"):
            with self.subTest(pipeline=pipeline_id):
                listed = next(p for p in pipelines if p["id"] == pipeline_id)
                detail = await self.dispatcher.pipeline_status(self.client, pipeline_id, {})
                self.assertIsNotNone(listed["lastDispatchedAt"])
                self.assertIsNone(listed["nextDueAt"])
                self.assertIsNone(detail["nextDueAt"])

    async def test_orphaned_running_row_self_heals_in_list(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        # The run died; Durable reports it terminal.
        self.client.statuses[result.instance_id] = RunStatus("Failed")

        pipelines = await self.dispatcher.list_pipelines(self.client)
        cr = next(p for p in pipelines if p["id"] == "cr_usage")

        self.assertFalse(cr["running"])
        self.assertIsNone(self.state.get("cr_usage")["activeInstanceId"])


class UpdateConfigTests(DispatcherTestBase):
    _WHO = {"objectId": "admin", "name": "Admin", "tenantId": "t"}

    async def test_creates_config_row_on_first_edit(self):
        row = self.dispatcher.update_config(
            "cr_usage",
            enabled=True,
            frequency_seconds=3600,
            anchor_seconds=0,
            expected_revision=None,
            updated_by=self._WHO,
        )

        self.assertEqual(1, row["revision"])
        config = self.dispatcher.effective_config(registry.get("cr_usage"))
        self.assertEqual(3600, config.frequency_seconds)

    async def test_stale_revision_rejected(self):
        self.dispatcher.update_config(
            "cr_usage",
            enabled=True,
            frequency_seconds=3600,
            anchor_seconds=0,
            expected_revision=None,
            updated_by=self._WHO,
        )
        with self.assertRaises(ConfigUpdateError) as ctx:
            self.dispatcher.update_config(
                "cr_usage",
                enabled=True,
                frequency_seconds=7200,
                anchor_seconds=0,
                expected_revision=None,  # should be 1 now
                updated_by=self._WHO,
            )
        self.assertEqual("stale_revision", ctx.exception.code)

    async def test_cannot_disable_infrastructural_pipeline(self):
        with self.assertRaises(ConfigUpdateError) as ctx:
            self.dispatcher.update_config(
                "subscription_reference",
                enabled=False,
                frequency_seconds=900,
                anchor_seconds=0,
                expected_revision=None,
                updated_by=self._WHO,
            )
        self.assertEqual("cannot_disable", ctx.exception.code)

    async def test_frequency_below_minimum_rejected(self):
        with self.assertRaises(ConfigUpdateError) as ctx:
            self.dispatcher.update_config(
                "cr_usage",
                enabled=True,
                frequency_seconds=60,
                anchor_seconds=0,
                expected_revision=None,
                updated_by=self._WHO,
            )
        self.assertEqual("invalid_frequency", ctx.exception.code)

    async def test_zero_frequency_allowed_as_manual(self):
        row = self.dispatcher.update_config(
            "zone_mapping",
            enabled=True,
            frequency_seconds=0,
            anchor_seconds=0,
            expected_revision=None,
            updated_by=self._WHO,
        )
        self.assertEqual(0, row["frequencySeconds"])

    async def test_invalid_anchor_rejected(self):
        with self.assertRaises(ConfigUpdateError) as ctx:
            self.dispatcher.update_config(
                "cr_usage",
                enabled=True,
                frequency_seconds=3600,
                anchor_seconds=90000,
                expected_revision=None,
                updated_by=self._WHO,
            )
        self.assertEqual("invalid_anchor", ctx.exception.code)

    async def test_unknown_pipeline_rejected(self):
        with self.assertRaises(ConfigUpdateError) as ctx:
            self.dispatcher.update_config(
                "nope",
                enabled=True,
                frequency_seconds=3600,
                anchor_seconds=0,
                expected_revision=None,
                updated_by=self._WHO,
            )
        self.assertEqual("unknown_pipeline", ctx.exception.code)


class NormalizeProgressTests(unittest.TestCase):
    def test_none_and_non_dict_yield_none(self):
        self.assertIsNone(normalize_progress(None))
        self.assertIsNone(normalize_progress("running"))

    def test_already_normalized_shape_passes_through_clamped(self):
        self.assertEqual(
            {"complete": 0.5, "label": "halfway"},
            normalize_progress({"complete": 0.5, "label": "halfway"}),
        )
        # Out-of-range complete clamps to [0, 1]; non-string label drops to None.
        self.assertEqual({"complete": 1.0, "label": None}, normalize_progress({"complete": 4, "label": 7}))

    def test_per_subscription_shape_maps_to_common_shape(self):
        self.assertEqual(
            {"complete": 0.4, "label": "2/5 subscriptions completed"},
            normalize_progress(
                {"completedSubscriptions": 2, "totalSubscriptions": 5, "percentCompleted": 40}
            ),
        )
        self.assertEqual(
            {"complete": 0.4, "label": "2/5 subscriptions reconciled"},
            normalize_progress(
                {
                    "completedSubscriptions": 2,
                    "totalSubscriptions": 5,
                    "percentCompleted": 40,
                    "phase": "reconciliation",
                }
            ),
        )

    def test_indeterminate_shape_yields_none(self):
        self.assertIsNone(normalize_progress({"foo": "bar"}))


class PipelineStatusTests(DispatcherTestBase):
    async def test_envelope_wraps_detail_and_scheduling_fields(self):
        detail = {"hasData": True, "finalizedThrough": "2026-09-01"}

        envelope = await self.dispatcher.pipeline_status(self.client, "cr_usage", detail)

        self.assertEqual("cr_usage", envelope["id"])
        self.assertEqual("CR usage", envelope["name"])
        self.assertTrue(envelope["enabled"])
        self.assertFalse(envelope["running"])
        self.assertIsNone(envelope["progress"])
        self.assertEqual(detail, envelope["detail"])

    async def test_running_pipeline_reports_normalized_progress(self):
        result = await self.dispatcher.start(self.client, "activity_log", "refresh", "manual")
        self.client.statuses[result.instance_id] = RunStatus(
            "Running",
            custom_status={"completedSubscriptions": 8, "totalSubscriptions": 10, "percentCompleted": 80},
        )

        envelope = await self.dispatcher.pipeline_status(self.client, "activity_log", {})

        self.assertTrue(envelope["running"])
        self.assertEqual(
            {"complete": 0.8, "label": "8/10 subscriptions completed"}, envelope["progress"]
        )

    async def test_next_due_uses_grid_after_off_anchor_manual_dispatch(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.dispatcher.record_outcome("cr_usage", result.instance_id, "completed")

        envelope = await self.dispatcher.pipeline_status(self.client, "cr_usage", {})

        expected = (self.now + timedelta(days=1)).replace(hour=6, minute=30).isoformat()
        self.assertEqual("completed", envelope["lastOutcome"])
        self.assertEqual(expected, envelope["nextDueAt"])

    async def test_orphaned_running_row_self_heals(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.client.statuses[result.instance_id] = RunStatus("Failed")

        envelope = await self.dispatcher.pipeline_status(self.client, "cr_usage", {})

        self.assertFalse(envelope["running"])
        self.assertIsNone(self.state.get("cr_usage")["activeInstanceId"])


class RunHistoryTests(DispatcherTestBase):
    async def test_terminal_cost_details_preserves_achieved_progress_from_summary(self):
        result = await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
        summary = {"progress": {"complete": 0.42, "label": "Partial acquisition", "percentCompleted": 42}}
        self.dispatcher.record_outcome("cost_details", result.instance_id, "partial", summary)

        history = await self.dispatcher.run_history(self.client, "cost_details")

        run = history["runs"][0]
        self.assertEqual({"complete": 0.42, "label": "Partial acquisition"}, run["progress"])
        self.assertEqual(summary, run["summary"])
        self.assertEqual("partial", run["status"])

    async def test_reconciled_cost_details_progress_is_normalized_from_terminal_output(self):
        result = await self.dispatcher.start(self.client, "cost_details", "refresh", "manual")
        self.client.statuses[result.instance_id] = RunStatus(
            "Failed", output={"progress": {"complete": 0.25, "label": "Download failed"}},
        )

        history = await self.dispatcher.run_history(self.client, "cost_details")

        self.assertEqual("failed", history["runs"][0]["status"])
        self.assertEqual({"complete": 0.25, "label": "Download failed"}, history["runs"][0]["progress"])

    async def test_terminal_progress_does_not_change_unrelated_collectors_or_absent_progress(self):
        for pipeline_id, summary in (
            ("cr_usage", {"progress": {"complete": 0.5, "label": "Halfway"}}),
            ("cost_details", {"upserted": 5}),
        ):
            with self.subTest(pipeline_id=pipeline_id):
                result = await self.dispatcher.start(self.client, pipeline_id, "refresh", "manual")
                self.dispatcher.record_outcome(pipeline_id, result.instance_id, "failed", summary)
                history = await self.dispatcher.run_history(self.client, pipeline_id)
                self.assertNotIn("progress", history["runs"][0])

    async def test_terminal_rows_use_stored_summary_newest_first(self):
        first = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.dispatcher.record_outcome("cr_usage", first.instance_id, "completed", {"upserted": 5})
        self.now = _NOW + timedelta(minutes=1)
        second = await self.dispatcher.start(self.client, "cr_usage", "refresh", "scheduled")
        self.dispatcher.record_outcome("cr_usage", second.instance_id, "failed", {"error": "boom"})

        result = await self.dispatcher.run_history(self.client, "cr_usage")

        self.assertEqual("cr_usage", result["pipeline"])
        self.assertEqual(2, len(result["runs"]))
        # Newest first: the second (failed) run leads.
        self.assertEqual("failed", result["runs"][0]["status"])
        self.assertEqual({"error": "boom"}, result["runs"][0]["summary"])
        self.assertEqual("completed", result["runs"][1]["status"])
        self.assertEqual({"upserted": 5}, result["runs"][1]["summary"])
        self.assertIsNone(result["nextContinuation"])

    async def test_running_row_enriched_with_live_progress(self):
        result = await self.dispatcher.start(self.client, "activity_log", "refresh", "manual")
        self.client.statuses[result.instance_id] = RunStatus(
            "Running",
            custom_status={"completedSubscriptions": 3, "totalSubscriptions": 4, "percentCompleted": 75},
        )

        history = await self.dispatcher.run_history(self.client, "activity_log")

        run = history["runs"][0]
        self.assertEqual("running", run["status"])
        self.assertEqual("Running", run["runtimeStatus"])
        self.assertEqual({"complete": 0.75, "label": "3/4 subscriptions completed"}, run["progress"])

    async def test_running_row_with_dead_instance_self_heals(self):
        result = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
        self.client.statuses.pop(result.instance_id)

        history = await self.dispatcher.run_history(self.client, "cr_usage")

        run = history["runs"][0]
        self.assertEqual("failed", run["status"])
        self.assertIsNone(self.state.get("cr_usage")["activeInstanceId"])

    async def test_limit_and_continuation_paging(self):
        keys = []
        for minute in range(3):
            self.now = _NOW + timedelta(minutes=minute)
            started = await self.dispatcher.start(self.client, "cr_usage", "refresh", "manual")
            self.dispatcher.record_outcome("cr_usage", started.instance_id, "completed")

        page1 = await self.dispatcher.run_history(self.client, "cr_usage", limit=2)
        self.assertEqual(2, len(page1["runs"]))
        self.assertIsNotNone(page1["nextContinuation"])

        page2 = await self.dispatcher.run_history(
            self.client, "cr_usage", limit=2, after=page1["nextContinuation"]
        )
        self.assertEqual(1, len(page2["runs"]))
        self.assertIsNone(page2["nextContinuation"])
        # No overlap between pages.
        page1_keys = {run["rowKey"] for run in page1["runs"]}
        page2_keys = {run["rowKey"] for run in page2["runs"]}
        self.assertEqual(set(), page1_keys & page2_keys)


if __name__ == "__main__":
    unittest.main()
