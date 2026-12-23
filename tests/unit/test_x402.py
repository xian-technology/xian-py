from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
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
    construct_permit_message,
    decode_json_header,
    encode_json_header,
    generate_payment_id,
    is_valid_payment_id,
    sign_xian_x402_payment,
    verify_xian_x402_payment,
    xian_network_id,
)
from xian_py.wallet import Wallet


def _wallet():
    from xian_py.account_master import account_backup_from_master, create_account_master
    from xian_py.hybrid import HybridWallet

    return HybridWallet(
        account_backup_from_master(
            create_account_master("xian-local-1", policy_version=2), "active"
        )
    )


def test_ed25519_only_buyer_cannot_sign():
    with pytest.raises(ValueError, match="active"):
        sign_xian_x402_payment(_requirement(), Wallet())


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
        construct_permit_message(
            token_contract="currency",
            owner="a" * 64,
            spender="con_settlement",
            value=value,
            deadline="2030-01-01 00:00:00",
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


def test_payment_payload_signs_and_verifies_account_proof() -> None:
    wallet = _wallet()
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
        account_record=wallet.public_record,
        now=datetime(2026, 1, 1),
    )

    assert result.valid is True
    assert result.payer == wallet.public_key
    assert result.payment_id == "pay_1234567890abcdef"
    assert payload.permit_nonce == 7


def test_payment_payload_header_round_trips() -> None:
    wallet = _wallet()
    payload = sign_xian_x402_payment(
        _requirement(),
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
    )

    restored = XianX402PaymentPayload.from_header(payload.to_header())

    assert len(payload.to_header()) < 8190
    assert restored == payload
    assert decode_json_header(payload.to_header())["paymentId"] == payload.payment_id


def test_tampered_payment_requirement_fails_verification() -> None:
    wallet = _wallet()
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
        account_record=wallet.public_record,
        now=datetime(2026, 1, 1),
    )

    assert result.valid is False
    assert result.error == "Payment payload does not match requirements."


def test_expired_payment_fails_verification() -> None:
    wallet = _wallet()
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
        account_record=wallet.public_record,
        now=datetime(2026, 1, 2),
    )

    assert result.valid is False
    assert result.error == "Payment has expired."


def test_invalid_payment_signature_fails_verification() -> None:
    wallet = _wallet()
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
            "accountProof": "0" * 128,
        }
    )

    result = verify_xian_x402_payment(
        tampered,
        requirement,
        account_record=wallet.public_record,
        now=datetime(2026, 1, 1),
    )

    assert result.valid is False
    assert result.error == "Invalid account permit."


def test_tampered_permit_nonce_fails_verification() -> None:
    wallet = _wallet()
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
            "permitNonce": 9,
        }
    )

    result = verify_xian_x402_payment(
        tampered,
        requirement,
        account_record=wallet.public_record,
        now=datetime(2026, 1, 1),
    )

    assert result.valid is False
    assert result.error == "Invalid account permit."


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
    permit_message = construct_permit_message(
        token_contract="currency",
        owner="buyer",
        spender="con_x402_settlement",
        value="0.001",
        deadline="2099-01-01 00:00:00",
        chain_id="xian-local-1",
        nonce=12,
    )

    assert message.startswith("xian-x402-exact-v1:")
    assert permit_message.startswith("xian-permit-v3:")
    assert len(permit_message.split(":")) == 9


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
    async def get_state(self, contract, name, owner):
        assert (contract, name, owner) == ("_accounts", "records", self.wallet.public_key)
        return self.wallet.public_record

    def __init__(self, wallet, receipt: object | None = None) -> None:
        self.wallet = wallet
        self.fake_contract = _FakeContract(receipt)

    async def call(self, contract, function, kwargs):
        assert (contract, function) == ("con_x402_settlement", "supports_token")
        return kwargs["token_contract"] in {"currency", "con_shop"}

    def contract(self, name: str) -> _FakeContract:
        assert name == "con_x402_settlement"
        return self.fake_contract


