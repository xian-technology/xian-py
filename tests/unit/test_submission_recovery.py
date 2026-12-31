import asyncio
import base64
import json
from sys import float_info
from unittest.mock import AsyncMock, patch

import pytest

from xian_py import NonceReservationError, XianAsync
from xian_py import transaction as tr
from xian_py.config import RetryPolicy, SubmissionConfig, XianClientConfig
from xian_py.exception import RpcError, TransportError, TxTimeoutError


@pytest.mark.parametrize(
    "options",
    [
        {"timeout_seconds": 0},
        {"timeout_seconds": True},
        {"poll_interval_seconds": False},
        {"timeout_seconds": -1},
        {"timeout_seconds": float("nan")},
        {"timeout_seconds": float("inf")},
        {"poll_interval_seconds": float("inf")},
        {"poll_interval_seconds": float("nan")},
        {"poll_interval_seconds": -0.5},
    ],
)
def test_bad_wait_timing_cannot_reserve_a_nonce_or_broadcast(options):
    async def scenario():
        async with XianAsync("http://unused", chain_id="local") as client:
            with (
                patch.object(client, "get_tx", AsyncMock(side_effect=RpcError("no receipt"))),
                patch.object(tr, "get_nonce_async", AsyncMock(return_value=7)) as nonce,
                patch.object(
                    tr, "broadcast_tx_wait_async", AsyncMock(return_value={"result": {"code": 1}})
                ) as send,
            ):
                with pytest.raises(ValueError, match="seconds"):
                    await client.send_tx(
                        "currency", "transfer", {}, chi=100, wait_for_tx=True, **options
                    )
                nonce.assert_not_awaited()
                send.assert_not_awaited()
        with patch.object(tr, "get_tx_async", AsyncMock(return_value={})) as lookup:
            with pytest.raises(ValueError, match="seconds"):
                await tr.wait_for_tx_async("http://unused", "DEAD", **options)
            lookup.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("timeout,poll", [(0.01, 0), (float_info.max, float_info.max)])
def test_finite_wait_timing_with_zero_or_long_poll_is_supported(timeout, poll):
    config = SubmissionConfig(timeout_seconds=timeout, poll_interval_seconds=poll)
    assert (config.timeout_seconds, config.poll_interval_seconds) == (timeout, poll)


def test_bad_wait_timing_in_default_config_is_rejected():
    with pytest.raises(ValueError, match="poll_interval_seconds"):
        SubmissionConfig(poll_interval_seconds=float("nan"))


def test_prebroadcast_failure_releases_nonce():
    async def scenario():
        async with XianAsync("http://unused", chain_id="local") as client:
            with (
                patch.object(tr, "get_nonce_async", AsyncMock(return_value=7)),
                patch.object(
                    tr, "broadcast_tx_wait_async", AsyncMock(return_value={"result": {"code": 0}})
                ),
            ):
                with pytest.raises(Exception):
                    await client.send_tx("invalid-name", "transfer", {}, chi=100)
                assert (await client.send_tx("currency", "transfer", {}, chi=100)).nonce == 7

    asyncio.run(scenario())


def test_send_goes_on_behind_what_another_program_with_the_same_account_sent():
    async def scenario():
        async with XianAsync("http://unused", chain_id="local") as client:
            with (
                patch.object(tr, "get_nonce_async", AsyncMock(side_effect=[7, 7, 12, 12])),
                patch.object(
                    tr, "broadcast_tx_wait_async", AsyncMock(return_value={"result": {"code": 0}})
                ),
            ):
                sent = [await client.send_tx("currency", "transfer", {}, chi=100) for _ in range(4)]
                assert [submission.nonce for submission in sent] == [7, 8, 12, 13]

    asyncio.run(scenario())


def test_unanswered_nonce_question_keeps_the_own_count():
    async def scenario():
        retry = RetryPolicy(max_attempts=1)
        config = XianClientConfig(retry=retry)
        async with XianAsync("http://unused", chain_id="local", config=config) as client:
            nonces = AsyncMock(side_effect=[7, TransportError("no answer"), 7])
            with (
                patch.object(tr, "get_nonce_async", nonces),
                patch.object(
                    tr, "broadcast_tx_wait_async", AsyncMock(return_value={"result": {"code": 0}})
                ),
            ):
                assert (await client.send_tx("currency", "transfer", {}, chi=100)).nonce == 7
                with pytest.raises(TransportError):
                    await client.send_tx("currency", "transfer", {}, chi=100)
                assert (await client.send_tx("currency", "transfer", {}, chi=100)).nonce == 8

    asyncio.run(scenario())


