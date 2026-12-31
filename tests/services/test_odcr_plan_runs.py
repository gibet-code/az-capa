from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pyarrow as pa
import pytest

from clients.azure_monitor import MetricsError
from core.app_scope import ConfiguredAppScope, MODE_ALL, ResolvedAppScope
from services.odcr_resource_inventory import POOL, VM, VMSS
from services.odcr_plan_runs import Owner, PlanError, PlanService, parse_resource_ids
from services.vm_meter_reader import VmMeter, VmMeters
from services.vm_price_reader import VmPrice, VmPrices, VmPriceSource
from storage.odcr_plan_store import OdcrPlanStore
from tests.services.test_odcr_history import Loader, metadata, record, snapshot
from tests.storage._fake_blob import FakeContainer

# The shared fixture's window: 2026-11-02 to 2026-12-01.
TODAY = date(2026, 12, 3)
DAYS = [date(2026, 11, 2) + timedelta(days=index) for index in range(30)]
OWNER = Owner("tenant", "user")
SCOPE = ResolvedAppScope(ConfiguredAppScope(MODE_ALL, (), ()), ("sub",))
COMPUTE = "/subscriptions/sub/resourcegroups/rg/providers/microsoft.compute/"
A, B, SET = COMPUTE + "virtualmachines/a", COMPUTE + "virtualmachines/b", COMPUTE + "virtualmachinescalesets/set"
POOL_ID = "/subscriptions/sub/resourcegroups/rg/providers/microsoft.containerservice/managedclusters/c/agentpools/system"
OLD, NEW = (f"/subscriptions/sub/resourcegroups/nodes/providers/microsoft.compute/virtualmachinescalesets/{name}"
            for name in ("old", "new"))


def selected(resource_id, kind=VM, **overrides):
    return {
        "id": resource_id, "resourceType": kind, "name": resource_id.rsplit("/", 1)[-1], "subscriptionId": "sub",
        "resourceGroup": "rg", "location": "westeurope", "size": "Standard_D4s_v5", "zones": [], "created": "2025-01-01",
        "requirements": {}, "typeDetails": {"nodeResourceGroup": "nodes", "clusterName": "c"}, **overrides,
    }


def billed(resource_id, hours=24., *, days=DAYS, name=None, size="Standard_D4s_v5", tags=None, **overrides):
    info = {"ServiceType": size, **({"VMName": name} if name else {})}
    return [record(resource_id, Date=day, Quantity=hours, CostInBillingCurrency=hours / 10, BillingCurrency="EUR",
                   AdditionalInfo=json.dumps(info), Tags=tags, **overrides) for day in days]


COLLECTED = datetime(2026, 11, 30, tzinfo=timezone.utc)


class Prices:
    """Price and meter readers over fixed data."""

    def __init__(self, *, currency="EUR", month="2026-12", sources=("source",), regions=("westeurope",), sizes=None, **models):
        self.price = VmPrice(currency, **{**dict.fromkeys(("payg", "ri1y", "ri3y", "sp1y", "sp3y")), "payg": .1, **models})
        self.month, self.known, self.regions, self.reads = month, sources, regions, 0
        self.sizes = sizes or {"standard_d4s_v5": "m1"}
        self.meters = type("Meters", (), {"read": lambda _, sizes: self._meters(sizes)})()

    def _meters(self, sizes):
        self.reads += 1
        regions = {region for _, region in sizes}
        return VmMeters(
            dict.fromkeys(regions.intersection(self.regions), COLLECTED), frozenset(regions.difference(self.regions)),
            {(size, region): VmMeter(self.sizes[size], frozenset({"ri3y", "sp3y"})) for size, region in sizes
             if region in self.regions and size in self.sizes},
        )

    def read(self, source_ids, meter_ids):
        self.reads += 1
        known = set(source_ids).intersection(self.known)
        return VmPrices({source: VmPriceSource(self.month, COLLECTED, COLLECTED) for source in known},
                        frozenset(source_ids).difference(known), {(source, meter): self.price for source in known for meter in meter_ids})


