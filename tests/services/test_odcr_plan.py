from datetime import date, timedelta

import pytest

from services.odcr_plan import (
    PlanResource, build_running_count, build_shopping_list, observed_days, resources_needing_metrics,
)
from services.odcr_plan_pricing import Billed, SizePrices

START = date(2026, 11, 2)  # A Monday.
DAYS = [START + timedelta(days=index) for index in range(30)]
WINDOW = (DAYS[0], DAYS[-1])
BEFORE = date(2025, 1, 1)


def resource(name, hours=24., *, days=DAYS, **overrides):
    """Hours are one value, or a list with one value per instance, for each day."""
    per_day = hours if callable(hours) else lambda _: hours
    billed = {}
    for day in days:
        value = per_day(day)
        values = value if isinstance(value, list) else [value]
        billed[day] = values
    return PlanResource(**{
        "id": name, "subscription_id": "sub", "location": "westeurope", "size": "Standard_D4s_v5",
        "is_vm": True, "created": BEFORE, "instance_hours": billed, **overrides,
    })


def pool(name, hours, **overrides):
    return resource(name, hours, is_vm=False, **overrides)


def on(*spans, days=DAYS):
    """Hourly running counts from (first hour, last hour, count) spans."""
    counts = [sum(count for first, last, count in spans if first <= hour < last) for hour in range(24)]
    return {day: counts for day in days}


def plan(*resources, complete=DAYS, prices=(), **options):
    return build_shopping_list(resources, WINDOW, complete, dict(prices), **options)


def only_line(*resources, **options):
    lines = plan(*resources, **options)["lines"]
    assert len(lines) == 1
    return lines[0]


@pytest.mark.parametrize("hours,usage,quantity", [
    (24., 1., 1),
    (lambda day: 22. if day in DAYS[:5] else 24., .9861, 1),
    (lambda day: 0. if day in DAYS[5:7] else 24., .9333, 1),
    (lambda day: 0. if day.weekday() >= 5 else 24., .7333, 0),
    (21.6, .9, 1),
    (10., .4167, 0),
])
def test_a_vm_is_24_7_from_90_percent_of_observed_time(hours, usage, quantity):
    line = only_line(resource("vm", hours))
    assert line["recommended"] == {"quantity": quantity, "low": quantity, "high": quantity, "source": "billing"}
    assert line["slotUsage"] == [usage] and not line["usageEstimated"]


@pytest.mark.parametrize("first,second,usage,quantity", [
    ((0, 10), (0, 10), [.4167, .4167], 0),
    ((0, 10), (10, 20), [.8333], 0),
    ((0, 12), (12, 24), [1.], 1),
])
def test_part_time_vms_share_a_slot_only_when_they_run_at_different_times(first, second, usage, quantity):
    length = float(first[1] - first[0])
    vms = [resource(name, length, running=on((*span, 1))) for name, span in (("a", first), ("b", second))]
    line = only_line(*vms)
    assert line["slotUsage"] == usage
    assert line["recommended"] == {"quantity": quantity, "low": quantity, "high": quantity, "source": "metrics"}
    # A VM running all the time keeps its own slot.
    line = only_line(resource("always"), *vms)
    assert line["recommended"]["quantity"] == quantity + 1
    assert line["contributions"] == [
        {"kind": "resource", "resourceId": "always", "slots": 1},
        {"kind": "shared", "resourceIds": ["a", "b"], "slots": quantity},
    ]
    # Without sharing, part-time VMs always start at zero.
    assert [item["recommended"]["quantity"] for item in plan(*vms, sharing="none")["lines"]] == [0, 0]


def test_unknown_timing_gives_a_range_that_starts_at_the_top_with_matching_usage():
    line = only_line(resource("a", 12.), resource("b", 12.))
    assert line["recommended"] == {"quantity": 1, "low": 0, "high": 1, "source": "estimate"}
    assert line["slotUsage"] == [1.] and line["usageEstimated"]
    # Overlapping as much as possible can also be the higher end.
    line = only_line(pool("p", [21.6, 21.6]))
    assert line["recommended"] == {"quantity": 2, "low": 1, "high": 2, "source": "estimate"}
    assert line["slotUsage"] == [.9, .9]


