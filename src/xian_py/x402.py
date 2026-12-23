from __future__ import annotations

import base64
import json
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import aiohttp
from xian_accounts.hybrid import (
    AUTH_BYTES,
    AccountRecord,
    contract_proof_payload,
    hex_bytes,
    verify,
)

from xian_py.config import MAX_RESPONSE_BYTES, MAX_X402_CHALLENGE_BYTES
from xian_py.exception import TransportError
from xian_py.hybrid import HybridWallet
from xian_py.models import TransactionSubmission
from xian_py.permits import (
    canonical_amount,
    construct_permit_message,
    field_digest,
    normalize_contract_time,
    parse_contract_time,
)
from xian_py.permits import (
    canonical_permit_amount as canonical_permit_amount,
)
from xian_py.transaction import read_limited_body

PAYMENT_REQUIRED_HEADER = "PAYMENT-REQUIRED"
PAYMENT_SIGNATURE_HEADER = "PAYMENT-SIGNATURE"
PAYMENT_RESPONSE_HEADER = "PAYMENT-RESPONSE"
PAYMENT_IDENTIFIER = "payment-identifier"
DEFAULT_SETTLEMENT_CONTRACT = "con_x402_settlement"
XIAN_X402_EXACT_MESSAGE_TAG = "xian-x402-exact-v1"
PAYMENT_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{16,128}$")


def _json_dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def encode_json_header(payload: dict[str, Any]) -> str:
    """Encode a JSON object for an x402 HTTP header."""
    return base64.b64encode(_json_dumps(payload).encode("utf-8")).decode("ascii")


def decode_json_header(value: str) -> dict[str, Any]:
    """Decode a base64 JSON x402 HTTP header."""
    payload = json.loads(base64.b64decode(value).decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("x402 header payload must decode to a JSON object.")
    return payload


def generate_payment_id(prefix: str = "pay_") -> str:
    return f"{prefix}{secrets.token_hex(16)}"


def is_valid_payment_id(value: str) -> bool:
    return bool(PAYMENT_ID_PATTERN.fullmatch(value))


def amount_for_contract(value: object) -> int | Decimal:
    text = canonical_amount(value)
    if text.isdigit():
        return int(text)
    return Decimal(text)


def contract_deadline(seconds_from_now: int = 300) -> str:
    deadline = datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now)
    return normalize_contract_time(deadline)


def xian_network_id(chain_id: str) -> str:
    if not chain_id:
        raise ValueError("chain_id is required.")
    return f"xian:{chain_id}"


def chain_id_from_xian_network(network: str) -> str:
    prefix = "xian:"
    if not network.startswith(prefix) or network == prefix:
        raise ValueError(f"Unsupported Xian x402 network: {network!r}")
    return network[len(prefix) :]


# The reference settlement emits these terms; the VM refuses a longer event argument.
SETTLEMENT_EVENT_TEXT_BYTES = 1024


def _require_event_text(name: str, value: str) -> None:
    if not value:
        raise ValueError(f"{name} is required.")
    if len(value.encode("utf-8")) > SETTLEMENT_EVENT_TEXT_BYTES:
        raise ValueError(f"{name} must fit the settlement event (1024 UTF-8 bytes).")


def _offered_requirements(payment_required: dict[str, Any]) -> list[Any]:
    """The payment options a 402 challenge offers; anything but a list offers none."""
    accepts = payment_required.get("accepts") or payment_required.get("paymentDetails")
    return accepts if isinstance(accepts, list) else []


def construct_payment_message(
    *,
    x402_version: int,
    scheme: str,
    network: str,
    asset: str,
    amount: str,
    pay_to: str,
    resource: str,
    payer: str,
    payment_id: str,
    deadline: str,
    settlement_contract: str,
) -> str:
    fields = [
        str(x402_version),
        scheme,
        network,
        asset,
        amount,
        pay_to,
        resource,
        payer,
        payment_id,
        deadline,
        settlement_contract,
    ]
    return XIAN_X402_EXACT_MESSAGE_TAG + ":" + ":".join(field_digest(field) for field in fields)


