from __future__ import annotations

import base64
import io
import json
import unittest
import urllib.error
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

from clients.billing import ARM, BillingClient, BillingRequestError, canonical_source

ACCOUNT = "/providers/Microsoft.Billing/billingAccounts/example-account"


def account(agreement="EnterpriseAgreement", read=True, **extra):
    return {"id": ACCOUNT, "name": "example-account", "properties": {
        "agreementType": agreement, "displayName": "Example enrollment", "hasReadAccess": read, **extra,
    }}


def client(handler, groups=None):
    identity = MagicMock()
    claims = {"oid": "example-principal", "tid": "example-tenant"}
    if groups is not None:
        claims["groups"] = groups
    identity.get_token.return_value = "header." + base64.urlsafe_b64encode(
        json.dumps(claims).encode()
    ).decode().rstrip("=") + ".signature"
    calls = []

    def open_request(request, timeout):
        calls.append(request)
        value = handler(request.full_url)
        if isinstance(value, int):
            raise urllib.error.HTTPError(request.full_url, value, "Failure", {}, io.BytesIO(b"{}"))
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(value).encode()
        return response

    return BillingClient(identity=identity, opener=open_request), calls


class BillingDiscoveryTests(unittest.TestCase):
    def test_source_preserves_identifier_case_with_case_insensitive_identity(self):
        scope = "/providers/Microsoft.Billing/billingAccounts/Account:Tenant/billingProfiles/API-Profile"
        source = canonical_source(scope, "MicrosoftCustomerAgreement")
        self.assertEqual(scope, source["scope"])
        self.assertEqual("API-Profile", source["displayId"])
        self.assertEqual(
            source["sourceId"],
            canonical_source(scope.lower(), "MicrosoftCustomerAgreement")["sourceId"],
        )

    def test_ea_reads_flag_and_paginates_without_role_calls(self):
        billing, calls = client(lambda url: (
            {"value": [account()], "nextLink": ARM + "/accounts-page-two"}
            if "billingAccounts?" in url else {"value": [
                {**account(read=False), "id": ACCOUNT + "-second"},
            ]}
        ))
        result = billing.discover()
        self.assertEqual(["readable", "denied"], [s["access"]["status"] for s in result["sources"]])
        self.assertEqual(2, len(calls))
        self.assertTrue(all(not s["access"]["roles"] for s in result["sources"]))
        self.assertEqual("complete", result["discovery"]["status"])

    def test_missing_read_flag_is_unverified_and_explicit(self):
        item = account()
        del item["properties"]["hasReadAccess"]
        billing, _ = client(lambda _: {"value": [item]})
        result = billing.discover()
        self.assertEqual("unverified", result["sources"][0]["access"]["status"])
        self.assertEqual("access_unverified", result["discovery"]["issues"][0]["code"])

    def test_mca_incomplete_expansion_uses_profile_system_id_and_preserves_partial_pages(self):
        def handler(url):
            if "billingAccounts?" in url:
                return {"value": [account("MicrosoftCustomerAgreement", billingProfiles={
                    "value": [{"name": "internal-name", "properties": {"systemId": "API-Profile"}}],
                    "hasMoreResults": True,
                })]}
            if "/billingProfiles?" in url:
                return {"value": [{"name": "internal-name", "properties": {
                    "systemId": "API-Profile", "displayName": "Production", "hasReadAccess": True,
                }}], "nextLink": ARM + "/profile-page-two"}
            if url.endswith("/profile-page-two"):
                return 503
            return {"value": []}

        billing, calls = client(handler)
        result = billing.discover()
        self.assertEqual(1, len(result["sources"]))
        self.assertEqual(ACCOUNT + "/billingProfiles/API-Profile", result["sources"][0]["scope"])
        self.assertEqual("API-Profile", result["sources"][0]["displayId"])
        self.assertEqual("readable", result["sources"][0]["access"]["status"])
        self.assertEqual("partial", result["discovery"]["status"])
        self.assertTrue(any("profiles_unavailable" == issue["code"] for issue in result["discovery"]["issues"]))
        self.assertTrue(any("/billingProfiles?" in call.full_url for call in calls))

    def test_partial_expansion_prefix_survives_failed_profile_listing(self):
        def handler(url):
            if "billingAccounts?" in url:
                return {"value": [account("MicrosoftCustomerAgreement", billingProfiles={
                    "value": [{"name": "api-profile", "properties": {"hasReadAccess": True}}],
                    "hasMoreResults": True,
                })]}
            if "/billingProfiles?" in url:
                return 503
            return {"value": []}

        billing, _ = client(handler)
        result = billing.discover()
        self.assertEqual(1, len(result["sources"]))
        self.assertEqual("readable", result["sources"][0]["access"]["status"])
        self.assertEqual("partial", result["discovery"]["status"])

    def test_mca_verified_account_inheritance_profile_role_and_group_evidence(self):
        account_role = ACCOUNT + "/billingRoleDefinitions/account-reader"
        profile_scope = ACCOUNT + "/billingProfiles/api-profile"
        profile_role = profile_scope + "/billingRoleDefinitions/profile-reader"

        def handler(url):
            if "billingAccounts?" in url:
                return {"value": [account("MicrosoftCustomerAgreement", billingProfiles={
                    "hasMoreResults": False, "value": [{"name": "api-profile", "properties": {
                        "hasReadAccess": True,
                    }}],
                })]}
            profile = "/billingProfiles/" in url
            if "/billingRoleAssignments?" in url:
                self.assertEqual(["assignedTo('example-principal')"], parse_qs(urlsplit(url).query)["filter"])
                return {"value": [{"properties": {
                    "principalId": "example-group" if profile else "example-principal",
                    "principalType": "Group" if profile else "ServicePrincipal",
                    "principalTenantId": "example-tenant", "scope": profile_scope if profile else ACCOUNT,
                    "roleDefinitionId": profile_role if profile else account_role,
                }}]}
            return {"value": [{"id": profile_role if profile else account_role,
                               "properties": {"roleName": "Billing profile reader" if profile else "Billing account reader"}}]}

        billing, _ = client(handler, groups=["example-group"])
        roles = billing.discover()["sources"][0]["access"]["roles"]
        self.assertEqual([
            {"name": "Billing account reader", "scope": ACCOUNT.lower(), "inherited": True},
            {"name": "Billing profile reader", "scope": profile_scope.lower(), "inherited": False},
        ], roles)

    def test_mca_unknown_group_never_fabricates_membership(self):
        definition = ACCOUNT + "/billingRoleDefinitions/account-reader"

        def handler(url):
            if "billingAccounts?" in url:
                return {"value": [account("MicrosoftCustomerAgreement", billingProfiles={
                    "hasMoreResults": False, "value": [{"name": "api-profile", "properties": {"hasReadAccess": True}}],
                })]}
            if "/billingRoleAssignments?" in url:
                return {"value": [{"properties": {
                    "principalId": "unverified-group", "principalType": "Group", "roleDefinitionId": definition,
                }}]}
            return {"value": [{"id": definition, "properties": {"roleName": "Billing account reader"}}]}

        billing, _ = client(handler)
        result = billing.discover()
        self.assertEqual([], result["sources"][0]["access"]["roles"])
        self.assertEqual("readable", result["sources"][0]["access"]["status"])
        self.assertEqual({"status": "complete", "issues": []}, result["discovery"])

    def test_optional_role_lookup_failures_do_not_make_source_discovery_partial(self):
        for failure in ("assignments", "definitions", "unresolved"):
            with self.subTest(failure=failure):
                def handler(url):
                    if "billingAccounts?" in url:
                        return {"value": [account("MicrosoftCustomerAgreement", billingProfiles={
                            "hasMoreResults": False, "value": [
                                {"name": "api-profile", "properties": {"hasReadAccess": True}},
                            ],
                        })]}
                    if "/billingRoleAssignments?" in url:
                        if failure == "assignments":
                            return 403
                        return {"value": [{"properties": {
                            "principalId": "example-principal",
                            "roleDefinitionId": ACCOUNT + "/billingRoleDefinitions/missing",
                        }}]}
                    return 503 if failure == "definitions" else {"value": []}

                billing, _ = client(handler)
                result = billing.discover()
                self.assertEqual(1, len(result["sources"]))
                self.assertEqual({"status": "readable", "roles": []}, result["sources"][0]["access"])
                self.assertEqual({"status": "complete", "issues": []}, result["discovery"])

    def test_mca_account_flag_does_not_replace_missing_profile_flag(self):
        def handler(url):
            if "billingAccounts?" in url:
                return {"value": [account("MicrosoftCustomerAgreement", billingProfiles={
                    "hasMoreResults": False, "value": [{"name": "api-profile", "properties": {}}],
                })]}
            return {"value": []}

        billing, _ = client(handler)
        self.assertEqual("unverified", billing.discover()["sources"][0]["access"]["status"])

    def test_total_failure_not_empty_and_partial_accounts_preserved(self):
        billing, _ = client(lambda _: 403)
        with self.assertRaises(BillingRequestError):
            billing.discover()
        billing, _ = client(lambda url: {"value": [account()], "nextLink": ARM + "/next"}
                            if "billingAccounts?" in url else 429)
        result = billing.discover()
        self.assertEqual(1, len(result["sources"]))
        self.assertEqual("partial", result["discovery"]["status"])

    def test_missing_source_access_403_denied_404_and_transient_unverified(self):
        source = canonical_source(ACCOUNT, "EnterpriseAgreement")
        for status in (403, 404, 429, 503):
            billing, _ = client(lambda _, status=status: status)
            access, issue = billing.check_access(source)
            self.assertEqual("denied" if status == 403 else "unverified", access["status"])
            self.assertEqual(status != 403, issue is not None)

    def test_source_scope_validation_and_stable_id(self):
        source = canonical_source(ACCOUNT, "EnterpriseAgreement")
        self.assertEqual(source["sourceId"], canonical_source(ACCOUNT.upper() + "/", "EnterpriseAgreement")["sourceId"])
        for scope, agreement in [
            (ACCOUNT + "/billingProfiles/p", "EnterpriseAgreement"),
            (ACCOUNT, "MicrosoftCustomerAgreement"), (ACCOUNT, "MicrosoftPartnerAgreement"),
            ("/subscriptions/example", "EnterpriseAgreement"),
            (ACCOUNT + "/billingProfiles/p%2Fq", "MicrosoftCustomerAgreement"),
        ]:
            with self.assertRaises(ValueError):
                canonical_source(scope, agreement)

    def test_untrusted_or_repeated_continuation_does_not_leak_token(self):
        billing, calls = client(lambda _: {"value": [account()], "nextLink": "https://example.invalid/next"})
        result = billing.discover()
        self.assertEqual(1, len(calls))
        self.assertEqual("partial", result["discovery"]["status"])
        billing, calls = client(lambda url: {"value": [account()], "nextLink": url})
        self.assertEqual("partial", billing.discover()["discovery"]["status"])
        self.assertEqual(1, len(calls))