def test_uncertain_submission_quarantines_nonce_and_exposes_identity():
    async def scenario():
        async with XianAsync(
            "http://unused",
            chain_id="local",
            config=XianClientConfig(retry=RetryPolicy(max_attempts=1)),
        ) as client:
            broadcast = AsyncMock(side_effect=TransportError("lost response"))
            with (
                patch.object(tr, "get_nonce_async", AsyncMock(return_value=7)),
                patch.object(tr, "broadcast_tx_wait_async", broadcast),
            ):
                with pytest.raises(TransportError) as lost:
                    await client.send_tx("currency", "transfer", {"to": "alice"}, chi=100)
                tx_hash = lost.value.details["tx_hash"]
                assert len(tx_hash) == 64
                with pytest.raises(NonceReservationError) as blocked:
                    await client.send_tx("currency", "transfer", {"to": "bob"}, chi=100)
                assert blocked.value.details == {"nonce": 7, "tx_hash": tx_hash}
                with pytest.raises(NonceReservationError):
                    await client.refresh_nonce()
                assert broadcast.await_count == 1

    asyncio.run(scenario())


def test_receipt_timeout_exposes_prepared_identity_for_an_explicit_nonce():
    async def scenario():
        async with XianAsync("http://unused", chain_id="local") as client:
            broadcast = AsyncMock(return_value={"result": {"code": 0}})
            with (
                patch.object(tr, "broadcast_tx_wait_async", broadcast),
                patch.object(
                    tr, "wait_for_tx_async", AsyncMock(side_effect=TxTimeoutError("deadline"))
                ),
                pytest.raises(TxTimeoutError) as timeout,
            ):
                await client.send_tx(
                    "currency", "transfer", {}, chi=100, nonce=42, wait_for_tx=True
                )
            assert timeout.value.details == {
                "nonce": 42,
                "tx_hash": broadcast.await_args.args[1].tx_hash,
            }

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("refused", "admission"),
    [
        ({"error": {"data": "consensus is catching up"}}, "unknown"),
        ({"result": {"code": 1, "log": "CheckTx refused the retry"}}, "rejected"),
    ],
)
@pytest.mark.parametrize("wait_for_tx", [False, True])
def test_refused_retry_preserves_the_original_lost_broadcast(refused, admission, wait_for_tx):
    async def scenario():
        config = XianClientConfig(retry=RetryPolicy(max_attempts=2, initial_delay_seconds=0))
        async with XianAsync("http://unused", chain_id="local", config=config) as client:
            lost_response = TransportError("lost response")
            broadcast = AsyncMock(side_effect=[lost_response, refused])
            with (
                patch.object(tr, "get_nonce_async", AsyncMock(return_value=7)),
                patch.object(tr, "broadcast_tx_wait_async", broadcast),
                patch.object(tr, "wait_for_tx_async", AsyncMock()) as lookup,
            ):
                if wait_for_tx:

                    async def find_receipt(_url, tx_hash, **kwargs):
                        return {"result": {"hash": tx_hash, "tx_result": {"code": 0}}}

                    lookup.side_effect = find_receipt
                    result = await client.send_tx(
                        "currency", "transfer", {}, chi=100, wait_for_tx=True
                    )
                    tx_hash = result.tx_hash
                    assert result.finalized and result.receipt.success
                    assert result.admission == admission
                    assert lookup.await_args.args[1] == tx_hash
                else:
                    with pytest.raises(TransportError, match="lost response") as lost:
                        await client.send_tx("currency", "transfer", {}, chi=100)
                    tx_hash = lost.value.details["tx_hash"]
                    with pytest.raises(NonceReservationError) as blocked:
                        await client.send_tx("currency", "transfer", {}, chi=100)
                    assert blocked.value.details == {"nonce": 7, "tx_hash": tx_hash}
                    lookup.assert_not_awaited()

                assert [call.args[1].tx_hash for call in broadcast.await_args_list] == [
                    tx_hash,
                    tx_hash,
                ]

    asyncio.run(scenario())


@pytest.mark.parametrize("wait_for_tx", [False, True])
def test_a_repeated_transaction_that_already_ran_is_not_reported_as_rejected(wait_for_tx):
    nonce_used = "Transaction nonce is invalid. Must be greater than 7, got 7"

    async def scenario():
        async with XianAsync("http://unused", chain_id="local") as client:
            refused = {"result": {"code": 1, "log": nonce_used}}

            async def receipt(_url, tx_hash, **kwargs):
                return {"result": {"hash": tx_hash, "height": "5", "tx_result": {"code": 0}}}

            unknown = {"error": {"data": "tx (AB) not found"}}
            lookup = AsyncMock(side_effect=receipt)
            with (
                patch.object(tr, "broadcast_tx_wait_async", AsyncMock(return_value=refused)),
                patch.object(tr, "get_tx_async", lookup),
            ):

                async def repeat():
                    return await client.send_tx(
                        "currency", "transfer", {}, chi=100, nonce=7, wait_for_tx=wait_for_tx
                    )

                ran = await repeat()
                assert (ran.submitted, ran.admission, ran.finalized) == (True, "unknown", True)
                assert ran.receipt.success and ran.message is None
                assert lookup.await_args.args[1] == ran.tx_hash

                lookup.side_effect = [unknown]
                refusal = await repeat()
                assert (refusal.admission, refusal.finalized) == ("rejected", False)
                assert refusal.message == nonce_used and refusal.receipt is None

    asyncio.run(scenario())


