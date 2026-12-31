"""The guided upgrade of an old address, stopped at every step.

``Node`` plays the committed state of a strict network and checks each enrollment as
the chain does. Keys and phrases are invented or public test vectors.
"""

import asyncio
import hashlib
import json
import stat
from types import SimpleNamespace

import pytest
from nacl.signing import SigningKey
from xian_accounts import hybrid as wire

from xian_py import upgrade
from xian_py.account_master import read_account_credential
from xian_py.exception import TransportError, TxNotFoundError
from xian_py.hybrid import HybridWallet
from xian_py.transaction import canonical_json
from xian_py.wallet import Wallet

PASSWORD = "a long test password"
CHAIN = "xian-upgrade-test"
OLD = Wallet("11" * 32)
PHRASE = "abandon " * 11 + "about"
OPEN = {"version": 2, "transition_chi": 4096, "enrollment_open": True}


class Killed(BaseException):
    """The process ends here. Nothing after it runs, not even error handling."""


class Node:
    def __init__(self, *, policy=OPEN, listed=(OLD,), balance=10, network=CHAIN):
        self.node_url, self.session, self.network = "http://node", None, network
        self.policy, self.catching_up = policy, False
        self.listed = {wallet.public_key for wallet in listed}
        self.balances = {address: balance for address in self.listed}
        self.records, self.nonces, self.receipts, self.pool = {}, {}, {}, []
        self.stop_at, self.steps, self.offline, self.producing = None, 0, False, True

    # Every request and every file write is one step before and one after its effect.
    def step(self):
        if self.steps == self.stop_at:
            raise Killed
        self.steps += 1

    async def request(self, effect):
        self.step()
        await asyncio.sleep(0)
        if self.offline:
            raise TransportError("offline")
        value = effect()
        self.step()
        return value

    async def get_node_status(self):
        status = SimpleNamespace(network=self.network, catching_up=self.catching_up)
        return await self.request(lambda: status)

    async def get_state(self, contract, variable, *keys):
        name = ":".join([f"{contract}.{variable}", *keys])
        state = {"_accounts.policy": self.policy, "chi_cost.S:value": 500}
        state |= {f"_accounts.legacy:{a}": True for a in self.listed}
        state |= {f"_accounts.records:{a}": r for a, r in self.records.items()}
        return await self.request(lambda: state.get(name))

    async def get_balance(self, address):
        return await self.request(lambda: self.balances.get(address, 0))

    async def get_tx(self, tx_hash):
        def read():
            if tx_hash not in self.receipts:
                raise TxNotFoundError(tx_hash)
            code, message = self.receipts[tx_hash]
            return SimpleNamespace(success=code == 0, message=message, chi_used=4096)

        return await self.request(read)

    async def nonce(self, _url, address, **_options):
        return await self.request(lambda: self.nonces.get(address, 0))

    async def broadcast(self, _url, prepared, **_options):
        def admit():
            document = json.loads(prepared.json_bytes)
            refusal = self.refusal(document)
            if refusal is None and self.producing:
                self.commit(prepared.tx_hash, document)
            elif refusal is None:
                self.pool.append((prepared.tx_hash, document))
            code = 0 if refusal is None else 1
            return {"result": {"code": code, "log": refusal or "", "hash": prepared.tx_hash}}

        return await self.request(admit)

    def refusal(self, document):
        payload, auth = document["payload"], document["metadata"]["auth"]
        sender, record = payload["sender"], payload["kwargs"]["record"]
        message = canonical_json(payload).encode()
        if payload["chain_id"] != self.network:
            return "wrong chain"
        if payload["nonce"] != self.nonces.get(sender, 0):
            return "nonce"
        if self.policy.get("enrollment_open") is not True:
            return "legacy enrollment is unavailable"
        if sender in self.records:
            return "invalid account transition for current authority"
        if sender not in self.listed:
            return "account is not listed for enrollment"
        if payload["chi_supplied"] < self.policy["transition_chi"]:
            return "insufficient registry chi budget"
        SigningKey(bytes.fromhex(OLD.private_key)).verify_key.verify(
            wire.enrollment_transcript(message), bytes.fromhex(auth["signature"])
        )
        parsed = wire.AccountRecord.from_dict(record)
        for keys, name, role in (
            (parsed.active, "active_proof", "new_active"),
            (parsed.recovery, "recovery_proof", "new_recovery"),
        ):
            assert wire.verify(keys, 0, message, bytes.fromhex(auth[name]), role=role)
        return None

    def commit(self, tx_hash, document):
        sender = document["payload"]["sender"]
        self.nonces[sender] = document["payload"]["nonce"] + 1
        if self.balances[sender] * 500 < 4096:
            self.receipts[tx_hash] = (1, "not enough balance")
            return
        self.balances[sender] -= 4096 / 500
        self.records[sender] = document["payload"]["kwargs"]["record"]
        self.receipts[tx_hash] = (0, None)

    def produce(self):
        """One block of everything that still fits."""
        for tx_hash, document in self.pool:
            if self.refusal(document) is None:
                self.commit(tx_hash, document)
        self.pool = []