def test_metrics_combine_with_resources_known_only_from_billing():
    known = resource("a", 12., running=on((0, 12, 1)))
    line = only_line(known, resource("b", 12.))
    assert (line["recommended"]["low"], line["recommended"]["high"]) == (0, 1)
    assert only_line(known, resource("b", 6.))["slotUsage"] == [.75]


def test_replaced_pool_instances_keep_one_slot_busy():
    swapped = pool("p", [24., 14., 10.], running=on((0, 24, 1), (0, 14, 1), (14, 24, 1)))
    assert only_line(swapped)["recommended"] == {"quantity": 2, "low": 2, "high": 2, "source": "metrics"}
    overlapping = pool("p", [24., 14., 10.], running=on((0, 24, 1), (0, 14, 1), (0, 10, 1)))
    line = only_line(overlapping)
    assert line["recommended"]["quantity"] == 1 and line["slotUsage"] == [1., .5833, .4167]


def test_metrics_are_ignored_when_they_do_not_match_billed_hours():
    hours = [12., 12.]
    assert only_line(pool("p", hours, running=on((0, 12, 1), (12, 23, 1))))["recommended"]["source"] == "metrics"
    line = only_line(pool("p", hours, running=on((0, 12, 1), (12, 22, 1))))
    assert line["recommended"]["source"] == "estimate"
    assert line["metricsIssues"] == [{"resourceId": "p", "reason": "billingMismatch"}]
    line = only_line(pool("p", hours, metrics_issue="accessDenied"))
    assert line["metricsIssues"] == [{"resourceId": "p", "reason": "accessDenied"}]
    # The reason is irrelevant when billing alone is conclusive.
    assert only_line(resource("vm", metrics_issue="accessDenied"))["metricsIssues"] == []


def test_a_vm_reporting_twice_is_still_one_instance():
    line = only_line(resource("vm", 12., running=on((0, 12, 2))))
    assert line["slotUsage"] == [.5]


def test_observation_starts_after_creation_and_skips_incompletely_billed_days():
    vm = resource("vm", days=DAYS[10:], created=DAYS[10])
    assert observed_days(vm, WINDOW, DAYS) == DAYS[11:]
    assert only_line(vm)["slotUsage"] == [1.]
    # Created long ago but started mid-window: the stopped days count as unused.
    assert only_line(resource("vm", days=DAYS[10:]))["slotUsage"] == [.6667]
    # Without a creation date, usage on the first day means it already existed.
    assert observed_days(resource("p", created=None), WINDOW, DAYS) == DAYS
    assert observed_days(resource("p", days=DAYS[3:], created=None), WINDOW, DAYS) == DAYS[4:]
    # Usage of an earlier resource with the same name is not this one's.
    assert only_line(resource("vm", lambda day: 24. if day <= DAYS[10] else 0., created=DAYS[10]))["slotUsage"] == []
    # A gap in billing is neither used nor unused.
    gap = resource("vm", days=DAYS[:10] + DAYS[15:])
    assert only_line(gap, complete=DAYS[:10] + DAYS[15:])["slotUsage"] == [1.]


def test_a_new_24_7_vm_is_not_diluted_by_older_resources_on_its_line():
    line = only_line(resource("old"), resource("new", days=DAYS[14:], created=DAYS[14]), resource("part", 12.))
    assert line["recommended"]["quantity"] == 2 and line["slotUsage"] == [1., 1., .5]


def test_too_little_history_is_reported_and_never_counted_as_zero_demand():
    result = plan(resource("new", days=DAYS[17:], created=DAYS[17]), pool("never", 0., created=None))
    assert result["tooLittleHistory"] == [
        {"resourceId": "never", "observedDays": 0}, {"resourceId": "new", "observedDays": 12},
    ]
    line, = result["lines"]
    assert line["tooLittleHistory"] == ["never", "new"] and line["contributions"] == []
    assert line["recommended"]["quantity"] == 0 and line["pricing"]
    assert plan(resource("ok", created=DAYS[15]))["tooLittleHistory"] == []