def test_facilitator_settlement_reports_the_failed_receipt_message() -> None:
    wallet = _wallet()
    requirement = _requirement()
    payload = sign_xian_x402_payment(
        requirement,
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
    )
    client = _FakeClient(wallet, receipt=SimpleNamespace(success=False, message="Out of chi."))
    facilitator = XianX402Facilitator(client=client, requirement=requirement)

    result = asyncio.run(facilitator.settle(payload))

    assert (result.success, result.transaction, result.error) == (False, "tx-x402", "Out of chi.")


@pytest.mark.parametrize("asset", ["currency", "con_shop"])
def test_facilitator_settlement_forwards_the_settlement_call(asset) -> None:
    wallet = _wallet()
    requirement = replace(_requirement(), asset=asset)
    payload = sign_xian_x402_payment(
        requirement,
        wallet,
        payment_id="pay_1234567890abcdef",
        deadline="2099-01-01 00:00:00",
    )
    client = _FakeClient(wallet)
    facilitator = XianX402Facilitator(client=client, requirement=requirement)

    result = asyncio.run(facilitator.settle(payload))

    assert result.success is True
    assert result.transaction == "tx-x402"
    function, kwargs = client.fake_contract.calls[0]
    assert function == "settle"
    assert kwargs["token_contract"] == result.asset == asset
    assert kwargs["settlement_contract"] == "con_x402_settlement"
    assert kwargs["permit_nonce"] == payload.permit_nonce


def test_facilitator_rejects_mismatched_payment_before_submission() -> None:
    wallet = _wallet()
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
    client = _FakeClient(wallet)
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


@pytest.mark.parametrize("status", [302, 307])
@pytest.mark.parametrize("same_origin", [True, False])
def test_x402_request_keeps_the_payment_on_its_origin(status: int, same_origin: bool) -> None:
    """A redirect of the paid request must not hand the permit to another server."""
    from aiohttp import ClientSession, web

    from xian_py import PAYMENT_SIGNATURE_HEADER, x402_request
    from xian_py.exception import TransportError

    received: list[bool] = []
    session_calls: list[str] = []

    async def target(request: web.Request) -> web.Response:
        received.append(PAYMENT_SIGNATURE_HEADER in request.headers)
        return web.Response(text="paid")

    async def run():
        ports: list[int] = []

        async def shop(request: web.Request) -> web.Response:
            if PAYMENT_SIGNATURE_HEADER not in request.headers:
                offer = {"x402Version": 2, "accepts": [_accepts()], "extensions": {}}
                return web.json_response(offer, status=402)
            port = ports[0 if same_origin else 1]
            location = f"http://127.0.0.1:{port}/target"
            return web.Response(status=status, headers={"Location": location})

        async def log(request, handler):
            session_calls.append(request.url.path)
            return await handler(request)

        runners = []
        for _ in range(2):
            app = web.Application()
            app.router.add_get("/", shop)
            app.router.add_get("/target", target)
            runners.append(web.AppRunner(app))
            await runners[-1].setup()
            await web.TCPSite(runners[-1], "127.0.0.1", 0).start()
            ports.append(runners[-1].addresses[0][1])
        try:
            async with ClientSession(middlewares=(log,)) as session:
                return await x402_request(
                    "GET",
                    f"http://127.0.0.1:{ports[0]}/",
                    session=session,
                    wallet=_wallet(),
                    **_EXPECTED,
                )
        finally:
            for runner in runners:
                await runner.cleanup()

    if same_origin:
        assert asyncio.run(run()).body == b"paid"
        assert received == [True]
    else:
        with pytest.raises(TransportError, match="Refused to forward an x402 payment"):
            asyncio.run(run())
        assert received == []
    assert session_calls == ["/", "/", "/target"]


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
        asyncio.run(call(wallet=_wallet(), pay_to="seller", **_EXPECTED))

    assert signed == []


def test_x402_request_returns_a_free_resource_without_paying() -> None:
    signed, call = _serve_payment_required(None)

    response = asyncio.run(call(wallet=_wallet(), **_EXPECTED))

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

    response = asyncio.run(call(wallet=_wallet(), **_EXPECTED))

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


