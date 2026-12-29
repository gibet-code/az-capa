"""Paged deletion of Durable jobs, against a local copy of the Durable HTTP API."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from aiohttp import web

from functions._durable import DurableClientAdapter

BEFORE = datetime(2026, 11, 29, tzinfo=timezone.utc)


def test_every_page_is_followed_and_each_job_deleted_by_id():
    pages = {None: (["a", "b"], "2"), "2": ([], "3"), "3": (["c"], None)}
    queries, purged = [], []

    async def listing(request):
        queries.append(dict(request.query))
        ids, following = pages[request.headers.get("x-ms-continuation-token")]
        headers = {"x-ms-continuation-token": following} if following else {}
        return web.json_response([{"instanceId": instance_id} for instance_id in ids], headers=headers)

    async def purge(instance_id):
        purged.append(instance_id)
        return SimpleNamespace(instances_deleted=1)

    async def scenario():
        app = web.Application()
        app.router.add_get("/instances/", listing)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        jobs = DurableClientAdapter(SimpleNamespace(
            _orchestration_bindings=SimpleNamespace(rpc_base_url=f"http://127.0.0.1:{port}/"),
            purge_instance_history=purge,
        ))
        try:
            page, deleted = None, []
            while True:
                count, page = await jobs.purge_finished(BEFORE, page)
                deleted.append(count)
                if page is None:
                    return deleted
        finally:
            await runner.cleanup()

    assert asyncio.run(scenario()) == [2, 0, 1]
    assert purged == ["a", "b", "c"]
    assert {query["runtimeStatus"] for query in queries} == {"Completed,Failed,Canceled,Terminated"}
    assert {query["createdTimeTo"] for query in queries} == {"2026-11-29T00:00:00.000000Z"}