@dataclass(frozen=True)
class XianX402PaymentRequirement:
    network: str
    asset: str
    amount: object
    pay_to: str
    resource: str
    settlement_contract: str = DEFAULT_SETTLEMENT_CONTRACT
    scheme: str = "exact"
    x402_version: int = 2
    description: str | None = None
    mime_type: str | None = None
    extensions: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.scheme != "exact":
            raise ValueError("Milestone 1 only supports exact x402 payments.")
        chain_id_from_xian_network(self.network)
        if not isinstance(self.asset, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.asset):
            raise ValueError("asset must be a token contract name.")
        for name in ("pay_to", "resource"):
            _require_event_text(name, getattr(self, name))
        if not self.settlement_contract:
            raise ValueError("settlement_contract is required.")
        object.__setattr__(self, "amount", canonical_amount(self.amount))

    def to_accepts_item(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "scheme": self.scheme,
            "network": self.network,
            "asset": self.asset,
            "maxAmountRequired": self.amount,
            "amount": self.amount,
            "payTo": self.pay_to,
            "resource": self.resource,
            "settlementContract": self.settlement_contract,
        }
        if self.description:
            item["description"] = self.description
        if self.mime_type:
            item["mimeType"] = self.mime_type
        return item

    def to_payment_required(self, *, error: str = "") -> dict[str, Any]:
        extensions = dict(self.extensions)
        extensions.setdefault(PAYMENT_IDENTIFIER, {"required": True})
        return {
            "x402Version": self.x402_version,
            "accepts": [self.to_accepts_item()],
            "extensions": extensions,
            "error": error,
        }

    def to_payment_required_header(self, *, error: str = "") -> str:
        return encode_json_header(self.to_payment_required(error=error))

    @classmethod
    def from_payment_required(
        cls,
        payload: dict[str, Any],
        *,
        selected_index: int = 0,
    ) -> "XianX402PaymentRequirement":
        accepts = _offered_requirements(payload)
        if not accepts:
            raise ValueError("Payment required payload has no accepts list.")
        try:
            item = accepts[selected_index]
        except IndexError as exc:
            raise ValueError("Selected payment requirement is missing.") from exc
        if not isinstance(item, dict):
            raise ValueError("Selected payment requirement must be an object.")

        amount = item.get("maxAmountRequired") or item.get("amount") or item.get("price")
        if isinstance(amount, str) and amount.startswith("$"):
            raise ValueError(
                "Dollar-denominated x402 prices must be resolved to a Xian token amount."
            )
        pay_to = item.get("payTo") or item.get("pay_to")
        settlement_contract = (
            item.get("settlementContract")
            or item.get("settlement_contract")
            or DEFAULT_SETTLEMENT_CONTRACT
        )
        x402_version = payload.get("x402Version") or payload.get("x402_version", 2)
        extensions = item.get("extensions") or payload.get("extensions") or {}

        return cls(
            network=str(item.get("network") or ""),
            asset=str(item.get("asset") or ""),
            amount=amount,
            pay_to=str(pay_to or ""),
            resource=str(item.get("resource") or payload.get("resource") or ""),
            settlement_contract=str(settlement_contract),
            scheme=str(item.get("scheme") or "exact"),
            x402_version=int(x402_version),
            description=item.get("description"),
            mime_type=item.get("mimeType") or item.get("mime_type"),
            extensions=extensions if isinstance(extensions, dict) else {},
        )


