"""BRC-29 payment construction and 402 auto-retry flow.

When a BRC-31 authenticated request gets an HTTP 402 response, the server
is requesting payment.  This module:

    1. Parses the 402 response headers for payment requirements.
    2. Derives a payment public key via BRC-42 key derivation.
    3. Builds a P2PKH locking script for that derived key.
    4. Creates a funded transaction via MetaNet Client (``createAction``).
    5. Packages the payment as JSON in the ``x-bsv-payment`` header.
    6. Retries the original request with the payment attached.

Reference implementations:
    - TS SDK: ``AuthFetch.handlePaymentAndRetry()`` + ``createPaymentContext()``
    - Rust:   ``middleware/payment.rs`` ``process_payment()`` (server side)
    - Rust:   ``poc-server/src/lib.rs`` ``handle_paid()`` (server handler)

Protocol:
    The payment JSON sent in the ``x-bsv-payment`` header:
        ``{"derivationPrefix": "...", "derivationSuffix": "...", "transaction": "..."}``
    No ``senderIdentityKey`` field -- identity comes from BRC-31 auth context.
"""

from __future__ import annotations

import json
import os
import base64
import hashlib
import logging
import requests
import time
import shlex
import sys
import tempfile
from pathlib import Path
from email.utils import parsedate_to_datetime

from lib.metanet import get_public_key, create_action, find_actions_paying
from lib.auth_request import authenticated_request
from lib.handshake import get_or_create_session

log = logging.getLogger(__name__)

# Payment key derivation protocol ID.
# Matches the TS SDK AuthFetch.createPaymentContext() exactly:
#   protocolID: [2, '3241645161d8']
# The server (poc-server) internalizes via storage.babbage.systems with
# protocol "wallet payment".  The hex string 3241645161d8 is the protocol
# identifier that the wallet maps to "wallet payment" internally.
PAYMENT_PROTOCOL = [2, "3241645161d8"]

# BRC-29 payment protocol version.  Must match server expectation.
PAYMENT_VERSION = "1.0"

# Maximum number of ordinary retries after the first paid send.
MAX_PAYMENT_ATTEMPTS = 3
PAYMENT_BACKOFF = (2, 5, 10)
MAX_UNAVAILABLE_ATTEMPTS = 6
QUOTE_WINDOW = 300
PENDING_DIR = Path.home() / ".x402" / "pending"

# How long one paid send waits for its answer.  A generation job (an image,
# a video) can run for minutes; a timeout here never makes a new payment, it
# only re-presents the same one, so the wait is long (issue #7).  Override
# with X402_PAID_TIMEOUT (seconds).
PAID_RESPONSE_TIMEOUT = 900

# A served payment's record is closed, not deleted: it moves to
# ~/.x402/closed/ and is kept this long for the caller's own audit (to match
# a wallet history line or a door's receipt to a request).  Thirty days
# outlasts every door's job and status window (24 to 72 hours) and a monthly
# reconciliation, and keeps the folder from growing without bound.
CLOSED_RETENTION_SECONDS = 30 * 24 * 3600

# When the wallet's answer to createAction is lost, the helper looks for the
# payment among this many of the wallet's newest actions, by its payee script.
# (No label is put on the action: MetaNet Client asks the user's permission for
# each new label, and for listing by label.)
WALLET_LOOKBACK = 50

# Signed 503 codes that mean "the same payment will work later".
RETRY_SAME_CODES = (
    "ERR_PAYMENT_UNAVAILABLE",          # claim ledger down (fleet and reference)
    "ERR_HEADER_SERVICE_UNAVAILABLE",   # the door's header service did not answer
)

# What the helper does with each answer to a PRESENTED payment.  One row per
# case, in the order the code tests them.  README.md carries this same table
# (tests/test_one_payment.py compares them).  No row calls createAction.
PAID_ANSWERS = (
    ("No answer (connection error, timeout), or a 5xx or 2xx without a body or a verified signature",
     "Presents the SAME payment again after 2, 5 and 10 s, inside the quote window",
     "kept"),
    ("401",
     "One fresh handshake, then the SAME payment; a 401 after that stops, as the 4xx row below",
     "kept"),
    ("Any 4xx without a verified signature (a proxy's 413, a 401 the fresh handshake did not cure)",
     "Stops. Never pays again; names the txid and the record",
     "kept; `retry-payment` presents the same payment"),
    ("Any 402 (signed or not)",
     "Stops. Never pays again; names the txid and the record",
     "kept; `retry-payment` presents the same payment"),
    ("409, or `ERR_PAYMENT_REPLAYED` (fleet: presented twice; reference: its wallet did not newly accept)",
     "Stops. Tells the caller the payment's state",
     "kept as `replayed-unconfirmed`"),
    ("4xx `ERR_QUOTE_EXPIRED`",
     "Stops",
     "kept as `expired-unclaimed`"),
    ("Signed 503 with `retryable: true`, or `ERR_PAYMENT_UNAVAILABLE`, or `ERR_HEADER_SERVICE_UNAVAILABLE`",
     "Presents the SAME payment again after `Retry-After` (5 s without it), up to six sends",
     "kept"),
    ("Signed 202",
     "Presents the SAME payment again after `Retry-After`, inside the quote window",
     "kept"),
    ("A signed body carrying `refund` or `excessRefund`",
     "Imports the refund into the wallet, then as 200 below",
     "closed; kept open with an `import-refund` command if the import fails"),
    ("Signed 200",
     "Returns the answer",
     "closed: moved to `~/.x402/closed/`, kept 30 days"),
    ("Any other signed status: any other 4xx (400 `ERR_PAYMENT_INVALID`, `ERR_INVALID_PAYMENT`, `ERR_INVALID_DERIVATION_PREFIX`, `ERR_MALFORMED_PAYMENT`, `ERR_PAYMENT_FAILED`; 413; 422 for a script the door declined to judge under its work bound), a 507, another 5xx, 201",
     "Stops. Never pays again; returns the answer and names the txid, the door's code and description, and the record",
     "kept as `terminal-unresolved`"),
)


