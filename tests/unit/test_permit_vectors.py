"""Shared XSC-002 permit message vectors (tests/fixtures/permit_messages.json).

xian-py builds the reference messages; xian-js keeps a byte-identical copy of
the file and must build the same message for every accepted case and reject
every rejected one. Run this file as a script to rewrite the fixture after an
intended change, then copy it to
xian-js/packages/client/tests/fixtures/permit-messages.json.
"""

import json
from datetime import datetime
from pathlib import Path

import pytest

from xian_py.permits import XIAN_PERMIT_MESSAGE_TAG, construct_permit_message

FIXTURE = Path(__file__).parents[1] / "fixtures" / "permit_messages.json"
BASE = {
    "chain_id": "xian-local-1",
    "token_contract": "currency",
    "owner": "ab" * 32,
    "spender": "con_dex",
    "value": "2.5",
    "deadline": "2099-01-01 00:00:00",
    "nonce": "0",
    "context": "",
}
ACCEPTED = {
    "basic": {},
    "engineering notation amount": {"value": "1E+6"},
    "trailing fractional zeros": {"value": "2.50000"},
    "smallest amount": {"value": "0." + "0" * 29 + "1"},
    "zero clears the allowance": {"value": "0"},
    "negative zero": {"value": "-0"},
    "explicit plus": {"value": "+3"},
    "bare fraction": {"value": ".5"},
    "bare point": {"value": "5."},
    "negative exponent": {"value": "12e-2"},
    "integer amount": {"value": {"integer": "1" + "0" * 30}},
    "largest whole amount": {"value": "9" * 61},
    "nonce beyond 64 bits": {"nonce": "18446744073709551616"},
    "unicode context": {"context": "x402:é漢🙂", "spender": "con_shop"},
    "token factory contract": {"token_contract": "con_token_abc", "chain_id": "xian-testnet-13"},
    "aware deadline": {"deadline": {"iso": "2099-12-31T23:59:59.750+02:00"}},
    "utc deadline": {"deadline": {"iso": "2099-06-01T12:30:45Z"}},
    "earliest year": {"deadline": "1000-01-01 00:00:00"},
}
REJECTED = {
    "negative amount": {"value": "-1"},
    "not a number": {"value": "abc"},
    "empty amount": {"value": ""},
    "padded amount": {"value": " 1"},
    "below scale 30": {"value": "1e-31"},
    "above the supported range": {"value": "1" + "0" * 61},
    "negative nonce": {"nonce": "-1"},
    "impossible date": {"deadline": "2099-02-30 00:00:00"},
    "iso separator": {"deadline": "2099-01-01T00:00:00"},
    "hour 24": {"deadline": "2099-01-01 24:00:00"},
    "unpadded date": {"deadline": "2099-1-1 00:00:00"},
    "unpadded time": {"deadline": "2099-01-01 0:0:0"},
    "double space": {"deadline": "2099-01-01  00:00:00"},
    "year below 1000": {"deadline": "0999-01-01 00:00:00"},
    "year 999 instant": {"deadline": {"iso": "0999-01-01T00:00:00+00:00"}},
    "unpaired surrogate": {"context": "\ud800"},
}


def _terms(case):
    terms = {**BASE, **case}
    value, deadline = terms["value"], terms["deadline"]
    return {
        **terms,
        "value": int(value["integer"]) if isinstance(value, dict) else value,
        "deadline": datetime.fromisoformat(deadline["iso"])
        if isinstance(deadline, dict)
        else deadline,
        "nonce": int(terms["nonce"]),
    }


def generate():
    return {
        "tag": XIAN_PERMIT_MESSAGE_TAG,
        "accepted": [
            {
                "name": name,
                "terms": {**BASE, **case},
                "message": construct_permit_message(**_terms(case)),
            }
            for name, case in ACCEPTED.items()
        ],
        "rejected": [{"name": name, "terms": {**BASE, **case}} for name, case in REJECTED.items()],
    }


def load():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_the_builder_reproduces_every_accepted_vector():
    vectors = load()
    assert vectors["tag"] == XIAN_PERMIT_MESSAGE_TAG
    for case in vectors["accepted"]:
        assert construct_permit_message(**_terms(case["terms"])) == case["message"], case["name"]


def test_the_builder_refuses_every_rejected_vector():
    for case in load()["rejected"]:
        with pytest.raises((ValueError, TypeError, ArithmeticError)):
            construct_permit_message(**_terms(case["terms"]))


def test_the_fixture_is_current():
    assert load() == generate()


if __name__ == "__main__":
    text = json.dumps(generate(), indent=1, ensure_ascii=True) + "\n"
    FIXTURE.write_text(text, encoding="utf-8")
