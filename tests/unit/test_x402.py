from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from xian_py import (
    PAYMENT_IDENTIFIER,
    XianX402Facilitator,
    XianX402PaymentPayload,
    XianX402PaymentRequirement,
    amount_for_contract,
    canonical_amount,
    canonical_permit_amount,
    chain_id_from_xian_network,
    construct_payment_message,
    construct_permit_authorizer_message,
    decode_json_header,
    encode_json_header,
    generate_payment_id,
    is_valid_payment_id,
    sign_xian_x402_payment,
    verify_xian_x402_payment,
    xian_network_id,
)
from xian_py.wallet import Wallet


def _requirement() -> XianX402PaymentRequirement:
    return XianX402PaymentRequirement(
        network=xian_network_id("xian-local-1"),
        asset="currency",
        amount=Decimal("0.0010"),
        pay_to="seller",
        resource="https://api.example.test/data",
    )


def test_payment_id_generation_uses_supported_shape() -> None:
    payment_id = generate_payment_id()

    assert payment_id.startswith("pay_")
    assert is_valid_payment_id(payment_id)
    assert not is_valid_payment_id("short")


def test_canonical_amount_rejects_floats_for_exact_payments() -> None:
    assert canonical_amount("1.2300") == "1.23"
    precise = "9007199254740993.123456789012345678901234567891"
    assert canonical_amount(precise) == precise
    assert canonical_permit_amount(precise) == precise
    assert canonical_amount(10) == "10"
    assert amount_for_contract("10") == 10
    assert amount_for_contract("0.001") == Decimal("0.001")
    assert canonical_permit_amount("0.000") == "0"

    with pytest.raises(TypeError):
        canonical_amount(0.1)


@pytest.mark.parametrize("value", [100.0, 0.1 + 0.2])
def test_permit_messages_refuse_binary_floats_the_call_cannot_carry(value: float) -> None:
    """A float permit would sign text (``0.30000000000000004``) no transaction can submit."""
    with pytest.raises(TypeError):
        canonical_permit_amount(value)
    with pytest.raises(TypeError):
        construct_permit_authorizer_message(
            token_contract="currency",
            owner="a" * 64,
            spender="con_settlement",
            value=value,
            deadline="2030-01-01 00:00:00",
            authorizer_contract="permit_authorizer",
            chain_id="xian-local-1",
            nonce=0,
        )


def test_payment_required_header_round_trips() -> None:
    requirement = _requirement()
    encoded = requirement.to_payment_required_header()
    decoded = decode_json_header(encoded)
    restored = XianX402PaymentRequirement.from_payment_required(decoded)

    assert decoded["x402Version"] == 2
    assert decoded["extensions"][PAYMENT_IDENTIFIER]["required"] is True
    assert restored.network == requirement.network
    assert restored.asset == requirement.asset
    assert restored.amount == requirement.amount
    assert restored.pay_to == requirement.pay_to
    assert restored.resource == requirement.resource
    assert restored.extensions[PAYMENT_IDENTIFIER]["required"] is True


def test_payment_payload_signs_and_verifies_both_messages() -> None:
    wallet = Wallet()
    requirement = _requirement()
    payload = sign_xian_x402_payment(
        requirement,
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
        permit_nonce=7,
    )

    result = verify_xian_x402_payment(
        payload,
        requirement,
        now=datetime(2026, 1, 1),
    )

    assert result.valid is True
    assert result.payer == wallet.public_key
    assert result.payment_id == "pay_1234567890abcdef"
    assert payload.permit_nonce == 7


def test_payment_payload_header_round_trips() -> None:
    wallet = Wallet()
    payload = sign_xian_x402_payment(
        _requirement(),
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
    )

    restored = XianX402PaymentPayload.from_header(payload.to_header())

    assert restored == payload
    assert decode_json_header(payload.to_header())["paymentId"] == payload.payment_id


def test_tampered_payment_requirement_fails_verification() -> None:
    wallet = Wallet()
    requirement = _requirement()
    payload = sign_xian_x402_payment(
        requirement,
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
    )
    tampered = XianX402PaymentRequirement(
        network=requirement.network,
        asset=requirement.asset,
        amount=requirement.amount,
        pay_to="attacker",
        resource=requirement.resource,
    )

    result = verify_xian_x402_payment(
        payload,
        tampered,
        now=datetime(2026, 1, 1),
    )

    assert result.valid is False
    assert result.error == "Payment payload does not match requirements."


def test_expired_payment_fails_verification() -> None:
    wallet = Wallet()
    requirement = _requirement()
    payload = sign_xian_x402_payment(
        requirement,
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2026-01-01 00:00:00",
    )

    result = verify_xian_x402_payment(
        payload,
        requirement,
        now=datetime(2026, 1, 2),
    )

    assert result.valid is False
    assert result.error == "Payment has expired."