class Payment(dict):
    """Wire payment fields with local-only transaction metadata."""

    txid: str


# Threshold for switching from header to multipart payment transport.
# When payment JSON exceeds this, we send it as a multipart/form-data body
# part instead of the x-bsv-payment header (BRC-105 multipart transport).
# 8KB gives safe margin under the ~16KB typical header limit.
MULTIPART_THRESHOLD = 8_192


class PaymentError(Exception):
    """Raised when payment construction or submission fails."""
    pass


class PaymentRequired:
    """Parsed 402 response data.

    Attributes:
        satoshis:           Amount required in satoshis.
        derivation_prefix:  Server-generated HMAC nonce for key derivation.
        version:            Payment protocol version (should be "1.0").
    """

    def __init__(
        self,
        satoshis: int,
        derivation_prefix: str,
        version: str = PAYMENT_VERSION,
        transports: list | None = None,
    ):
        self.satoshis = satoshis
        self.derivation_prefix = derivation_prefix
        self.version = version
        self.transports = transports or []

    def supports_multipart(self) -> bool:
        """Whether the server advertises multipart transport support (BRC-105)."""
        return "multipart" in self.transports

    def __repr__(self) -> str:
        return (
            f"PaymentRequired(satoshis={self.satoshis}, "
            f"derivation_prefix={self.derivation_prefix[:16]}..., "
            f"version={self.version!r})"
        )


# ---------------------------------------------------------------------------
# 402 Parsing
# ---------------------------------------------------------------------------


def parse_402_response(response: requests.Response) -> PaymentRequired:
    """Parse payment requirements from a 402 response.

    Reads the BRC-29 payment headers:
        - ``x-bsv-payment-version``
        - ``x-bsv-payment-satoshis-required``
        - ``x-bsv-payment-derivation-prefix``

    Args:
        response: HTTP response with status 402.

    Returns:
        ``PaymentRequired`` with the parsed fields.

    Raises:
        PaymentError: if required headers are missing or invalid.
    """
    # Version check
    version = response.headers.get("x-bsv-payment-version")
    if not version:
        raise PaymentError(
            "402 response is missing x-bsv-payment-version header. "
            "The server may not support BRC-29 payments."
        )
    if version != PAYMENT_VERSION:
        raise PaymentError(
            f"Unsupported payment version: server={version!r}, "
            f"client={PAYMENT_VERSION!r}"
        )

    # Satoshis required
    satoshis_str = response.headers.get("x-bsv-payment-satoshis-required")
    if not satoshis_str:
        raise PaymentError(
            "402 response is missing x-bsv-payment-satoshis-required header."
        )
    try:
        satoshis = int(satoshis_str)
    except ValueError:
        raise PaymentError(
            f"Invalid x-bsv-payment-satoshis-required value: {satoshis_str!r}"
        )
    if satoshis <= 0:
        raise PaymentError(
            f"x-bsv-payment-satoshis-required must be > 0, got {satoshis}"
        )

    # Derivation prefix (server-generated HMAC nonce)
    derivation_prefix = response.headers.get("x-bsv-payment-derivation-prefix")
    if not derivation_prefix:
        raise PaymentError(
            "402 response is missing x-bsv-payment-derivation-prefix header."
        )

    transports_raw = response.headers.get("x-bsv-payment-transports", "")
    transports = [t.strip() for t in transports_raw.split(",") if t.strip()] if transports_raw else []

    payment_req = PaymentRequired(
        satoshis=satoshis,
        derivation_prefix=derivation_prefix,
        version=version,
        transports=transports,
    )
    log.debug("Parsed 402: %s", payment_req)
    return payment_req


# ---------------------------------------------------------------------------
# Cryptographic helpers
# ---------------------------------------------------------------------------


def hash160(data: bytes) -> bytes:
    """Compute RIPEMD160(SHA256(data)).

    This is the standard Bitcoin hash160 used in P2PKH addresses.

    Args:
        data: Raw bytes to hash (typically a compressed public key).

    Returns:
        20-byte hash.
    """
    sha256_digest = hashlib.sha256(data).digest()
    try:
        # Try the C-extension RIPEMD160 first (available on most systems
        # with OpenSSL compiled with legacy algorithms enabled).
        ripemd160 = hashlib.new("ripemd160")
        ripemd160.update(sha256_digest)
        return ripemd160.digest()
    except ValueError:
        # RIPEMD160 not available in hashlib -- this can happen on some
        # Python builds where OpenSSL has RIPEMD160 disabled (FIPS mode
        # or stripped builds).  Fall back to a pure-Python implementation.
        return _ripemd160_pure(sha256_digest)


