from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch

import azure.functions as func

from functions import billing_sources_bp
from functions._authorization import AuthorizationError
from services.billing_sources import BillingSourceError


def _request(method="GET", raw=b""):
    return func.HttpRequest(
        method=method, url="http://localhost/api/billing-sources/example-source",
        headers={"content-type": "application/json"}, params={},
        route_params={"sourceId": "example-source"}, body=raw,
    )


class BillingSourcesEndpointTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        principal = MagicMock(object_id="admin-oid", tenant_id="tenant")
        principal.name = "Admin"
        patcher = patch("functions.billing_sources_bp.authorization.require_admin", return_value=principal)
        self.require_admin = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_list_and_update_with_audit(self):
        with patch.object(billing_sources_bp.service, "list", return_value={"revision": 3}):
            response = await billing_sources_bp.billing_sources_list(_request())
        self.assertEqual({"revision": 3}, json.loads(response.get_body()))
        with patch.object(billing_sources_bp.service, "update", return_value={"revision": 4}) as update:
            response = await billing_sources_bp.billing_sources_update(
                _request("PATCH", b'{"enabled": false, "expectedRevision": 3}'))
        self.assertEqual(200, response.status_code)
        update.assert_called_once_with("example-source", False, 3, {
            "objectId": "admin-oid", "name": "Admin", "tenantId": "tenant",
        })

    async def test_both_routes_require_admin(self):
        self.require_admin.side_effect = AuthorizationError(403, "forbidden", "Admin required")
        for response in (await billing_sources_bp.billing_sources_list(_request()),
                         await billing_sources_bp.billing_sources_update(_request("PATCH", b"{}"))):
            self.assertEqual(403, response.status_code)

    async def test_update_rejects_other_bodies(self):
        for raw in (b"", b"[]", b"null", b"{", b'{"enabled": true}', b'{"enabled": true, "expectedRevision": 1, "x": 1}'):
            response = await billing_sources_bp.billing_sources_update(_request("PATCH", raw))
            self.assertEqual(400, response.status_code)

    async def test_service_errors_keep_their_code_and_status(self):
        for code, status in (("discovery_unavailable", 503), ("stale_revision", 409)):
            with patch.object(billing_sources_bp.service, "list", side_effect=BillingSourceError(code, "Unavailable", status)):
                response = await billing_sources_bp.billing_sources_list(_request())
            self.assertEqual((status, code), (response.status_code, json.loads(response.get_body())["error"]))
