"""Data-collection scheduler facade: one dispatch timer + one route family.

Replaces every per-pipeline timer and the per-pipeline ``refresh``/``flush``/
``status`` routes. Admin gating and registry validation happen here once; all
starts flow through the single ``DataCollectionDispatcher.start`` service method.
"""
from __future__ import annotations

import asyncio
import json
import logging

import azure.durable_functions as df
import azure.functions as func

from services.billing_sources import BillingSourceError, service as billing_sources
from services.cost_details import StoredSchemaError
from services.data_collection import registry
from services.data_collection.dispatcher import ConfigUpdateError, DataCollectionDispatcher
from services.feature_activation import FeatureStateUnavailableError

from . import _authorization as authorization
from ._durable import DurableClientAdapter

bp = df.Blueprint()

_dispatcher = DataCollectionDispatcher()

# ConfigUpdateError.code → HTTP status for the config edit route.
_CONFIG_ERROR_STATUS = {
    "unknown_pipeline": 404,
    "cannot_disable": 409,
    "stale_revision": 409,
    "invalid_frequency": 400,
    "invalid_anchor": 400,
}


def get_dispatcher() -> DataCollectionDispatcher:
    return _dispatcher


def _json(body: dict, status_code: int = 200) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps(body, default=str), status_code=status_code, mimetype="application/json"
    )


def _not_found(pipeline_id: str) -> func.HttpResponse:
    return _json({"error": "unknown_pipeline", "message": f"Unknown pipeline {pipeline_id!r}."}, 404)


def _status_body(pipeline_id: str) -> dict:
    """Return the pipeline's own freshness ``status()`` body (lazy-imported)."""
    if registry.get(pipeline_id).kind == registry.MAINTENANCE:
        return {}
    if pipeline_id == "cost_details_projection":
        from services import cost_details_projection

        return cost_details_projection.pipeline.status({})
    if pipeline_id == "cost_details":
        from services import cost_details

        return cost_details.pipeline.status({})
    if pipeline_id == "price_sheet":
        from services import price_sheet

        return price_sheet.pipeline.status({})
    if pipeline_id == "price_sheet_projection":
        from services import price_sheet_projection

        return price_sheet_projection.pipeline.status({})
    if pipeline_id == "vm_meters":
        from services import vm_meters

        return vm_meters.pipeline.status({})
    if pipeline_id == "cr_usage":
        from services import cr_usage

        return cr_usage.pipeline.status({})
    if pipeline_id == "activity_log":
        from services import activity_log

        return activity_log.pipeline.status({})
    if pipeline_id == "compute_skus":
        from services import compute_skus

        return compute_skus.pipeline.status({})
    if pipeline_id == "zone_mapping":
        from services import zone_mapping

        return zone_mapping.pipeline.status({})
    if pipeline_id == "subscription_reference":
        from services.reference_data import subscription_pipeline

        return subscription_pipeline.status()
    if pipeline_id == "location_reference":
        from services.reference_data import location_pipeline

        return location_pipeline.status()
    if pipeline_id == "subscription_context":
        from services.subscription_context import service as context_service

        return context_service.status()
    raise KeyError(pipeline_id)


def _flush_targets(pipeline_id: str) -> list[dict]:
    if pipeline_id == "cost_details":
        from services import cost_details

        return cost_details.pipeline.flush_targets()
    if pipeline_id == "price_sheet":
        from services import price_sheet

        return price_sheet.pipeline.flush_targets()
    raise KeyError(pipeline_id)


def _invalid_flush(pipeline_id: str, body: object) -> func.HttpResponse | None:
    """Reject a selection the pipeline can't flush, before anything starts."""
    targets = body.get("targets") if isinstance(body, dict) and set(body) == {"targets"} else None
    if not isinstance(targets, list) or not targets or not all(
        isinstance(target, str) and target.strip() for target in targets
    ):
        return _json({"error": "invalid_body", "message": "Only a nonempty list of targets is accepted."}, 400)
    if not registry.get(pipeline_id).supports_flush_targets:
        return _json({"error": "invalid_body", "message": "This pipeline can only be flushed entirely."}, 400)
    known = {node["id"] for target in _flush_targets(pipeline_id) for node in (target, *target.get("children", ()))}
    if not known.issuperset(targets):
        return _json({"error": "unknown_target", "message": "Some of this data no longer exists. Reload and try again."}, 404)
    return None