def _ripemd160_pure(data: bytes) -> bytes:
    """Pure-Python RIPEMD-160 implementation (fallback).

    This is a minimal, correct RIPEMD-160 implementation used only when
    hashlib doesn't have RIPEMD-160 available.  It follows the original
    specification from Hans Dobbertin, Antoon Bosselaers, and Bart Preneel.
    """
    # Initial hash values
    h0 = 0x67452301
    h1 = 0xEFCDAB89
    h2 = 0x98BADCFE
    h3 = 0x10325476
    h4 = 0xC3D2E1F0

    # Constants
    KL = [0x00000000, 0x5A827999, 0x6ED9EBA1, 0x8F1BBCDC, 0xA953FD4E]
    KR = [0x50A28BE6, 0x5C4DD124, 0x6D703EF3, 0x7A6D76E9, 0x00000000]

    # Selection of message word
    RL = [
        0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15,
        7, 4, 13, 1, 10, 6, 15, 3, 12, 0, 9, 5, 2, 14, 11, 8,
        3, 10, 14, 4, 9, 15, 8, 1, 2, 7, 0, 6, 13, 11, 5, 12,
        1, 9, 11, 10, 0, 8, 12, 4, 13, 3, 7, 15, 14, 5, 6, 2,
        4, 0, 5, 9, 7, 12, 2, 10, 14, 1, 3, 8, 11, 6, 15, 13,
    ]
    RR = [
        5, 14, 7, 0, 9, 2, 11, 4, 13, 6, 15, 8, 1, 10, 3, 12,
        6, 11, 3, 7, 0, 13, 5, 10, 14, 15, 8, 12, 4, 9, 1, 2,
        15, 5, 1, 3, 7, 14, 6, 9, 11, 8, 12, 2, 10, 0, 4, 13,
        8, 6, 4, 1, 3, 11, 15, 0, 5, 12, 2, 13, 9, 7, 10, 14,
        12, 15, 10, 4, 1, 5, 8, 7, 6, 2, 13, 14, 0, 3, 9, 11,
    ]

    # Left rotate amounts
    SL = [
        11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8,
        7, 6, 8, 13, 11, 9, 7, 15, 7, 12, 15, 9, 11, 7, 13, 12,
        11, 13, 6, 7, 14, 9, 13, 15, 14, 8, 13, 6, 5, 12, 7, 5,
        11, 12, 14, 15, 14, 15, 9, 8, 9, 14, 5, 6, 8, 6, 5, 12,
        9, 15, 5, 11, 6, 8, 13, 12, 5, 12, 13, 14, 11, 8, 5, 6,
    ]
    SR = [
        8, 9, 9, 11, 13, 15, 15, 5, 7, 7, 8, 11, 14, 14, 12, 6,
        9, 13, 15, 7, 12, 8, 9, 11, 7, 7, 12, 7, 6, 15, 13, 11,
        9, 7, 15, 11, 8, 6, 6, 14, 12, 13, 5, 14, 13, 13, 7, 5,
        15, 5, 8, 11, 14, 14, 6, 14, 6, 9, 12, 9, 12, 5, 15, 8,
        8, 5, 12, 9, 12, 5, 14, 6, 8, 13, 6, 5, 15, 13, 11, 11,
    ]

    MASK = 0xFFFFFFFF

    def _rotl(x, n):
        return ((x << n) | (x >> (32 - n))) & MASK

    def _f(j, x, y, z):
        if j < 16:
            return x ^ y ^ z
        elif j < 32:
            return (x & y) | (~x & MASK & z)
        elif j < 48:
            return (x | ~y & MASK) ^ z
        elif j < 64:
            return (x & z) | (y & ~z & MASK)
        else:
            return x ^ (y | ~z & MASK)

    # Pre-processing: padding
    msg = bytearray(data)
    msg_len = len(data) * 8
    msg.append(0x80)
    while len(msg) % 64 != 56:
        msg.append(0x00)
    msg += msg_len.to_bytes(8, byteorder="little")

    # Process each 512-bit block
    for i in range(0, len(msg), 64):
        block = msg[i:i + 64]
        X = [int.from_bytes(block[j:j + 4], "little") for j in range(0, 64, 4)]

        al, bl, cl, dl, el = h0, h1, h2, h3, h4
        ar, br, cr, dr, er = h0, h1, h2, h3, h4

        for j in range(80):
            rnd = j // 16
            # Left
            t = (al + _f(j, bl, cl, dl) + X[RL[j]] + KL[rnd]) & MASK
            t = (_rotl(t, SL[j]) + el) & MASK
            al = el
            el = dl
            dl = _rotl(cl, 10)
            cl = bl
            bl = t
            # Right
            t = (ar + _f(79 - j, br, cr, dr) + X[RR[j]] + KR[rnd]) & MASK
            t = (_rotl(t, SR[j]) + er) & MASK
            ar = er
            er = dr
            dr = _rotl(cr, 10)
            cr = br
            br = t

        t = (h1 + cl + dr) & MASK
        h1 = (h2 + dl + er) & MASK
        h2 = (h3 + el + ar) & MASK
        h3 = (h4 + al + br) & MASK
        h4 = (h0 + bl + cr) & MASK
        h0 = t

    return b"".join(v.to_bytes(4, "little") for v in [h0, h1, h2, h3, h4])


def build_p2pkh_script(pubkey_hex: str) -> str:
    """Build a P2PKH locking script from a hex public key.

    P2PKH script template:
        OP_DUP OP_HASH160 <20-byte-hash> OP_EQUALVERIFY OP_CHECKSIG
        76     a9          14 {hash160}   88              ac

    Args:
        pubkey_hex: Compressed public key as hex string (66 chars).

    Returns:
        Hex-encoded locking script.

    Raises:
        PaymentError: if the public key format is invalid.
    """
    # Validate pubkey format
    if not pubkey_hex or len(pubkey_hex) != 66:
        raise PaymentError(
            f"Invalid public key length: expected 66 hex chars, "
            f"got {len(pubkey_hex) if pubkey_hex else 0}"
        )
    if pubkey_hex[0:2] not in ("02", "03"):
        raise PaymentError(
            f"Invalid compressed public key prefix: {pubkey_hex[:2]!r}. "
            "Expected '02' or '03'."
        )

    try:
        pubkey_bytes = bytes.fromhex(pubkey_hex)
    except ValueError as e:
        raise PaymentError(f"Invalid hex in public key: {e}") from e

    # hash160 = RIPEMD160(SHA256(pubkey))
    pkh = hash160(pubkey_bytes)
    assert len(pkh) == 20

    # OP_DUP OP_HASH160 OP_PUSH20 <hash160> OP_EQUALVERIFY OP_CHECKSIG
    script = b"\x76\xa9\x14" + pkh + b"\x88\xac"
    return script.hex()