def test_automatic_broadcasts_wait_for_preceding_admission():
    async def scenario():
        async with XianAsync("http://unused", chain_id="local") as client:
            first_started = asyncio.Event()
            release_first = asyncio.Event()
            seen = []

            async def broadcast(url, prepared, **kwargs):
                nonce = json.loads(prepared.json_bytes)["payload"]["nonce"]
                seen.append(nonce)
                if nonce == 7:
                    first_started.set()
                    await release_first.wait()
                return {"result": {"code": 0}}

            with (
                patch.object(tr, "get_nonce_async", AsyncMock(return_value=7)),
                patch.object(tr, "broadcast_tx_wait_async", broadcast),
            ):
                first = asyncio.create_task(client.send_tx("currency", "transfer", {}, chi=100))
                await first_started.wait()
                second = asyncio.create_task(client.send_tx("currency", "transfer", {}, chi=100))
                await asyncio.sleep(0)
                assert seen == [7]
                release_first.set()
                await asyncio.gather(first, second)
                assert seen == [7, 8]

    asyncio.run(scenario())


def test_refusal_and_refresh_preserve_previously_admitted_nonces():
    async def scenario():
        async with XianAsync("http://unused", chain_id="local") as client:
            broadcast = AsyncMock(
                side_effect=[
                    {"result": {"code": 0}},
                    {"result": {"code": 1}},
                    {"result": {"code": 0}},
                    {"result": {"code": 0}},
                ]
            )
            with (
                patch.object(tr, "get_nonce_async", AsyncMock(side_effect=[7, 7, 7, 7, 12, 12])),
                patch.object(tr, "broadcast_tx_wait_async", broadcast),
            ):

                async def send():
                    return await client.send_tx("currency", "transfer", {}, chi=100)

                assert (await send()).nonce == 7
                assert (await send()).nonce == 8
                assert (await send()).nonce == 8
                assert await client.refresh_nonce() == 9
                assert await client.refresh_nonce() == 12
                assert (await send()).nonce == 12

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "results",
    [
        {"error": {"message": "pruned"}},
        {"result": {"height": "1", "txs_results": []}},
        {"result": {"height": "1", "txs_results": [{}]}},
        {"result": {"height": "2", "txs_results": [{"code": 0}]}},
    ],
)
def test_block_fallback_never_invents_success(results):
    prepared = tr.prepare_transaction({"payload": {"value": 1}})
    block_tx = base64.b64encode(prepared.submitted_bytes).decode()

    async def scenario():
        with (
            patch.object(
                tr,
                "get_block_async",
                AsyncMock(
                    return_value={
                        "result": {
                            "block": {"header": {"height": "1"}, "data": {"txs": [block_tx]}}
                        }
                    }
                ),
            ),
            patch.object(tr, "get_block_results_async", AsyncMock(return_value=results)),
        ):
            with pytest.raises(RpcError):
                await tr._lookup_tx_in_recent_blocks_async(
                    "http://unused", prepared.tx_hash, start_height=1, end_height=1
                )

    asyncio.run(scenario())


def test_cancellation_after_broadcast_quarantines_but_explicit_nonce_does_not_clear_it():
    async def scenario():
        async with XianAsync("http://unused", chain_id="local") as client:
            started = asyncio.Event()

            async def interrupted(*args, **kwargs):
                started.set()
                await asyncio.Event().wait()

            with (
                patch.object(tr, "get_nonce_async", AsyncMock(return_value=7)),
                patch.object(tr, "broadcast_tx_wait_async", interrupted),
            ):
                task = asyncio.create_task(client.send_tx("currency", "transfer", {}, chi=100))
                await started.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            with (
                patch.object(tr, "get_nonce_async", AsyncMock(return_value=7)),
                patch.object(
                    tr, "broadcast_tx_wait_async", AsyncMock(return_value={"result": {"code": 0}})
                ),
            ):
                explicit = await client.send_tx("currency", "transfer", {}, chi=100, nonce=42)
                assert explicit.nonce == 42
                with pytest.raises(NonceReservationError):
                    await client.send_tx("currency", "transfer", {}, chi=100)

    asyncio.run(scenario())