# ── Dispatch timer (the single scheduler for every pipeline) ──────────────────
@bp.timer_trigger(
    schedule="%DATA_COLLECTION_DISPATCH_SCHEDULE%", arg_name="timer", run_on_startup=True
)
@bp.durable_client_input(client_name="client")
async def data_collection_dispatch(
    timer: func.TimerRequest, client: df.DurableOrchestrationClient
) -> None:
    await get_dispatcher().tick(DurableClientAdapter(client))


# ── Facade routes ─────────────────────────────────────────────────────────────
@bp.route(route="api/data-collection", methods=["GET"])
@bp.durable_client_input(client_name="client")
async def data_collection_list(
    req: func.HttpRequest, client: df.DurableOrchestrationClient
) -> func.HttpResponse:
    try:
        authorization.require_admin(req)
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    try:
        pipelines = await get_dispatcher().list_pipelines(DurableClientAdapter(client))
    except FeatureStateUnavailableError as exc:
        return _json({"error": "feature_state_unavailable", "message": str(exc)}, 503)
    for row in pipelines:
        if registry.get(row["id"]).uses_billing_sources:
            row["billingSourceCount"] = billing_sources.enabled_count()
    return _json({"pipelines": pipelines})


@bp.route(route="api/data-collection/{pipeline}/status", methods=["GET"])
@bp.durable_client_input(client_name="client")
async def data_collection_status(
    req: func.HttpRequest, client: df.DurableOrchestrationClient
) -> func.HttpResponse:
    try:
        authorization.require_admin(req)
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    pipeline_id = req.route_params.get("pipeline")
    if registry.try_get(pipeline_id) is None:
        return _not_found(pipeline_id)

    try:
        detail = _status_body(pipeline_id)
        envelope = await get_dispatcher().pipeline_status(
            DurableClientAdapter(client), pipeline_id, detail
        )
    except StoredSchemaError as exc:
        return _json({"error": "incompatible_data", "message": str(exc)}, 409)
    except FeatureStateUnavailableError as exc:
        return _json({"error": "feature_state_unavailable", "message": str(exc)}, 503)
    # Spread the pipeline body at top level too, so the details drawer's status
    # panel (which reads flat freshness fields) works alongside the §2.2 envelope.
    return _json({**detail, **envelope})


@bp.route(route="api/data-collection/{pipeline}/run-history", methods=["GET"])
@bp.durable_client_input(client_name="client")
async def data_collection_run_history(
    req: func.HttpRequest, client: df.DurableOrchestrationClient
) -> func.HttpResponse:
    try:
        authorization.require_admin(req)
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    pipeline_id = req.route_params.get("pipeline")
    if registry.try_get(pipeline_id) is None:
        return _not_found(pipeline_id)
    try:
        limit = int(req.params.get("limit", 50))
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 200))
    after = req.params.get("after") or None
    result = await get_dispatcher().run_history(
        DurableClientAdapter(client), pipeline_id, limit=limit, after=after
    )
    return _json(result)


@bp.route(route="api/data-collection/{pipeline}/{action}", methods=["POST"])
@bp.durable_client_input(client_name="client")
async def data_collection_action(
    req: func.HttpRequest, client: df.DurableOrchestrationClient
) -> func.HttpResponse:
    try:
        authorization.require_admin(req)
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    pipeline_id = req.route_params.get("pipeline")
    action = req.route_params.get("action")
    descriptor = registry.try_get(pipeline_id)
    if descriptor is None:
        return _not_found(pipeline_id)
    if action not in ("refresh", "flush"):
        return _json({"error": "unknown_action", "message": f"Unknown action {action!r}."}, 404)
    if action == "flush" and not descriptor.supports_flush:
        return _json(
            {"error": "flush_unsupported", "message": f"{descriptor.label} does not support flush."},
            405,
        )

    operation_input = None
    if action == "flush":
        try:
            body = req.get_json() if req.get_body().strip() else {}
        except ValueError:
            return _json({"error": "invalid_body", "message": "A JSON object is required."}, 400)
        if body != {}:
            try:
                invalid = _invalid_flush(pipeline_id, body)
            except StoredSchemaError as exc:
                return _json({"error": "incompatible_data", "message": str(exc)}, 409)
            if invalid is not None:
                return invalid
            operation_input = body

    try:
        if operation_input:
            result = await get_dispatcher().start(
                DurableClientAdapter(client), pipeline_id, action, "manual", operation_input=operation_input
            )
        else:
            result = await get_dispatcher().start(
                DurableClientAdapter(client), pipeline_id, action, "manual"
            )
    except FeatureStateUnavailableError as exc:
        return _json({"error": "feature_state_unavailable", "message": str(exc)}, 503)
    if result.status == "not_required":
        return _json(
            {
                "error": "collector_not_required",
                "message": f"{descriptor.label} is not required by any enabled feature.",
            },
            409,
        )
    if result.status == "busy":
        return _json(
            {
                "error": "operation_in_progress",
                "message": f"A {descriptor.label} operation is already in progress.",
            },
            409,
        )
    logging.info("Started %s %s orchestration %s", descriptor.label, action, result.instance_id)
    return _json({"status": "started", "instanceId": result.instance_id}, 202)