class Harness:
    def __init__(self, resources, records, *, meta=None, prices=None):
        self.container = FakeContainer()
        store = OdcrPlanStore()
        store._cached_container = self.container
        full = metadata(snapshot(start=date(2026, 11, 1)))
        self.prices = prices or Prices()
        self.service = PlanService(store, lambda: Loader(meta if meta is not None else full, records),
                                   self.prices, self.prices.meters)
        self.resources = resources
        with patch("services.odcr_plan_runs.load_selection", return_value=(resources, [])):
            self.id = self.service.create("token", OWNER, tuple(item["id"] for item in resources), SCOPE)

    def collect(self, counts=None):
        self.requests = []

        def metrics(_token, subscription, region, namespace, ids, start, end):
            self.requests.append((subscription, region, namespace, sorted(ids)))
            if isinstance(counts, Exception):
                raise counts
            return {key: {day: values for day in DAYS} for key, values in (counts or {}).items() if key in ids}

        with patch("services.odcr_plan_runs.azure_monitor.get_running_counts", side_effect=metrics), patch(
            "services.odcr_plan_runs.identity.for_backend_operation",
        ), patch("core.settings.cost_finalization_lag_days", return_value=2):
            return self.service.collect(self.id, today=TODAY)

    def lines(self, sharing="all"):
        return self.service.shopping_list(self.id, OWNER, sharing)["lines"]


def _mix(line):
    return [(mix["bucket"], mix["hours"]) for mix in line["pricingMix"]]


def day_counts(*spans):
    return [float(sum(first <= index / 12 < last for first, last in spans)) for index in range(288)]


def test_billing_and_metrics_become_a_shopping_list_and_graph():
    h = Harness([selected(A), selected(B)], [*billed(A, 12.), *billed(B, 12.), *billed(COMPUTE + "virtualmachines/x")])
    assert h.service.status(h.id, OWNER)["status"] == "running"
    seen, update = [], h.service._store.update_status
    h.service._store.update_status = lambda key, status: (seen.append(status.get("progress")), update(key, status))
    with pytest.raises(PlanError) as error:
        h.lines()
    assert (error.value.code, error.value.status) == ("plan_not_ready", 409)
    assert h.collect({A: day_counts((0, 12)), B: day_counts((12, 24))}) == "ready"
    assert h.requests == [("sub", "westeurope", "microsoft.compute/virtualmachines", [A, B])]
    assert [step["complete"] for step in seen if step] == [None, 0., 1.], "a stage that can't be measured never claims a percentage"
    assert h.service.status(h.id, OWNER)["status"] == "ready"
    result = h.service.shopping_list(h.id, OWNER, "all")
    assert result["window"] == {"start": "2026-11-02", "end": "2026-12-01", "days": 30}
    assert result["existingReservationsDeducted"] is False
    line, = result["lines"]
    assert line["recommended"] == {"quantity": 1, "low": 1, "high": 1, "source": "metrics"}
    assert line["pricing"]["historical"]["unused"] == [{"currency": "EUR", "hourly": pytest.approx(.1)}]
    assert result["priceSheets"] == [{"month": "2026-12", "collectedAt": COLLECTED.isoformat()}]
    assert _mix(line) == [("PAYG", 720.)]
    assert [item["recommended"]["quantity"] for item in h.lines("none")] == [0, 0]
    graph = h.service.running_count(h.id, OWNER, "all", line["lineId"])
    assert graph["source"] == "metrics" and set(graph["average"]) == {1.}
    with pytest.raises(PlanError, match="line"):
        h.service.running_count(h.id, OWNER, "none", line["lineId"])