@pytest.mark.parametrize("code", [0, 1])
@pytest.mark.parametrize(("height", "next_tip"), [(1, 9), (2, 8)])
@pytest.mark.parametrize(
    "unavailable",
    [
        {"error": {"message": "results not yet available"}},
        {"result": {"height": "1", "txs_results": {"0": {"code": 0}}}},
        {"result": {"height": "1", "txs_results": []}},
        {"result": {"height": "1", "txs_results": [{}]}},
        {"result": {"height": "3", "txs_results": [{"code": 0}]}},
    ],
)
def test_receipt_polling_retries_block_until_actual_execution_results_exist(
    code, height, next_tip, unavailable
):
    prepared = tr.prepare_transaction({"payload": {"value": 1}})
    block_tx = base64.b64encode(prepared.submitted_bytes).decode()

    async def scenario():
        async def block(_url, requested, **kwargs):
            txs = [block_tx] if requested == height else []
            return {
                "result": {"block": {"header": {"height": str(requested)}, "data": {"txs": txs}}}
            }

        blocks = AsyncMock(side_effect=block)
        with (
            patch.object(
                tr, "get_tx_async", AsyncMock(return_value={"error": {"message": "index pending"}})
            ),
            patch.object(
                tr,
                "get_status_async",
                AsyncMock(
                    side_effect=[
                        {"result": {"sync_info": {"latest_block_height": "8"}}},
                        {"result": {"sync_info": {"latest_block_height": str(next_tip)}}},
                    ]
                ),
            ),
            patch.object(tr, "get_block_async", blocks),
            patch.object(
                tr,
                "get_block_results_async",
                AsyncMock(
                    side_effect=[
                        unavailable,
                        {
                            "result": {
                                "height": str(height),
                                "txs_results": [{"code": code, "log": "actual execution"}],
                            }
                        },
                    ]
                ),
            ),
        ):
            result = await tr.wait_for_tx_async(
                "http://unused", prepared.tx_hash, poll_interval_seconds=0
            )
            assert result["result"]["tx_result"]["code"] == code
            assert result["result"]["tx_result"]["log"] == "actual execution"
            assert [call.args[1] for call in blocks.await_args_list] == [
                *range(1, height + 1),
                height,
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "refusal",
    [
        "consensus is catching up",
        "transaction submission queue is full",
    ],
)
@pytest.mark.parametrize(
    ("mode", "broadcaster"),
    [("checktx", "broadcast_tx_wait_async"), ("async", "broadcast_tx_nowait_async")],
)
def test_node_refusal_rpc_error_releases_the_automatic_nonce(refusal, mode, broadcaster):
    # The node answers a sync/async broadcast it refused with a
    # JSON-RPC error: the transaction was never admitted, so the nonce is
    # free again once the node recovers (no hash to reconcile).
    refused = {"error": {"code": -32000, "message": "Node unavailable", "data": refusal}}

    async def scenario():
        async with XianAsync("http://unused", chain_id="local") as client:
            broadcast = AsyncMock(side_effect=[refused, {"result": {"code": 0, "hash": "AB"}}])
            with (
                patch.object(tr, "get_nonce_async", AsyncMock(return_value=7)),
                patch.object(tr, broadcaster, broadcast),
            ):
                first = await client.send_tx("currency", "transfer", {}, chi=100, mode=mode)
                assert first.submitted is False and first.message == refusal
                retried = await client.send_tx("currency", "transfer", {}, chi=100, mode=mode)
                assert retried.nonce == 7

    asyncio.run(scenario())


def test_commit_rpc_error_can_be_reconciled_by_local_hash():
    async def scenario():
        async with XianAsync("http://unused", chain_id="local") as client:
            response = {"error": {"data": "timed out waiting for inclusion"}}
            broadcast = AsyncMock(return_value=response)

            async def find_receipt(_url, tx_hash, **kwargs):
                return {"result": {"hash": tx_hash, "tx_result": {"code": 0}}}

            with (
                patch.object(tr, "get_nonce_async", AsyncMock(return_value=7)),
                patch.object(tr, "broadcast_tx_commit_async", broadcast),
                patch.object(
                    tr, "wait_for_tx_async", AsyncMock(side_effect=find_receipt)
                ) as lookup,
            ):
                result = await client.send_tx(
                    "currency", "transfer", {}, chi=100, mode="commit", wait_for_tx=True
                )
                assert result.finalized and result.receipt.success
                assert result.admission == "unknown"
                assert lookup.await_args.args[1] == broadcast.await_args.args[1].tx_hash

    asyncio.run(scenario())
