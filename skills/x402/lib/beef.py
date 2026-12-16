"""A payment's transaction from a public source, checked before it is used.

When the wallet's answer to ``createAction`` is lost, the helper later finds
the payment in the wallet's ``listActions`` (its txid and status), but no
BRC-100 call returns a listed action's transaction bytes: ``listActions``
carries none, and ``listOutputs`` returns whole transactions only for the
wallet's own baskets (MetaNet Client keeps the ``default`` basket, where the
change lands, to itself). So the bytes come from a public source, and
nothing from it is trusted: :func:`atomic_payment` keeps them only if the
bundle parses, the transaction in it hashes to the txid the WALLET named, its
output at the recorded index pays the recorded payee script the quoted
amount, and every ancestor the door needs (back to transactions with a merkle
proof) is in the bundle. The door checks the proofs against the chain.

Formats: BEEF V1 and V2 (BRC-62, BRC-96), Atomic BEEF (BRC-95), BUMP
(BRC-74), as ts-sdk's ``Beef.fromReader`` reads them. The result is Atomic
BEEF V1 holding the payment and only its ancestry, parents first.
"""
from __future__ import annotations

import hashlib
import time

import requests

BEEF_V1 = 0xEFBE0001
BEEF_V2 = 0xEFBE0002
ATOMIC_BEEF = 0x01010101

# A public source of a transaction with its ancestors' proofs: WhatsOnChain
# answers BEEF as hex text.
TX_SOURCE = "https://api.whatsonchain.com/v1/bsv/main/tx/{txid}/beef"
TX_SOURCE_HOST = "api.whatsonchain.com"


class BeefError(ValueError):
    """The bytes are not this payment's transaction in a usable bundle."""


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise BeefError("the bundle ends early")
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def u8(self) -> int:
        return self.take(1)[0]

    def u32(self) -> int:
        return int.from_bytes(self.take(4), "little")

    def varint(self) -> int:
        first = self.u8()
        if first < 0xFD:
            return first
        size = {0xFD: 2, 0xFE: 4, 0xFF: 8}[first]
        return int.from_bytes(self.take(size), "little")


def _varint(n: int) -> bytes:
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + n.to_bytes(2, "little")
    if n <= 0xFFFFFFFF:
        return b"\xfe" + n.to_bytes(4, "little")
    return b"\xff" + n.to_bytes(8, "little")


def txid_of(raw: bytes) -> str:
    """The txid of a serialized transaction: double SHA-256, byte-reversed, hex."""
    return hashlib.sha256(hashlib.sha256(raw).digest()).digest()[::-1].hex()


def _read_tx(r: _Reader) -> dict:
    start = r.pos
    r.take(4)                                           # version
    inputs = []
    for _ in range(r.varint()):
        source = r.take(32)[::-1].hex()
        vout = r.u32()
        r.take(r.varint())                              # unlocking script
        r.take(4)                                       # sequence
        inputs.append((source, vout))
    outputs = []
    for _ in range(r.varint()):
        satoshis = int.from_bytes(r.take(8), "little")
        outputs.append((satoshis, r.take(r.varint()).hex()))
    r.take(4)                                           # lock time
    raw = r.data[start:r.pos]
    return {"txid": txid_of(raw), "raw": raw, "inputs": inputs, "outputs": outputs, "bump": None}


def _read_bump(r: _Reader) -> tuple[bytes, set]:
    """A BUMP's bytes and the transaction hashes at its lowest level."""
    start = r.pos
    r.varint()                                          # block height
    height = r.u8()
    if not 0 < height <= 64:
        raise BeefError("a merkle proof has an impossible tree height")
    leaves = set()
    for level in range(height):
        for _ in range(r.varint()):
            r.varint()                                  # offset
            flags = r.u8()
            if not flags & 1:
                digest = r.take(32)[::-1].hex()
                if level == 0:
                    leaves.add(digest)
    return r.data[start:r.pos], leaves


def parse_beef(data: bytes) -> dict:
    """Read a BEEF (V1, V2 or Atomic). Raises BeefError on anything malformed."""
    r = _Reader(bytes(data))
    version = r.u32()
    atomic = None
    if version == ATOMIC_BEEF:
        atomic = r.take(32)[::-1].hex()
        version = r.u32()
    if version not in (BEEF_V1, BEEF_V2):
        raise BeefError("the bytes are not a BEEF bundle")
    bumps = [_read_bump(r) for _ in range(r.varint())]
    txs = []
    for _ in range(r.varint()):
        if version == BEEF_V2:
            form = r.u8()
            if form == 2:                               # txid only: no bytes to check
                txs.append({"txid": r.take(32)[::-1].hex(), "raw": None, "bump": None})
                continue
            if form not in (0, 1):
                raise BeefError("the bundle has an unknown transaction form")
            bump = r.varint() if form == 1 else None
            tx = _read_tx(r)
        else:
            tx = _read_tx(r)
            bump = r.varint() if r.u8() else None
        if bump is not None and bump >= len(bumps):
            raise BeefError("a transaction names a merkle proof the bundle lacks")
        tx["bump"] = bump
        txs.append(tx)
    if r.pos != len(r.data):
        raise BeefError("the bundle has bytes after its end")
    return {"atomic": atomic, "bumps": bumps, "txs": txs}