def test_exclusions_and_prerequisite_warnings():
    result = plan(
        resource("host", requirements={"dedicatedHost": "Failed", "regularPriority": "Failed"}),
        resource("size", requirements={"vmSkuSupport": "Failed"}),
        resource("spot", requirements={"regularPriority": "Failed"}), resource("nosize", size=None),
        resource("kept", requirements={"vmSkuSupport": "Unknown", "availabilitySet": "Failed",
                                       "ultraDisk": "Passed", "vmssPlacementModel": "Not applicable"}),
    )
    assert result["excluded"] == [
        {"reason": "dedicatedHost", "resourceIds": ["host"]},
        {"reason": "sizeNotSupported", "resourceIds": ["size"]},
        {"reason": "sizeUnknown", "resourceIds": ["nosize"]},
        {"reason": "spot", "resourceIds": ["spot"]},
    ]
    line, = result["lines"]
    assert line["recommended"]["quantity"] == 1
    assert line["warnings"] == [
        {"resourceId": "kept", "code": "availabilitySet", "status": "Failed"},
        {"resourceId": "kept", "code": "vmSkuSupport", "status": "Unknown"},
    ]


def quantities(result):
    return {line["physicalZone"]: line["recommended"]["quantity"] for line in result["lines"]}


def test_zone_split_adds_up_and_extra_instances_go_to_the_least_served_zone():
    zones = ("az1", "az2", "az3")
    result = plan(pool("p", [24.] * 7 + [6.], zones=zones))
    assert quantities(result) == {"az1": 3, "az2": 2, "az3": 2}
    assert all(line["zoneSplitEstimated"] for line in result["lines"])
    assert [line["slotUsage"] for line in result["lines"]] == [[1.] * 3, [1., 1., .25], [1., 1.]]
    pools = [pool(name, [24.] * 4, zones=zones) for name in ("p1", "p2")]
    assert quantities(plan(*pools)) == {"az1": 3, "az2": 3, "az3": 2}
    assert plan(*pools) == plan(*reversed(pools))
    # A regional VM cannot use a zonal reservation.
    assert quantities(plan(resource("regional"), resource("zonal", zones=("az2",)))) == {None: 1, "az2": 1}


def test_metric_based_zone_split_keeps_total_usage():
    running = on((0, 24, 4), (6, 18, 3))
    result = plan(pool("p", [24.] * 4 + [12.] * 3, zones=("az1", "az2"), running=running))
    assert quantities(result) == {"az1": 2, "az2": 2}
    assert sum(sum(line["slotUsage"]) for line in result["lines"]) == pytest.approx(5.5)


def test_sharing_option_controls_lines_and_pooling():
    vms = [resource("a", 12., running=on((0, 12, 1))),
           resource("b", 12., running=on((12, 24, 1)), subscription_id="other")]
    shared, = plan(*vms)["lines"]
    assert shared["recommended"]["quantity"] == 1 and shared["subscriptionId"] is None
    separate = plan(*vms, sharing="subscription")["lines"]
    assert [(line["subscriptionId"], line["recommended"]["quantity"]) for line in separate] == [("other", 0), ("sub", 0)]
    assert [line["resourceId"] for line in plan(*vms, sharing="none")["lines"]] == ["b", "a"]
    assert len({line["lineId"] for line in [shared, *separate]}) == 3
    assert len(plan(resource("a"), resource("b", size="standard_d4S_v5"), resource("c", size="other"))["lines"]) == 2
    with pytest.raises(ValueError, match="sharing"):
        plan(sharing="some")


def billed(bucket, cost, hours, currency="EUR", source="source"):
    return Billed(source, currency, bucket, cost, hours)


def test_line_price_and_mix_use_the_hours_of_its_resources_and_zones():
    zones = ("az1", "az2")
    lines = plan(resource("vm", billed=[billed("RI 1y", 1., 10.)], zones=("az1",)),
                 pool("p", [24., 24.], billed=[billed("SP 3y", 1.6, 4.), billed("RI 1y", 1.2, 6.)], zones=zones))["lines"]
    assert [line["pricingMix"] for line in lines] == [
        [{"bucket": "RI 1y", "hours": 13.}, {"bucket": "SP 3y", "hours": 2.}],
        [{"bucket": "RI 1y", "hours": 3.}, {"bucket": "SP 3y", "hours": 2.}],
    ]
    assert [line["pricing"]["historical"]["unused"][0]["hourly"] for line in lines] == [pytest.approx(2.4 / 15), pytest.approx(.28)]
    assert only_line(resource("a"))["pricing"]["historical"] == {"unavailable": "noHours"}