@bp.route(route="api/data-collection/{pipeline}/flush-targets", methods=["GET"])
async def data_collection_flush_targets(req: func.HttpRequest) -> func.HttpResponse:
    try:
        authorization.require_admin(req)
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    pipeline_id = req.route_params.get("pipeline")
    descriptor = registry.try_get(pipeline_id)
    if descriptor is None:
        return _not_found(pipeline_id)
    if not descriptor.supports_flush_targets:
        return _json({"error": "flush_targets_unsupported",
                      "message": f"{descriptor.label} can only be flushed entirely."}, 405)
    try:
        targets = _flush_targets(pipeline_id)
        if descriptor.uses_billing_sources:
            billing_sources.add_flush_warnings(targets)
    except StoredSchemaError as exc:
        return _json({"error": "incompatible_data", "message": str(exc)}, 409)
    except BillingSourceError as exc:
        return _json({"error": exc.code, "message": exc.message}, exc.status)
    return _json({"targets": targets})


@bp.route(route="api/data-collection/{pipeline}/config", methods=["PATCH"])
async def data_collection_config(req: func.HttpRequest) -> func.HttpResponse:
    try:
        principal = authorization.require_admin(req)
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    pipeline_id = req.route_params.get("pipeline")
    if registry.try_get(pipeline_id) is None:
        return _not_found(pipeline_id)
    try:
        body = req.get_json()
    except ValueError:
        return _json({"error": "invalid_body", "message": "A JSON body is required."}, 400)
    try:
        enabled = bool(body["enabled"])
        frequency_seconds = int(body["frequencySeconds"])
        anchor_seconds = int(body["anchorSeconds"])
    except (KeyError, TypeError, ValueError):
        return _json(
            {
                "error": "invalid_body",
                "message": "enabled, frequencySeconds and anchorSeconds are required.",
            },
            400,
        )
    expected_revision = body.get("expectedRevision")
    updated_by = {
        "objectId": principal.object_id,
        "name": principal.name,
        "tenantId": principal.tenant_id,
    }
    try:
        row = get_dispatcher().update_config(
            pipeline_id,
            enabled=enabled,
            frequency_seconds=frequency_seconds,
            anchor_seconds=anchor_seconds,
            expected_revision=expected_revision,
            updated_by=updated_by,
        )
    except ConfigUpdateError as exc:
        return _json({"error": exc.code, "message": exc.message}, _CONFIG_ERROR_STATUS.get(exc.code, 400))
    return _json(row)


@bp.route(route="api/data-collection/reset-defaults", methods=["POST"])
async def data_collection_reset_defaults(req: func.HttpRequest) -> func.HttpResponse:
    try:
        principal = authorization.require_admin(req)
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    cleared = get_dispatcher().reset_config()
    logging.info(
        "Reset data-collection schedule to defaults (%d override rows cleared) by %s",
        cleared,
        principal.object_id,
    )
    return _json({"status": "reset", "cleared": cleared})


# ── Shared completion activity (called by every orchestrator) ─────────────────
@bp.activity_trigger(input_name="payload")
@bp.durable_client_input(client_name="client")
async def record_run_outcome(payload: dict, client: df.DurableOrchestrationClient) -> dict:
    # A separate activity for the dependents would break the runs in progress during an update.
    # The client binding needs an async function, whose storage calls would block the whole worker.
    await asyncio.to_thread(
        get_dispatcher().record_outcome,
        payload["pipeline"],
        payload["instanceId"],
        payload.get("outcome") or "completed",
        payload.get("summary"),
    )
    await get_dispatcher().start_waiting(DurableClientAdapter(client))
    return {"recorded": True}
