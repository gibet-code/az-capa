from __future__ import annotations

import unittest
from unittest.mock import MagicMock, call, patch

from clients.billing import BillingRequestError, canonical_source
from services.cost_details_settings import CostDetailsSettingsService, SettingsError
from storage.cost_details_store import CURRENT

SOURCE = canonical_source("/providers/Microsoft.Billing/billingAccounts/example", "EnterpriseAgreement",
                          accountName="Example", displayName="Example")
OTHER = canonical_source("/providers/Microsoft.Billing/billingAccounts/other", "EnterpriseAgreement")


class CostDetailsSettingsTests(unittest.TestCase):
    def setUp(self):
        self.config = MagicMock()
        self.config.get.return_value = {"revision": 3, "sources": [SOURCE]}
        self.retained = MagicMock()
        self.retained.get_json.return_value = {"updatedAt": "2026-12-15T00:00:00Z", "snapshots": {
            "october": {"source": SOURCE, "start": "2026-10-01", "end": "2026-10-31"},
            "december": {"source": SOURCE, "start": "2026-12-01", "end": "2026-12-15"},
        }}
        self.billing = MagicMock()
        self.billing.discover.return_value = {"identity": {"objectId": "example-backend", "tenantId": "example-tenant"},
                                             "sources": [{**SOURCE, "access": {"status": "readable", "roles": []}}],
                                             "discovery": {"status": "complete", "issues": []}}
        self.service = CostDetailsSettingsService(self.config, self.retained, self.billing)
        self.policy = patch("services.cost_details_settings.settings.cost_details_retention_months", return_value=2, create=True)
        self.policy.start()
        self.addCleanup(self.policy.stop)

    def test_merges_and_deduplicates_without_hiding_coverage_gaps(self):
        result = self.service.get_settings()
        self.assertEqual(1, len(result["sources"]))
        source = result["sources"][0]
        self.assertTrue(source["enabled"])
        self.assertEqual([
            {"start": "2026-10-01", "end": "2026-10-31"},
            {"start": "2026-12-01", "end": "2026-12-15"},
        ], source["data"]["coverage"])
        self.assertEqual("2026-12-15T00:00:00Z", source["data"]["lastUpdated"])
        self.assertIsNone(source["data"]["parquetBytes"])
        self.config.patch.assert_not_called()
        self.billing.check_access.assert_not_called()

    def test_sizes_sum_published_snapshots_per_source_only_without_reading_shards(self):
        current = self.retained.get_json.return_value
        current["snapshots"]["october"]["parquetBytes"] = 1200
        current["snapshots"]["december"]["parquetBytes"] = 2300
        current["snapshots"]["other"] = {
            "source": OTHER, "start": "2026-11-01", "end": "2026-11-30", "parquetBytes": 7,
        }
        current["retired"] = [{"source": SOURCE, "parquetBytes": 999999}]
        self.billing.discover.return_value["sources"].append(
            {**OTHER, "access": {"status": "readable", "roles": []}},
        )
        sources = {item["sourceId"]: item for item in self.service.get_settings()["sources"]}
        self.assertEqual(3500, sources[SOURCE["sourceId"]]["data"]["parquetBytes"])
        self.assertEqual(7, sources[OTHER["sourceId"]]["data"]["parquetBytes"])
        self.assertFalse(sources[OTHER["sourceId"]]["enabled"])
        self.assertEqual([call.get_json(CURRENT)], self.retained.method_calls)

    def test_missing_mixed_unknown_and_zero_sizes_remain_distinct(self):
        for sizes, expected in [
            (("missing", 100), None), ((100, "missing"), None), (("missing", "missing"), None),
            ((None, 100), None), ((100, None), None), ((0, 0), 0),
        ]:
            with self.subTest(sizes=sizes):
                for entry, size in zip(self.retained.get_json.return_value["snapshots"].values(), sizes):
                    if size == "missing":
                        entry.pop("parquetBytes", None)
                    else:
                        entry["parquetBytes"] = size
                data = self.service.get_settings()["sources"][0]["data"]
                self.assertTrue(data["hasData"])
                self.assertEqual(expected, data["parquetBytes"])

    def test_source_without_retained_snapshots_keeps_no_data_state(self):
        self.retained.get_json.return_value = {"snapshots": {}}
        data = self.service.get_settings()["sources"][0]["data"]
        self.assertEqual({"hasData": False, "coverage": [], "lastUpdated": None, "parquetBytes": 0}, data)

    def test_invalid_size_metadata_is_an_explicit_settings_error(self):
        for size in (-1, True, "100", 1.5):
            with self.subTest(size=size):
                self.retained.get_json.return_value["snapshots"]["october"]["parquetBytes"] = size
                with self.assertRaises(SettingsError) as error:
                    self.service.get_settings()
                self.assertEqual("settings_unavailable", error.exception.code)
        self.billing.discover.assert_not_called()

    def test_retained_disabled_source_survives_partial_discovery_and_is_live_checked(self):
        self.config.get.return_value["sources"] = []
        self.billing.discover.return_value["sources"] = []
        self.billing.check_access.return_value = ({"status": "unverified", "roles": []}, {
            "code": "access_unverified", "message": "Access check unavailable", "sourceId": SOURCE["sourceId"],
        })
        result = self.service.get_settings()
        self.assertEqual("partial", result["discovery"]["status"])
        self.assertFalse(result["sources"][0]["enabled"])
        self.assertTrue(result["sources"][0]["data"]["hasData"])
        self.billing.check_access.assert_called_once_with(SOURCE)

    def test_disabling_and_flush_validation_work_without_billing_access(self):
        self.billing.discover.side_effect = BillingRequestError(403)
        self.config.patch.return_value = {"revision": 4, "enabled": False}
        self.assertEqual(4, self.service.update(SOURCE["sourceId"], False, 3, {"objectId": "example-admin"})["revision"])
        self.assertEqual(SOURCE, self.service.validate_flush_source(SOURCE["sourceId"]))
        self.billing.discover.assert_not_called()
        self.assertFalse(self.config.patch.call_args.kwargs["enabled"])

    def test_original_id_casing_survives_enablement_and_retained_source_normalization(self):
        source = canonical_source("/providers/Microsoft.Billing/billingAccounts/Example-Account",
                                  "EnterpriseAgreement")
        self.billing.discover.return_value["sources"] = [
            {**source, "access": {"status": "readable", "roles": []}},
        ]
        self.service.update(source["sourceId"], True, 3, {})
        persisted = self.config.patch.call_args.args[0]
        self.assertEqual("Example-Account", persisted["displayId"])
        self.assertEqual(source["scope"], persisted["scope"])
        self.config.get.return_value["sources"] = [persisted]
        self.billing.discover.return_value["sources"] = []
        self.billing.check_access.return_value = ({"status": "unverified", "roles": []}, None)
        result = self.service.get_settings()
        retained = next(item for item in result["sources"] if item["sourceId"] == source["sourceId"])
        self.assertEqual("Example-Account", retained["displayId"])

    def test_enable_allows_unknown_access_and_roles_but_rejects_explicit_denial(self):
        self.billing.discover.return_value["sources"][0]["access"]["status"] = "unverified"
        self.service.update(SOURCE["sourceId"], True, 3, {})
        self.config.patch.assert_called_once()
        self.config.patch.reset_mock()
        self.billing.discover.return_value["sources"][0]["access"]["status"] = "denied"
        with self.assertRaises(SettingsError) as error:
            self.service.update(SOURCE["sourceId"], True, 3, {})
        self.assertEqual("source_not_readable", error.exception.code)
        self.billing.discover.return_value["sources"] = []
        self.billing.check_access.return_value = ({"status": "readable", "roles": []}, None)
        with self.assertRaises(SettingsError):
            self.service.update(SOURCE["sourceId"], True, 3, {})
        self.config.patch.assert_not_called()

    def test_total_discovery_failure_not_successful_empty(self):
        self.billing.discover.side_effect = BillingRequestError(503)
        with self.assertRaises(SettingsError) as error:
            self.service.get_settings()
        self.assertEqual(503, error.exception.status)
        self.assertEqual("discovery_unavailable", error.exception.code)

    def test_successful_empty_discovery_distinct_from_failure(self):
        self.config.get.return_value = {"revision": 0, "sources": []}
        self.retained.get_json.return_value = None
        self.billing.discover.return_value["sources"] = []
        result = self.service.get_settings()
        self.assertEqual([], result["sources"])
        self.assertEqual("complete", result["discovery"]["status"])

    def test_invalid_inputs_stale_revision_and_unknown_source(self):
        for source_id, enabled, revision, status in [
            (SOURCE["sourceId"], "false", 3, 400), (SOURCE["sourceId"], True, True, 400),
            (SOURCE["sourceId"], False, 2, 409), ("unknown", False, 3, 404),
        ]:
            with self.assertRaises(SettingsError) as error:
                self.service.update(source_id, enabled, revision, {})
            self.assertEqual(status, error.exception.status)
        self.config.patch.assert_not_called()
        self.billing.discover.assert_not_called()

    def test_missing_or_corrupt_snapshot_state_is_not_empty_evidence(self):
        self.retained.get_json.side_effect = ValueError("Invalid JSON")
        with self.assertRaises(SettingsError) as error:
            self.service.get_settings()
        self.assertEqual("settings_unavailable", error.exception.code)

    def test_enabling_overlapping_account_and_profile_is_rejected(self):
        profile = canonical_source(SOURCE["scope"] + "/billingProfiles/example-profile",
                                   "MicrosoftCustomerAgreement")
        self.billing.discover.return_value["sources"] = [
            {**profile, "access": {"status": "readable", "roles": []}},
        ]
        with self.assertRaises(SettingsError) as error:
            self.service.update(profile["sourceId"], True, 3, {})
        self.assertEqual("overlapping_source", error.exception.code)
        self.config.patch.assert_not_called()

    def test_malformed_canonical_source_cannot_be_enabled(self):
        self.billing.discover.return_value["sources"][0]["scope"] = "/subscriptions/example"
        with self.assertRaises(SettingsError) as error:
            self.service.update(SOURCE["sourceId"], True, 3, {})
        self.assertEqual("invalid_source", error.exception.code)
        self.config.patch.assert_not_called()