@pytest.fixture
def node(monkeypatch):
    def start(**options):
        node = Node(**options)
        monkeypatch.setattr(upgrade, "get_nonce_async", node.nonce)
        monkeypatch.setattr(upgrade, "broadcast_tx_wait_async", node.broadcast)
        publish = original

        def write(path, text, **changes):
            node.step()
            publish(path, text, **changes)
            node.step()

        monkeypatch.setattr(upgrade, "_publish", write)
        return node

    original = upgrade._publish
    # The password derivation takes most of the time, and it is not what is tested here.
    derive = hashlib.pbkdf2_hmac

    def quick(name, key, salt, rounds, size=None):
        return derive(name, key, salt, 1 if rounds == 600_000 else rounds, size)

    monkeypatch.setattr(hashlib, "pbkdf2_hmac", quick)
    return start


def run(node, folder, *, wallet=OLD, password=PASSWORD, chain_id=CHAIN, **options):
    options = {"timeout_seconds": 0.05, "poll_seconds": 0.001} | options
    return asyncio.run(
        upgrade.upgrade_account(node, wallet, folder, password, chain_id=chain_id, **options)
    )


def saved(folder, role):
    return read_account_credential((folder / "master.json").read_text(), PASSWORD, role)


def assert_upgraded(node, folder, result):
    """The committed keys are the saved ones, they open, and one price was paid."""
    assert result["status"] == "completed"
    record = node.records[OLD.public_key]
    active = saved(folder, "active")
    assert active["record"] == saved(folder, "recovery")["record"] == record
    assert active["sender"] == OLD.public_key and active["chain_id"] == CHAIN
    daily = read_account_credential((folder / "active.json").read_text(), PASSWORD, "active")
    assert HybridWallet(daily).public_record == record
    assert daily["policy_version"] == 2
    assert node.balances[OLD.public_key] == 10 - 4096 / 500


@pytest.mark.parametrize(
    "options",
    [
        {"timeout_seconds": 0},
        {"timeout_seconds": float("nan")},
        {"poll_seconds": float("inf")},
        {"poll_seconds": -1},
    ],
)
def test_upgrade_bad_wait_timing_leaves_the_wallet_untouched(node, tmp_path, options):
    chain = node()
    folder = tmp_path / "keys"
    with pytest.raises(upgrade.UpgradeError, match="seconds"):
        run(chain, folder, **options)
    assert not folder.exists()
    assert not chain.records


def test_an_old_address_gets_new_keys_and_a_backup_before_anything_is_sent(node, tmp_path):
    chain, seen = node(), []

    def confirm(plan):
        # Both keys are on disk and open, and nothing was sent.
        assert saved(tmp_path / "keys", "recovery")["sender"] == OLD.public_key
        assert not chain.nonces
        seen.append(plan)
        return True

    result = run(chain, tmp_path / "keys", confirm=confirm)
    assert_upgraded(chain, tmp_path / "keys", result)
    [plan] = seen
    assert plan == {
        "address": OLD.public_key,
        "chain_id": CHAIN,
        "balance": "10",
        "cost": "8.192",
        "backup": str(tmp_path / "keys" / "master.json"),
    }
    assert all(value in upgrade.describe(plan) for value in plan.values())
    assert stat.S_IMODE((tmp_path / "keys").stat().st_mode) == 0o700
    for name in ("master.json", "active.json", "upgrade.json"):
        path = tmp_path / "keys" / name
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert OLD.private_key not in path.read_text()


