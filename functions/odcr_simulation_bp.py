"""User-scoped ODCR simulation routes and their single background job."""
from __future__ import annotations

import asyncio
import json
import logging

import azure.durable_functions as df
import azure.functions as func

from core import identity
from services.app_scope import resolve_app_scope
from services.feature_activation import ODCR
from services.odcr_simulation_runs import Owner, SimulationError, parse_resource_ids, service
from . import _authorization as authorization
from ._app_scope_http import app_scope_error_response
from ._durable import DurableClientAdapter

bp = df.Blueprint()


def _json(body: dict, status: int = 200, headers: dict | None = None) -> func.HttpResponse:
    return func.HttpResponse(json.dumps(body, allow_nan=False), status_code=status, mimetype="application/json",
                             headers=headers)


def _error(code: str, message: str, status: int, **details) -> func.HttpResponse:
    return _json({"error": code, "message": message, **details}, status)


async def _guarded(req: func.HttpRequest, action) -> func.HttpResponse:
    """Authorize, identify the caller and map failures the same way for every route."""
    try:
        authorization.require_user(req, feature=ODCR)
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    try:
        who = identity.for_user_action(req)
        token = await asyncio.to_thread(who.get_token)
        user = identity.user_audit_metadata(who, token)
    except identity.UserNotAuthenticated:
        return _error("not_authenticated", "Sign in to simulate capacity reservations.", 401)
    except ValueError as exc:
        return _error("invalid_identity", str(exc), 401)
    try:
        return await action(Owner(user.tenant_id, user.object_id), token)
    except SimulationError as exc:
        return _error(exc.code, exc.message, exc.status, **exc.details)
    except Exception as exc:  # noqa: BLE001 - surfaced as a stable API error
        mapped = app_scope_error_response(exc)
        if mapped is not None:
            return mapped
        logging.exception("ODCR simulation request failed")
        return _error("simulation_failed", str(exc), 502)


@bp.route(route="api/odcr/simulations", methods=["POST"])
@bp.durable_client_input(client_name="client")
async def odcr_simulation_start(req: func.HttpRequest, client: df.DurableOrchestrationClient) -> func.HttpResponse:
    async def action(owner, token):
        try:
            payload = req.get_json()
        except ValueError:
            payload = None
        resource_ids = parse_resource_ids(payload)
        scope = await asyncio.to_thread(lambda: resolve_app_scope(identity.for_backend_operation()))
        simulation_id = await asyncio.to_thread(service.create, token, owner, resource_ids, scope)
        try:
            await client.start_new("odcr_simulation_orchestrator", instance_id=simulation_id)
        except Exception:
            await asyncio.to_thread(service.discard, simulation_id)
            raise
        return _json({"simulationId": simulation_id, "status": "running"}, 202, {
            "Location": f"/api/odcr/simulations/{simulation_id}", "Retry-After": "1",
        })

    return await _guarded(req, action)


@bp.route(route="api/odcr/simulations/{simulationId}", methods=["GET", "DELETE"])
@bp.durable_client_input(client_name="client")
async def odcr_simulation(req: func.HttpRequest, client: df.DurableOrchestrationClient) -> func.HttpResponse:
    simulation_id = req.route_params["simulationId"]

    async def action(owner, _token):
        status = await asyncio.to_thread(service.status, simulation_id, owner)
        if req.method == "DELETE":
            await asyncio.to_thread(service.discard, simulation_id, owner)
            if status["status"] == "running":
                try:
                    await client.terminate(simulation_id, "Discarded by the user")
                except Exception:  # noqa: BLE001 - the job also stops when its data is gone
                    logging.warning("Could not terminate simulation %s", simulation_id, exc_info=True)
            return func.HttpResponse(status_code=204)
        if status["status"] == "running":
            # The job reports its own result; only a crash leaves it running for good.
            job = await DurableClientAdapter(client).get_status(simulation_id)
            if job is not None and job.is_terminal:
                await asyncio.to_thread(service.mark_stopped, simulation_id)
                status = await asyncio.to_thread(service.status, simulation_id, owner)
        return _json(status, headers={"Cache-Control": "no-store"})

    return await _guarded(req, action)


@bp.route(route="api/odcr/simulations/{simulationId}/shopping-list", methods=["GET"])
async def odcr_simulation_shopping_list(req: func.HttpRequest) -> func.HttpResponse:
    async def action(owner, _token):
        return _json(await asyncio.to_thread(
            service.shopping_list, req.route_params["simulationId"], owner, req.params.get("sharing", "all"),
        ))

    return await _guarded(req, action)


@bp.route(route="api/odcr/simulations/{simulationId}/running-count", methods=["GET"])
async def odcr_simulation_running_count(req: func.HttpRequest) -> func.HttpResponse:
    async def action(owner, _token):
        return _json(await asyncio.to_thread(
            service.running_count, req.route_params["simulationId"], owner, req.params.get("sharing", "all"),
            req.params.get("lineId", ""),
        ))

    return await _guarded(req, action)


@bp.orchestration_trigger(context_name="context")
def odcr_simulation_orchestrator(context: df.DurableOrchestrationContext):
    # One activity: every extra step can wait for a queue poll on an idle app.
    return (yield context.call_activity("odcr_simulation_collect", context.instance_id))


@bp.activity_trigger(input_name="simulationId")
def odcr_simulation_collect(simulationId: str) -> str:
    return service.collect(simulationId)
