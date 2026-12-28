from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import azure.functions as func

from functions import data_collection_bp
from functions.data_collection_bp import data_collection_config
from services.data_collection.dispatcher import ConfigUpdateError


def _principal() -> MagicMock:
    principal = MagicMock()
    principal.object_id = "admin-oid"
    principal.name = "Admin"
    principal.tenant_id = "tenant"
    return principal


def _patch_request(pipeline: str, body: dict | None) -> func.HttpRequest:
    raw = json.dumps(body).encode() if body is not None else b""
    return func.HttpRequest(
        method="PATCH",
        url=f"http://localhost/api/data-collection/{pipeline}/config",
        headers={"content-type": "application/json"},
        params={},
        route_params={"pipeline": pipeline},
        body=raw,
    )


class ConfigEndpointTests(unittest.IsolatedAsyncioTestCase):
    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_patch_config_success(self, require_admin):
        require_admin.return_value = _principal()
        saved = {"pipeline": "cr_usage", "revision": 2, "enabled": True}
        request = _patch_request(
            "cr_usage",
            {"enabled": True, "frequencySeconds": 3600, "anchorSeconds": 0, "expectedRevision": 1},
        )
        with patch.object(
            data_collection_bp._dispatcher, "update_config", return_value=saved
        ) as update_config:
            response = await data_collection_config(request)

        self.assertEqual(200, response.status_code)
        self.assertEqual(saved, json.loads(response.get_body()))
        _, kwargs = update_config.call_args
        self.assertEqual(1, kwargs["expected_revision"])
        self.assertEqual("admin-oid", kwargs["updated_by"]["objectId"])

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_patch_config_unknown_pipeline_404(self, require_admin):
        require_admin.return_value = _principal()
        request = _patch_request(
            "nope", {"enabled": True, "frequencySeconds": 3600, "anchorSeconds": 0}
        )
        response = await data_collection_config(request)
        self.assertEqual(404, response.status_code)

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_patch_config_invalid_body_400(self, require_admin):
        require_admin.return_value = _principal()
        request = _patch_request("cr_usage", {"enabled": True})  # missing frequency/anchor
        response = await data_collection_config(request)
        self.assertEqual(400, response.status_code)

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_patch_config_cannot_disable_409(self, require_admin):
        require_admin.return_value = _principal()
        request = _patch_request(
            "subscription_reference",
            {"enabled": False, "frequencySeconds": 900, "anchorSeconds": 0, "expectedRevision": 1},
        )
        with patch.object(
            data_collection_bp._dispatcher,
            "update_config",
            side_effect=ConfigUpdateError("cannot_disable", "no"),
        ):
            response = await data_collection_config(request)
        self.assertEqual(409, response.status_code)
        self.assertEqual("cannot_disable", json.loads(response.get_body())["error"])

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_patch_config_invalid_frequency_400(self, require_admin):
        require_admin.return_value = _principal()
        request = _patch_request(
            "cr_usage",
            {"enabled": True, "frequencySeconds": 60, "anchorSeconds": 0, "expectedRevision": 1},
        )
        with patch.object(
            data_collection_bp._dispatcher,
            "update_config",
            side_effect=ConfigUpdateError("invalid_frequency", "too small"),
        ):
            response = await data_collection_config(request)
        self.assertEqual(400, response.status_code)


def _reset_request() -> func.HttpRequest:
    return func.HttpRequest(
        method="POST",
        url="http://localhost/api/data-collection/reset-defaults",
        headers={"content-type": "application/json"},
        params={},
        route_params={},
        body=b"{}",
    )


class ResetDefaultsEndpointTests(unittest.IsolatedAsyncioTestCase):
    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_reset_defaults_clears_overrides(self, require_admin):
        require_admin.return_value = _principal()
        with patch.object(
            data_collection_bp._dispatcher, "reset_config", return_value=3
        ) as reset_config:
            response = await data_collection_bp.data_collection_reset_defaults(_reset_request())

        self.assertEqual(200, response.status_code)
        body = json.loads(response.get_body())
        self.assertEqual({"status": "reset", "cleared": 3}, body)
        reset_config.assert_called_once_with()

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_reset_defaults_requires_admin(self, require_admin):
        from functions import _authorization as authorization

        require_admin.side_effect = authorization.AuthorizationError(403, "forbidden", "no")
        with patch.object(data_collection_bp._dispatcher, "reset_config") as reset_config:
            response = await data_collection_bp.data_collection_reset_defaults(_reset_request())

        self.assertEqual(403, response.status_code)
        reset_config.assert_not_called()


def _settings_request(method="GET", body=None, raw=None):
    return func.HttpRequest(
        method=method, url="http://localhost/api/data-collection/cost_details/settings",
        headers={"content-type": "application/json"}, params={},
        route_params={"pipeline": "cost_details", "action": "flush"} if method == "POST" else {},
        body=raw if raw is not None else json.dumps(body).encode() if body is not None else b"",
    )


async def _call_action(request):
    handler = data_collection_bp.data_collection_action._function.get_user_function().__wrapped__
    return await handler(request, MagicMock())


