"""Impact of each pricing model, checked with made-up prices."""
from __future__ import annotations

import pytest

from services.odcr_plan_pricing import MODELS, Billed, SizePrices, line_pricing, pricing_mix

PRICES = {"payg": .20, "ri1y": .13, "ri3y": .10, "sp1y": .15, "sp3y": .12}
ALL = frozenset(PRICES) - {"payg"}


def hours(bucket, value, hourly, *, source="a", currency="EUR"):
    return Billed(source, currency, bucket, value * hourly, value)


def book(prices=PRICES, *, offers=ALL, sources=("a",), currency="EUR"):
    return SizePrices(None, offers, {(source, currency): prices for source in sources})


def impact(option, covered=1800, unused=360):
    """The two parts of the impact, as the page calculates them."""
    def total(name, count):
        return {item["currency"]: round(item["hourly"] * count, 6) for item in option[name]}
    change, extra = total("coveredChange", covered), total("unused", unused)
    return tuple(next(iter(part.values())) if len(part) == 1 else part for part in (change, extra))


def without(*models):
    return {model: price for model, price in PRICES.items() if model not in models}


def test_example_of_the_specification():
    result = line_pricing([hours("PAYG", 500, .20), hours("SP 3y", 500, .12)], book())
    assert {model: impact(result[model]) for model in ("historical", "payg", "sp3y", "ri3y")} == {
        "historical": (0, 57.6), "payg": (72, 72), "sp3y": (-72, 43.2), "ri3y": (-108, 36),
    }
    assert all(impact(result[model], 0, 0) == (0, 0) for model in MODELS), "reserving nothing changes nothing"


def test_hours_already_on_the_chosen_model_do_not_change_even_at_another_price():
    result = line_pricing([hours("RI 3y", 100, .08)], book())
    assert impact(result["ri3y"]) == (0, 36)
    assert impact(result["historical"]) == (0, 28.8)


def test_a_windows_licence_on_the_bill_is_in_no_part_of_the_impact():
    result = line_pricing([hours("PAYG", 100, .37)], book())
    assert impact(result["historical"]) == (0, 72) and impact(result["payg"]) == (0, 72)
    assert impact(result["ri3y"]) == (-180, 36)


@pytest.mark.parametrize("prices,offers,reason", [
    (book(offers=ALL - {"ri3y"}), None, "notSold"), (book(without("ri3y")), None, "noPrice"),
])
def test_a_missing_reservation_falls_back_to_the_savings_plan_of_its_term(prices, offers, reason):
    result = line_pricing([hours("PAYG", 100, .20), hours("SP 3y", 50, .11), hours("RI 3y", 50, .09)], prices)
    option = result["ri3y"]
    assert option["unavailable"] == reason and option["fallback"]["model"] == "sp3y"
    # Hours on the reservation or on the savings plan of that term keep their price.
    assert impact(option["fallback"]) == (-72, 43.2)
    assert "fallback" not in result["ri1y"] and "unavailable" not in result["ri1y"]


def test_no_other_fallback():
    billed = [hours("PAYG", 100, .20)]
    result = line_pricing(billed, book(without("ri3y", "sp3y")))
    assert result["ri3y"] == {"unavailable": "noPrice"} and result["sp3y"] == {"unavailable": "noPrice"}
    result = line_pricing(billed, book(offers=frozenset()))
    assert {model: result[model] for model in ALL} == dict.fromkeys(ALL, {"unavailable": "notSold"})
    assert impact(result["payg"]) == (0, 72), "pay-as-you-go is always sold"


def test_pay_as_you_go_hours_need_their_price_but_other_hours_keep_their_bill():
    result = line_pricing([hours("PAYG", 100, .20)], book(without("payg")))
    assert {model: option.get("unavailable") for model, option in result.items()} == dict.fromkeys(MODELS, "noPrice")
    result = line_pricing([hours("RI 1y", 100, .13)], book(without("payg")))
    assert impact(result["historical"]) == (0, 46.8)
    assert result["payg"] == {"unavailable": "noPrice"} and impact(result["ri3y"]) == (-54, 36)


def test_several_billing_sources_need_the_same_price_except_for_historical():
    billed = [hours("PAYG", 100, .20), hours("SP 3y", 100, .12, source="b")]
    assert impact(line_pricing(billed, book(sources=("a", "b")))["ri3y"]) == (-108, 36)
    other = SizePrices(None, ALL, {("a", "EUR"): PRICES, ("b", "EUR"): {**PRICES, "ri3y": .11}})
    result = line_pricing(billed, other)
    assert result["ri3y"] == {"unavailable": "sourcesDiffer"}
    assert impact(result["historical"]) == (0, 57.6) and impact(result["sp3y"]) == (-72, 43.2)
    missing = SizePrices(None, ALL, {("a", "EUR"): PRICES, ("b", "EUR"): "noPriceSheet"})
    result = line_pricing(billed, missing)
    assert result["ri3y"] == {"unavailable": "noPriceSheet"} and impact(result["historical"]) == (0, 57.6)


