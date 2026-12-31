from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from clients.billing import BillingRequestError, canonical_source
from services.billing_sources import BillingSourceError, BillingSourcesService

SOURCE = canonical_source("/providers/Microsoft.Billing/billingAccounts/example", "EnterpriseAgreement",
                          accountName="Example", displayName="Example")
OTHER = canonical_source("/providers/Microsoft.Billing/billingAccounts/other", "EnterpriseAgreement")


class BillingSourcesTests(unittest.TestCase):
    def setUp(self):
        self.config = MagicMock()
        self.config.get.return_value = {"revision": 3, "sources": [SOURCE]}
        self.data = {SOURCE["sourceId"]: {"source": SOURCE, "coverage": [
            {"start": "2026-10-01", "end": "2026-10-31"}, {"start": "2026-12-01", "end": "2026-12-15"},
        ], "lastUpdated": "2026-12-15T00:00:00Z", "bytes": 100}}
        self.read = MagicMock(side_effect=lambda: self.data)
        self.billing = MagicMock()
        self.billing.discover.return_value = {"identity": {"objectId": "example-backend", "tenantId": "example-tenant"},
                                             "sources": [{**SOURCE, "access": {"status": "readable", "roles": []}}],
                                             "discovery": {"status": "complete", "issues": []}}
        self.service = BillingSourcesService(self.config, {"costDetails": self.read}, self.billing)

    def test_source_shows_what_each_collector_holds(self):
        self.billing.discover.return_value["sources"].append({**OTHER, "access": {"status": "readable", "roles": []}})
        sources = {source["sourceId"]: source for source in self.service.list()["sources"]}
        self.assertEqual({
            "coverage": self.data[SOURCE["sourceId"]]["coverage"], "lastUpdated": "2026-12-15T00:00:00Z", "bytes": 100,
        }, sources[SOURCE["sourceId"]]["data"]["costDetails"])
        self.assertTrue(sources[SOURCE["sourceId"]]["enabled"])
        self.assertEqual({"costDetails": None}, sources[OTHER["sourceId"]]["data"])
        self.assertFalse(sources[OTHER["sourceId"]]["enabled"])
        self.config.patch.assert_not_called()
        self.billing.check_access.assert_not_called()

    def test_retained_disabled_source_survives_partial_discovery_and_is_live_checked(self):
        self.config.get.return_value["sources"] = []
        self.billing.discover.return_value["sources"] = []
        self.billing.check_access.return_value = ({"status": "unverified", "roles": []}, {
            "code": "access_unverified", "message": "Access check unavailable", "sourceId": SOURCE["sourceId"],
        })
        result = self.service.list()
        self.assertEqual("partial", result["discovery"]["status"])
        self.assertFalse(result["sources"][0]["enabled"])
        self.assertEqual(100, result["sources"][0]["data"]["costDetails"]["bytes"])
        self.billing.check_access.assert_called_once_with(SOURCE)

    def test_disabling_works_without_billing_access(self):
        self.billing.discover.side_effect = BillingRequestError(403)
        self.config.patch.return_value = {"revision": 4, "enabled": False}
        self.assertEqual(4, self.service.update(SOURCE["sourceId"], False, 3, {"objectId": "example-admin"})["revision"])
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
        result = self.service.list()
        retained = next(item for item in result["sources"] if item["sourceId"] == source["sourceId"])
        self.assertEqual("Example-Account", retained["displayId"])

    def test_enable_allows_unknown_access_and_roles_but_rejects_explicit_denial(self):
        self.billing.discover.return_value["sources"][0]["access"]["status"] = "unverified"
        self.service.update(SOURCE["sourceId"], True, 3, {})
        self.config.patch.assert_called_once()
        self.config.patch.reset_mock()
        self.billing.discover.return_value["sources"][0]["access"]["status"] = "denied"
        with self.assertRaises(BillingSourceError) as error:
            self.service.update(SOURCE["sourceId"], True, 3, {})
        self.assertEqual("source_not_readable", error.exception.code)
        self.billing.discover.return_value["sources"] = []
        self.billing.check_access.return_value = ({"status": "readable", "roles": []}, None)
        with self.assertRaises(BillingSourceError):
            self.service.update(SOURCE["sourceId"], True, 3, {})
        self.config.patch.assert_not_called()

    def test_total_discovery_failure_not_successful_empty(self):
        self.billing.discover.side_effect = BillingRequestError(503)
        with self.assertRaises(BillingSourceError) as error:
            self.service.list()
        self.assertEqual(503, error.exception.status)
        self.assertEqual("discovery_unavailable", error.exception.code)

    def test_successful_empty_discovery_distinct_from_failure(self):
        self.config.get.return_value = {"revision": 0, "sources": []}
        self.data = {}
        self.billing.discover.return_value["sources"] = []
        result = self.service.list()
        self.assertEqual([], result["sources"])
        self.assertEqual("complete", result["discovery"]["status"])

    def test_invalid_inputs_stale_revision_and_unknown_source(self):
        for source_id, enabled, revision, status in [
            (SOURCE["sourceId"], "false", 3, 400), (SOURCE["sourceId"], True, True, 400),
            (SOURCE["sourceId"], False, 2, 409), ("unknown", False, 3, 404),
        ]:
            with self.assertRaises(BillingSourceError) as error:
                self.service.update(source_id, enabled, revision, {})
            self.assertEqual(status, error.exception.status)
        self.config.patch.assert_not_called()
        self.billing.discover.assert_not_called()

    def test_missing_or_corrupt_snapshot_state_is_not_empty_evidence(self):
        self.read.side_effect = ValueError("Invalid JSON")
        with self.assertRaises(BillingSourceError) as error:
            self.service.list()
        self.assertEqual("settings_unavailable", error.exception.code)

    def test_enabling_overlapping_account_and_profile_is_rejected(self):
        profile = canonical_source(SOURCE["scope"] + "/billingProfiles/example-profile",
                                   "MicrosoftCustomerAgreement")
        self.billing.discover.return_value["sources"] = [
            {**profile, "access": {"status": "readable", "roles": []}},
        ]
        with self.assertRaises(BillingSourceError) as error:
            self.service.update(profile["sourceId"], True, 3, {})
        self.assertEqual("overlapping_source", error.exception.code)
        self.config.patch.assert_not_called()

    def test_malformed_canonical_source_cannot_be_enabled(self):
        self.billing.discover.return_value["sources"][0]["scope"] = "/subscriptions/example"
        with self.assertRaises(BillingSourceError) as error:
            self.service.update(SOURCE["sourceId"], True, 3, {})
        self.assertEqual("invalid_source", error.exception.code)
        self.config.patch.assert_not_called()

    def test_flush_warns_when_data_will_not_come_back(self):
        self.data[OTHER["sourceId"]] = {"source": OTHER, "coverage": [], "lastUpdated": None, "bytes": 1}
        def warnings(statuses):
            self.billing.check_access.side_effect = lambda source: (statuses[source["sourceId"]], None)
            targets = self.service.add_flush_warnings([{"id": SOURCE["sourceId"]}, {"id": OTHER["sourceId"]}])
            return [target.get("warning") for target in targets]
        readable, denied = {"status": "readable"}, {"status": "denied"}
        enabled, disabled = warnings({SOURCE["sourceId"]: readable, OTHER["sourceId"]: readable})
        self.assertIsNone(enabled)
        self.assertIn("Collection is off", disabled)
        for text in warnings({SOURCE["sourceId"]: denied, OTHER["sourceId"]: denied}):
            self.assertIn("can no longer read", text)

    def test_failed_access_check_never_prevents_a_flush(self):
        self.billing.check_access.side_effect = RuntimeError("No identity")
        with self.assertLogs(level="WARNING"):
            self.assertEqual([{"id": SOURCE["sourceId"]}], self.service.add_flush_warnings([{"id": SOURCE["sourceId"]}]))