def test_facilitator_rejects_plain_token_before_submission():
    wallet = _wallet()
    required = replace(_requirement(), asset="con_plain")
    client = _FakeClient(wallet)
    signed = sign_xian_x402_payment(required, wallet)
    result = asyncio.run(XianX402Facilitator(client=client, requirement=required).settle(signed))
    assert not result.success and "XSC-002" in result.error
    assert client.fake_contract.calls == []


def test_replacing_token_invalidates_a_payment_even_for_equal_terms():
    wallet = _wallet()
    required = replace(_requirement(), asset="con_shop")
    signed = sign_xian_x402_payment(required, wallet, permit_nonce=7)
    assert verify_xian_x402_payment(signed, required, account_record=wallet.public_record).valid
    changed = replace(signed, asset="currency")
    assert not verify_xian_x402_payment(
        changed, _requirement(), account_record=wallet.public_record
    ).valid


def test_x402_request_selects_only_the_requested_token():
    signed, call = _serve_payment_required([_accepts(), _accepts(asset="con_shop")])
    response = asyncio.run(
        call(wallet=_wallet(), permit_nonce=7, **dict(_EXPECTED, asset="con_shop"))
    )
    assert response.status == 200
    assert [(p.asset, p.permit_nonce) for p in signed] == [("con_shop", 7)]


def test_facilitator_rejects_malformed_payer_before_lookup():
    required = _requirement()
    payload = sign_xian_x402_payment(required, _wallet())
    facilitator = XianX402Facilitator(client=object(), requirement=required)
    result = asyncio.run(facilitator.verify(replace(payload, payer="bad:key")))
    assert not result.valid and result.error == "Invalid payer account."


def test_missing_account_proof_is_rejected():
    with pytest.raises(ValueError, match="accountProof"):
        XianX402PaymentPayload.from_dict({"paymentId": "pay_1234567890abcdef"})


def test_seller_retries_only_the_same_payment_and_terms(monkeypatch):
    pytest.importorskip("fastapi")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from examples.x402_exact import paid_api_service as service
    from xian_py import PAYMENT_SIGNATURE_HEADER

    wallet = _wallet()
    required = replace(_requirement(), asset="con_shop")
    signed = sign_xian_x402_payment(required, wallet)
    client = _FakeClient(wallet)
    monkeypatch.setattr(
        service.app.state, "wallet", SimpleNamespace(public_key="seller"), raising=False
    )
    monkeypatch.setattr(service.app.state, "client", client, raising=False)
    monkeypatch.setattr(service.app.state, "cache", {}, raising=False)
    monkeypatch.setattr(service, "build_requirement", lambda **kw: required)

    def pay(payload):
        request = SimpleNamespace(
            url=required.resource, headers={PAYMENT_SIGNATURE_HEADER: payload.to_header()}
        )
        return asyncio.run(service.paid_data(request)).status_code

    assert pay(signed) == pay(signed) == 200
    assert pay(replace(signed, asset="currency")) == 402
    assert len(client.fake_contract.calls) == 1
    required = replace(required, asset="currency")
    assert pay(signed) == 402
    second = sign_xian_x402_payment(required, wallet, payment_id=signed.payment_id)
    assert pay(second) == 200
    assert len(client.fake_contract.calls) == 2


@pytest.mark.parametrize("name", ["shop:coin", "con shop", "SHOP", "con_shop.balance"])
def test_requirement_requires_a_token_contract_name(name):
    with pytest.raises(ValueError, match="asset"):
        replace(_requirement(), asset=name)


# The reference settlement emits resource and pay_to in its event; the VM refuses
# an event string above 1024 UTF-8 bytes, so a longer term can never settle.
@pytest.mark.parametrize("field", ["resource", "pay_to"])
@pytest.mark.parametrize(
    "fits, too_long",
    [("h" * 1024, "h" * 1025), ("é" * 512, "é" * 512 + "h")],
    ids=["ascii", "utf8"],
)
def test_requirement_terms_fit_the_settlement_event(field, fits, too_long):
    assert getattr(replace(_requirement(), **{field: fits}), field) == fits
    with pytest.raises(ValueError, match=f"{field} must fit"):
        replace(_requirement(), **{field: too_long})