@dataclass(frozen=True)
class XianX402PaymentPayload:
    network: str
    asset: str
    amount: object
    pay_to: str
    resource: str
    payer: str
    payment_id: str
    deadline: str
    signature: str
    permit_nonce: int
    settlement_contract: str = DEFAULT_SETTLEMENT_CONTRACT
    scheme: str = "exact"
    x402_version: int = 2

    def __post_init__(self) -> None:
        chain_id_from_xian_network(self.network)
        if not is_valid_payment_id(self.payment_id):
            raise ValueError("Invalid x402 payment_id.")
        object.__setattr__(self, "amount", canonical_amount(self.amount))
        object.__setattr__(self, "deadline", normalize_contract_time(self.deadline))
        if type(self.permit_nonce) is not int:
            raise TypeError("permit_nonce must be an integer.")
        permit_nonce = int(self.permit_nonce)
        if permit_nonce < 0:
            raise ValueError("permit_nonce must be non-negative.")
        object.__setattr__(self, "permit_nonce", permit_nonce)

    def to_dict(self) -> dict[str, Any]:
        return {
            "x402Version": self.x402_version,
            "scheme": self.scheme,
            "network": self.network,
            "asset": self.asset,
            "amount": self.amount,
            "payTo": self.pay_to,
            "resource": self.resource,
            "payer": self.payer,
            "paymentId": self.payment_id,
            "deadline": self.deadline,
            "settlementContract": self.settlement_contract,
            "accountProof": base64.b64encode(bytes.fromhex(self.signature)).decode("ascii"),
            "permitNonce": self.permit_nonce,
            "extensions": {
                PAYMENT_IDENTIFIER: {
                    "id": self.payment_id,
                },
            },
        }

    def to_header(self) -> str:
        return encode_json_header(self.to_dict())

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "XianX402PaymentPayload":
        payment_id = payload.get("paymentId") or payload.get("payment_id")
        pay_to = payload.get("payTo") or payload.get("pay_to")
        proof = payload.get("accountProof")
        if not isinstance(proof, str) or not proof:
            raise ValueError("accountProof is required.")
        signature = base64.b64decode(proof, validate=True).hex()
        permit_nonce = payload.get("permitNonce")
        if permit_nonce is None:
            permit_nonce = payload.get("permit_nonce")
        if permit_nonce is None:
            raise ValueError("permitNonce is required.")
        if type(permit_nonce) is not int:
            raise TypeError("permitNonce must be an integer.")
        settlement_contract = (
            payload.get("settlementContract")
            or payload.get("settlement_contract")
            or DEFAULT_SETTLEMENT_CONTRACT
        )
        x402_version = payload.get("x402Version") or payload.get("x402_version", 2)
        return cls(
            network=str(payload.get("network") or ""),
            asset=str(payload.get("asset") or ""),
            amount=payload.get("amount"),
            pay_to=str(pay_to or ""),
            resource=str(payload.get("resource") or ""),
            payer=str(payload.get("payer") or ""),
            payment_id=str(payment_id or ""),
            deadline=str(payload.get("deadline") or ""),
            signature=signature,
            permit_nonce=int(permit_nonce),
            settlement_contract=str(settlement_contract),
            scheme=str(payload.get("scheme") or "exact"),
            x402_version=int(x402_version),
        )

    @classmethod
    def from_header(cls, value: str) -> "XianX402PaymentPayload":
        return cls.from_dict(decode_json_header(value))


@dataclass(frozen=True)
class XianX402VerificationResult:
    valid: bool
    payer: str | None = None
    payment_id: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "payer": self.payer,
            "paymentId": self.payment_id,
            "error": self.error,
        }


@dataclass(frozen=True)
class XianX402SettlementResult:
    success: bool
    network: str
    payment_id: str
    payer: str
    pay_to: str
    asset: str
    amount: str
    transaction: str | None = None
    error: str | None = None
    submission: TransactionSubmission | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "network": self.network,
            "paymentId": self.payment_id,
            "payer": self.payer,
            "payTo": self.pay_to,
            "asset": self.asset,
            "amount": self.amount,
            "transaction": self.transaction,
            "error": self.error,
        }

    def to_header(self) -> str:
        return encode_json_header(self.to_dict())


@dataclass(frozen=True)
class XianX402HTTPResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    payment_required: dict[str, Any] | None = None
    payment_payload: XianX402PaymentPayload | None = None
    payment_response: dict[str, Any] | None = None

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")

    def json(self) -> Any:
        return json.loads(self.text)