# ---------------------------------------------------------------------------
# Payment construction
# ---------------------------------------------------------------------------


def new_derivation_suffix() -> str:
    """A random base64 derivation suffix, as the TS SDK draws one."""
    return base64.b64encode(os.urandom(32)).decode("ascii")


def payment_locking_script(derivation_prefix: str, derivation_suffix: str,
                           server_identity_key: str) -> str:
    """Derive the BRC-29 payee key and return its P2PKH locking script (hex)."""
    # The TS SDK uses protocolID [2, '3241645161d8'],
    # keyID `${derivationPrefix} ${derivationSuffix}`, counterparty = server key.
    key_id = f"{derivation_prefix} {derivation_suffix}"
    try:
        payment_pubkey = get_public_key(
            protocol_id=PAYMENT_PROTOCOL,
            key_id=key_id,
            counterparty=server_identity_key,
            for_self=False,
        )
    except Exception as e:
        raise PaymentError(f"Failed to derive payment public key: {e}") from e
    log.debug("Derived payment pubkey: %s", payment_pubkey)
    return build_p2pkh_script(payment_pubkey)


def create_payment(
    derivation_prefix: str,
    server_identity_key: str,
    satoshis: int,
    server_url: str = "",
    derivation_suffix: str | None = None,
    locking_script: str | None = None,
    labels: list[str] | None = None,
) -> dict:
    """Create a BRC-29 payment: ONE call to the wallet's ``createAction``.

    Derives a payment key, builds a P2PKH output, creates a transaction
    via the wallet, and packages everything into the payment JSON
    structure expected by the server.  ``paid_request`` journals the
    suffix and script before it calls this; direct callers that
    pass nothing get a fresh suffix, as before.

    Returns:
        Dict with keys ``derivationPrefix``, ``derivationSuffix`` and
        ``transaction`` (base64 Atomic BEEF), plus ``.txid``.

    Raises:
        PaymentError: if key derivation, script building, or tx creation fails.
    """
    if derivation_suffix is None:
        derivation_suffix = new_derivation_suffix()
    log.info(
        "Creating payment: %d sats to %s... (prefix=%s..., suffix=%s)",
        satoshis, server_identity_key[:16], derivation_prefix[:16], derivation_suffix[:8],
    )
    if locking_script is None:
        locking_script = payment_locking_script(
            derivation_prefix, derivation_suffix, server_identity_key)

    description = f"BRC-29 payment: {satoshis} sats"
    if server_url:
        description += f" to {server_url}"

    try:
        result = create_action(
            outputs=[{
                "lockingScript": locking_script,
                "satoshis": satoshis,
                "outputDescription": "BRC-29 payment output",
            }],
            description=description,
            accept_delayed_broadcast=False,
            randomize_outputs=False,
            labels=labels,
        )
    except Exception as e:
        raise PaymentError(f"Failed to create payment transaction: {e}") from e

    txid = result.get("txid", "unknown")
    tx_bytes = result.get("tx")
    if tx_bytes is None:
        raise PaymentError(
            "createAction returned no transaction data. "
            f"Response: {result}"
        )

    log.info("Payment tx created: txid=%s, size=%d bytes", txid, len(tx_bytes))
    tx_b64 = base64.b64encode(tx_bytes).decode("ascii")
    # camelCase keys to match the server; no senderIdentityKey (BRC-31 carries it).
    payment = Payment({
        "derivationPrefix": derivation_prefix,
        "derivationSuffix": derivation_suffix,
        "transaction": tx_b64,
    })
    payment.txid = txid
    return payment


# ---------------------------------------------------------------------------
# Multipart body construction (BRC-105 multipart transport)
# ---------------------------------------------------------------------------


def build_multipart_body(
    payment_json: str,
    original_body: bytes | str | None = None,
    original_content_type: str | None = None,
) -> tuple[bytes, str]:
    """Build a multipart/form-data body for BRC-105 multipart payment transport.

    Returns (body_bytes, content_type_header_value).
    """
    boundary = f"----BsvPayment{os.urandom(8).hex()}"
    parts = []

    # Part 1: x-bsv-payment
    parts.append(f"--{boundary}\r\n")
    parts.append('Content-Disposition: form-data; name="x-bsv-payment"\r\n')
    parts.append("Content-Type: application/json\r\n")
    parts.append("\r\n")
    parts.append(payment_json)
    parts.append("\r\n")

    # Part 2: body (if present)
    if original_body is not None:
        body_bytes = (
            original_body.encode("utf-8")
            if isinstance(original_body, str)
            else original_body
        )
        if len(body_bytes) > 0:
            ct = original_content_type or "application/octet-stream"
            parts.append(f"--{boundary}\r\n")
            parts.append('Content-Disposition: form-data; name="body"\r\n')
            parts.append(f"Content-Type: {ct}\r\n")
            parts.append("\r\n")
            # Flush text parts first, then append binary body
            text_so_far = "".join(parts).encode("utf-8")
            result = text_so_far + body_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
            content_type = f"multipart/form-data; boundary={boundary}"
            return result, content_type

    # Closing boundary (no body part case)
    parts.append(f"--{boundary}--\r\n")
    result = "".join(parts).encode("utf-8")
    content_type = f"multipart/form-data; boundary={boundary}"
    return result, content_type


