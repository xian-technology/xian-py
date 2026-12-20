from decimal import Decimal

import pytest

from xian_py.event_filters import build_event_query


def test_query_encodes_exact_decimals_and_does_not_coerce_text():
    query = build_event_query(
        "con_orders", "OrderPlaced", {"price": Decimal("12.5000"), "code": "001", "live": False}
    )
    assert query == (
        "xian.event='Tx' AND OrderPlaced.contract='con_orders'"
        " AND OrderPlaced.price='12.5' AND OrderPlaced.code='001' AND OrderPlaced.live='False'"
    )


@pytest.mark.parametrize("bad", [None, " ", 0])
def test_bad_event_or_contract_names(bad):
    with pytest.raises(ValueError):
        build_event_query(bad, "Transfer")
    with pytest.raises(ValueError):
        build_event_query("currency", bad)


def test_subscription_accepts_three_maximum_length_escaped_strings():
    query = build_event_query("demo", "Event", {key: "\\" * 1024 for key in "abc"})
    assert query.count("\\") == 6144