def test_invalid_payment_signature_fails_verification() -> None:
    wallet = Wallet()
    requirement = _requirement()
    payload = sign_xian_x402_payment(
        requirement,
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
    )
    tampered = XianX402PaymentPayload.from_dict(
        {
            **payload.to_dict(),
            "signature": "0" * 128,
        }
    )

    result = verify_xian_x402_payment(
        tampered,
        requirement,
        now=datetime(2026, 1, 1),
    )

    assert result.valid is False
    assert result.error == "Invalid x402 payment signature."


def test_invalid_permit_signature_fails_verification() -> None:
    wallet = Wallet()
    requirement = _requirement()
    payload = sign_xian_x402_payment(
        requirement,
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
    )
    tampered = XianX402PaymentPayload.from_dict(
        {
            **payload.to_dict(),
            "permitSignature": "0" * 128,
        }
    )

    result = verify_xian_x402_payment(
        tampered,
        requirement,
        now=datetime(2026, 1, 1),
    )

    assert result.valid is False
    assert result.error == "Invalid x402 permit signature."


def test_signable_messages_match_contract_profile() -> None:
    message = construct_payment_message(
        x402_version=2,
        scheme="exact",
        network="xian:xian-local-1",
        asset="currency",
        amount="0.001",
        pay_to="seller",
        resource="https://api.example.test/data",
        payer="buyer",
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
        settlement_contract="con_x402_settlement",
    )
    permit_message = construct_permit_authorizer_message(
        token_contract="currency",
        owner="buyer",
        spender="con_x402_settlement",
        value="0.001",
        deadline="2099-01-01 00:00:00",
        authorizer_contract="permit_authorizer",
        chain_id="xian-local-1",
        nonce=12,
    )

    assert message.startswith("xian-x402-exact-v1:")
    assert permit_message == (
        "xian-permit-v2\n"
        "chain_id:xian-local-1\n"
        "authorizer:permit_authorizer\n"
        "token_contract:currency\n"
        "owner:buyer\n"
        "spender:con_x402_settlement\n"
        "amount:0.001\n"
        "deadline:2099-01-01 00:00:00\n"
        "nonce:12"
    )


def test_network_helpers() -> None:
    assert xian_network_id("xian-local-1") == "xian:xian-local-1"
    assert chain_id_from_xian_network("xian:xian-local-1") == "xian-local-1"
    with pytest.raises(ValueError):
        chain_id_from_xian_network("eip155:8453")


def test_json_header_requires_object() -> None:
    encoded = encode_json_header({"ok": True})
    assert decode_json_header(encoded) == {"ok": True}

    with pytest.raises(ValueError):
        decode_json_header("W10=")


def test_payment_required_selection_and_price_guards() -> None:
    requirement = _requirement()
    payload = requirement.to_payment_required()
    payload["accepts"].insert(
        0,
        {
            "scheme": "exact",
            "network": "xian:other-chain",
            "asset": "currency",
            "maxAmountRequired": "2",
            "payTo": "other-seller",
            "resource": "https://api.example.test/other",
        },
    )

    restored = XianX402PaymentRequirement.from_payment_required(
        payload,
        selected_index=1,
    )

    assert restored.network == requirement.network
    assert restored.amount == requirement.amount

    payload["accepts"][1]["maxAmountRequired"] = "$0.01"
    with pytest.raises(ValueError, match="Dollar-denominated"):
        XianX402PaymentRequirement.from_payment_required(
            payload,
            selected_index=1,
        )


class _FakeContract:
    def __init__(self, receipt: object | None = None) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.receipt = receipt or SimpleNamespace(success=True, message=None)

    async def send(self, function: str, **kwargs: object) -> object:
        self.calls.append((function, kwargs))
        return SimpleNamespace(
            submitted=True,
            admission="accepted",
            finalized=True,
            receipt=self.receipt,
            message=None,
            tx_hash="tx-x402",
        )


class _FakeClient:
    def __init__(self, receipt: object | None = None) -> None:
        self.fake_contract = _FakeContract(receipt)

    def contract(self, name: str) -> _FakeContract:
        assert name == "con_x402_settlement"
        return self.fake_contract


def test_facilitator_settlement_reports_the_failed_receipt_message() -> None:
    wallet = Wallet()
    requirement = _requirement()
    payload = sign_xian_x402_payment(
        requirement,
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
    )
    client = _FakeClient(receipt=SimpleNamespace(success=False, message="Out of chi."))
    facilitator = XianX402Facilitator(client=client, requirement=requirement)

    result = asyncio.run(facilitator.settle(payload))

    assert (result.success, result.transaction, result.error) == (False, "tx-x402", "Out of chi.")


def test_facilitator_settlement_forwards_the_settlement_call() -> None:
    wallet = Wallet()
    requirement = _requirement()
    payload = sign_xian_x402_payment(
        requirement,
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
    )
    client = _FakeClient()
    facilitator = XianX402Facilitator(client=client, requirement=requirement)

    result = asyncio.run(facilitator.settle(payload))

    assert result.success is True
    assert result.transaction == "tx-x402"
    function, kwargs = client.fake_contract.calls[0]
    assert function == "settle"
    assert kwargs["settlement_contract"] == "con_x402_settlement"
    assert kwargs["permit_nonce"] == payload.permit_nonce