def test_stopping_at_any_step_loses_no_keys_and_pays_once(node, tmp_path):
    complete = node()
    run(complete, tmp_path / "complete")
    assert complete.steps > 20
    for stop in range(complete.steps):
        chain, folder = node(), tmp_path / str(stop)
        chain.stop_at = stop
        with pytest.raises(Killed):
            run(chain, folder)
        chain.stop_at = None
        kept = (folder / "master.json").read_text() if (folder / "master.json").exists() else None
        assert kept or not chain.nonces, "something was sent without saved keys"
        assert_upgraded(chain, folder, run(chain, folder))
        assert kept in (None, (folder / "master.json").read_text())
        # Once more changes nothing.
        steps = dict(chain.nonces)
        assert_upgraded(chain, folder, run(chain, folder))
        assert chain.nonces == steps


def test_stopping_twice_at_any_step_while_no_block_comes(node, tmp_path):
    """The transaction waits in the pool while the holder runs the command again."""
    for stop in range(0, 60, 3):
        chain, folder = node(), tmp_path / str(stop)
        chain.producing = False
        for limit in (stop, stop):
            chain.steps, chain.stop_at = 0, limit
            try:
                run(chain, folder)
            except Killed:
                pass
        chain.stop_at, chain.producing = None, True
        chain.produce()
        assert_upgraded(chain, folder, run(chain, folder))


def test_a_declined_confirmation_sends_nothing_and_can_continue(node, tmp_path):
    chain = node()
    result = run(chain, tmp_path / "keys", confirm=lambda plan: False)
    assert result["status"] == "saved" and not chain.nonces
    before = (tmp_path / "keys" / "master.json").read_text()
    assert_upgraded(chain, tmp_path / "keys", run(chain, tmp_path / "keys"))
    assert (tmp_path / "keys" / "master.json").read_text() == before


def test_upgrade_poll_waits_at_most_the_remaining_timeout(node, tmp_path, monkeypatch):
    chain = node()
    chain.producing = False
    sleep = asyncio.sleep

    async def bounded_sleep(delay):
        assert 0 <= delay <= 0.05
        await sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", bounded_sleep)
    result = run(chain, tmp_path / "keys", timeout_seconds=0.05, poll_seconds=600)
    assert result["status"] == "pending"


def test_without_a_block_the_result_is_pending_and_the_same_transaction_is_kept(node, tmp_path):
    chain, folder = node(), tmp_path / "keys"
    chain.producing = False
    first, again = run(chain, folder), run(chain, folder)
    assert first["status"] == again["status"] == "pending"
    assert first["tx_hash"] == again["tx_hash"]
    chain.produce()
    assert_upgraded(chain, folder, run(chain, folder))


def test_a_lost_answer_does_not_lose_the_result(node, tmp_path, monkeypatch):
    chain, folder = node(), tmp_path / "keys"

    async def lost(url, prepared, **options):
        await chain.broadcast(url, prepared, **options)
        raise TransportError("the connection broke")

    monkeypatch.setattr(upgrade, "broadcast_tx_wait_async", lost)
    assert_upgraded(chain, folder, run(chain, folder))


def refused(node, folder, code, **options):
    with pytest.raises(upgrade.UpgradeError) as caught:
        run(node, folder, **options)
    assert caught.value.code == code, str(caught.value)
    return str(caught.value)


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ({"network": "xian-other"}, "wrong_network"),
        ({"policy": None}, "not_available"),
        ({"policy": {"version": 1, "transition_chi": 1, "enrollment_open": True}}, "not_available"),
        ({"policy": {"version": 2, "transition_chi": 4096}}, "not_available"),
        ({"policy": OPEN | {"enrollment_open": False}}, "closed"),
        ({"listed": ()}, "not_listed"),
        ({"balance": 8}, "balance_too_low"),
    ],
)
def test_what_cannot_succeed_creates_no_keys(node, tmp_path, options, code):
    chain = node(**options)
    refused(chain, tmp_path / "keys", code)
    assert not (tmp_path / "keys").exists() and not chain.nonces


def test_a_balance_of_exactly_the_price_is_enough(node, tmp_path):
    chain = node(balance=8.192)
    assert run(chain, tmp_path / "keys")["status"] == "completed"
    assert chain.balances[OLD.public_key] == 0