def test_prices_are_those_of_the_region_and_size_of_the_line():
    prices = {("westeurope", "standard_d4s_v5"): SizePrices(sources={("source", "EUR"): {"payg": .2}})}
    vms = [resource("a", billed=[billed("PAYG", 9., 10.)]), resource("b", size="other", billed=[billed("PAYG", 9., 10.)])]
    lines = plan(*vms, prices=prices)["lines"]
    assert [line["pricing"]["historical"].get("unavailable") for line in lines] == ["noMeter", None]
    assert lines[1]["pricing"]["payg"]["unused"] == [{"currency": "EUR", "hourly": .2}]


def test_running_count_follows_metrics_and_billing_per_line():
    def graph(*resources, complete=DAYS, index=0, **options):
        line = plan(*resources, complete=complete, **options)["lines"][index]
        return build_running_count(resources, WINDOW, complete, line_id=line["lineId"], **options)

    vms = [resource("always"), resource("a", 6., running=on((0, 6, 1)))]
    result = graph(*vms)
    assert (result["source"], result["intervalMinutes"], len(result["average"])) == ("metrics", 60, 720)
    assert result["average"][:8] == [2.] * 6 + [1.] * 2 and result["peak"][:8] == result["average"][:8]
    assert graph(*vms, resource("b", 12.))["source"] == "mixed"
    result = graph(resource("a", 6.), complete=DAYS[1:])
    assert (result["source"], result["intervalMinutes"], result["peak"]) == ("billing", 1440, None)
    assert result["average"] == [None] + [.25] * 29
    split = pool("p", [24., 24., 24., 12.], zones=("az1", "az2"), running=on((0, 24, 3), (0, 12, 1)))
    assert [graph(split, index=index)["average"][0] for index in (0, 1)] == [2., 2.]
    assert [graph(split, index=index)["average"][23] for index in (0, 1)] == [2., 1.]
    # Short peaks stay visible although points are hourly averages.
    burst = {day: [1.] * 11 + [4.] + [1.] * 276 for day in DAYS}
    result = graph(pool("p", [24.] + [.0833] * 3, running=burst))
    assert (result["average"][0], result["peak"][0]) == (1.25, 4.)
    assert build_running_count(vms, WINDOW, DAYS, line_id="other") is None


def test_metrics_are_requested_only_where_timing_can_matter():
    def needed(*resources):
        return resources_needing_metrics(resources, WINDOW, DAYS)

    assert needed(resource("always"), resource("part", 10.), pool("flat", [24., 24.]), pool("one", [24., 5.])) == []
    assert needed(resource("a", 10.), resource("b", 10., size="other"), resource("always")) == ["a", "b"]
    # The recommendation is certain here, but the slots above it are not.
    assert needed(pool("p", [24., 10., 10.])) == ["p"]
    assert needed(resource("a", 10., requirements={"regularPriority": "Failed"}), resource("b", 10.)) == []


def test_contributions_always_add_up_and_recommended_slots_are_busy():
    zones = ("az1", "az2", "az3")
    mixed = [
        *(resource(f"vm{index}", float(hours), zones=(zones[index % 3],))
          for index, hours in enumerate((24, 23, 22, 12, 12, 11, 8, 3, 0, 24, 13, 9))),
        pool("p1", [24., 24., 20., 9., 3.], zones=zones), pool("p2", [24.] * 5 + [15., 9.], zones=zones[:2]),
        pool("p3", lambda day: [24.] * (2 + day.day % 3) + [7., 7.], zones=zones),
    ]
    for sharing in ("all", "subscription", "none"):
        for line in plan(*mixed, sharing=sharing)["lines"]:
            quantity = line["recommended"]["quantity"]
            assert sum(item["slots"] for item in line["contributions"]) == quantity
            assert line["recommended"]["low"] <= quantity == line["recommended"]["high"]
            assert line["slotUsage"] == sorted(line["slotUsage"], reverse=True)
            assert sum(usage >= .9 for usage in line["slotUsage"]) == quantity