# ---------------------------------------------------------------------------
# High-level paid request
# ---------------------------------------------------------------------------


def _recovery_command(path: Path, command: str) -> str:
    helper = Path(__file__).resolve().parents[1] / "scripts" / "brc31_helpers.py"
    return shlex.join([sys.executable, str(helper), command, str(path)])


def _closed_dir() -> Path:
    return PENDING_DIR.parent / "closed"


def _paid_timeout() -> float:
    try:
        return max(1.0, float(os.environ.get("X402_PAID_TIMEOUT", PAID_RESPONSE_TIMEOUT)))
    except ValueError:
        return PAID_RESPONSE_TIMEOUT


def _save_pending(record: dict, path: Path | None = None) -> Path:
    """Persist payment bytes and request before sending, readable only by the payer."""
    path = path or PENDING_DIR / (record["txid"] + ".json")
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".payment-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path


def _close_record(record: dict, path: Path, state: str, status: int | None = None) -> Path | None:
    """Move a finished record out of pending/, keeping it for the audit window."""
    closed = _closed_dir()
    try:
        closed.mkdir(parents=True, exist_ok=True, mode=0o700)
        record.update(state=state, closed_at=time.time(), closed_status=status)
        target = _save_pending(record, closed / path.name)
        path.unlink(missing_ok=True)
        return target
    except OSError as exc:
        log.warning("Could not close payment record %s: %s", path, exc)
        path.unlink(missing_ok=True)
        return None


def prune_closed(now: float | None = None) -> int:
    """Delete closed records older than CLOSED_RETENTION_SECONDS. Returns the count."""
    closed = _closed_dir()
    if not closed.is_dir():
        return 0
    now = time.time() if now is None else now
    removed = 0
    for entry in closed.glob("*.json"):
        try:
            if now - json.loads(entry.read_text()).get("closed_at", now) > CLOSED_RETENTION_SECONDS:
                entry.unlink()
                removed += 1
        except (OSError, ValueError):
            continue
    return removed


def _state(response, record: dict, path: Path, message: str) -> None:
    """Attach the payment's state to a returned response, for the caller."""
    response.payment_state = {
        "txid": record.get("txid"), "state": record.get("state", "presented"),
        "record": str(path), "message": message,
    }


def _expired_unclaimed(record: dict, path: Path, code=None, server_message=None) -> PaymentError:
    message = (
        "the quote expired; the server may not have claimed this payment; "
        "the sats are yours if no service was delivered: keep this file; "
        "recover with the server operator using this saved payment and the refund path "
        "or a later receipt query; import returned refund data with import-refund."
    )
    record.update(state="expired-unclaimed", terminal_at=time.time(),
                  server_code=code, server_message=server_message,
                  recovery_message=message)
    _save_pending(record, path)
    error = PaymentError(f"Payment {record['txid']}: {message} Saved payment: {path}.")
    log.error("%s", error)
    return error


def _replayed(record: dict, path: Path, status: int, code, server_message) -> PaymentError:
    message = (
        f"the door answered HTTP {status} {code or ''}".rstrip() + ": it will not take this payment "
        "on this send. Either an earlier send of this same payment was taken (its answer was lost: "
        "for a job, poll the door's status route; any refund comes there), or the door's wallet did "
        "not accept it (the reference door's 409). No new payment was made, and none will be. "
        "Keep this file: it holds the txid, derivation prefix and suffix the operator needs "
        "to find the payment or refund it."
    )
    record.update(state="replayed-unconfirmed", terminal_at=time.time(), server_code=code,
                  server_status=status, server_message=server_message, recovery_message=message)
    _save_pending(record, path)
    error = PaymentError(f"Payment {record['txid']}: {message} Saved payment: {path}.")
    log.error("%s", error)
    return error


def _unresolved(record: dict, path: Path, reason: str) -> PaymentError:
    message = f"Payment {record['txid']}: {reason}. Saved payment: {path}. "
    if time.time() >= record["expires_at"]:
        return _expired_unclaimed(record, path, record.get("server_code"),
                                  record.get("server_message"))
    elif record.get("state") == "terminal-unresolved":
        message += record["recovery_message"]
    else:
        message += f"Retry the same payment by hand: {_recovery_command(path, 'retry-payment')}"
    log.error(message)
    return PaymentError(message)


def import_refund(path: str | Path) -> dict:
    """Import a saved response's refund without sending another paid request."""
    from lib.metanet import get_identity_key
    from lib.refund import parse_refund, process_refund
    path = Path(path).expanduser()
    record = json.loads(path.read_text())
    if record["identity_key"] != get_identity_key():
        raise PaymentError("Use the wallet identity that created this payment to import its refund.")
    if record.get("refund_imported"):
        return {"accepted": True, "already_imported": True}
    refund = parse_refund(json.loads(base64.b64decode(record["response"]["body"])))
    if refund is None:
        raise PaymentError("Saved response has no importable refund.")
    result = process_refund(refund)
    if not result.get("accepted", False):
        raise PaymentError("Wallet did not accept refund; saved response retained.")
    # Preserve the delivered response after import, but mark it as complete.
    record["refund_imported"] = True
    _save_pending(record, path)
    return result


