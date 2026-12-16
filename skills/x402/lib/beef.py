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


# Checking a bundle's merkle proofs may take at most this many double SHA-256
# hashes in all; a bundle that needs more is refused as a bad bundle.  A real
# payment's ancestry needs a few thousand (about one per level per transaction).
MAX_PROOF_HASHES = 100_000


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0
        self.hashes = 0                                 # proof hashes spent on this bundle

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


def _hash2(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(left + right).digest()).digest()


def _read_bump(r: _Reader) -> tuple[bytes, set]:
    """A BUMP's bytes and the transaction hashes at its lowest level.

    Every hash at the lowest level must compute, through the path, to ONE
    root (as ts-sdk's ``MerklePath`` requires); the door checks that root
    against the chain.
    """
    start = r.pos
    r.varint()                                          # block height
    height = r.u8()
    if not 0 < height <= 64:
        raise BeefError("a merkle proof has an impossible tree height")
    levels = []                                         # offset -> hash (None: duplicate)
    for _ in range(height):
        level = {}
        for _ in range(r.varint()):
            offset = r.varint()
            flags = r.u8()
            level[offset] = None if flags & 1 else r.take(32)
        levels.append(level)

    known: dict = {}

    def hash2(left: bytes, right: bytes) -> bytes:
        r.hashes += 1
        if r.hashes > MAX_PROOF_HASHES:
            raise BeefError(f"the bundle's merkle proofs need more than {MAX_PROOF_HASHES} hashes")
        return _hash2(left, right)

    def node(at: int, offset: int):
        """(found, hash) at this level: given, or computed once from the level below."""
        if offset in levels[at]:
            return True, levels[at][offset]
        if at == 0:
            return False, None
        if (at, offset) not in known:
            found, left = node(at - 1, offset * 2)
            if found and left is not None:
                found, right = node(at - 1, offset * 2 + 1)
            else:
                found = False
            known[at, offset] = ((True, hash2(left, left if right is None else right))
                                 if found else (False, None))
        return known[at, offset]

    roots = set()
    for offset, leaf in levels[0].items():
        if leaf is None:
            continue
        work = leaf
        for at in range(height):
            sibling = (offset >> at) ^ 1
            found, other = node(at, sibling)
            if not found:
                if height == 1 and len(levels[0]) == 1:
                    break                               # a block of one transaction
                raise BeefError("a merkle proof lacks a hash its path needs")
            other = work if other is None else other
            work = hash2(work, other) if sibling & 1 else hash2(other, work)
        roots.add(work)
    if len(roots) > 1:
        raise BeefError("a merkle proof's paths do not compute to one root")
    leaves = {leaf[::-1].hex() for leaf in levels[0].values() if leaf is not None}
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


# The most the source may send for one transaction's bundle, as hex text.
# A payment spending fresh change can carry a few unconfirmed ancestors; this
# is far above any payment this helper makes, and keeps a source from filling
# memory.
MAX_BEEF_TEXT = 8 * 1024 * 1024


def _ask_source(url: str, timeout: float, out: dict) -> None:
    """One GET: no redirect followed, the body read up to MAX_BEEF_TEXT."""
    try:
        answer = requests.get(url, timeout=timeout, allow_redirects=False, stream=True)
        try:
            if answer.status_code != 200:
                out["status"] = answer.status_code
                return
            text = bytearray()
            for chunk in answer.iter_content(65536):
                text += chunk
                if len(text) > MAX_BEEF_TEXT:
                    out["too_big"] = True
                    return
            out["text"] = bytes(text)
        finally:
            close = getattr(answer, "close", None)
            if close:
                close()
    except requests.RequestException:
        out["status"] = None


def fetch_beef(txid: str, deadline: float, interval: float = 3.0) -> bytes | None:
    """The transaction's BEEF from the public source, asked every ``interval``
    seconds until ``deadline`` (a transaction just broadcast may not be
    indexed yet; the source may answer 429). None if it never answered.

    ``deadline`` bounds the whole call, not each read: a source that trickles
    bytes is left behind when it passes.  A redirect is never followed (it
    ends the asking); an answer over MAX_BEEF_TEXT raises BeefError.
    """
    import threading
    url = TX_SOURCE.format(txid=txid)
    while True:
        left = deadline - time.time()
        if left <= 0:
            return None
        out: dict = {}
        worker = threading.Thread(target=_ask_source, args=(url, max(0.5, min(10.0, left)), out),
                                  daemon=True)
        worker.start()
        worker.join(max(0.0, deadline - time.time()))
        if worker.is_alive():
            return None                                 # the quote ended mid-answer
        if out.get("too_big"):
            raise BeefError(f"the source's answer is larger than {MAX_BEEF_TEXT} bytes")
        if "text" in out:
            try:
                return bytes.fromhex(out["text"].decode("ascii", "replace").strip())
            except ValueError:
                return b""                              # refused by the check, and said
        status = out.get("status")
        if isinstance(status, int) and 300 <= status < 400:
            return None                                 # never followed
        if time.time() + interval >= deadline:
            return None
        time.sleep(interval)