def test_pool_adds_up_its_replaced_scale_sets_and_ignores_other_pools():
    def node(scale_set, name, hours, days=DAYS, pool="system"):
        return billed(scale_set, hours, days=days, name=name, tags=f'"aks-managed-poolName": "{pool}"')

    pool = selected(POOL_ID, POOL, name="system", created=None)
    h = Harness([pool], [*node(OLD, "n1", 14.), *node(NEW, "n2", 10.), *node(NEW, "n3", 24.),
                         *node(NEW, "other", 24., pool="user")])
    counts = {OLD: day_counts((0, 14)), NEW: day_counts((14, 24), (0, 24))}
    assert h.collect(counts) == "ready"
    assert h.requests == [("sub", "westeurope", "microsoft.compute/virtualmachinescalesets", [NEW, OLD])]
    assert h.lines()[0]["recommended"] == {"quantity": 2, "low": 2, "high": 2, "source": "metrics"}


@pytest.mark.parametrize("problem,reason", [
    (MetricsError(403, "denied"), "accessDenied"), (MetricsError(500, "down"), "unavailable"),
    (ValueError("bad"), "unavailable"), (None, "noData"),
])
def test_metric_problems_keep_the_billing_range_and_say_why(problem, reason):
    h = Harness([selected(A), selected(B)], [*billed(A, 12.), *billed(B, 12.)])
    assert h.collect(problem) == "ready"
    line, = h.lines()
    assert line["recommended"] == {"quantity": 1, "low": 0, "high": 1, "source": "estimate"}
    assert {item["reason"] for item in line["metricsIssues"]} == {reason}


def test_rate_uses_only_regular_hours_at_the_current_size_but_usage_counts_them_all():
    h = Harness([selected(A)], [
        *billed(A, 24., days=DAYS[:10], size="Standard_D2s_v5"), *billed(A, 24., days=DAYS[10:20], PricingModel="Spot"),
        *billed(A, 24., days=DAYS[20:]),
    ])
    h.collect()
    line, = h.lines()
    assert line["slotUsage"] == [1.] and _mix(line) == [("PAYG", 240.)]
    assert h.requests == []
    savings_plan = {"PricingModel": "SavingsPlan", "Term": "P3Y"}
    h = Harness([selected(A, created=DAYS[10].isoformat())],
                [*({**row, "CostInBillingCurrency": 240.} for row in billed(A, days=DAYS[:10], **savings_plan)),
                 *billed(A, days=DAYS[10:], **savings_plan)])
    h.collect()
    line, = h.lines()
    assert line["pricing"]["historical"]["unused"][0]["hourly"] == pytest.approx(.1), "an earlier resource with the same name sets no price"
    assert _mix(line) == [("SP 3y", 480.)]
    h = Harness([selected(A)], billed(A, size="Standard_D2s_v5"))
    h.collect()
    assert h.lines()[0]["pricing"]["historical"] == {"unavailable": "noHours"}


def test_a_plan_of_an_earlier_version_asks_to_be_created_again():
    h = Harness([selected(A)], billed(A))
    h.collect()
    line_id = h.lines()[0]["lineId"]
    with patch("services.odcr_plan_runs._EVIDENCE_VERSION", 3):
        for answer in (h.lines, lambda: h.service.running_count(h.id, OWNER, "all", line_id)):
            with pytest.raises(PlanError, match="Create it again") as error:
                answer()
            assert error.value.status == 404


def _pricing(records, **prices):
    h = Harness([selected(A)], records, prices=Prices(**prices))
    assert h.collect() == "ready"
    return h, h.lines()[0]["pricing"]


def test_every_option_is_priced_once_from_the_latest_sheet():
    h, pricing = _pricing(billed(A), month="2026-11", ri1y=.07, ri3y=.05, sp3y=.06)
    assert {model: option.get("unavailable") or option["unused"][0]["hourly"] for model, option in pricing.items()} == {
        "historical": pytest.approx(.1), "payg": .1, "ri1y": "notSold", "ri3y": .05, "sp1y": "notSold", "sp3y": .06,
    }
    assert pricing["ri3y"]["coveredChange"][0]["hourly"] == pytest.approx(-.05)
    reads = h.prices.reads
    h.lines("none")
    assert h.prices.reads == reads == 2, "changing an option reads no price again"
    assert h.service.shopping_list(h.id, OWNER, "all")["priceSheets"][0]["month"] == "2026-11"


