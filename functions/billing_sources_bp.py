"""Admin routes for the billing sources that collectors read."""
from __future__ import annotations

import json

import azure.functions as func

from services.billing_sources import BillingSourceError, service

from . import _authorization as authorization

bp = func.Blueprint()


def _json(body: dict, status_code: int = 200) -> func.HttpResponse:
    return func.HttpResponse(json.dumps(body, default=str), status_code=status_code, mimetype="application/json")


@bp.route(route="api/billing-sources", methods=["GET"])
async def billing_sources_list(req: func.HttpRequest) -> func.HttpResponse:
    try:
        authorization.require_admin(req)
        return _json(service.list())
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    except BillingSourceError as exc:
        return _json({"error": exc.code, "message": exc.message}, exc.status)


@bp.route(route="api/billing-sources/{sourceId}", methods=["PATCH"])
async def billing_sources_update(req: func.HttpRequest) -> func.HttpResponse:
    try:
        principal = authorization.require_admin(req)
        try:
            body = req.get_json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or set(body) != {"enabled", "expectedRevision"}:
            raise BillingSourceError("invalid_body", "enabled and expectedRevision are required.", 400)
        return _json(service.update(
            req.route_params["sourceId"], body["enabled"], body["expectedRevision"],
            {"objectId": principal.object_id, "name": principal.name, "tenantId": principal.tenant_id},
        ))
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    except BillingSourceError as exc:
        return _json({"error": exc.code, "message": exc.message}, exc.status)