def test_currencies_are_added_side_by_side_for_historical_and_never_merged():
    billed = [hours("RI 3y", 100, .30), hours("RI 3y", 100, .30, source="b", currency="USD")]
    prices = SizePrices(None, ALL, {("a", "EUR"): PRICES, ("b", "USD"): PRICES})
    result = line_pricing(billed, prices)
    # An unused hour costs both parts together, not the full price of each currency.
    assert result["historical"]["unused"] == [{"currency": "EUR", "hourly": .15}, {"currency": "USD", "hourly": .15}]
    assert result["ri3y"] == {"unavailable": "sourcesDiffer"}


@pytest.mark.parametrize("reason", ["noPriceList", "noMeter"])
def test_size_without_meter_keeps_the_price_of_hours_that_need_none(reason):
    result = line_pricing([hours("SP 3y", 100, .12)], SizePrices(reason))
    assert impact(result["historical"]) == (0, 43.2)
    assert {result[model]["unavailable"] for model in MODELS[1:]} == {reason}
    assert line_pricing([hours("PAYG", 100, .2)], SizePrices(reason))["historical"] == {"unavailable": reason}


def test_cancelled_hours_never_hide_the_price_of_the_others():
    kept = hours("SP 3y", 100, .12)
    cancelled = [hours("PAYG", .1, .2, source="b"), hours("PAYG", .2, .2, source="b"), hours("PAYG", -.3, .2, source="b")]
    assert sum(item.hours for item in cancelled) != 0, "adding them leaves a rounding residue"
    assert line_pricing([kept, *cancelled], book()) == line_pricing([kept], book())


def test_corrections_reduce_hours_and_more_corrections_than_hours_give_no_price():
    paid = [hours("RI 3y", 100, .10), hours("PAYG", 100, .20)]
    corrected = line_pricing([*paid, hours("PAYG", -50, .20)], book())
    assert corrected["historical"]["unused"][0]["hourly"] == pytest.approx(20 / 150)
    result = line_pricing([*paid, hours("SP 1y", -10, .15)], book())
    assert result == dict.fromkeys(MODELS, {"unavailable": "negativeHours"})


def test_no_hours_or_no_cost_is_never_a_zero_price():
    for billed in ([], [hours("PAYG", 0, .2)], [hours("PAYG", 10, .2), hours("PAYG", -10, .2)]):
        assert {option["unavailable"] for option in line_pricing(billed, book()).values()} == {"noHours"}
    result = line_pricing([hours("RI 3y", 100, 0)], book())
    assert result["historical"] == {"unavailable": "noCost"} and impact(result["ri3y"]) == (0, 36)


def test_mix_shows_the_price_used_and_the_one_in_the_price_sheet():
    def shown(billed, prices):
        value = lambda amounts: amounts and [(item["currency"], round(item["hourly"], 6)) for item in amounts]
        return {mix["bucket"]: (mix["hours"], value(mix["used"]), value(mix["sheet"])) for mix in pricing_mix(billed, prices)}

    billed = [hours("PAYG", 100, .37), hours("RI 3y", 100, .09), hours("RI 3y", 300, .11), hours("SP 1y", 50, .15), hours("Unknown", 10, .5)]
    assert shown(billed, book(offers=ALL - {"sp1y"})) == {
        "PAYG": (100, [("EUR", .2)], [("EUR", .2)]), "RI 3y": (400, [("EUR", .105)], [("EUR", .1)]),
        "SP 1y": (50, [("EUR", .15)], None), "Unknown": (10, [("EUR", .5)], None),
    }
    assert shown([hours("PAYG", 100, .37)], SizePrices("noMeter")) == {"PAYG": (100, None, None)}
    assert shown([hours("RI 3y", 100, 0)], book())["RI 3y"][1] is None
    cancelled = [hours("PAYG", 10, .2, source="b"), hours("PAYG", -10, .2, source="b")]
    assert shown([hours("PAYG", 100, .2), *cancelled], book())["PAYG"] == (100, [("EUR", .2)], [("EUR", .2)])
    several = SizePrices(None, ALL, {("a", "EUR"): PRICES, ("b", "EUR"): {**PRICES, "ri3y": .2}})
    assert shown([hours("RI 3y", 100, .1), hours("RI 3y", 100, .1, source="b")], several)["RI 3y"][2] == [("EUR", .15)]