def test_sheet_in_another_currency_uses_the_latest_rate_of_the_source():
    def rated(rate, days, resource_id=COMPUTE + "virtualmachines/other", **overrides):
        return billed(resource_id, days=days, PricingCurrency="USD", ExchangeRate=rate, **overrides)

    # The rate can come from any VM of the source, never from a reservation.
    records = [*billed(A), *rated(.8, DAYS[:5]), *rated(.9, DAYS[5:9]), *rated(.5, DAYS[9:], PricingModel="Reservation", Term="P3Y")]
    _, pricing = _pricing(records, currency="USD", ri3y=.05)
    assert pricing["payg"]["unused"] == [{"currency": "EUR", "hourly": pytest.approx(.09)}]
    assert pricing["ri3y"]["unused"] == [{"currency": "EUR", "hourly": pytest.approx(.045)}]
    _, pricing = _pricing(billed(A), currency="USD", ri3y=.05)
    assert {option["unavailable"] for option in pricing.values()} == {"noExchangeRate"}


@pytest.mark.parametrize("prices,reason", [
    ({"sources": ()}, "noPriceSheet"), ({"regions": ()}, "noPriceList"), ({"sizes": {"other": "m2"}}, "noMeter"),
    ({"payg": None}, "noPrice"),
])
def test_missing_prices_are_explained_and_never_stop_the_plan(prices, reason):
    h, pricing = _pricing(billed(A), **prices)
    assert pricing["historical"] == {"unavailable": reason}
    assert h.lines()[0]["recommended"]["quantity"] == 1


def test_unusable_hours_and_missing_instance_names_are_disclosed_not_zeroed():
    h = Harness([selected(A), selected(SET, VMSS, size="Standard_D8s_v5")],
                [*billed(A), record(A, Quantity=None), *billed(SET, 60.), *billed(SET, -5., days=[], name="x")])
    h.collect()
    vm, scale_set = h.lines()
    assert vm["warnings"] == [{"resourceId": A, "code": "billedHours", "status": "Unknown"}]
    assert scale_set["slotUsage"] == [1., 1., .5]


@pytest.mark.parametrize("meta,code", [
    (metadata(), "no_billing_data"),
    (metadata(snapshot(start=date(2026, 11, 1)), enabled=("source", "never-collected")), "incomplete_billing_data"),
])
def test_missing_billing_fails_with_an_explanation(meta, code):
    h = Harness([selected(A)], billed(A), meta=meta)
    assert h.collect() == "failed"
    status = h.service.status(h.id, OWNER)
    assert status["status"] == "failed" and status["error"]["code"] == code and status["error"]["message"]


def test_other_users_expired_and_unknown_plans_look_the_same():
    h = Harness([selected(A)], billed(A))
    h.collect()
    errors = []
    for plan_id, owner, now in (
        (h.id, Owner("tenant", "other"), None), (h.id, Owner("other", "user"), None), ("0" * 32, OWNER, None),
        ("../" + h.id, OWNER, None), (h.id, OWNER, datetime.now(timezone.utc) + timedelta(hours=24, seconds=1)),
    ):
        with patch("services.odcr_plan_runs._now", return_value=now or datetime.now(timezone.utc)):
            calls = [h.service.status, lambda *args: h.service.shopping_list(*args, "all")]
            for call in calls if now else [*calls, h.service.discard]:
                with pytest.raises(PlanError) as error:
                    call(plan_id, owner)
                errors.append((error.value.code, error.value.message, error.value.status))
    assert len(set(errors)) == 1 and errors[0][2] == 404
    assert h.lines()


def test_closing_an_expired_plan_still_deletes_it():
    h = Harness([selected(A)], billed(A))
    with patch("services.odcr_plan_runs._now", return_value=datetime.now(timezone.utc) + timedelta(hours=25)):
        assert h.service.discard(h.id, OWNER) is True, "its job never ran"
    assert h.container.data == {}


