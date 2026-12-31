"""Move an old Ed25519 address to new keys on a network that lists it.

Such a network accepts one ``enroll`` per listed address. It is signed with the old key
and names the new keys, so losing those keys afterwards loses the account. Everything
therefore starts from one folder: ``master.json``, the encrypted new keys, is on disk and
was opened again before anything is signed. ``upgrade.json`` is the signed transaction.
``active.json`` holds the encrypted keys for daily use.

``upgrade_account`` can stop at any point. Run it again with the same folder: it never makes
a second set of keys there, and because all its transactions name the same keys, the
network accepts only one of them.
"""

import asyncio
import hashlib
import hmac
import os
from fractions import Fraction
from pathlib import Path
from tempfile import NamedTemporaryFile

from xian_py.config import validate_wait_timing
from xian_py.exception import XianException
from xian_py.transaction import (
    broadcast_tx_wait_async,
    canonical_json,
    classify_broadcast_response,
    get_nonce_async,
    prepare_transaction,
)
from xian_py.wallet import Wallet, _load_mnemonic_library, _normalize_bip39_mnemonic

MASTER, SIGNED, ACTIVE = "master.json", "upgrade.json", "active.json"


class UpgradeError(ValueError):
    """Why the upgrade can't go on. ``code`` names the reason for programs."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# --- old keys -------------------------------------------------------------------


def _slip10(seed: bytes, path: tuple[int, ...]) -> str:
    digest = hmac.new(b"ed25519 seed", seed, hashlib.sha512).digest()
    for index in path:
        data = b"\0" + digest[:32] + (index + 0x80000000).to_bytes(4, "big")
        digest = hmac.new(digest[32:], data, hashlib.sha512).digest()
    return digest[:32].hex()


def _phrase_keys(seed: bytes, account: int):
    """The private keys that released wallets derived for one account of a phrase."""
    number = account.to_bytes(4, "big")
    # Browser and mobile wallet, since June 2026 and before.
    yield hashlib.sha256(seed + b"xian-wallet-seed-v2" + number).hexdigest()
    first = seed + b"xian-wallet-seed-v1"
    yield hashlib.sha256(first + number if account else first).hexdigest()
    # HDWallet of this SDK before October 2026, with the paths of its documentation.
    for coin in (0, 734):
        yield _slip10(seed, (44, coin, 0, 0, account))


def _raw_key(text: str) -> Wallet | None:
    """A 32-byte key, or the 64 bytes of key and address that some wallets exported."""
    text = text.lower().removeprefix("0x")
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        return None
    if len(text) not in (64, 128) or len(raw) * 2 != len(text):
        return None
    wallet = Wallet(raw[:32].hex())
    return wallet if raw[32:].hex() in ("", wallet.public_key) else None


def old_wallets(secret: str, accounts: int = 20) -> dict[str, Wallet]:
    """The old addresses that belong to a private key or a recovery phrase."""
    secret = secret.strip()
    if " " not in secret:
        wallet = _raw_key(secret)
        if wallet is not None:
            return {wallet.public_key: wallet}
    else:
        try:
            phrase = _normalize_bip39_mnemonic(secret)
        except ValueError:
            pass
        else:
            seed = _load_mnemonic_library().to_seed(phrase)
            keys = (key for n in range(accounts) for key in _phrase_keys(seed, n))
            return {wallet.public_key: wallet for wallet in map(Wallet, keys)}
    raise UpgradeError(
        "invalid_key",
        "This is not an old private key (64 hex characters) or recovery phrase. Check it for typos.",
    )


async def _is_listed(client, address: str) -> bool:
    return await client.get_state("_accounts", "legacy", address) is True


async def find_listed(client, wallets: dict[str, Wallet], address: str | None = None) -> Wallet:
    """The one wallet whose address the network lists, or the one of ``address``."""
    if address is not None:
        if address not in wallets:
            raise UpgradeError("wrong_key", f"This key or phrase does not belong to {address}.")
        return wallets[address]
    found = [address for address in wallets if await _is_listed(client, address)]
    if len(found) == 1:
        return wallets[found[0]]
    if found:
        raise UpgradeError(
            "several_addresses",
            f"This phrase has {len(found)} old addresses: {', '.join(found)}. "
            "Choose one with its address, and upgrade each of them in its own folder.",
        )
    raise UpgradeError(
        "not_listed",
        f"None of the {len(wallets)} addresses of this key or phrase is listed on this network. "
        "Check that it is the right one.",
    )


# --- files ----------------------------------------------------------------------


def _publish(path: Path, text: str, *, replace: bool = False) -> None:
    """Write a complete owner-only file that survives a power loss, or none."""
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as file:
        try:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
            if replace:
                os.replace(file.name, path)
            else:
                os.link(file.name, path)
        finally:
            Path(file.name).unlink(missing_ok=True)
    if os.name == "nt":
        return  # no handle for folders there
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _check_folder(folder: Path) -> None:
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise UpgradeError("wrong_folder", f"{folder} is not a folder.")
    if (folder / SIGNED).exists() and not (folder / MASTER).exists():
        raise UpgradeError(
            "backup_missing",
            f"{folder} has a signed upgrade, but {MASTER} with its keys is missing. "
            f"Put {MASTER} back first: without it the account would be lost.",
        )


def _open_master(folder: Path, password: str, chain_id: str, address: str):
    """The saved keys of this folder as a draft that can sign, or None."""
    from cryptography.exceptions import InvalidTag

    from xian_py.account_master import SavedMasterDraft

    path = folder / MASTER
    if not path.exists():
        return None
    try:
        draft = SavedMasterDraft(path.read_text(encoding="utf-8"), password)
    except InvalidTag as exc:
        raise UpgradeError("wrong_password", f"The password does not open {path}.") from exc
    if (draft.active["chain_id"], draft.active["sender"]) != (chain_id, address):
        raise UpgradeError("wrong_folder", f"{path} belongs to another account or network.")
    return draft


def _create_master(folder: Path, password: str, chain_id: str, address: str):
    from xian_py.account_master import MasterAccountTransitionDraft

    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    draft = MasterAccountTransitionDraft(chain_id, address, 0, policy_version=2)
    try:
        _publish(folder / MASTER, draft.export_master_backup(password))
    except FileExistsError:
        pass  # a second run made them; the keys on disk count
    return _open_master(folder, password, chain_id, address)


# --- the network ----------------------------------------------------------------


async def _check_network(client, chain_id: str) -> None:
    status = await client.get_node_status()
    if status.network != chain_id:
        raise UpgradeError(
            "wrong_network", f"The node belongs to {status.network}, not to {chain_id}."
        )
    if status.catching_up is not False:
        raise UpgradeError("node_not_ready", "The node is still catching up. Try again later.")


async def _price(client, address: str) -> tuple[int, Fraction, Fraction]:
    """The chi, the price in XIAN and the balance, if this address can upgrade now."""
    from xian_py.hybrid import committed_policy_version

    policy = await client.get_state("_accounts", "policy")
    if policy is None or committed_policy_version(policy) != 2 or "enrollment_open" not in policy:
        raise UpgradeError("not_available", "This network has no upgrade for old addresses.")
    if not policy["enrollment_open"]:
        raise UpgradeError("closed", "The upgrade of old addresses is closed on this network.")
    if not await _is_listed(client, address):
        raise UpgradeError("not_listed", f"{address} is not listed for an upgrade on this network.")
    chi = policy["transition_chi"]
    cost = Fraction(chi, await client.get_state("chi_cost", "S", "value"))
    balance = Fraction(str(await client.get_balance(address)))
    if balance < cost:
        raise UpgradeError(
            "balance_too_low",
            f"The upgrade costs {_xian(cost)} XIAN, and {address} has {_xian(balance)} XIAN.",
        )
    return chi, cost, balance


def _xian(amount: Fraction) -> str:
    whole, rest = divmod(amount.numerator * 10**30 // amount.denominator, 10**30)
    return f"{whole}.{rest:030d}".rstrip("0").rstrip(".")


async def _has_new_keys(client, address: str, draft) -> bool:
    record = await client.get_state("_accounts", "records", address)
    if record is None:
        return False
    if draft is not None and record == draft.active["record"]:
        return True
    raise UpgradeError(
        "already_upgraded",
        f"{address} already has new keys, but other keys than the ones in this folder. "
        "Use the folder or backup of that upgrade.",
    )


async def _receipt(client, tx_hash: str):
    try:
        return await client.get_tx(tx_hash)
    except XianException:
        return None  # not in a block, or the node did not answer


async def _wait(client, address: str, draft, tx_hash: str, timeout: float, poll: float) -> bool:
    """Wait until the new keys are committed. False if nothing is known after the timeout."""
    end = asyncio.get_running_loop().time() + timeout
    while True:
        try:
            if await _has_new_keys(client, address, draft):
                return True
        except XianException:
            pass  # sent is sent: keep asking
        receipt = await _receipt(client, tx_hash)
        if receipt is not None and not receipt.success:
            raise UpgradeError("failed", f"The upgrade failed: {receipt.message}. Run it again.")
        remaining = end - asyncio.get_running_loop().time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(poll, remaining))


async def _broadcast(client, transaction) -> str | None:
    """Send it. Returns why the node refused it, or None if it may be on its way."""
    try:
        reply = await broadcast_tx_wait_async(client.node_url, transaction, session=client.session)
    except (XianException, TimeoutError):
        return None  # the answer is lost, not necessarily the transaction
    outcome = classify_broadcast_response(reply)
    return str(outcome.message) if outcome.admission == "rejected" else None


class _Run:
    """One run of the command. Everything it must remember is in the folder."""

    def __init__(self, client, wallet, folder, password, chain_id):
        self.client, self.wallet, self.folder = client, wallet, folder
        self.password, self.chain_id = password, chain_id
        self.address = wallet.public_key

    async def draft(self):
        draft = _open_master(self.folder, self.password, self.chain_id, self.address)
        self.done = await _has_new_keys(self.client, self.address, draft)
        if draft is None:
            await _price(self.client, self.address)
            draft = _create_master(self.folder, self.password, self.chain_id, self.address)
        return draft

    async def sign(self, draft, confirm):
        """Sign with the current nonce and price. None if the holder does not want to send."""
        chi, cost, balance = await _price(self.client, self.address)
        plan = {
            "address": self.address,
            "chain_id": self.chain_id,
            "balance": _xian(balance),
            "cost": _xian(cost),
            "backup": str(self.folder / MASTER),
        }
        if confirm is not None and not confirm(plan):
            return None
        nonce = await get_nonce_async(
            self.client.node_url, self.address, session=self.client.session
        )
        payload = {
            "chain_id": self.chain_id,
            "sender": self.address,
            "contract": "_accounts",
            "function": "enroll",
            "nonce": nonce,
            "chi_supplied": chi,
            "kwargs": {"record": draft.active["record"]},
        }
        signed = canonical_json(draft.sign(payload, self.wallet.private_key))
        _publish(self.folder / SIGNED, signed, replace=True)
        return prepare_transaction(signed)

    async def saved_transaction(self):
        """The transaction of an earlier run that may still be on its way."""
        path = self.folder / SIGNED
        if not path.exists():
            return None
        transaction = prepare_transaction(path.read_text(encoding="utf-8"))
        if await _receipt(self.client, transaction.tx_hash) is not None:
            return None  # it ran, and the address still has no keys
        return None if await _broadcast(self.client, transaction) else transaction

    async def send(self, draft, confirm):
        # A new transaction names the same keys, so at most one of the two can succeed.
        transaction = await self.saved_transaction()
        if transaction is None:
            transaction = await self.sign(draft, confirm)
            if transaction is None:
                return None
            if refusal := await _broadcast(self.client, transaction):
                raise UpgradeError("refused", f"The network refused the upgrade: {refusal}")
        return transaction.tx_hash

    def save_active(self, draft) -> None:
        from xian_py.hybrid import HybridWallet, decrypt_backup

        path = self.folder / ACTIVE
        if not path.exists():
            _publish(path, HybridWallet(draft.active).export_active_backup(self.password))
        if decrypt_backup(path.read_text(encoding="utf-8"), self.password) != draft.active:
            raise UpgradeError("wrong_folder", f"{path} holds other keys. Move it away.")

    def result(self, status: str, tx_hash: str | None = None) -> dict:
        files = {"master_backup": str(self.folder / MASTER)}
        if status == "completed":
            files["active_backup"] = str(self.folder / ACTIVE)
        return {"status": status, "address": self.address, "tx_hash": tx_hash} | files


def describe(plan: dict) -> str:
    """What a holder has to know before the upgrade is signed."""
    return (
        f"The new keys for {plan['address']} on {plan['chain_id']} are saved in {plan['backup']}.\n"
        "Copy this file to a second place now, and keep the password apart from it. "
        "Without the file or without the password the account is lost.\n"
        f"The upgrade costs {plan['cost']} XIAN of the {plan['balance']} XIAN at this address. "
        "It can't be undone: afterwards the old key or phrase can do nothing on this network."
    )


async def upgrade_account(
    client,
    wallet: Wallet,
    folder: Path,
    password: str,
    *,
    chain_id: str,
    confirm=None,
    timeout_seconds: float = 60,
    poll_seconds: float = 1,
) -> dict:
    """Give the address of ``wallet`` new keys, or go on where an earlier run stopped.

    ``confirm`` gets the plan after the keys are saved and before anything is signed. The
    status is ``completed`` once the network has committed the saved keys, ``saved`` if
    ``confirm`` returned False, or ``pending`` if no result came in time. In both of the
    last cases run it again with the same folder.
    """
    try:
        validate_wait_timing(timeout_seconds, poll_seconds, poll_name="poll_seconds")
    except ValueError as exc:
        raise UpgradeError("invalid_timing", str(exc)) from exc
    folder = Path(folder)
    if len(password) < 12:
        raise UpgradeError("weak_password", "Use a password of at least 12 characters.")
    _check_folder(folder)
    await _check_network(client, chain_id)
    run = _Run(client, wallet, folder, password, chain_id)
    draft = await run.draft()
    tx_hash = None
    if not run.done:
        tx_hash = await run.send(draft, confirm)
        if tx_hash is None:
            return run.result("saved")
        if not await _wait(client, run.address, draft, tx_hash, timeout_seconds, poll_seconds):
            return run.result("pending", tx_hash)
    run.save_active(draft)
    return run.result("completed", tx_hash)