def sign_xian_x402_payment(
    requirement: XianX402PaymentRequirement,
    wallet: HybridWallet,
    *,
    payment_id: str | None = None,
    deadline: str | datetime | None = None,
    permit_nonce: int = 0,
) -> XianX402PaymentPayload:
    """Sign for the exact token specified by the buyer. This offline step cannot inspect its code."""
    if not isinstance(wallet, HybridWallet):
        raise ValueError("An active hybrid account is required for payments.")
    if wallet.chain_id != chain_id_from_xian_network(requirement.network):
        raise ValueError("Payment chain differs from the active account.")
    payment_id = payment_id or generate_payment_id()
    deadline_text = contract_deadline() if deadline is None else normalize_contract_time(deadline)
    payer = wallet.public_key
    payment_msg = construct_payment_message(
        x402_version=requirement.x402_version,
        scheme=requirement.scheme,
        network=requirement.network,
        asset=requirement.asset,
        amount=str(requirement.amount),
        pay_to=requirement.pay_to,
        resource=requirement.resource,
        payer=payer,
        payment_id=payment_id,
        deadline=deadline_text,
        settlement_contract=requirement.settlement_contract,
    )
    proof = wallet.sign_permit(
        token_contract=requirement.asset,
        spender=requirement.settlement_contract,
        amount=requirement.amount,
        deadline=deadline_text,
        nonce=permit_nonce,
        context=payment_msg,
    )
    return XianX402PaymentPayload(
        network=requirement.network,
        asset=requirement.asset,
        amount=requirement.amount,
        pay_to=requirement.pay_to,
        resource=requirement.resource,
        payer=payer,
        payment_id=payment_id,
        deadline=deadline_text,
        signature=proof,
        permit_nonce=permit_nonce,
        settlement_contract=requirement.settlement_contract,
        scheme=requirement.scheme,
        x402_version=requirement.x402_version,
    )


def verify_xian_x402_payment(
    payload: XianX402PaymentPayload,
    requirement: XianX402PaymentRequirement,
    *,
    account_record: dict | None,
    now: datetime | None = None,
) -> XianX402VerificationResult:
    """Verify terms and the account proof offline. The facilitator also checks token support."""
    expected = {
        "x402_version": requirement.x402_version,
        "scheme": requirement.scheme,
        "network": requirement.network,
        "asset": requirement.asset,
        "amount": requirement.amount,
        "pay_to": requirement.pay_to,
        "resource": requirement.resource,
        "settlement_contract": requirement.settlement_contract,
    }
    observed = {
        "x402_version": payload.x402_version,
        "scheme": payload.scheme,
        "network": payload.network,
        "asset": payload.asset,
        "amount": payload.amount,
        "pay_to": payload.pay_to,
        "resource": payload.resource,
        "settlement_contract": payload.settlement_contract,
    }
    if observed != expected:
        return XianX402VerificationResult(
            valid=False,
            payer=payload.payer,
            payment_id=payload.payment_id,
            error="Payment payload does not match requirements.",
        )

    deadline = parse_contract_time(payload.deadline)
    current_time = now or datetime.now(timezone.utc).replace(tzinfo=None)
    if deadline <= current_time:
        return XianX402VerificationResult(
            valid=False,
            payer=payload.payer,
            payment_id=payload.payment_id,
            error="Payment has expired.",
        )

    payment_msg = construct_payment_message(
        x402_version=payload.x402_version,
        scheme=payload.scheme,
        network=payload.network,
        asset=payload.asset,
        amount=str(payload.amount),
        pay_to=payload.pay_to,
        resource=payload.resource,
        payer=payload.payer,
        payment_id=payload.payment_id,
        deadline=payload.deadline,
        settlement_contract=payload.settlement_contract,
    )
    permit_msg = construct_permit_message(
        token_contract=payload.asset,
        owner=payload.payer,
        spender=payload.settlement_contract,
        value=str(payload.amount),
        deadline=payload.deadline,
        context=payment_msg,
        chain_id=chain_id_from_xian_network(payload.network),
        nonce=payload.permit_nonce,
    )
    try:
        record = AccountRecord.from_dict(account_record)
        valid = verify(
            record.active,
            record.epoch,
            contract_proof_payload(payload.asset, payload.payer, permit_msg),
            hex_bytes(payload.signature, AUTH_BYTES),
            role="contract_proof",
        )
    except (ValueError, TypeError):
        valid = False
    if not valid:
        return XianX402VerificationResult(
            valid=False,
            payer=payload.payer,
            payment_id=payload.payment_id,
            error="Invalid account permit.",
        )

    return XianX402VerificationResult(
        valid=True,
        payer=payload.payer,
        payment_id=payload.payment_id,
    )


def _settlement_outcome(submission: Any, *, wait_for_tx: bool | None) -> tuple[bool, str | None]:
    """Whether a settlement submission paid, and the error when it did not."""
    if submission.finalized and submission.receipt is not None:
        return (True, None) if submission.receipt.success else (False, submission.receipt.message)
    if not wait_for_tx and submission.submitted and submission.admission != "rejected":
        return True, None
    return False, submission.message