def _send_pending(record: dict, path: Path, max_retries: int) -> requests.Response:
    """Re-sign the same payment and body, without ever asking for another quote.

    Implements PAID_ANSWERS.  Nothing here can reach createAction.
    """
    body = base64.b64decode(record["body"]) if record["body"] is not None else None
    sign_whole = bool(record.get("sign_whole_multipart_content_type", False))
    last_error = "quote window expired"
    retry_after = None
    ordinary_retries = 0
    unavailable_attempts = 0
    unavailable_retry = False
    first_send = True
    retry_limit = min(max(0, max_retries), len(PAYMENT_BACKOFF))
    while True:
        if not first_send:
            if not unavailable_retry:
                if ordinary_retries >= retry_limit:
                    break
                ordinary_retries += 1
            delay = retry_after if retry_after is not None else PAYMENT_BACKOFF[ordinary_retries - 1]
            if retry_after is not None:
                delay = min(delay, max(0, record["expires_at"] - time.time()))
                time.sleep(delay)
                retry_after = None
            elif time.time() + delay >= record["expires_at"]:
                break
            else:
                time.sleep(delay)
        first_send = False
        unavailable_retry = False
        remaining = record["expires_at"] - time.time()
        if remaining <= 0:
            break
        try:
            response = authenticated_request(
                method=record["method"], url=record["url"],
                headers=dict(record["headers"]), body=body,
                timeout=_paid_timeout(),
                _deadline=record["expires_at"],
                sign_whole_multipart_content_type=sign_whole,
            )
        except Exception as exc:
            # The wallet has already broadcast. Local signing failures must
            # also retain the journal and can never restart payment creation.
            last_error = f"paid request failed ({type(exc).__name__})"
            continue
        if not response.content or getattr(response, "signature_verdict", None) != "signed":
            if 400 <= response.status_code < 500:
                # Any 4xx stops, signed or not (a 401 here survived the one fresh
                # handshake). The record stays open for retry-payment by hand.
                raise _unresolved(record, path, f"paid request returned unsigned HTTP "
                                  f"{response.status_code}; no new payment created")
            last_error = "paid response missing a body or verified BRC-104 signature"
            continue
        # Only verified claim codes can establish a claimed payment outcome.
        try:
            parsed = response.json()
        except ValueError:
            parsed = None
        code = parsed.get("code") if isinstance(parsed, dict) else None
        server_message = (parsed.get("message", parsed.get("description"))
                          if isinstance(parsed, dict) else None)
        if 400 <= response.status_code < 500 and code == "ERR_QUOTE_EXPIRED":
            raise _expired_unclaimed(record, path, code, server_message)
        if response.status_code == 409 or (
                400 <= response.status_code < 500 and code == "ERR_PAYMENT_REPLAYED"):
            raise _replayed(record, path, response.status_code, code, server_message)
        if response.status_code == 402:
            raise _unresolved(record, path, "paid request returned HTTP 402; no new payment created")
        unavailable = response.status_code == 503 and isinstance(parsed, dict) and (
            code in RETRY_SAME_CODES or parsed.get("retryable") is True
        )
        if response.status_code == 202 or unavailable:
            last_error = "payment unavailable" if unavailable else "payment outcome still pending"
            if unavailable:
                unavailable_attempts += 1
                if unavailable_attempts >= MAX_UNAVAILABLE_ATTEMPTS:
                    break
                unavailable_retry = True
            try:
                retry_after = max(0, int(response.headers.get("Retry-After", "5")))
            except ValueError:
                retry_after = 5
            continue
        # Keep a journal when a refund cannot be imported, so it can be recovered.
        from lib.refund import parse_refund, process_refund
        refund = parse_refund(parsed) if isinstance(parsed, dict) else None
        if refund:
            try:
                result = process_refund(refund)
                if not result.get("accepted", False):
                    raise PaymentError("Wallet did not accept refund")
                response.refund_result = {
                    "processed": True, "accepted": True,
                    "satoshis": refund.satoshis, "txid": refund.txid,
                }
            except Exception as exc:
                record["response"] = {
                    "status": response.status_code, "headers": dict(response.headers),
                    "body": base64.b64encode(response.content).decode("ascii"),
                }
                command = _recovery_command(path, "import-refund")
                error = f"refund internalization failed ({type(exc).__name__})"
                try:
                    _save_pending(record, path)
                except OSError:
                    # Return the response even if the disk has become unwritable.
                    print("Could not save refund response. Recovery JSON: " +
                          json.dumps(record), file=sys.stderr)
                    error += "; response save failed; recovery JSON printed to stderr"
                response.refund_result = {
                    "processed": False, "error": error,
                    "path": str(path), "command": command,
                }
                log.error("Payment %s: %s. Saved response: %s. Import by hand: %s",
                          record["txid"], error, path, command)
                _state(response, record, path, error)
                return response
        if response.status_code == 200 or refund:
            state = "refunded" if refund else "delivered"
            closed = _close_record(record, path, state, response.status_code)
            _state(response, record, closed or path, f"payment {state}; record closed")
        else:
            record.update(state="terminal-unresolved", terminal_at=time.time(),
                          recovery_message="The server did not confirm delivery or refund; keep this file "
                          "and contact the server operator for recovery through the refund path or a later receipt query.",
                          server_code=code, server_status=response.status_code,
                          server_message=server_message)
            _save_pending(record, path)
            said = " ".join(str(x) for x in (code, server_message) if x)
            error = _unresolved(record, path, f"returned signed HTTP {response.status_code}"
                                + (f" ({said})" if said else "") + "; no new payment created")
            _state(response, record, path, str(error))
        return response
    raise _unresolved(record, path, f"identical-payment retries exhausted: {last_error}")