def atomic_payment(data: bytes, txid: str, vout: int, locking_script: str,
                   satoshis: int) -> bytes:
    """Check ``data`` carries this payment and cut it to the payment's Atomic BEEF.

    ``txid`` is the wallet's; ``vout``, ``locking_script`` and ``satoshis``
    are the record's. Raises BeefError saying what did not hold.
    """
    beef = parse_beef(data)
    txid = txid.lower()
    if beef["atomic"] is not None and beef["atomic"] != txid:
        raise BeefError(f"the bundle is for transaction {beef['atomic']}, not {txid}")
    full = {tx["txid"]: tx for tx in beef["txs"] if tx["raw"] is not None}
    subject = full.get(txid)
    if subject is None:
        raise BeefError(f"the bundle does not carry transaction {txid}")
    outputs = subject["outputs"]
    if vout >= len(outputs) or outputs[vout][1] != locking_script.lower():
        raise BeefError(f"output {vout} of {txid} does not pay this payment's payee script")
    if outputs[vout][0] != satoshis:
        raise BeefError(f"output {vout} of {txid} pays {outputs[vout][0]} sats, not the "
                        f"{satoshis} quoted")
    # The payment and its ancestry back to proven transactions, parents first.
    parents = {}                    # txid -> the in-bundle parents the door needs
    stack = [subject]
    while stack:
        tx = stack.pop()
        if tx["txid"] in parents:
            continue
        if tx["bump"] is not None:
            if tx["txid"] not in beef["bumps"][tx["bump"]][1]:
                raise BeefError(f"the merkle proof given for {tx['txid']} does not hold it")
            parents[tx["txid"]] = set()
            continue
        parents[tx["txid"]] = {source for source, _ in tx["inputs"]}
        for source in parents[tx["txid"]]:
            if source not in full:
                raise BeefError(f"the bundle lacks {source}, an ancestor the door needs")
            stack.append(full[source])
    # Parents first (Kahn's order); the payment, which nothing here spends, last.
    children = {key: [] for key in parents}
    waiting = {key: len(value) for key, value in parents.items()}
    for key, value in parents.items():
        for source in value:
            children[source].append(key)
    ready = [key for key, count in waiting.items() if count == 0]
    order = []
    while ready:
        key = ready.pop()
        order.append(full[key])
        for child in children[key]:
            waiting[child] -= 1
            if waiting[child] == 0:
                ready.append(child)
    if len(order) != len(parents) or order[-1]["txid"] != txid:
        raise BeefError("the bundle's transactions spend each other in a cycle")
    used = sorted({tx["bump"] for tx in order if tx["bump"] is not None})
    index = {old: new for new, old in enumerate(used)}
    out = [ATOMIC_BEEF.to_bytes(4, "little"), bytes.fromhex(txid)[::-1],
           BEEF_V1.to_bytes(4, "little"), _varint(len(used))]
    out += [beef["bumps"][i][0] for i in used]
    out.append(_varint(len(order)))
    for tx in order:
        out.append(tx["raw"])
        out.append(b"\x00" if tx["bump"] is None else b"\x01" + _varint(index[tx["bump"]]))
    return b"".join(out)


def fetch_beef(txid: str, deadline: float, interval: float = 3.0) -> bytes | None:
    """The transaction's BEEF from the public source, asked every ``interval``
    seconds until ``deadline`` (a transaction just broadcast may not be
    indexed yet; the source may answer 429). None if it never answered.
    """
    url = TX_SOURCE.format(txid=txid)
    while True:
        left = deadline - time.time()
        if left <= 0:
            return None
        try:
            answer = requests.get(url, timeout=max(1.0, min(10.0, left)))
            if answer.status_code == 200:
                try:
                    return bytes.fromhex(answer.text.strip())
                except ValueError:
                    return b""                          # refused by the check, and said
        except requests.RequestException:
            pass
        if time.time() + interval >= deadline:
            return None
        time.sleep(interval)
