from __future__ import annotations

import json
import threading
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


def _request(pipeline="cost_details", body=None, raw=None, method="POST"):
    return func.HttpRequest(
        method=method, url=f"http://localhost/api/data-collection/{pipeline}/flush",
        headers={"content-type": "application/json"}, params={},
        route_params={"pipeline": pipeline, "action": "flush"},
        body=raw if raw is not None else json.dumps(body).encode() if body is not None else b"",
    )


async def _call_action(request):
    handler = data_collection_bp.data_collection_action._function.get_user_function().__wrapped__
    return await handler(request, MagicMock())


_TARGETS = [{"id": "one", "label": "One", "bytes": 3, "children": [{"id": "one/2026-11", "label": "November 2026", "bytes": 3}]}]


class FlushTargetsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch("functions.data_collection_bp.authorization.require_admin", return_value=_principal())
        self.require_admin = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_status_explains_data_stored_with_another_schema(self):
        from services import cost_details

        handler = data_collection_bp.data_collection_status._function.get_user_function().__wrapped__
        with patch.object(cost_details.pipeline.store, "get_json", return_value={"schemaVersion": 0, "snapshots": {}}):
            responses = [await handler(_request(), MagicMock()),
                         await data_collection_bp.data_collection_flush_targets(_request(method="GET"))]
        for response in responses:
            self.assertEqual(409, response.status_code)
            self.assertIn("Flush all sources", json.loads(response.get_body())["message"])

    async def test_targets_are_listed_with_warnings_for_supporting_pipelines_only(self):
        with patch.object(data_collection_bp, "_flush_targets", return_value=_TARGETS), \
                patch.object(data_collection_bp.billing_sources, "add_flush_warnings") as warnings:
            response = await data_collection_bp.data_collection_flush_targets(_request(method="GET"))
        self.assertEqual({"targets": _TARGETS}, json.loads(response.get_body()))
        warnings.assert_called_once_with(_TARGETS)
        for pipeline, status in (("cost_details_projection", 405), ("unknown", 404)):
            response = await data_collection_bp.data_collection_flush_targets(_request(pipeline, method="GET"))
            self.assertEqual(status, response.status_code)

    async def test_targets_require_admin(self):
        from functions._authorization import AuthorizationError

        self.require_admin.side_effect = AuthorizationError(403, "forbidden", "Admin required")
        response = await data_collection_bp.data_collection_flush_targets(_request(method="GET"))
        self.assertEqual(403, response.status_code)

    async def test_selected_targets_reach_the_operation(self):
        with patch.object(data_collection_bp, "_flush_targets", return_value=_TARGETS), \
                patch.object(data_collection_bp._dispatcher, "start", new_callable=AsyncMock) as start:
            start.return_value = MagicMock(status="started", instance_id="example-instance")
            response = await _call_action(_request(body={"targets": ["one/2026-11"]}))
        self.assertEqual(202, response.status_code)
        self.assertEqual({"targets": ["one/2026-11"]}, start.call_args.kwargs["operation_input"])

    async def test_empty_body_flushes_everything(self):
        for raw in (b"", b"  ", b"{}"):
            with patch.object(data_collection_bp._dispatcher, "start", new_callable=AsyncMock) as start:
                start.return_value = MagicMock(status="started", instance_id="example-instance")
                response = await _call_action(_request(raw=raw))
            self.assertEqual(202, response.status_code)
            self.assertEqual({}, start.call_args.kwargs)

    async def test_invalid_selection_never_starts_and_never_becomes_a_full_flush(self):
        cases = [("cost_details", raw, 400) for raw in (
            b"null", b"[]", b"{", b'{"targets":null}', b'{"targets":[]}', b'{"targets":[""]}', b'{"targets":"one"}',
            b'{"targets":["one"],"extra":1}', b'{"sourceId":"one"}',
        )] + [("cost_details", b'{"targets":["one","gone"]}', 404),
              ("cost_details_projection", b'{"targets":["one"]}', 400)]
        for pipeline, raw, status in cases:
            with self.subTest(pipeline=pipeline, raw=raw), \
                    patch.object(data_collection_bp, "_flush_targets", return_value=_TARGETS), \
                    patch.object(data_collection_bp._dispatcher, "start", new_callable=AsyncMock) as start:
                response = await _call_action(_request(pipeline, raw=raw))
                self.assertEqual(status, response.status_code)
                start.assert_not_called()

    async def test_list_says_how_many_billing_sources_are_enabled(self):
        handler = data_collection_bp.data_collection_list._function.get_user_function().__wrapped__
        rows = [{"id": "cost_details"}, {"id": "zone_mapping"}]
        with patch.object(data_collection_bp._dispatcher, "list_pipelines", new_callable=AsyncMock, return_value=rows), \
                patch.object(data_collection_bp.billing_sources, "enabled_count", return_value=2):
            response = await handler(_request(method="GET"), MagicMock())
        self.assertEqual([{"id": "cost_details", "billingSourceCount": 2}, {"id": "zone_mapping"}],
                         json.loads(response.get_body())["pipelines"])


class RunOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_end_of_a_run_is_recorded_off_the_event_loop_then_starts_waiting_dependents(self):
        handler = data_collection_bp.record_run_outcome._function.get_user_function().__wrapped__
        dispatcher, threads = MagicMock(), []
        dispatcher.record_outcome.side_effect = lambda *args: threads.append(threading.current_thread())
        dispatcher.start_waiting = AsyncMock()
        with patch.object(data_collection_bp, "_dispatcher", dispatcher):
            await handler({"pipeline": "price_sheet", "instanceId": "run", "outcome": "partial", "summary": {"a": 1}}, MagicMock())
        self.assertEqual(["record_outcome", "start_waiting"], [call[0] for call in dispatcher.method_calls])
        dispatcher.record_outcome.assert_called_once_with("price_sheet", "run", "partial", {"a": 1})
        self.assertIsNot(threading.main_thread(), threads[0])


if __name__ == "__main__":
    unittest.main()