async def supports_x402_token(
    client: Any, *, asset: str, settlement_contract: str = DEFAULT_SETTLEMENT_CONTRACT
) -> bool:
    """Ask the settlement contract whether the token exposes the required methods."""
    result = await client.call(settlement_contract, "supports_token", {"token_contract": asset})
    return result is True


class XianX402Facilitator:
    def __init__(
        self,
        *,
        client: Any,
        requirement: XianX402PaymentRequirement,
    ) -> None:
        self.client = client
        self.requirement = requirement

    async def verify(self, payload: XianX402PaymentPayload) -> XianX402VerificationResult:
        try:
            hex_bytes(payload.payer, 32)
        except ValueError:
            return XianX402VerificationResult(
                valid=False, payment_id=payload.payment_id, error="Invalid payer account."
            )
        record = await self.client.get_state("_accounts", "records", payload.payer)
        checked = verify_xian_x402_payment(payload, self.requirement, account_record=record)
        if not checked.valid:
            return checked
        if not await supports_x402_token(
            self.client, asset=payload.asset, settlement_contract=payload.settlement_contract
        ):
            return XianX402VerificationResult(
                valid=False,
                payer=payload.payer,
                payment_id=payload.payment_id,
                error="Token must support XSC-002 and delegated transfers.",
            )
        return checked

    async def settle(
        self,
        payload: XianX402PaymentPayload,
        *,
        mode: str | None = "checktx",
        wait_for_tx: bool | None = True,
        chi: int | None = None,
    ) -> XianX402SettlementResult:
        verification = await self.verify(payload)
        if not verification.valid:
            return XianX402SettlementResult(
                success=False,
                network=payload.network,
                payment_id=payload.payment_id,
                payer=payload.payer,
                pay_to=payload.pay_to,
                asset=payload.asset,
                amount=str(payload.amount),
                error=verification.error,
            )

        submission = await self.client.contract(payload.settlement_contract).send(
            "settle",
            token_contract=payload.asset,
            payer=payload.payer,
            pay_to=payload.pay_to,
            amount=amount_for_contract(payload.amount),
            amount_text=str(payload.amount),
            resource=payload.resource,
            payment_id=payload.payment_id,
            deadline=payload.deadline,
            permit_signature=payload.signature,
            permit_nonce=payload.permit_nonce,
            x402_version=payload.x402_version,
            scheme=payload.scheme,
            network=payload.network,
            settlement_contract=payload.settlement_contract,
            mode=mode,
            wait_for_tx=wait_for_tx,
            chi=chi,
        )
        success, error = _settlement_outcome(submission, wait_for_tx=wait_for_tx)
        return XianX402SettlementResult(
            success=success,
            network=payload.network,
            payment_id=payload.payment_id,
            payer=payload.payer,
            pay_to=payload.pay_to,
            asset=payload.asset,
            amount=str(payload.amount),
            transaction=submission.tx_hash,
            error=error,
            submission=submission,
        )


@dataclass(frozen=True)
class XianX402PaymentExpectation:
    """Payment terms the buyer accepts before any server-supplied option is signed."""

    chain_id: str
    asset: str
    settlement_contract: str
    max_amount: object
    pay_to: str | None = None

    def __post_init__(self) -> None:
        for name in ("chain_id", "asset", "settlement_contract"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} is required.")
        if self.pay_to is not None and (not isinstance(self.pay_to, str) or not self.pay_to):
            raise ValueError("pay_to must be a non-empty string when provided.")
        object.__setattr__(self, "max_amount", canonical_amount(self.max_amount))

    def accepts(self, requirement: XianX402PaymentRequirement) -> bool:
        return (
            requirement.network == xian_network_id(self.chain_id)
            and requirement.asset == self.asset
            and requirement.settlement_contract == self.settlement_contract
            and Decimal(requirement.amount) <= Decimal(self.max_amount)
            and (self.pay_to is None or requirement.pay_to == self.pay_to)
        )

    def select(self, payment_required: dict[str, Any]) -> XianX402PaymentRequirement:
        """Return the first offered requirement within these terms."""
        for index in range(len(_offered_requirements(payment_required))):
            try:
                requirement = XianX402PaymentRequirement.from_payment_required(
                    payment_required, selected_index=index
                )
            except (TypeError, ValueError):
                continue
            if self.accepts(requirement):
                return requirement
        raise ValueError(
            "No x402 payment option matches the expected chain_id, asset, "
            "settlement_contract, max_amount and pay_to."
        )