def test_facilitator_rejects_mismatched_payment_before_submission() -> None:
    wallet = Wallet()
    requirement = _requirement()
    payload = sign_xian_x402_payment(
        requirement,
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
    )
    tampered_requirement = XianX402PaymentRequirement(
        network=requirement.network,
        asset=requirement.asset,
        amount="0.002",
        pay_to=requirement.pay_to,
        resource=requirement.resource,
    )
    client = _FakeClient()
    facilitator = XianX402Facilitator(
        client=client,
        requirement=tampered_requirement,
    )

    result = asyncio.run(facilitator.settle(payload))

    assert result.success is False
    assert result.error == "Payment payload does not match requirements."
    assert client.fake_contract.calls == []


def _serve_payment_required(
    accepts: list[dict] | None,
) -> tuple[list[XianX402PaymentPayload], object]:
    """Run x402_request against a loopback server offering ``accepts`` (``None``: free)."""
    from aiohttp import web

    from xian_py import PAYMENT_SIGNATURE_HEADER

    signed: list[XianX402PaymentPayload] = []
    payment_required = {"x402Version": 2, "accepts": accepts, "extensions": {}}

    async def handler(request: web.Request) -> web.Response:
        header = request.headers.get(PAYMENT_SIGNATURE_HEADER)
        if header:
            signed.append(XianX402PaymentPayload.from_header(header))
            return web.Response(text="paid")
        if accepts is None:
            return web.Response(text="free", headers={"X-Resource": "open"})
        return web.Response(
            status=402,
            headers={"PAYMENT-REQUIRED": encode_json_header(payment_required)},
        )

    async def call(**kwargs):
        from xian_py import x402_request

        app = web.Application()
        app.router.add_get("/", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        try:
            port = runner.addresses[0][1]
            return await x402_request("GET", f"http://127.0.0.1:{port}/", **kwargs)
        finally:
            await runner.cleanup()

    return signed, call


def _accepts(**overrides) -> dict:
    item = _requirement().to_accepts_item()
    item.update(overrides)
    return item


_EXPECTED = {
    "chain_id": "xian-local-1",
    "asset": "currency",
    "settlement_contract": "con_x402_settlement",
    "max_amount": "0.001",
}


def test_x402_request_requires_explicit_payment_expectations() -> None:
    from xian_py import x402_request

    for missing in _EXPECTED:
        kwargs = {key: value for key, value in _EXPECTED.items() if key != missing}
        with pytest.raises(TypeError, match=missing):
            asyncio.run(x402_request("GET", "http://127.0.0.1:9/", wallet=Wallet(), **kwargs))


@pytest.mark.parametrize(
    "override",
    [
        {"network": "xian:other-chain"},
        {"asset": "con_valuable_token"},
        {"settlementContract": "con_attacker_controlled"},
        {"maxAmountRequired": "0.0011", "amount": "0.0011"},
        {"payTo": "attacker"},
    ],
)
def test_x402_request_refuses_to_sign_unexpected_terms(override: dict) -> None:
    signed, call = _serve_payment_required([_accepts(**override)])

    with pytest.raises(ValueError, match="No x402 payment option matches"):
        asyncio.run(call(wallet=Wallet(), pay_to="seller", **_EXPECTED))

    assert signed == []


def test_x402_request_returns_a_free_resource_without_paying() -> None:
    signed, call = _serve_payment_required(None)

    response = asyncio.run(call(wallet=Wallet(), **_EXPECTED))

    assert (response.status, response.body) == (200, b"free")
    assert response.headers["X-Resource"] == "open"
    assert (response.payment_payload, response.payment_response) == (None, None)
    assert signed == []


def test_x402_request_signs_the_first_option_matching_expectations() -> None:
    signed, call = _serve_payment_required(
        [
            _accepts(settlementContract="con_attacker_controlled"),
            _accepts(),
        ]
    )

    response = asyncio.run(call(wallet=Wallet(), **_EXPECTED))

    assert response.status == 200
    assert [(p.network, p.asset, p.amount, p.settlement_contract) for p in signed] == [
        ("xian:xian-local-1", "currency", "0.001", "con_x402_settlement")
    ]


@pytest.mark.parametrize(
    "override",
    [
        {"chain_id": ""},
        {"chain_id": 5},
        {"asset": ""},
        {"settlement_contract": None},
        {"pay_to": ""},
        {"pay_to": 5},
        {"max_amount": 0},
        {"max_amount": 0.5},
    ],
)
def test_x402_payment_expectation_rejects_unusable_terms(override: dict) -> None:
    from xian_py import XianX402PaymentExpectation

    with pytest.raises((TypeError, ValueError)):
        XianX402PaymentExpectation(**{**_EXPECTED, **override})


def test_x402_payment_expectation_rejects_payloads_without_options() -> None:
    from xian_py import XianX402PaymentExpectation

    expectation = XianX402PaymentExpectation(**_EXPECTED)
    for payload in ({}, {"accepts": "x"}, {"accepts": [None, {"network": "bogus"}]}):
        with pytest.raises(ValueError, match="No x402 payment option matches"):
            expectation.select(payload)
