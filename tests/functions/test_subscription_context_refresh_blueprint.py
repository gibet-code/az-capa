from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from functions.subscription_context_bp import (
    _run_context_refresh,
    subscription_context_flush_activity,
    subscription_context_refresh_activity,
)
from services.data_collection.dispatcher import DataCollectionDispatcher
from services.subscription_context import SubscriptionContextService


class SubscriptionContextRefreshBlueprintTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatcher_trigger_selects_dynamic_fields_only_for_scheduled_refresh(self):
        subscription_id = "11111111-1111-1111-1111-111111111111"
        definitions = [
            {
                "key": "organization", "name": "Organization", "enabled": True, "revision": 1,
                "valueSource": {"type": "management_group_level", "version": 1,
                                "config": {"level": 1, "outputMode": "selected_level"}},
            },
            {
                "key": "environment", "name": "Environment", "enabled": True, "revision": 1,
                "valueSource": {"type": "subscription_tag", "version": 1,
                                "config": {"tagKey": "Environment"}},
            },
            {
                "key": "business_unit", "name": "Business Unit", "enabled": True, "revision": 1,
                "valueSource": {"type": "manual_file", "version": 1},
            },
            {
                "key": "disabled", "name": "Disabled", "enabled": False, "revision": 1,
                "valueSource": {"type": "subscription_tag", "version": 1,
                                "config": {"tagKey": "Disabled"}},
            },
        ]
        for trigger in ("scheduled", "manual"):
            with self.subTest(trigger=trigger):
                state, history, config = MagicMock(), MagicMock(), MagicMock()
                state.get.return_value = None
                state.try_claim.return_value = True
                config.get.return_value = None
                dispatcher = DataCollectionDispatcher(
                    state_store=state, history_store=history, config_store=config,
                )
                client = AsyncMock()
                started = await dispatcher.start(client, "subscription_context", "refresh", trigger)
                self.assertEqual("started", started.status)
                orchestrator, instance_id, incoming = client.start_new.await_args.args
                self.assertEqual("subscription_context_refresh_orchestrator", orchestrator)
                self.assertEqual({"trigger": trigger}, incoming)

                store = MagicMock()
                store.list_definitions.return_value = definitions
                store.get_source_mapping.return_value = {subscription_id: "HR"}
                store.publish_refresh_batch.return_value = {"generation": instance_id}
                inventory_loader = MagicMock(return_value=[{
                    "id": subscription_id, "tags": {"Environment": "Production"},
                    "managementGroupAncestors": [
                        {"id": "org", "name": "Organization"}, {"id": "root", "name": "Root"},
                    ],
                }])
                service = SubscriptionContextService(store, inventory_loader=inventory_loader)
                context = MagicMock()
                context.instance_id = instance_id
                context.get_input.return_value = incoming
                context.call_activity.side_effect = lambda name, payload: (name, payload)
                generator = _run_context_refresh(context)
                activity, payload = next(generator)
                self.assertEqual("subscription_context_refresh_activity", activity)
                with patch("functions.subscription_context_bp.context_service", service):
                    result = subscription_context_refresh_activity(payload)
                with self.assertRaises(StopIteration) as finished:
                    generator.send(result)
                self.assertEqual("completed", finished.exception.value["status"])
                expected = {
                    "organization": {subscription_id: "Organization"},
                    "environment": {subscription_id: "Production"},
                }
                if trigger == "manual":
                    expected["business_unit"] = {subscription_id: "HR"}
                    store.get_source_mapping.assert_called_once_with(definitions[2])
                else:
                    store.get_source_mapping.assert_not_called()
                store.publish_refresh_batch.assert_called_once()
                self.assertEqual(expected, store.publish_refresh_batch.call_args.args[1])
                self.assertEqual(
                    {key: 1 for key in expected},
                    store.publish_refresh_batch.call_args.args[2],
                )
                inventory_loader.assert_called_once_with()

    @patch("functions.subscription_context_bp.context_service")
    def test_refresh_activity_is_thin(self, service):
        service.refresh.return_value = {"status": "ok"}
        request = {"refreshRunId": "run-1", "trigger": "scheduled"}

        self.assertEqual({"status": "ok"}, subscription_context_refresh_activity(request))
        service.refresh.assert_called_once_with(request)

    @patch("functions.subscription_context_bp.context_service")
    def test_flush_activity_is_thin(self, service):
        service.flush.return_value = {"status": "ok"}

        self.assertEqual({"status": "ok"}, subscription_context_flush_activity({}))
        service.flush.assert_called_once_with({})

    def test_orchestrator_passes_instance_id_without_mapping_payloads(self):
        context = MagicMock()
        context.instance_id = "run-7"
        context.current_utc_datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)
        context.get_input.return_value = {"trigger": "scheduled"}
        generator = _run_context_refresh(context)

        activity = next(generator)
        self.assertIs(activity, context.call_activity.return_value)
        context.call_activity.assert_called_once_with(
            "subscription_context_refresh_activity",
            {"refreshRunId": "run-7", "trigger": "scheduled", "finalAttempt": False},
        )
        with self.assertRaises(StopIteration) as completed:
            generator.send({"status": "ok"})
        self.assertEqual({"status": "ok"}, completed.exception.value)

    def test_orchestrator_uses_durable_timer_for_transient_failure(self):
        context = MagicMock()
        context.instance_id = "run-8"
        context.current_utc_datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)
        context.get_input.return_value = {"trigger": "scheduled"}
        generator = _run_context_refresh(context)

        next(generator)
        timer = generator.send({"status": "transient"})

        self.assertIs(timer, context.create_timer.return_value)
        context.create_timer.assert_called_once()


if __name__ == "__main__":
    unittest.main()