# ---------------------------------------------------------------------------
# The record written BEFORE the wallet is asked to pay
# ---------------------------------------------------------------------------

_SPENT_STATUSES = {"completed", "unproven", "sending", "unprocessed"}


def _ask_wallet(record: dict) -> str:
    """Ask the wallet (listActions, matched by the payee script) what it did. Read-only.

    Updates ``record`` and returns one line saying what is known.
    """
    try:
        actions = find_actions_paying(record["locking_script"], WALLET_LOOKBACK)
    except Exception as exc:
        record.update(wallet_asked_at=time.time(), wallet_answer="unavailable")
        return (f"the wallet could not be asked what it did ({type(exc).__name__}); "
                "whether it made this payment is UNKNOWN")
    record.update(wallet_asked_at=time.time())
    if not actions:
        record.update(wallet_answer="none")
        return (f"none of the wallet's {WALLET_LOOKBACK} newest actions pays this payment's "
                "script: it made no payment")
    action = actions[0]
    txid = action.get("txid")
    status = action.get("status", "unknown")
    record.update(wallet_answer="found", txid=txid, wallet_status=status,
                  wallet_actions=len(actions))
    spent = ("its inputs are spent and the payment output pays the door's derived key"
             if status in _SPENT_STATUSES else "it was not broadcast")
    return (f"the wallet made payment {txid} (status {status}; {spent}), but its answer was lost "
            "before the transaction reached the helper, so it was never presented to the door")


def _wallet_failed(record: dict, path: Path, exc: Exception) -> PaymentError:
    """createAction raised. Never call it again for this request: ask, record, stop."""
    cause = exc.__cause__ if exc.__cause__ is not None else exc
    answered = bool(getattr(cause, "answered", False))
    finding = _ask_wallet(record)
    if answered and record.get("wallet_answer") == "none":
        # The wallet refused and confirms it made nothing: nothing to recover.
        record["wallet_error"] = str(cause)[:300]
        _close_record(record, path, "wallet-refused")
        return PaymentError(f"Failed to create payment transaction: {cause}. "
                            "The wallet refused and made no payment.")
    record.update(state="wallet-answer-lost", wallet_error=str(cause)[:300],
                  terminal_at=time.time())
    known = (f"{record['satoshis']} sats to {record['server']} under derivation prefix "
             f"{record['derivationPrefix']} and suffix {record['derivationSuffix']} "
             f"(payee key derived from the server key {record['server_identity_key']}; "
             f"payee script {record['locking_script']})")
    message = (f"Failed to create payment transaction: the wallet's answer was lost ({cause}); "
               f"{finding}. No second payment will be made for this request. The record of what "
               f"was asked holds {known}. Record: {path}. Ask the wallet again, without paying: "
               f"{_recovery_command(path, 'retry-payment')}")
    record["recovery_message"] = message
    try:
        _save_pending(record, path)
    except OSError:
        print("Payment intent recovery JSON: " + json.dumps(record), file=sys.stderr)
    log.error(message)
    return PaymentError(message)


def _recheck_intent(record: dict, path: Path) -> PaymentError:
    """retry-payment on a record whose wallet answer was lost: ask again, never pay."""
    finding = _ask_wallet(record)
    record["recovery_message"] = (
        f"{finding}. This record never carried a transaction, so it cannot be presented; "
        "nothing was or will be paid again for this request. If the wallet made the payment, "
        "the door's operator can take it with the txid, derivation prefix and suffix in this file.")
    _save_pending(record, path)
    return PaymentError(f"Request {record['request_id']}: {record['recovery_message']} Record: {path}.")


def retry_payment(path: str | Path) -> requests.Response:
    """Replay a saved request using the original wallet, without making a payment."""
    from lib.metanet import get_identity_key
    path = Path(path).expanduser()
    record = json.loads(path.read_text())
    if record["identity_key"] != get_identity_key():
        raise PaymentError("Use the wallet identity that created this payment to retry it.")
    if "payment" not in record:
        raise _recheck_intent(record, path)
    if record.get("state") in ("expired-unclaimed", "terminal-unresolved", "replayed-unconfirmed"):
        raise PaymentError(
            f"Payment {record['txid']}: {record['recovery_message']} Saved payment: {path}.")
    if "response" in record:
        raise PaymentError(
            f"Payment {record['txid']}: response already saved at {path}; "
            f"import its refund by hand: {_recovery_command(path, 'import-refund')}")
    return _send_pending(record, path, MAX_PAYMENT_ATTEMPTS)


