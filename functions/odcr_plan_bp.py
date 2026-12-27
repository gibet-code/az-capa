"""User-scoped, read-only ODCR historical planning HTTP adapter."""
from __future__ import annotations

import json
import logging
import time

import azure.durable_functions as df
import azure.functions as func

from core import identity
from services import request_dimensions
from services.app_scope import resolve_app_scope
from services.feature_activation import ODCR
from services.odcr_plan import build_plan_report
from . import _authorization as authorization
from ._app_scope_http import app_scope_error_response
from .odcr_coverage_bp import _vm_request_filters

bp = df.Blueprint()


def _response(body, status=200, headers=None):
    return func.HttpResponse(
        json.dumps(body, allow_nan=False), status_code=status, mimetype="application/json",
        headers=headers,
    )


@bp.route(route="api/odcr/plan", methods=["POST"])
def odcr_plan(req: func.HttpRequest) -> func.HttpResponse:
    try:
        authorization.require_user(req, feature=ODCR)
    except authorization.AuthorizationError as exc:
        return authorization.error_response(exc)
    started = time.perf_counter()
    try:
        who = identity.for_user_action(req)
    except identity.UserNotAuthenticated:
        return _response({"error": "not_authenticated", "message": "Sign in to list resources."}, 401)
    try:
        filters = _vm_request_filters(req)
        if any(not value.strip() for value in filters["subscriptionId"] or []):
            raise ValueError("subscriptionIds must contain non-empty strings.")
    except ValueError as exc:
        return _response({"error": "invalid_filter", "message": str(exc)}, 400)
    try:
        app_scope = resolve_app_scope(identity.for_backend_operation())
        dimensions = request_dimensions.open_current_view({"subscriptions", "locations", "business_context"})
        subscriptions = dimensions.filter_subscriptions(
            app_scope.subscription_ids, filters["subscriptionId"], filters["contextFilters"],
        )
        locations = dimensions.filter_locations(app_scope.configured.locations, filters["location"])
        if filters["location"] is not None and not locations:
            subscriptions = ()
    except Exception as exc:  # noqa: BLE001 - fail closed at the adapter boundary
        mapped = app_scope_error_response(exc)
        if mapped is not None:
            return mapped
        logging.exception("Plan scope resolution failed")
        return _response({"error": "scope_resolution_failed", "message": str(exc)}, 502)
    try:
        scope_seconds = time.perf_counter() - started
        report, timings = build_plan_report(
            who.get_token(), subscriptions, locations=locations, dimensions=dimensions,
        )
        serialization_started = time.perf_counter()
        body = json.dumps(report, allow_nan=False)
        timings.update({
            "scope": scope_seconds, "json_serialization": time.perf_counter() - serialization_started,
            "total": time.perf_counter() - started,
        })
    except Exception as exc:  # noqa: BLE001 - report/reader failures are explicit errors
        logging.exception("ODCR Plan report failed (identity source=%s)", who.source)
        return _response({"error": "query_failed", "message": str(exc)}, 502)
    logging.info(
        "ODCR Plan performance: resources=%d output_bytes=%d timings_ms=%s",
        report["count"], len(body.encode("utf-8")),
        {name: round(seconds * 1000, 1) for name, seconds in timings.items()},
    )
    return func.HttpResponse(body, mimetype="application/json", headers={
        "Server-Timing": ", ".join(f"{name};dur={seconds * 1000:.1f}" for name, seconds in timings.items()),
    })