def _stay_on(origin: str) -> aiohttp.ClientMiddlewareType:
    """Refuse every request, including each redirect, that leaves ``origin``."""

    async def middleware(
        request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
    ) -> aiohttp.ClientResponse:
        target = str(request.url.origin())
        if target != origin:
            raise TransportError(
                f"Refused to forward an x402 payment from {origin} to {target}",
                details={"origin": origin, "redirect_origin": target},
            )
        return await handler(request)

    return middleware


async def x402_request(
    method: str,
    url: str,
    *,
    wallet: HybridWallet,
    chain_id: str,
    asset: str,
    settlement_contract: str,
    max_amount: object,
    pay_to: str | None = None,
    permit_nonce: int = 0,
    session: aiohttp.ClientSession | None = None,
    headers: dict[str, str] | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    **request_kwargs: Any,
) -> XianX402HTTPResponse:
    """Request ``url`` and pay a 402 challenge only within the caller's stated terms.

    The server chooses the payment option, so the buyer must name the chain,
    token, settlement contract (the permit spender) and maximum amount it
    accepts; ``pay_to`` optionally pins the recipient. Options outside those
    terms are never signed. The signed payment is not forwarded to another
    origin: such a redirect raises ``TransportError``. A 402 challenge body over
    ``MAX_X402_CHALLENGE_BYTES`` and a resource body over ``max_response_bytes``
    raise ``ResponseTooLargeError``.
    """
    expectation = XianX402PaymentExpectation(
        chain_id=chain_id,
        asset=asset,
        settlement_contract=settlement_contract,
        max_amount=max_amount,
        pay_to=pay_to,
    )
    owned_session = session is None
    if session is None:
        session = aiohttp.ClientSession()

    request_headers = dict(headers or {})
    try:
        async with session.request(
            method,
            url,
            headers=request_headers,
            **request_kwargs,
        ) as response:
            challenge = response.status == 402
            body = await read_limited_body(
                response, MAX_X402_CHALLENGE_BYTES if challenge else max_response_bytes
            )
            if not challenge:
                return XianX402HTTPResponse(
                    status=response.status,
                    headers=dict(response.headers),
                    body=body,
                )

            payment_required = _payment_required_from_response(response.headers, body)
            requested = response.history[0] if response.history else response
            origin = str(requested.url.origin())

        requirement = expectation.select(payment_required)

        payment_payload = sign_xian_x402_payment(
            requirement,
            wallet,
            permit_nonce=permit_nonce,
        )
        retry_headers = dict(request_headers)
        retry_headers[PAYMENT_SIGNATURE_HEADER] = payment_payload.to_header()
        # A request's middlewares replace the session's, so keep those that applied.
        middlewares = request_kwargs.pop("middlewares", None)
        if middlewares is None:
            middlewares = session._middlewares

        async with session.request(
            method,
            url,
            headers=retry_headers,
            middlewares=(*middlewares, _stay_on(origin)),
            **request_kwargs,
        ) as retry_response:
            retry_body = await read_limited_body(retry_response, max_response_bytes)
            payment_response = _decode_optional_header(
                retry_response.headers, PAYMENT_RESPONSE_HEADER
            )
            return XianX402HTTPResponse(
                status=retry_response.status,
                headers=dict(retry_response.headers),
                body=retry_body,
                payment_required=payment_required,
                payment_payload=payment_payload,
                payment_response=payment_response,
            )
    finally:
        if owned_session:
            await session.close()


def _payment_required_from_response(
    headers: Any,
    body: bytes,
) -> dict[str, Any]:
    header_value = headers.get(PAYMENT_REQUIRED_HEADER)
    if header_value:
        return decode_json_header(header_value)
    try:
        payload = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("402 response has no payment requirements.") from exc
    if not isinstance(payload, dict):
        raise ValueError("402 response body must be a JSON object.")
    return payload


def _decode_optional_header(headers: Any, name: str) -> dict[str, Any] | None:
    value = headers.get(name)
    if not value:
        return None
    return decode_json_header(value)