def test_a_node_that_is_behind_is_not_used(node, tmp_path):
    chain = node()
    chain.catching_up = True
    refused(chain, tmp_path / "keys", "node_not_ready")


def test_an_address_that_somebody_upgraded_with_other_keys_is_not_touched(node, tmp_path):
    chain = node()
    run(chain, tmp_path / "first")
    for folder in ("second", "second"):
        assert "other keys" in refused(chain, tmp_path / folder, "already_upgraded")
    assert not (tmp_path / "second").exists()


def test_two_folders_at_once_leave_one_set_of_keys(node, tmp_path):
    chain = node()
    chain.producing = False
    run(chain, tmp_path / "a")
    run(chain, tmp_path / "b")
    chain.producing = True
    chain.produce()
    assert_upgraded(chain, tmp_path / "a", run(chain, tmp_path / "a"))
    refused(chain, tmp_path / "b", "already_upgraded")
    assert chain.nonces[OLD.public_key] == 1


def test_two_runs_in_one_folder_at_once_share_the_first_saved_keys(node, tmp_path):
    """Both find an empty folder. Replaced keys could be those that get committed."""
    chain, folder = node(), tmp_path / "keys"
    chain.producing = False

    async def twice():
        options = {"chain_id": CHAIN, "timeout_seconds": 0.05, "poll_seconds": 0.001}
        steps = (upgrade.upgrade_account(chain, OLD, folder, PASSWORD, **options) for _ in "ab")
        await asyncio.gather(*steps)

    asyncio.run(twice())
    chain.producing = True
    chain.produce()
    assert_upgraded(chain, folder, run(chain, folder))
    assert chain.nonces[OLD.public_key] == 1


def test_keys_on_disk_are_never_replaced(tmp_path):
    keys = OLD.public_key
    first = upgrade._create_master(tmp_path, PASSWORD, CHAIN, keys)
    second = upgrade._create_master(tmp_path, PASSWORD, CHAIN, keys)
    assert first.active["record"] == second.active["record"]


def test_other_daily_keys_in_the_folder_are_not_reported_as_the_new_ones(node, tmp_path):
    chain, folder = node(), tmp_path / "keys"
    run(chain, folder)
    foreign = upgrade._create_master(tmp_path / "other", PASSWORD, CHAIN, OLD.public_key)
    other = HybridWallet(foreign.active).export_active_backup(PASSWORD)
    (folder / "active.json").write_text(other)
    refused(chain, folder, "wrong_folder")
    assert (folder / "active.json").read_text() == other


def test_a_failed_upgrade_keeps_the_keys_and_can_be_repeated(node, tmp_path):
    chain, folder = node(), tmp_path / "keys"

    def spend_first(_plan):
        chain.balances[OLD.public_key] = 1
        return True

    assert "not enough balance" in refused(chain, folder, "failed", confirm=spend_first)
    before = (folder / "master.json").read_text()
    refused(chain, folder, "balance_too_low")
    chain.balances[OLD.public_key] = 10
    assert_upgraded(chain, folder, run(chain, folder))
    assert (folder / "master.json").read_text() == before


def test_a_new_price_replaces_a_transaction_that_never_went_out(node, tmp_path):
    chain, folder = node(), tmp_path / "keys"
    chain.producing = False
    run(chain, folder)
    chain.pool.clear()
    chain.policy, chain.producing = OPEN | {"transition_chi": 4500}, True
    assert run(chain, folder)["status"] == "completed"
    assert json.loads((folder / "upgrade.json").read_text())["payload"]["chi_supplied"] == 4500


def test_a_refusal_by_the_node_is_shown(node, tmp_path):
    chain, folder = node(), tmp_path / "keys"

    def close(_plan):
        chain.policy = OPEN | {"enrollment_open": False}
        return True

    assert "legacy enrollment is unavailable" in refused(chain, folder, "refused", confirm=close)


def test_after_closing_an_upgraded_address_still_finishes(node, tmp_path):
    chain, folder = node(), tmp_path / "keys"
    run(chain, folder)
    (folder / "active.json").unlink()
    chain.policy = OPEN | {"enrollment_open": False}
    assert_upgraded(chain, folder, run(chain, folder))