def paid_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | str | None = None,
    max_payment_attempts: int = MAX_PAYMENT_ATTEMPTS,
) -> requests.Response:
    """Pay a verified quote at most once; re-present that same payment within bounded budgets.

    Before the wallet is asked to pay, the helper writes what it is about to
    pay (request id, server, derivation prefix and suffix, satoshis, payee
    script) to ``~/.x402/pending/<request id>.json``.  When the wallet answers,
    the transaction joins the record (renamed ``<txid>.json``).  If the
    wallet's answer is lost, the helper asks the wallet what it did (its newest
    actions, matched by the payment's unique payee script),
    records that, and stops: no path calls ``createAction`` twice for one
    request.  Answers to the presented payment follow ``PAID_ANSWERS``.

    ``max_payment_attempts`` limits ordinary re-sends after the first paid
    send.  Signed retryable 503s have a separate six-attempt budget.  All
    sends must begin within five minutes of the quote; each send waits up to
    ``X402_PAID_TIMEOUT`` seconds (default 900) for its answer.
    """
    from urllib.parse import urlparse
    from lib.headers import sign_whole_multipart_content_type

    headers = {k.lower(): v for k, v in (headers or {}).items()}
    # Normalize once, then preserve exactly these bytes for every send and replay.
    if isinstance(body, str):
        try:
            body = json.dumps(json.loads(body), separators=(",", ":"))
        except ValueError:
            pass
        body = body.encode("utf-8")
    if body is not None:
        headers.setdefault("content-type", "application/json")
    response = authenticated_request(method=method, url=url, headers=dict(headers), body=body)
    quote_time = time.time()
    if response.status_code != 402 or response.signature_verdict != "signed":
        return response
    payment_req = parse_402_response(response)
    if response.headers.get("Date"):
        try:
            server_time = parsedate_to_datetime(response.headers["Date"]).timestamp()
            if quote_time - 60 <= server_time <= quote_time:
                quote_time = server_time
        except (ValueError, TypeError, OverflowError):
            pass
    expires_at = quote_time + QUOTE_WINDOW
    parsed_url = urlparse(url)
    server_base = f"{parsed_url.scheme}://{parsed_url.netloc}"
    session = get_or_create_session(server_base)
    PENDING_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        prune_closed()
    except Exception:
        pass
    if time.time() >= expires_at:
        raise PaymentError("Quote expired before payment creation; no payment created.")

    # 1. Decide everything the payment will be, and write it down, BEFORE the wallet pays.
    request_id = os.urandom(16).hex()
    suffix = new_derivation_suffix()
    locking_script = payment_locking_script(
        payment_req.derivation_prefix, suffix, session.server_identity_key)
    sign_whole = sign_whole_multipart_content_type()
    record = {
        "request_id": request_id, "state": "creating", "created_at": time.time(),
        "url": url, "method": method, "server": server_base,
        "server_identity_key": session.server_identity_key,
        "identity_key": session.client_identity_key, "expires_at": expires_at,
        "derivationPrefix": payment_req.derivation_prefix, "derivationSuffix": suffix,
        "satoshis": payment_req.satoshis, "locking_script": locking_script,
        "headers": headers, "body": base64.b64encode(body).decode("ascii") if body is not None else None,
        "body_sha256": hashlib.sha256(body or b"").hexdigest(),
        "sign_whole_multipart_content_type": sign_whole,
    }
    intent_path = PENDING_DIR / f"{request_id}.json"
    try:
        _save_pending(record, intent_path)
    except OSError as exc:
        raise PaymentError(f"Could not write the payment record before paying; "
                           f"no payment created: {exc}") from exc

    # 2. The one wallet call that pays.  Never repeated for this request.
    try:
        payment = create_payment(payment_req.derivation_prefix, session.server_identity_key,
                                 payment_req.satoshis, server_base, derivation_suffix=suffix,
                                 locking_script=locking_script)
    except PaymentError as exc:
        raise _wallet_failed(record, intent_path, exc) from exc

    # 3. The transaction joins the record, which is renamed by txid.
    payment_json = json.dumps(payment, separators=(",", ":"))
    original_body = body
    if len(payment_json) > MULTIPART_THRESHOLD and payment_req.supports_multipart():
        body, headers["content-type"] = build_multipart_body(
            payment_json, body, headers.get("content-type"))
    else:
        headers["x-bsv-payment"] = payment_json
    record.update({
        "txid": payment.txid, "payment": payment, "state": "presenting",
        "headers": headers, "body": base64.b64encode(body).decode("ascii") if body is not None else None,
        "body_sha256": hashlib.sha256(original_body or b"").hexdigest(),
    })
    try:
        path = _save_pending(record)
    except OSError as exc:
        print(f"Payment {payment.txid} recovery JSON: {payment_json}", file=sys.stderr)
        raise PaymentError(f"Payment {payment.txid}: could not save recovery file: {exc}. "
                           f"The record of what was asked stays at {intent_path}.") from exc
    intent_path.unlink(missing_ok=True)
    return _send_pending(record, path, max_payment_attempts)


# ---------------------------------------------------------------------------
# CLI smoke test
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    import sys

    logging.basicConfig(
        level=logging.DEBUG,
        format="%(name)s %(levelname)s: %(message)s",
    )

    # Quick test: parse a mock 402, build a P2PKH script
    print("=== hash160 test ===")
    # Known test vector: hash160 of 0x00 should be a specific value
    test_hash = hash160(b"\x00")
    print(f"hash160(0x00) = {test_hash.hex()}")
    assert len(test_hash) == 20

    print("\n=== P2PKH script test ===")
    # Use a dummy compressed pubkey for testing
    dummy_pubkey = "02" + "ab" * 32
    script = build_p2pkh_script(dummy_pubkey)
    print(f"P2PKH script for {dummy_pubkey[:16]}...: {script}")
    assert script.startswith("76a914")
    assert script.endswith("88ac")
    assert len(script) == 50  # 25 bytes * 2 hex chars

    print("\n=== All local tests passed ===")

    if len(sys.argv) > 1 and sys.argv[1] == "--live":
        # Live test against poc-server's /paid endpoint
        print("\n=== Live test: paid_request to poc-server ===")
        poc_url = "https://poc-server.dev-a3e.workers.dev/paid"
        try:
            resp = paid_request("POST", poc_url)
            print(f"Response: HTTP {resp.status_code}")
            print(f"Headers: {dict(resp.headers)}")
            print(f"Body: {resp.text[:500]}")
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