class CostDetailsSettingsEndpointTests(unittest.IsolatedAsyncioTestCase):
    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_status_explains_data_stored_with_another_schema(self, require_admin):
        from services import cost_details

        require_admin.return_value = _principal()
        handler = data_collection_bp.data_collection_status._function.get_user_function().__wrapped__
        with patch.object(cost_details.pipeline.store, "get_json", return_value={"schemaVersion": 0, "snapshots": {}}):
            response = await handler(_settings_request("POST"), MagicMock())
        self.assertEqual(409, response.status_code)
        self.assertIn("Flush all sources", json.loads(response.get_body())["message"])

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_get_settings_and_patch_audit(self, require_admin):
        require_admin.return_value = _principal()
        with patch.object(data_collection_bp.cost_details_settings, "get_settings", return_value={"revision": 3}):
            response = await data_collection_bp.data_collection_cost_details_settings(_settings_request())
        self.assertEqual({"revision": 3}, json.loads(response.get_body()))
        with patch.object(data_collection_bp.cost_details_settings, "update", return_value={"revision": 4}) as update:
            response = await data_collection_bp.data_collection_cost_details_settings(_settings_request("PATCH", {
                "sourceId": "example-source", "enabled": False, "expectedRevision": 3,
            }))
        self.assertEqual(200, response.status_code)
        update.assert_called_once_with("example-source", False, 3, {
            "objectId": "admin-oid", "name": "Admin", "tenantId": "tenant",
        })

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_settings_admin_only_for_get_and_patch(self, require_admin):
        from functions._authorization import AuthorizationError
        require_admin.side_effect = AuthorizationError(403, "forbidden", "Admin required")
        for method in ("GET", "PATCH"):
            response = await data_collection_bp.data_collection_cost_details_settings(_settings_request(method))
            self.assertEqual(403, response.status_code)

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_settings_rejects_nonobject_unknown_fields_and_invalid_json(self, require_admin):
        require_admin.return_value = _principal()
        for raw in (b"[]", b"null", b"{", b'{"policy":{}}'):
            response = await data_collection_bp.data_collection_cost_details_settings(_settings_request("PATCH", raw=raw))
            self.assertEqual(400, response.status_code)

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_settings_dependency_and_revision_errors_keep_codes(self, require_admin):
        from services.cost_details_settings import SettingsError
        require_admin.return_value = _principal()
        for code, status in (("discovery_unavailable", 503), ("stale_revision", 409)):
            with patch.object(data_collection_bp.cost_details_settings, "get_settings",
                              side_effect=SettingsError(code, "Unavailable", status)):
                response = await data_collection_bp.data_collection_cost_details_settings(_settings_request())
            self.assertEqual(status, response.status_code)
            self.assertEqual(code, json.loads(response.get_body())["error"])

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_targeted_flush_validates_known_source_and_propagates_operation_input(self, require_admin):
        require_admin.return_value = _principal()
        request = _settings_request("POST", {"sourceId": "example-source"})
        with patch.object(data_collection_bp.cost_details_settings, "validate_flush_source") as validate, \
                patch.object(data_collection_bp._dispatcher, "start", new_callable=AsyncMock) as start:
            start.return_value = MagicMock(status="started", instance_id="example-instance")
            response = await _call_action(request)
        self.assertEqual(202, response.status_code)
        validate.assert_called_once_with("example-source")
        self.assertEqual({"sourceId": "example-source"}, start.call_args.kwargs["operation_input"])

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_full_flush_empty_body_and_object_preserve_existing_dispatch(self, require_admin):
        require_admin.return_value = _principal()
        for raw in (b"", b"  ", b"{}"):
            request = _settings_request("POST", raw=raw)
            with patch.object(data_collection_bp._dispatcher, "start", new_callable=AsyncMock) as start:
                start.return_value = MagicMock(status="started", instance_id="example-instance")
                response = await _call_action(request)
            self.assertEqual(202, response.status_code)
            self.assertEqual({}, start.call_args.kwargs)

    @patch("functions.data_collection_bp.authorization.require_admin")
    async def test_flush_invalid_target_unknown_source_and_unavailable_state(self, require_admin):
        from services.cost_details_settings import SettingsError
        require_admin.return_value = _principal()
        for raw in (b"null", b"[]", b"{", b'{"sourceId":null}', b'{"sourceId":""}',
                    b'{"sourceId":"  "}', b'{"sourceId":4}', b'{"unexpected":true}'):
            request = _settings_request("POST", raw=raw)
            with patch.object(data_collection_bp._dispatcher, "start", new_callable=AsyncMock) as start:
                response = await _call_action(request)
            self.assertEqual(400, response.status_code)
            start.assert_not_called()
        for status in (404, 503):
            request = _settings_request("POST", {"sourceId": "unknown"})
            with patch.object(data_collection_bp.cost_details_settings, "validate_flush_source",
                              side_effect=SettingsError("unknown_source", "Unknown", status)):
                response = await _call_action(request)
            self.assertEqual(status, response.status_code)


if __name__ == "__main__":
    unittest.main()