def test_a_folder_of_another_account_or_password_is_left_alone(node, tmp_path):
    chain, folder = node(listed=(OLD, Wallet("22" * 32))), tmp_path / "keys"
    run(chain, folder, confirm=lambda plan: False)
    before = (folder / "master.json").read_text()
    refused(chain, folder, "wrong_password", password="another long password")
    refused(chain, folder, "wrong_folder", wallet=Wallet("22" * 32))
    other = node(network="xian-other-test")
    refused(other, folder, "wrong_folder", chain_id="xian-other-test")
    assert (folder / "master.json").read_text() == before and not chain.nonces


def test_a_signed_upgrade_without_its_keys_stops_everything(node, tmp_path):
    chain, folder = node(), tmp_path / "keys"
    chain.producing = False
    run(chain, folder)
    (folder / "master.json").unlink()
    assert "master.json" in refused(chain, folder, "backup_missing")
    assert not (folder / "master.json").exists()


def test_a_short_password_is_refused_before_anything_is_written(node, tmp_path):
    refused(node(), tmp_path / "keys", "weak_password", password="short")
    assert not (tmp_path / "keys").exists()


def test_the_folder_is_not_a_link_or_a_file(node, tmp_path):
    (tmp_path / "file").write_text("x")
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    for name in ("file", "link"):
        refused(node(), tmp_path / name, "wrong_folder")


# The addresses that released wallets showed for this public test phrase.
OLD_SCHEMES = {
    # Browser and mobile wallet since June 2026.
    "7e15e2e068cb41b5c4b51dafef23d944aa7d120d362097d1f7c02100da5c2be5",
    # The same wallets before, account 1 and 2.
    Wallet("457c57823c3ba5c795eb91a34b3a666d2bdf7a40bf8154e715dcf687a3ded6ec").public_key,
    Wallet("a40393033de03256f7d4b2c42860464879c6d763febbc89a25989598af246fa7").public_key,
    # HDWallet of xian-py until October 2026.
    "294e9ba64538e04fac537760241ab3d10151a2fdb35cfb567f244689019c8850",
    "7c2e79f3a1701fb2a86a2c24a3fdf8634b7aad80886c0c0a526d44d23fe8e19a",
}


def test_an_old_phrase_gives_every_address_that_old_wallets_made_from_it():
    wallets = upgrade.old_wallets("  " + PHRASE.upper() + "\n")
    assert OLD_SCHEMES <= wallets.keys()
    assert all(address == wallet.public_key for address, wallet in wallets.items())
    assert len(wallets) == 4 * 20
    assert len(upgrade.old_wallets(PHRASE, accounts=3)) == 4 * 3


@pytest.mark.parametrize(
    "text",
    [
        OLD.private_key,
        OLD.private_key.upper() + "\n",
        "0x" + OLD.private_key,
        OLD.private_key + OLD.public_key,
    ],
)
def test_an_old_key_is_read_in_the_forms_wallets_exported(text):
    [(address, wallet)] = upgrade.old_wallets(text).items()
    assert address == OLD.public_key and wallet.private_key == OLD.private_key


@pytest.mark.parametrize(
    "text",
    ["", "11" * 31, OLD.private_key + "22" * 32, "abandon " * 12, "g" * 64, "one two"],
)
def test_a_mistyped_key_or_phrase_is_refused_without_repeating_it(text):
    with pytest.raises(upgrade.UpgradeError) as caught:
        upgrade.old_wallets(text)
    assert caught.value.code == "invalid_key"
    assert not text.strip() or text.strip() not in str(caught.value)


def test_a_phrase_finds_its_listed_address(node):
    wallets = upgrade.old_wallets(PHRASE, accounts=2)
    first, second = list(wallets.values())[1], list(wallets.values())[4]
    find = upgrade.find_listed

    assert asyncio.run(find(node(listed=(first,)), wallets)) is first
    both = node(listed=(first, second))
    with pytest.raises(upgrade.UpgradeError) as caught:
        asyncio.run(find(both, wallets))
    assert caught.value.code == "several_addresses"
    assert first.public_key in str(caught.value) and second.public_key in str(caught.value)
    assert asyncio.run(find(both, wallets, second.public_key)) is second
    with pytest.raises(upgrade.UpgradeError, match="8 addresses"):
        asyncio.run(find(node(listed=()), wallets))
    with pytest.raises(upgrade.UpgradeError) as caught:
        asyncio.run(find(both, wallets, OLD.public_key))
    assert caught.value.code == "wrong_key"
