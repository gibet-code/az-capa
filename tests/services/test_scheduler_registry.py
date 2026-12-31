from __future__ import annotations

import unittest
from dataclasses import replace

from services.data_collection import registry
from services.data_collection.registry import PipelineDescriptor


class RegistryTests(unittest.TestCase):
    def test_all_pipelines_present(self):
        self.assertEqual(
            {
                "subscription_reference",
                "location_reference",
                "compute_skus",
                "subscription_context",
                "cr_usage",
                "cost_details",
                "cost_details_projection",
                "price_sheet",
                "price_sheet_projection",
                "vm_meters",
                "activity_log",
                "zone_mapping",
                "expired_plans",
                "run_history",
            },
            set(registry.ids()),
        )

    def test_every_maintenance_task_has_its_function_and_cannot_be_disabled(self):
        from services.maintenance import TASKS

        tasks = [d for d in registry.all_descriptors() if d.kind == registry.MAINTENANCE]
        self.assertEqual({d.id for d in tasks}, set(TASKS))
        self.assertFalse(any(d.can_disable or d.supports_flush for d in tasks))
        self.assertTrue(all(d.description for d in tasks))

    def test_all_descriptors_sorted_by_priority(self):
        priorities = [descriptor.priority for descriptor in registry.all_descriptors()]
        self.assertEqual(priorities, sorted(priorities))

    def test_subscription_reference_warms_first_and_cannot_disable(self):
        first = registry.all_descriptors()[0]
        self.assertEqual("subscription_reference", first.id)
        self.assertFalse(first.can_disable)

    def test_cost_management_pipelines_share_contention_group(self):
        self.assertEqual("cost_management", registry.get("cr_usage").contention_group)
        self.assertEqual("cost_management", registry.get("cost_details").contention_group)
        self.assertEqual("cost_management", registry.get("price_sheet").contention_group)

    def test_a_projection_never_runs_while_its_data_is_collected(self):
        for collector, projection in (("cost_details", "cost_details_projection"), ("price_sheet", "price_sheet_projection")):
            gates = {registry.get(name).operation_gate_key for name in (collector, projection)}
            self.assertEqual({collector}, gates)

    def test_cost_details_runs_daily_without_a_feature_dependency(self):
        descriptor = registry.get("cost_details")
        self.assertTrue(descriptor.default_enabled)
        self.assertEqual(86400, descriptor.default_frequency_seconds)
        self.assertIsNone(descriptor.required_by_features)
        self.assertEqual("cost_management", descriptor.contention_group)

    def test_reference_pipelines_have_no_flush(self):
        for pipeline_id in ("subscription_reference", "location_reference"):
            descriptor = registry.get(pipeline_id)
            self.assertFalse(descriptor.supports_flush)
            self.assertIsNone(descriptor.flush_orchestrator)

    def test_projection_follows_acquisition_on_its_own_schedule(self):
        descriptor = registry.get("cost_details_projection")
        self.assertEqual(900, descriptor.default_frequency_seconds)
        self.assertTrue(descriptor.default_enabled)
        self.assertIsNone(descriptor.required_by_features)
        self.assertEqual(registry.get("cost_details").operation_gate_key, descriptor.operation_gate_key)

    def test_operation_gate_is_opt_in_and_rejects_invalid_keys(self):
        self.assertEqual(
            ["cost_details", "cost_details_projection", "price_sheet", "price_sheet_projection"],
            [d.id for d in registry.all_descriptors() if d.operation_gate_key is not None],
        )
        with self.assertRaises(ValueError):
            replace(registry.get("cost_details"), operation_gate_key="bad/key")

    def test_zone_mapping_defaults_to_daily(self):
        descriptor = registry.get("zone_mapping")
        self.assertEqual(86400, descriptor.default_frequency_seconds)

    def test_activity_log_defaults_to_hourly(self):
        descriptor = registry.get("activity_log")
        self.assertEqual(3600, descriptor.default_frequency_seconds)
        self.assertEqual(0, descriptor.default_anchor_seconds)

    def test_get_unknown_raises_keyerror(self):
        with self.assertRaises(KeyError):
            registry.get("does_not_exist")

    def test_try_get_unknown_returns_none(self):
        self.assertIsNone(registry.try_get("does_not_exist"))

    def test_invalid_id_rejected(self):
        with self.assertRaises(ValueError):
            PipelineDescriptor(
                id="Bad-Id",
                label="x",
                refresh_orchestrator="o",
                flush_orchestrator=None,
                scope="x",
                contention_group=None,
                priority=1,
                default_frequency_seconds=0,
                default_anchor_seconds=0,
                default_enabled=True,
                supports_flush=False,
                can_disable=True,
            )

    def test_supports_flush_requires_flush_orchestrator(self):
        with self.assertRaises(ValueError):
            PipelineDescriptor(
                id="x",
                label="x",
                refresh_orchestrator="o",
                flush_orchestrator=None,
                scope="x",
                contention_group=None,
                priority=1,
                default_frequency_seconds=0,
                default_anchor_seconds=0,
                default_enabled=True,
                supports_flush=True,
                can_disable=True,
            )


if __name__ == "__main__":
    unittest.main()