def test_only_plans_older_than_their_lifetime_are_deleted_in_bounded_steps():
    h = Harness([selected(A)], billed(A))
    h.collect()
    recent = h.id
    for index in range(3):
        old = f"{index:032x}"
        for name in ("request.json", "status.json"):
            h.container.get_blob_client(f"{old}/{name}").upload_blob(b"{}")
            h.container.modified[f"{old}/{name}"] = datetime.now(timezone.utc) - timedelta(hours=25)
    # Its evidence is recent: only the start counts.
    h.container.get_blob_client(f"{0:032x}/evidence.json.gz").upload_blob(b"x")
    h.container.get_blob_client("unrelated/file").upload_blob(b"x")
    h.container.modified["unrelated/file"] = datetime.now(timezone.utc) - timedelta(days=9)
    with patch("services.odcr_plan_runs._DELETE_LIMIT", 2):
        assert [h.service.delete_expired() for _ in range(3)] == [(2, True), (1, False), (0, False)]
    assert {name.split("/")[0] for name in h.container.data} == {recent, "unrelated"}


def test_discarding_removes_everything_and_a_running_collection_does_not_bring_it_back():
    h = Harness([selected(A), selected(B)], [*billed(A, 12.), *billed(B, 12.)])
    original = h.service._billing

    def discard_midway(*args):
        h.service.discard(h.id, OWNER)
        return original(*args)

    with patch.object(h.service, "_billing", side_effect=discard_midway):
        assert h.collect({}) == "discarded"
    assert h.container.data == {}
    assert h.collect() == "discarded" and h.container.data == {}
    h = Harness([selected(A)], billed(A))
    with patch.object(h.service, "_metrics", side_effect=lambda *_: h.service.discard(h.id, OWNER)):
        assert h.collect() == "discarded"
    assert h.container.data == {}


def test_a_crashed_job_is_reported_but_never_overrides_a_result():
    h = Harness([selected(A)], billed(A))
    h.service.mark_stopped(h.id)
    assert h.service.status(h.id, OWNER)["error"]["code"] == "collection_failed"
    h = Harness([selected(A)], billed(A))
    h.collect()
    h.service.mark_stopped(h.id)
    assert h.service.status(h.id, OWNER)["status"] == "ready"


def test_resources_that_are_gone_or_out_of_reach_are_excluded_and_the_rest_is_planned():
    elsewhere = A.replace("/sub/", "/elsewhere/")
    h = Harness([selected(A)], [*billed(A), *billed(B), *billed(elsewhere)])
    with patch("services.odcr_plan_runs.load_selection", return_value=([selected(A)], [])) as load:
        h.id = h.service.create("token", OWNER, (A, B, elsewhere), SCOPE)
    assert load.call_args.args[1] == (A, B), "a subscription outside the application scope is never read"
    assert h.collect() == "ready"
    result = h.service.shopping_list(h.id, OWNER, "all")
    assert result["excluded"] == [{"reason": "notFound", "resourceIds": sorted([B, elsewhere])}]
    assert [line["recommended"]["quantity"] for line in result["lines"]] == [1]
    assert "token" not in "".join(data.decode(errors="replace") for data in h.container.data.values())
    with patch("services.odcr_plan_runs.load_selection") as load:
        h.id = h.service.create("token", OWNER, (elsewhere,), SCOPE)
    load.assert_not_called()
    assert h.collect() == "ready"
    result = h.service.shopping_list(h.id, OWNER, "all")
    assert result["lines"] == [] and result["excluded"] == [{"reason": "notFound", "resourceIds": [elsewhere]}]


@pytest.mark.parametrize("payload", [
    None, [], {}, {"resourceIds": []}, {"resourceIds": "x"}, {"resourceIds": ["not-an-id"]}, {"resourceIds": [1]},
    {"resourceIds": [A], "sharing": "all"},
])
def test_invalid_selections_are_refused(payload):
    with pytest.raises(PlanError) as error:
        parse_resource_ids(payload)
    assert error.value.status == 400


def test_selection_ids_are_normalized_and_deduplicated():
    assert parse_resource_ids({"resourceIds": [A.upper(), A + "/", B]}) == (A, B)
