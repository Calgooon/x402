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

Protocol:
    The payment JSON sent in the ``x-bsv-payment`` header:
        ``{"derivationPrefix": "...", "derivationSuffix": "...", "transaction": "..."}``
    No ``senderIdentityKey`` field -- identity comes from BRC-31 auth context.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import base64
import calendar
import hashlib
import logging
import requests
import time
import shlex
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple
from email.utils import parsedate_to_datetime
import re

from lib.metanet import get_public_key, create_action, find_actions_paying, scan_actions, scan_actions_paying  # noqa: F401
from lib.auth_request import authenticated_request, QuoteWindowClosed
from lib.handshake import get_or_create_session
from lib.channels import (QUOTE_LIMIT, Unwritten, _quoted, capital, checked, fmt,  # noqa: F401
                          joined, own, say)

log = logging.getLogger(__name__)

# Payment key derivation protocol ID.
# Matches the TS SDK AuthFetch.createPaymentContext() exactly:
#   protocolID: [2, '3241645161d8']
# A door internalizes the payment into its wallet with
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
# A run waits this long for another run of the same request to write its record.
REQUEST_LOCK_WAIT = 120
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
    "ERR_PAYMENT_UNAVAILABLE",          # claim ledger down (x402agency.com doors and the reference)
    "ERR_HEADER_SERVICE_UNAVAILABLE",   # the door's header service did not answer
)

# Statuses that mean "the same payment, later", signed or not.
RETRY_SAME_STATUSES = (408, 429)

# What the helper does with each answer to a PRESENTED payment.  One row per
# case, in the order the code tests them.  README.md carries this same table
# (tests/test_one_payment.py compares them).  No row calls createAction.
# The quote window bounds when a send STARTS, never how long its answer takes.
PAID_ANSWERS = (
    ('No answer (connection error, timeout), or a 5xx or 2xx without a body or a verified signature',
     'Presents the SAME payment again after 2, 5 and 10 s while the quote window is open; a send that started inside the window and got no answer is presented once more even if the window has since closed',
     'kept'),
    ('A redirect (any 3xx, signed or not)',
     'Stops. A paid send never follows a redirect; names the target',
     'kept; `retry-payment` presents the same payment while the window is open'),
    ('408 or 429 (signed or not), or a signed 503 with `retryable: true`, `ERR_PAYMENT_UNAVAILABLE` or `ERR_HEADER_SERVICE_UNAVAILABLE` (`retryable` is read on a 503 only)',
     'Presents the SAME payment again after `Retry-After` (seconds or an HTTP date; 5 s without it), up to six sends, while the window is open (a wait that ends after the window: after 5 s if the answer is signed, and no more sends if it is not; "A wait the door asked for", below)',
     'kept'),
    ('401',
     'One fresh handshake, then the SAME payment; a 401 after that stops, as the 4xx row below; for a multipart payment the stop names the `X402_SIGN_MULTIPART_BOUNDARY` switch and `retry-payment --sign-multipart`, and under `auto` an unsigned 401 first gets the SAME payment once more, signed in the other form',
     'kept'),
    ("Any other 4xx without a verified signature (a proxy's 413, a 401 the fresh handshake did not cure)",
     'Stops. Never pays again; names the txid and the record',
     'kept; `retry-payment` presents the same payment while the window is open'),
    ('4xx `ERR_QUOTE_EXPIRED` to the first send of a payment',
     "Stops. Quotes the door's answer and its time; says to keep the record for the door's operator and to import a returned refund",
     'kept as `expired-unclaimed`'),
    ('4xx `ERR_QUOTE_EXPIRED` to a payment presented again (after a lost answer, or by `retry-payment`)',
     "Stops. Quotes the door's answer and its time and says how many times this helper presented the payment; never pays again; names the door's status or owed route if an earlier answer gave one, else the operator",
     'kept as `expired-after-send`'),
    ('409, or `ERR_PAYMENT_REPLAYED` (x402agency.com doors: presented twice, or still being processed; reference: its wallet did not newly accept)',
     'Stops. Quotes the door\'s answer and its time, says how many times this helper presented the payment (and that an answer did not arrive, after a lost one); never pays again; says what to do',
     'kept as `replayed-unconfirmed`; `retry-payment` presents the same payment while the window is open'),
    ('Any 402 (signed or not)',
     'Stops. Never pays again; names the txid and the record',
     'kept; `retry-payment` presents the same payment while the window is open'),
    ('Signed 202',
     'Presents the SAME payment again after `Retry-After` (at least 1 s), as often as the quote window allows (a wait that ends after the window: after 5 s; "A wait the door asked for", below); keeps any `prediction_id`, `job_id`, `poll_url` or `owed_url` it names',
     'kept, with those fields'),
    ('A signed body carrying `refund` or `excessRefund`',
     'Imports the refund into the wallet (one this wallet identity already took in is not '
     'asked again), then as 200 below',
     'closed: as `delivered` beside an answer below 400 (the request was served, and the message says how many of the satoshis paid came back), else as `refunded`; if the wallet does not accept the refund, kept open with an `import-refund` command, and the command exits non-zero unless it returned the answer beside it'),
    ('Signed 200',
     'Returns the answer',
     'closed as `delivered` once the answer is written on stdout: moved to `~/.x402/closed/` without the request body, headers or payment transaction, kept 30 days'),
    ('Any other signed status: any other 4xx (400 `ERR_PAYMENT_INVALID`, `ERR_INVALID_PAYMENT`, `ERR_INVALID_DERIVATION_PREFIX`, `ERR_MALFORMED_PAYMENT`, `ERR_PAYMENT_FAILED`; 413; 422 for a script the door declined to judge under its work bound), a 507, another 5xx, 201',
     "Stops. Never pays again; returns the answer and names the txid, the door's status, code and description, and the record, whenever the answer arrives",
     'kept as `terminal-unresolved`; `retry-payment` presents the same payment while the window is open'),
    ('The quote window closes before a final answer (sends used up, or a 202 or 503 still pending)',
     "Stops. Names the door's last answer, or that none arrived, and how many times this helper presented the payment (none, if no send started); names any status or owed route the door gave; says what to do",
     'kept as `window-closed`'),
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


class RecordClosed(PaymentError):
    """The record a command names is closed, at ``path``: there is nothing to present."""

    def __init__(self, message, path: Path, record: dict):
        super().__init__(message)
        self.path, self.record = path, record
        kept = record.get("upload")
        if isinstance(kept, dict) and ("stored_at" in kept
                                       or slot_of(record, time.time()) == "slot"):
            # A paid upload: the one command that finishes it, or gives its result.
            command = _recovery_command(path, "retry-upload")
            self.args = (fmt("{} {}", message, words(
                NEXT, "read_result" if "stored_at" in kept else "send_file", command)),)
            self.upload = {"record": str(path), "command": str(command)}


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
            fmt("Unsupported payment version: server={}, client={}", version, PAYMENT_VERSION)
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
            fmt("Invalid x-bsv-payment-satoshis-required value: {}", satoshis_str)
        )
    if satoshis <= 0:
        raise PaymentError(
            fmt("x-bsv-payment-satoshis-required must be > 0, got {}", satoshis)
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
            fmt("Invalid public key length: expected 66 hex chars, got {}",
                len(pubkey_hex) if pubkey_hex else 0)
        )
    if pubkey_hex[0:2] not in ("02", "03"):
        raise PaymentError(
            fmt("Invalid compressed public key prefix: {}. Expected '02' or '03'.", pubkey_hex[:2])
        )

    try:
        pubkey_bytes = bytes.fromhex(pubkey_hex)
    except ValueError as e:
        raise PaymentError(fmt("Invalid hex in public key: {}", e)) from e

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
        raise PaymentError(fmt("Failed to derive payment public key: {}", e)) from e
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
    wallet_timeout: float = 120,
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
            timeout=wallet_timeout,
        )
    except Exception as e:
        raise PaymentError(fmt("Failed to create payment transaction: {}", e)) from e

    txid, tx_bytes = result["txid"], result["tx"]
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


# The boundary as the reference draws it: this prefix, then 16 random bytes as
# 32 hex characters (ts-stack's paymentTransport.ts, buildMultipartPayment).
MULTIPART_BOUNDARY_PREFIX = "----BsvPayment"
MULTIPART_BOUNDARY_BYTES = 16
_BOUNDARY_DRAWS = 8


def new_multipart_boundary() -> str:
    """A fresh boundary: the reference's prefix and 32 hex characters."""
    return MULTIPART_BOUNDARY_PREFIX + os.urandom(MULTIPART_BOUNDARY_BYTES).hex()


def build_multipart_body(
    payment_json: str,
    original_body: bytes | str | None = None,
    original_content_type: str | None = None,
    boundary: str | None = None,
) -> tuple[bytes, str]:
    """Build a multipart/form-data body for BRC-105 multipart payment transport.

    The parts, their order and their headers are the reference's, byte for
    byte: ``x-bsv-payment`` (application/json), then ``body`` (the caller's
    content type, application/octet-stream if none) whenever a body is given.
    A drawn boundary whose delimiter occurs in either part is drawn again; a
    ``boundary`` passed in that collides is refused.

    Returns (body_bytes, content_type_header_value).
    """
    payment_bytes = payment_json.encode("utf-8")
    body_bytes = None
    if original_body is not None:
        body_bytes = (original_body.encode("utf-8") if isinstance(original_body, str)
                      else bytes(original_body))

    def collides(candidate: str) -> bool:
        delimiter = f"--{candidate}".encode("utf-8")
        return delimiter in payment_bytes or (body_bytes is not None and delimiter in body_bytes)

    if boundary is not None:
        if collides(boundary):
            raise PaymentError("Multipart boundary collides with the payload.")
    else:
        for _ in range(_BOUNDARY_DRAWS):
            boundary = new_multipart_boundary()
            if not collides(boundary):
                break
        else:
            raise PaymentError(fmt("{}.", words(HELPER, 'boundary')))

    pieces = [
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"x-bsv-payment\"\r\n"
         "Content-Type: application/json\r\n\r\n").encode("utf-8"),
        payment_bytes,
    ]
    if body_bytes is not None:
        ct = original_content_type or "application/octet-stream"
        pieces.append((f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"body\"\r\n"
                       f"Content-Type: {ct}\r\n\r\n").encode("utf-8"))
        pieces.append(body_bytes)
    pieces.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(pieces), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------------------
# High-level paid request
# ---------------------------------------------------------------------------


def _recovery_command(path: Path, command: str) -> str:
    return _helper_command(command, str(path))


def _helper_command(*args: str) -> str:
    """A command line of this helper, every argument shell-quoted."""
    helper = Path(__file__).resolve().parents[1] / "scripts" / "brc31_helpers.py"
    return own(shlex.join([sys.executable, str(helper), *args]))


def _closed_dir() -> Path:
    return PENDING_DIR.parent / "closed"


def _ensure_dirs() -> None:
    """~/.x402 and its folders, readable only by you."""
    for folder in (PENDING_DIR.parent, PENDING_DIR):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(folder, 0o700)


_TXID = re.compile(r"[0-9a-fA-F]{64}")


def valid_txid(txid) -> bool:
    """A txid is 64 hex characters; nothing else ever names a file."""
    return isinstance(txid, str) and _TXID.fullmatch(txid) is not None


def _paid_timeout() -> float:
    try:
        return max(1.0, float(os.environ.get("X402_PAID_TIMEOUT", PAID_RESPONSE_TIMEOUT)))
    except ValueError:
        return PAID_RESPONSE_TIMEOUT


def _save_pending(record: dict, path: Path | None = None) -> Path:
    """Persist payment bytes and request before sending, readable only by the payer."""
    if path is None:
        if not valid_txid(record.get("txid")):
            raise OSError("a record is named by a 64-hex txid only")
        path = PENDING_DIR / (record["txid"] + ".json")
    _noted(record)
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


def _save_or_name(record: dict, path: Path) -> str:
    """Save; on a write error say so with the record's path, never print the record."""
    try:
        _save_pending(record, path)
        return own("")
    except OSError as exc:
        say("{}.", words(HELPER, "unsaved", (own(path), exc,
                                              _txid(record.get("txid")) or fmt("not yet made"),
                                              record.get("derivationPrefix"),
                                              checked(record.get("derivationSuffix"), BASE64),
                                              _record_amount(record))))
        return fmt(" (the record could not be written to {}: {})", own(path), exc)


# What a closed record keeps: no request body, no caller's headers, no
# payment transaction (its BEEF carries your coins' ancestry).
CLOSED_KEEPS = (
    "request_id", "txid", "derivationPrefix", "derivationSuffix", "satoshis",
    "url", "method", "server", "state", "created_at", "expires_at", "terminal_at",
    "closed_at", "closed_status", "wallet_answer", "wallet_status", "wallet_error",
    "server_code", "server_status", "sign_whole_multipart_content_type",
    # How the payment travelled (1.1.6): identifiers and numbers only.
    *("transport", "payment_json_bytes", "transaction_bytes", "request_body_bytes",
      "multipart_body_bytes", "signing_form", "signing_fallback_used"),
    # Where a found payment's transaction came from (1.1.8): a host name.
    "transaction_source",
    # What the record's sentence reads (_history), so a closed record says what an
    # open one said: tests/test_reviewed_sequences.py derives this from _history.
    "sends", "answer_lost", "wallet_call", "wallet_seen_at", "wallet_failed_at",
    "server_message", "door_routes", "UNDELIVERED", "undelivered_why",
    "undelivered_detail", "undelivered_at", "bought_again_at",
    # A newer reason a found payment was not presented, beside the first.
    "undelivered_later_why", "undelivered_later_detail",
    # What the door answered when asked what happened to the payment (1.1.9).
    "door_status",
    # A paid upload's file and the place its answer named for it (1.1.9, _in_hand).
    "upload",
    # What came back beside a served answer (1.1.10, _came_back).
    "refunds",
    # The door that was paid, by its public key: only its word is a kept copy (1.1.12,
    # payment_status.give_again).
    "server_identity_key",
    # An action the wallet was asked for (1.1.12, lib/action.py), and every txid the wallet
    # named for it, or in its error to a payment, in order.
    "action", "txids",
    # Whose record it is, and of which request (1.1.13, _tie).
    "wallet_tie", "request_tie",
)
# What a record closed as served-not-kept, or an upload's until its result is given, keeps
# besides, for every version of this helper from 1.1.9 on to read (this one reads the ties).
# No other closed record holds the wallet's key or a digest of the body alone.
UNKEPT_KEEPS = ("identity_key", "request_sha256")
# What _history reads that a closed record does not keep: the transaction (its
# BEEF carries your coins' ancestry; ``transport`` says one was made), a saved
# refund answer (a record is closed only once the wallet took that refund in) and an
# answer saved until it is given (closed only once it is).
CLOSED_DROPS = ("payment", "response", "ungiven")

# The members of a record (and of the ``pay`` command's ``payment`` output)
# that say how the payment travelled.
TRANSPORT_KEYS = ("transport", "payment_json_bytes", "transaction_bytes",
                  "request_body_bytes", "multipart_body_bytes", "signing_form",
                  "signing_fallback_used")


def _caller_body_from_envelope(envelope: bytes, content_type: str) -> bytes | None:
    """The caller's body inside a multipart envelope this helper built (None if it has none)."""
    boundary = content_type.split("boundary=", 1)[1].split(";")[0].strip().strip('"')
    marker = (f"\r\n--{boundary}\r\nContent-Disposition: form-data; "
              f"name=\"body\"\r\n").encode("utf-8")
    at = envelope.find(marker)
    if at < 0:
        return None
    start = envelope.index(b"\r\n\r\n", at + len(marker)) + 4
    end = envelope.rindex(f"\r\n--{boundary}--".encode("utf-8"))
    return envelope[start:end]


def _transport_facts(record: dict, payment_json: str | None = None,
                     caller_body: bytes | None = None) -> dict:
    """How this record's payment travels: transport, sizes in bytes, signing form.

    ``request_body_bytes`` is the caller's body; ``multipart_body_bytes`` the
    whole multipart body sent (payment and caller's body), null in the header.
    ``caller_body`` is the caller's body when known; otherwise a multipart
    record's body part is read from its envelope.
    """
    from lib.headers import signing_form
    headers = record.get("headers") or {}
    pay = record.get("payment") or {}
    if payment_json is None:
        payment_json = headers.get("x-bsv-payment") or json.dumps(pay, separators=(",", ":"))
    try:
        transaction_bytes = len(base64.b64decode(pay.get("transaction") or ""))
    except (ValueError, TypeError):
        transaction_bytes = None
    body = record.get("body")
    content_type = headers.get("content-type", "")
    multipart = "x-bsv-payment" not in headers and content_type.split(
        ";")[0].strip().lower() == "multipart/form-data"
    sent = base64.b64decode(body) if body is not None else b""
    if caller_body is None:
        if multipart:
            caller_body = _caller_body_from_envelope(sent, content_type)
        elif body is not None:
            caller_body = sent
    return {
        "transport": "multipart" if multipart else "header",
        "payment_json_bytes": len(payment_json.encode("utf-8")),
        "transaction_bytes": transaction_bytes,
        "request_body_bytes": len(caller_body or b""),
        "multipart_body_bytes": len(sent) if multipart else None,
        "signing_form": (record.get("signing_form") or signing_form(
            bool(record.get("sign_whole_multipart_content_type")))) if multipart else None,
        "signing_fallback_used": bool(record.get("signing_fallback_used", False)),
    }


def _close_record(record: dict, path: Path, state: str, status: int | None = None) -> Path | None:
    """Move a finished record out of pending/, keeping its identifiers for the audit window.
    An upload's record that cannot be moved stays in pending/, closed and whole: it is the
    only copy of the place its payment bought, or of the stored file's result."""
    closed = _closed_dir()
    try:
        closed.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(closed, 0o700)
        record.update(state=state, closed_at=time.time(), closed_status=status)
        if record.get("identity_key"):
            record["wallet_tie"] = _tie(record, record["identity_key"])
            key = _record_key(record)
            if key is not None:
                record["request_tie"] = _tie(record, record["identity_key"], key)
        keys = (*CLOSED_KEEPS,
                *(UNKEPT_KEEPS if state == SERVED_UNKEPT or "upload" in record else ()))
        kept = {key: record[key] for key in keys if key in record}
        target = closed / path.name
        _save_pending(kept, target)
        if path.resolve() != target.resolve():
            path.unlink(missing_ok=True)
        return target
    except OSError as exc:
        log.warning("Could not close payment record %s: %s", own(path), exc)
        if "upload" in record:
            record.update(state=state, closed_at=time.time(), closed_status=status)
            _save_or_name(record, path)
        elif "action" not in record and path.parent.resolve() != closed.resolve():
            path.unlink(missing_ok=True)
        return None


class _Handover:
    """What waits, in memory only, for a command to write its paid answer: the ``steps``
    that mark the answer given, the locks of its record, and the command that gets the
    answer again (``again``)."""

    def __init__(self):
        self.steps, self.locks, self.again = [], [], None


_HANDOVER: list = [None]


@contextlib.contextmanager
def handing_over():
    """THE one rule of every command that hands over a paid answer: it counts as given
    only after it is written.  An entry point runs its command inside this; the answer's
    record stays open, and locked, until the command has written everything and returns.
    Any other end leaves the record open, and the next command goes on from it.  Outside
    this (a program that calls the library) the answer is given when the call returns."""
    waiting = _HANDOVER[0] = _Handover()
    try:
        yield
        for step in waiting.steps:
            step()
    except Unwritten as cut:
        if waiting.again:
            cut.lines.append(words(NEXT, "get_answer", waiting.again))
        raise
    finally:
        _HANDOVER[0] = None
        for lock in waiting.locks:
            lock.release()


def got_again_by(path: Path, command: str) -> None:
    """``command`` on the record at ``path`` gets the answer this run hands over, should
    writing it fail (``handing_over``)."""
    if _HANDOVER[0] is not None:
        _HANDOVER[0].again = _recovery_command(path, command)


def _waits(record: dict) -> bool:
    """This record's served answer is given when the command has written it.  A paid
    upload's is not among them: its record keeps the answer (``slot_of``)."""
    return _HANDOVER[0] is not None and "upload" not in record


def _close_answered(record: dict, path: Path, state: str, status: int) -> Path:
    """Close a record whose answer this run hands over: a served one once the answer is
    written (``handing_over``), any other now.  Returns the record's path once closed."""
    if state != "delivered" or not _waits(record):
        return _close_record(record, path, state, status) or path
    if "refunds" in record:                 # taken in already: said again if this run stops
        _save_or_name(record, path)
    try:                                    # an answer came: a later run says so (_first)
        saved = json.loads(path.read_text())
        _save_pending({**saved, "answered": True}, path)
    except (OSError, ValueError) as exc:
        log.warning("Could not update record %s: %s", own(path), exc)
    _noted({**record, "state": state})
    got_again_by(path, "retry-payment")
    _HANDOVER[0].steps.append(lambda: _close_record(record, path, state, status))
    return _closed_dir() / path.name


def _ungiven(record: dict, path: Path, response, recovered: str | None) -> None:
    """A served answer's refund is about to be saved in its record: the answer is saved
    with it, as ``ungiven``, until it is written.  A record holding one is given from the
    disk (``payment_status.give_saved``): no door is asked about it."""
    if "upload" in record:
        record.pop("ungiven", None)             # its record keeps the answer (slot_of)
        return
    record["ungiven"] = {**_saved_answer(response), "recovered": recovered}
    if not _waits(record):
        return                                  # given when the call returns

    def given():
        try:
            saved = json.loads(path.read_text())
            if saved.pop("ungiven", None):
                _save_pending(saved, path)
        except (OSError, ValueError) as exc:
            log.warning("Could not update record %s: %s", own(path), exc)
    got_again_by(path, "retry-payment")
    _HANDOVER[0].steps.append(given)


def _waiting_refund(record: dict):
    """The refund a record holds that no wallet took in yet, or None."""
    from lib.refund import parse_refund
    if "response" not in record or record.get("refund_imported"):
        return None
    try:
        body = json.loads(base64.b64decode(record["response"]["body"]))
    except (ValueError, KeyError, TypeError):
        return None
    return parse_refund(body) if isinstance(body, dict) else None


def _came_back(record: dict, txid, satoshis, in_answer: bool) -> None:
    """A refund the wallet took in beside a served answer, kept once in the record."""
    known = type(satoshis) is int and satoshis > 0
    record["refunds"] = [*(r for r in record.get("refunds") or () if r["txid"] != txid),
                         {"txid": txid, "satoshis": satoshis if known else None,
                          "in_answer": in_answer}]


def _returned(record: dict) -> int | None:
    """The satoshis that came back beside a served answer: None when no refund did, 0
    when one did and the record does not say how much."""
    if "refunds" not in record:             # closed before 1.1.10 with the old word
        return 0 if record.get("state") == "refunded" and _outcome(record) == "delivered" else None
    each = [refund["satoshis"] for refund in record["refunds"]]
    return sum(each) if all(each) else 0


def _outcome(record: dict):
    """A record's state, as it is said.  Before 1.1.10 a served answer with a refund beside
    it was closed as ``refunded``: that is ``delivered``, known by the status it was closed
    on, below 400, unless that was the door's own word on the refund (its status route's
    answer, or its owed link's, which close a record with no ``why`` beside it)."""
    state, status = record.get("state"), record.get("closed_status")
    if state != "refunded" or not isinstance(status, int) or status >= 400:
        return state
    word = record.get("door_status") or {}
    return ("refunded" if word and "why" not in word and word.get("state") not in ("served", "job")
            else "delivered")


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


OPEN_STATES = ("creating", "wallet-answer-lost", "presenting")
# A record holding no transaction whose quote has ended and whose wallet lists
# nothing paying its script is closed in this state: nothing was paid.
NO_PAYMENT_STATE = "no-payment-found"
# States a record holding a transaction ends in when the door did not serve it.
STOPPED_STATES = ("terminal-unresolved", "replayed-unconfirmed", "expired-unclaimed",
                  "expired-after-send", "window-closed")
# The state of a file that is no payment's record: a refund the wallet did not take in
# (lib/refund.py, save_served_refund).
REFUND_STATE = "refund-not-imported"
# The states of an action's record, which is no payment's either (lib/action.py): the wallet
# was asked; it sent the transaction; made it, under noSend; did neither.
ACTION_STATES = ("action-asked", "action-sent", "action-made", "action-not-sent")
# States that hold no transaction: retry-payment asks the wallet again, at any age,
# until the wallet shows the payment; then only while its quote is open.
NO_TRANSACTION_STATES = ("creating", "wallet-answer-lost")


def _actionable(record: dict) -> bool:
    """retry-payment can still do something: the record holds no transaction
    (the wallet can be asked again), or holds one whose quote window is open."""
    state = record.get("state", "presenting")
    if state not in OPEN_STATES or any(record.get(key) is not None for key in (
            "bought_again_at", "UNDELIVERED", "closed_at")):
        return False
    if state in NO_TRANSACTION_STATES and "payment" not in record:
        # A payment the wallet showed is presented only inside its quote; after
        # it, the record is the operator's, with nothing to run again.
        return not (record.get("wallet_answer") == "found" and not (
            isinstance(record.get("expires_at"), (int, float)) and time.time() < record["expires_at"]))
    expires_at = record.get("expires_at")
    return isinstance(expires_at, (int, float)) and time.time() < expires_at


def open_records() -> list[tuple[Path, dict]]:
    """Records in pending/ that retry-payment can still act on (see _actionable)."""
    found = []
    if not PENDING_DIR.is_dir():
        return found
    for entry in sorted(PENDING_DIR.glob("*.json")):
        try:
            record = json.loads(entry.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and _actionable(record):
            found.append((entry, record))
    return found


def _record_amount(record: dict) -> str:
    """'N sats to SERVER' from the record, or from a 1.1.4 record's payment and url."""
    from urllib.parse import urlparse
    sats = record.get("satoshis")
    if sats is None:
        sats = (record.get("payment") or {}).get("satoshis") if isinstance(record.get("payment"), dict) else None
    server = record.get("server")
    if not server and record.get("url"):
        parsed = urlparse(record["url"])
        server = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else None
    parts = []
    parts.append(fmt("{} sats", sats) if sats is not None else fmt("an amount not recorded"))
    if server:
        scheme, _, netloc = server.partition("://")
        named = named_host(netloc)
        parts.append(fmt("to {}://{}", own(scheme), named) if scheme in ("http", "https")
                     and isinstance(named, own) else fmt("to {}", server))
    else:
        parts.append(fmt("to a door not recorded"))
    return joined(" ", parts)


def _normal_body(body) -> bytes | None:
    """The body bytes as ``paid_request`` sends them (JSON compacted once)."""
    if isinstance(body, str):
        try:
            body = json.dumps(json.loads(body), separators=(",", ":"))
        except ValueError:
            pass
        body = body.encode("utf-8")
    return body


def open_records_notice(method: str | None = None, url: str | None = None, body=None) -> str:
    """One line per actionable record, with its retry-payment command. Empty if none.

    Given the request about to be paid, its own records are left out: ``pay``
    resumes those itself."""
    lines = []
    key = None
    if method and url:
        key = request_key(method, url, request_digest(body))
    for entry, record in open_records():
        try:
            if key is not None and _record_key(record) == key:
                continue
        except (ValueError, TypeError, KeyError):
            pass
        state = checked(record.get("state", "presenting"), RECORD_STATES)
        lines.append(words(NEXT, "check_open", (own(entry), state,
                                                _record_amount(record),
                                                _recovery_command(entry, "retry-payment"))))
    return "\n".join(lines)


def _state(response, record: dict, path: Path, message: str) -> None:
    """Attach the payment's state to a returned response, for the caller, and the record it
    is of: the one whose time the answer says (``_dated``)."""
    response.payment_record = record
    response.payment_state = {
        "txid": record.get("txid"), "state": record.get("state", "presented"),
        "record": str(path), "message": str(message),
        **{key: record.get(key) for key in TRANSPORT_KEYS},
    }


def _window_open(record: dict) -> bool:
    return time.time() < record["expires_at"]


def _when(seconds: float) -> own:
    return own(time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(seconds)))


def _retry_line(record: dict, path: Path) -> str:
    return words(NEXT, "retry_by_hand", (_when(record["expires_at"]),
                                         _recovery_command(path, "retry-payment")))


def _last_answer(record: dict) -> str:
    last = record.get("last_answer")
    if not last:
        return fmt("no answer from the door arrived")
    said = " ".join(str(x) for x in (last.get("code"), last.get("message")) if x)
    return fmt("the door's last answer was {} HTTP {}{}",
               own("signed" if last.get("signed") else "unsigned"), last.get("status"),
               fmt(" {}", _quoted(said)) if said else own(""))


# Fields a signed answer may carry that let the buyer find the job or the money
# again (nano-banana's journal 202, veo, kling, claude, the owed routes).
DOOR_ROUTE_KEYS = ("prediction_id", "job_id", "request_id", "claim_id",
                   "poll_url", "status_url", "owed_url")
# Of those, the ones that say where a refund owed to the buyer is (README, "Every
# ending"): on stdout as ``refund_links`` at every ending whose record keeps one.
REFUND_ROUTE_KEYS = ("claim_id", "owed_url")
# How much of each the record keeps, and the mark on a copy cut short.
ROUTE_KEPT = 300
CUT_MARK = " (cut at 300 characters)"


def _keep_door_routes(record: dict, parsed) -> None:
    """Keep what a signed answer says about where this request can be found."""
    if not isinstance(parsed, dict):
        return
    from urllib.parse import urljoin
    routes = dict(record.get("door_routes") or {})
    for key in DOOR_ROUTE_KEYS:
        value = parsed.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            cut = len(str(value)) > ROUTE_KEPT
            value = str(value)[:ROUTE_KEPT]
            if key.endswith("_url"):
                value = urljoin(record.get("url") or "", value)
            # A copy cut short says so (and, with a space in it, is no link to follow):
            # every link is asked whole, from the door's own answer, never from here.
            routes[key] = value + CUT_MARK if cut else value
    if routes:
        record["door_routes"] = routes


def _final_routes(record: dict, *answers) -> None:
    """The door's final word on this payment: the links it names (``answers``, the
    final answer and anything beside it) replace every link the record kept from
    earlier answers that were not final (README, "Every ending")."""
    record.pop("door_routes", None)
    for parsed in answers:
        _keep_door_routes(record, parsed)


# How a paid answer whose first copy did not arrive was got: the one field the
# payment's outcome object carries (``recovered``), and the line said beside it.
PRESENTED_AGAIN, DOOR_KEPT_COPY = "presented_again", "door_kept_copy"
# DOOR_ASKED: a job given back, or a delivered job's one read, got by asking the door;
# its outcome word is DOOR_KEPT_COPY's (the field's words are fixed), its line its own.
DOOR_ASKED = "door_asked"
RECOVERED_FORMS = {PRESENTED_AGAIN: "recovered_again", DOOR_KEPT_COPY: "recovered_kept",
                   DOOR_ASKED: "recovered_asked"}
RECOVERED_WORD = {DOOR_ASKED: DOOR_KEPT_COPY}
# What became of the first answer, said before how this one was got: it did not arrive; it
# did and an earlier run did not write it out (the record's ``answered``); or it was given,
# and is asked for again.
FIRST_LOST, FIRST_UNWRITTEN, FIRST_GIVEN = "first_lost", "first_unwritten", "first_given"


def _first(record: dict) -> str:
    """What became of the first answer of a record that is still open."""
    return FIRST_UNWRITTEN if record.get("answered") else FIRST_LOST


def _say_recovered(response, how: str | None, first: str) -> None:
    """A recovered answer says so: one line on the message channel and one fixed word
    in the payment's outcome object.  An ordinary answer (``how`` None) neither.
    ``first``: what became of the first answer."""
    if how is None or not isinstance(getattr(response, "payment_state", None), dict):
        return
    response.payment_state["recovered"] = RECOVERED_WORD.get(how, how)
    say("{}; {}.", words(HELPER, first), words(HELPER, RECOVERED_FORMS[how], cap=False))


# ---------------------------------------------------------------------------
# A paid upload: the place its answer named for the file
# ---------------------------------------------------------------------------

def _slot_expires(url: str) -> float | None:
    """When a presigned address stops taking the file: its own signing time and
    lifetime (``X-Amz-Date`` and ``X-Amz-Expires``, or the ``X-Goog-`` pair); None
    when it does not say in a form read here (then the storage decides)."""
    from urllib.parse import parse_qsl, urlsplit
    named = {key.lower(): value for key, value in parse_qsl(urlsplit(url).query)}
    for kind in ("x-amz", "x-goog"):
        try:
            start = calendar.timegm(time.strptime(named[kind + "-date"], "%Y%m%dT%H%M%SZ"))
            lives = int(named[kind + "-expires"])
        except (KeyError, ValueError, OverflowError):
            continue
        if 0 < lives <= CLOSED_RETENTION_SECONDS:
            return float(start + lives)
    return None


# The storage protocol's statement of the hosting's end: a header the file is sent with,
# an ISO 8601 time this many seconds past that end (POST /upload, "customTime").
HOSTING_HEADERS = ("x-amz-meta-custom-time", "x-goog-custom-time")
HOSTING_BUFFER = 300


def _hosting_ends(facts: dict, headers: dict) -> float | None:
    """When the hosting an upload paid for ends: what the door's answer states, else the
    minutes bought, counted from the payment.  None: at no time a calendar holds."""
    for key, value in headers.items():
        stated = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z", value)
        if key.lower() in HOSTING_HEADERS and stated:
            try:
                return float(calendar.timegm(time.strptime(
                    stated[1], "%Y-%m-%dT%H:%M:%S")) - HOSTING_BUFFER)
            except ValueError:
                pass
    try:
        ends = float(facts["paid_at"] + facts["retention_minutes"] * 60)
        time.gmtime(ends)
        return ends
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def upload_slot(parsed, facts: dict) -> dict | None:
    """The place a paid /upload's answer names for the file, joined to the upload's
    ``facts``: its address, the headers its signature needs, the price, when the address
    expires and when the hosting ends.  None when it names none."""
    from urllib.parse import urlsplit
    url = parsed.get("uploadURL") if isinstance(parsed, dict) else None
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.scheme not in ("http", "https") or not parts.netloc:
            return None
        expires_at = _slot_expires(url)
    except ValueError:
        return None
    headers = parsed.get("requiredHeaders")
    headers = ({key: str(value) for key, value in headers.items()}
               if isinstance(headers, dict) else {})
    return {**facts, "uploadURL": url, "amount": parsed.get("amount"), "expires_at": expires_at,
            "hosted_until": _hosting_ends(facts, headers), "requiredHeaders": headers}


def _in_hand(record: dict, path: Path, parsed, *carriers) -> None:
    """THE one step of every path on which a paid upload's answer comes into hand, before any
    wallet call or request that follows: the place it names joins the record, and the record
    is on disk as served, with the first refund of ``carriers`` (the answers that may hold
    one) that the wallet has not taken in.  The next `upload` of the file goes on from it."""
    from lib.refund import parse_refund
    slot = (upload_slot(parsed, record["upload"]) if isinstance(record.get("upload"), dict)
            else None)
    if slot is None:
        return
    record["upload"] = slot
    kept = {**record, "state": "delivered"}
    for carrier in carriers:
        body = carrier.json()
        if isinstance(body, dict) and parse_refund(body) is not None:
            kept["response"] = _saved_answer(carrier)
            kept.pop("refund_imported", None)       # of one saved here before it
            break
    _save_or_name(kept, path)


def _saved_answer(response) -> dict:
    """An answer as a record keeps it."""
    return {"status": response.status_code, "headers": dict(response.headers),
            "body": base64.b64encode(response.content).decode("ascii")}


def _slot_until(kept: dict) -> float | None:
    """When a paid upload's place ends: the earlier of its address's end and the end of
    the hosting paid for (None: neither is known, and storage decides)."""
    return min((end for end in (kept.get("expires_at"), kept.get("hosted_until"))
                if end is not None), default=None)


def slot_of(record: dict, now: float) -> str | None:
    """A paid upload, from its record: ``slot`` (a place that still takes the file),
    ``stored`` (the file is stored, its result not given yet), ``slot-expired`` (either,
    past ``_slot_until``), ``no-slot`` (the paid answer named none); None for any other
    record, and once the result has been given."""
    kept = record.get("upload")
    if not isinstance(kept, dict) or "given_at" in kept:
        return None
    if "stored_at" not in kept and not kept.get("uploadURL"):
        return ("no-slot" if record.get("state") == "delivered" and not any(
            refund["in_answer"] for refund in record.get("refunds") or ()) else None)
    until = _slot_until(kept)
    if until is not None and now >= until:
        return "slot-expired"
    return "stored" if "stored_at" in kept else "slot"


# What an upload's result is made from (lib/upload.py), kept once its file is stored: with
# the object's address, unsigned.
RESULT_KEEPS = ("amount", "size", "content_type", "server", "public_base", "retention_minutes",
                "paid_at", "hosted_until")


def unsigned(url: str) -> str:
    """A signed address with its signature left out: where the object is."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def slot_stored(path: Path | None, kept: dict) -> dict:
    """The storage took the file: the record drops the signed address and the file's name
    and keeps what the result needs, which is returned.  A failed write costs nothing: the
    same bytes would go to the same place again."""
    stored = {"stored_at": time.time(), "object_url": unsigned(kept["uploadURL"]),
              **{key: kept.get(key) for key in RESULT_KEEPS}}
    if path is not None:
        _update_upload(path, lambda _: stored)
    return stored


def result_given(path: Path) -> None:
    """The caller has the stored file's whole result: a plain run of the request no longer
    finds the record (`retry-upload` still gives the result, while the record is kept)."""
    _update_upload(path, lambda kept: {**kept, "given_at": time.time()})


def _update_upload(path: Path, change) -> None:
    try:
        record = json.loads(path.read_text())
        record["upload"] = change(record["upload"])
        if "given_at" in record["upload"] and record.get("closed_at") is not None:
            for key in ("wallet_tie", "request_tie", *UNKEPT_KEEPS):
                record.pop(key, None)
        _save_pending(record, path)
    except (OSError, ValueError, KeyError) as exc:
        log.warning("Could not update record %s: %s", own(path), exc)


def _slot_answer(record: dict, path: Path):
    """The paid answer of an upload whose result has not been given, from its record: a
    plain `upload` of the same file goes on from it, with no quote and no payment."""
    from lib.payment_status import _answered
    kept = record["upload"]
    response = _answered(record, path, 200, {
        key: kept.get(key) for key in ("uploadURL", "requiredHeaders", "amount")})
    said = words(HELPER, "stored_resumed" if "stored_at" in kept else "slot_resumed", own(path))
    _state(response, record, path, said)
    say("{}.", said)
    return response


def _name_unsent_file(response) -> None:
    """`retry-payment` settled an upload's payment: its file is still to be sent, and the
    one command that sends it is said and joins the payment's message.  The answer names
    the place without its signature, which only the record keeps."""
    record = _ENDING_RECORD[0]
    kept = (record or {}).get("upload")
    if isinstance(kept, dict) and kept.get("uploadURL"):
        response._content = json.dumps(
            {**response.json(), "uploadURL": unsigned(kept["uploadURL"])}).encode("utf-8")
    state = getattr(response, "payment_state", None)
    if record is None or not isinstance(state, dict) or slot_of(record, time.time()) != "slot":
        return
    got_again_by(Path(state["record"]), "retry-upload")
    line = words(NEXT, "send_file", _recovery_command(Path(state["record"]), "retry-upload"))
    say("{}", line)
    state["message"] = str(fmt("{}. {}", own(state["message"]), line))


def refund_links(record: dict | None) -> dict:
    """The refund links a record keeps (its ``door_routes`` of REFUND_ROUTE_KEYS)."""
    routes = (record or {}).get("door_routes") or {}
    return {key: routes[key] for key in REFUND_ROUTE_KEYS if key in routes}


# The payment record the running `pay` or `retry-payment` last wrote or read: the one
# its ending is about (``_ending``).
_ENDING_RECORD: list = [None]
# This run has asked the wallet for a payment of its own (``_pay_once``): its answer is
# that payment's.  Any other answer is an earlier payment's, and says when (``_dated``).
_PAID_HERE: list = [False]


def _noted(record: dict) -> dict:
    """A payment record written or read now (a copy: what it holds at this moment)."""
    if isinstance(record, dict) and "request_id" in record:
        _ENDING_RECORD[0] = dict(record)
    return record


def _ending(entry):
    """THE one place every ending of `pay` and `retry-payment` passes (README, "Every
    ending").  When the record the run ended on keeps a refund link, the answer or the
    stop carries it as ``refund_links`` (the entry points print it on stdout), and its
    message carries 1.1.8's routes line; so does every ending of a record the door's
    status route answered.  No ending adds them for itself.  An answer to a payment this run
    did not make says when that payment was made (``_dated``)."""
    @functools.wraps(entry)
    def run(*args, **kwargs):
        _ENDING_RECORD[0], _PAID_HERE[0] = None, False
        _ASKED_UNTIL.clear()
        try:
            response = entry(*args, **kwargs)
        except BaseException as stop:
            if _HANDOVER[0] is not None:
                _HANDOVER[0].steps.clear()      # a stop gives no answer
                _HANDOVER[0].again = None
            if isinstance(stop, PaymentError):
                _carry(stop, _ENDING_RECORD[0])
            raise
        _dated(response)
        _carry(response, _ENDING_RECORD[0])
        return response
    return run


def _dated(response) -> None:
    """An answer to a payment an earlier run made says when: ``paid_at`` and ``paid_ago`` in
    the payment's outcome object, and the words first in its message and on one line.  The
    time is that of the record the object names (``_state``)."""
    record = getattr(response, "payment_record", None)
    if (_PAID_HERE[0] or record is None
            or hasattr(response, "paid_when")):         # said by the retry this run made
        return
    response.paid_when = fields, at = paid_when(record)
    said, state = words(HELPER, "earlier_payment", at), response.payment_state
    state.update(fields, message=str(fmt("{}. {}", said, own(state["message"]))))
    say("{}.", said)


def _carry(ending, record: dict | None) -> None:
    links = refund_links(record)
    if record is None or getattr(ending, "refund_links", None) is not None:
        return
    if links:
        ending.refund_links = links
    line = _door_routes_line(record) if links or (
        record.get("door_status") and record.get("door_routes")) else own("")
    if not line:
        return
    if isinstance(ending, PaymentError):
        said = ending.args[0] if len(ending.args) == 1 else str(ending)
        if str(line) not in str(said):
            said = str(said).rstrip()
            ending.args = (fmt("{}{} {}", own(said), own(_stop_mark(said)), line),)
    elif isinstance(getattr(ending, "payment_state", None), dict):
        said = ending.payment_state.get("message") or ""
        if str(line) not in said:
            said = said.rstrip()
            ending.payment_state["message"] = str(fmt("{}{} {}", own(said),
                                                      own(_stop_mark(said)), line)).strip()


def _stop_mark(said: str) -> str:
    """The full stop a message needs before another sentence follows it."""
    said = said.rstrip()
    return "." if said and said[-1] not in ".!?" else ""


def answer_held(response) -> bool:
    """The buyer holds the PAID answer (or a job's acceptance): a payment was made for it
    (its state is attached), signed, below 400.  An ending that returned it exits 0
    whatever is owed or waits beside it (README, "Every ending"): a non-zero exit would
    invite a caller to buy it again.  A free read exits as 1.1.8 does."""
    return (isinstance(getattr(response, "payment_state", None), dict)
            and getattr(response, "signature_verdict", None) == "signed"
            and response.status_code < 400)


def _door_routes_line(record: dict) -> str:
    routes = record.get("door_routes") or {}
    if not routes:
        return own("")
    return fmt("The door named this request: {}.",
               joined(", ", (fmt("{} {}", checked(key, DOOR_ROUTE_KEYS), _whole(value))
                             for key, value in routes.items())))


def _whole(route):
    """A route the record keeps, quoted at the length it is kept (ROUTE_KEPT bounds that):
    a link cut shorter leads nowhere."""
    return _quoted(route, len(route)) if isinstance(route, str) else route


def _door_stop(record: dict, path: Path, state: str, lead: str = own(""), **facts) -> PaymentError:
    """The door gave its last word on a payment: the record is kept in ``state``
    and the sentence is ``_money``'s, from the record as it now stands."""
    record.update(state=state, terminal_at=time.time(), **facts)
    message = fmt("{}{}", lead, _stop_sentence(record, path))
    record["recovery_message"] = str(message)
    unsaved = _save_or_name(record, path)
    error = PaymentError(fmt("Payment {}: {} Saved payment: {}.{}", _txid(record["txid"]), message,
                             own(path), unsaved))
    log.error("%s", error)
    return error


def _window_closed(record: dict, path: Path, reason: str) -> PaymentError:
    """The window closed with no final answer from the door. Never says 'unclaimed'."""
    return _door_stop(record, path, "window-closed",
                      fmt("{}; the quote window closed at {} before the door gave a final answer; "
                          "{}. ", reason, _when(record['expires_at']), _last_answer(record)))


def _expired_after_send(record: dict, path: Path, code=None, server_message=None) -> PaymentError:
    """ERR_QUOTE_EXPIRED to a payment presented before."""
    return _door_stop(record, path, "expired-after-send", server_code=code,
                      server_message=server_message)


def _expired_unclaimed(record: dict, path: Path, code=None, server_message=None) -> PaymentError:
    """ERR_QUOTE_EXPIRED to the FIRST send of a payment."""
    if record.get("answer_lost") or record.get("sends", 0) > 1:
        return _expired_after_send(record, path, code, server_message)
    return _door_stop(record, path, "expired-unclaimed", server_code=code,
                      server_message=server_message)


def _replayed(record: dict, path: Path, status: int, code, server_message) -> PaymentError:
    return _door_stop(record, path, "replayed-unconfirmed", server_code=code,
                      server_status=status, server_message=server_message)


def _unresolved(record: dict, path: Path, reason: str) -> PaymentError:
    """A stop. A door's own answer is never rewritten as an expired quote."""
    state = record.get("state")
    if state in ("terminal-unresolved", "replayed-unconfirmed", "expired-unclaimed",
                 "expired-after-send", "window-closed"):
        message = fmt("Payment {}: {}. Saved payment: {}. {}", _txid(record["txid"]), reason,
                      own(path), record.get("recovery_message") or own(""))   # read back: quoted
    elif not _window_open(record):
        return _window_closed(record, path, reason)
    else:
        unsaved = _save_or_name(record, path)
        message = fmt("Payment {}: {}. {} Saved payment: {}.{} Command: {}", _txid(record["txid"]),
                      reason, _money(record), own(path), unsaved,
                      _recovery_command(path, "retry-payment"))
    log.error("%s", message)
    return PaymentError(message)


def import_refund(path: str | Path) -> dict:
    """Import a saved response's refund without sending another paid request."""
    from lib.refund import parse_refund, process_refund
    path = Path(path).expanduser()
    record = json.loads(path.read_text())
    if _another_wallet_s(record):
        raise PaymentError("Use the wallet identity that created this payment to import its refund.")
    if not isinstance(record.get("response"), dict):
        raise PaymentError(fmt("{}.", words(HELPER, "no_saved_answer", (
            own(path), checked(_outcome(record), RECORD_STATES)))))
    body = json.loads(base64.b64decode(record["response"]["body"]))
    refund = parse_refund(body)
    if refund is None:
        raise PaymentError(fmt("{}.", words(HELPER, 'no_refund')))
    inner = _inner_refund(body)
    if inner is not None and (
            inner.txid in (refund.txid, *(r["txid"] for r in record.get("refunds") or ()))
            or not valid_txid(inner.txid)
            or (PENDING_DIR / f"refund-{inner.txid}.json").exists()):
        inner = None                        # taken in already, or its own file's to import
    result = process_refund(refund, ask_always=True)      # always asks (README, "Refunds")
    took = result.get("accepted", False)
    if inner is not None:
        if took:                            # on disk before the other is offered
            _came_back(record, refund.txid, refund.satoshis, in_answer=False)
            _save_pending(record, path)
        took_inner = process_refund(inner).get("accepted", False)
        if took_inner:
            _came_back(record, inner.txid, inner.satoshis, in_answer=True)
            _save_pending(record, path)
        if took != took_inner:
            taken, refused = (refund, inner) if took else (inner, refund)
            raise PaymentError(fmt("{}; the saved answer is kept.", words(
                WALLET, "refund_one_of_two",
                (_txid(taken.txid), _txid(refused.txid), time.time()))))
        if not took:
            raise PaymentError(fmt("{}; the saved answer is kept.", words(
                WALLET, "refunds_refused",
                (_txid(refund.txid), _txid(inner.txid), time.time()))))
        result = {**result, "txid": refund.txid, "also_taken_in": inner.txid}
    if not took:
        raise PaymentError(fmt("{}; the saved answer is kept.",
                               words(WALLET, 'refund_refused', time.time())))
    if record.get("refund_imported"):
        return {**result, "already_imported": True}     # asked again; the file says so
    # Preserve the delivered response after import, but mark it as complete.
    record["refund_imported"] = True
    _save_pending(record, path)
    return result


def _inner_refund(body):
    """The receipt inside the kept answer that a payment route's saved answer carries, or
    None: a run stopped before it was offered or saved in its own file left it only here."""
    from lib.refund import parse_refund
    answer = body.get("answer")
    kept = answer.get("body") if isinstance(answer, dict) else None
    return parse_refund(kept) if isinstance(kept, dict) else None


def _refund_printed(path: Path, exc: OSError, refund, error: str) -> str:
    """The refund exists only in an answer whose record could not be written: print
    the refund (not the record) so it can still be imported; ``error`` says so.
    JSON-escaped (every control and non-ASCII character an escape, every string in
    JSON's quotes): shown whole, so it can be imported by hand."""
    say("{}", words(HELPER, "refund_unsaved", (own(path), exc, own(json.dumps({
        "transaction": refund.transaction, "derivationPrefix": refund.derivation_prefix,
        "derivationSuffix": refund.derivation_suffix,
        "senderIdentityKey": refund.sender_identity_key,
        "satoshis": refund.satoshis, "txid": refund.txid})))))
    return fmt("{}; the record could not be written to {}; {}", error, own(path),
               words(HELPER, "refund_printed", cap=False))


# The wait before the same payment is sent again when the answer named none.
UNNAMED_WAIT = 5


def _retry_after(response, default: float = UNNAMED_WAIT) -> float:
    """``Retry-After`` in seconds: a number or an HTTP date; ``default`` otherwise."""
    value = (response.headers.get("Retry-After") or "").strip()
    if not value:
        return default
    try:
        return max(0, int(value))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, IndexError):
        return default


# The latest time a signed answer of the door asked, in this run, not to be sent a payment
# before, by the payment's txid (_keep_wait).
_ASKED_UNTIL: dict = {}


def _hear_wait(record: dict, response) -> None:
    """An answer to a send of this payment: one the door signed, naming a wait, sets the
    time before which the payment is not presented again; an unsigned one never does."""
    asked = _retry_after(response, None) if getattr(
        response, "signature_verdict", None) == "signed" else None
    if asked is not None:
        txid = record.get("txid")
        until = time.time() + min(asked, CLOSED_RETENTION_SECONDS)      # any number adds up
        _ASKED_UNTIL[txid] = max(_ASKED_UNTIL.get(txid, 0), until)


def _keep_wait(record: dict, wait, refused=None) -> None:
    """THE one rule of every presentation of a payment presented before: a wait that a signed
    answer to a presentation asked for is kept while the payment can still be presented at the
    end of it; when it cannot, this helper goes on as if no wait had been asked.
    ``wait(seconds)`` waits the time left; False, with nothing waited, when the bounds of the
    path that presents (the quote's end, ``BOUNDS``) end first.  Either way the payment is
    presented next.  ``refused``: a 401 answered before a fresh
    handshake, heard first."""
    if refused is not None:
        _hear_wait(record, refused)
        if refused.signature_verdict == "signed":
            record["last_answer"] = {"status": refused.status_code, "signed": True}
    left = _ASKED_UNTIL.pop(record.get("txid"), 0) - time.time()
    if left >= 0.001:                       # under a millisecond: a clock's rounding
        wait(left)


def _multipart_note(record: dict, sign_whole: bool) -> str:
    """One line for any 401 to a multipart send: the switch, and retry-payment with a form."""
    if record.get("transport") != "multipart" and not (record.get("headers") or {}).get(
            "content-type", "").lower().startswith("multipart/form-data"):
        return own("")
    from lib.headers import SIGN_MULTIPART_BOUNDARY_ENV, SIGNING_OFF, SIGNING_ON
    if record.get("signing_fallback_used"):
        return fmt("; {}. {}", words(HELPER, "multipart_both", cap=False),
                   words(NEXT, "one_form", fmt(
                       "retry-payment --sign-multipart {}|{} on this record "
                       "(the {} switch: {}, {} or auto)", own(SIGNING_OFF), own(SIGNING_ON),
                       own(SIGN_MULTIPART_BOUNDARY_ENV), own(SIGNING_OFF), own(SIGNING_ON))))
    form = fmt("whole, boundary included") if sign_whole else fmt("as its media type only")
    other = own(SIGNING_OFF if sign_whole else SIGNING_ON)
    flip = (fmt("--sign-multipart {}", other) if sign_whole
            else fmt("--sign-multipart {} (or --sign-multipart-whole)", other))
    return fmt("; {}: {}", words(HELPER, "multipart_form", form, cap=False),
               words(NEXT, "other_form", (
                   fmt("the {} switch: off signs the media type only, on signs it whole as the "
                       "reference does, auto tries the other form once after an unsigned 401",
                       own(SIGN_MULTIPART_BOUNDARY_ENV)),
                   flip, fmt("{}={}", own(SIGN_MULTIPART_BOUNDARY_ENV), other)), cap=False))


def _send_pending(record: dict, path: Path, max_retries: int,
                  sign_whole: bool | None = None,
                  signing: str | None = None,
                  other_form: bool = False,
                  fallback: bool = True) -> requests.Response:
    """Re-sign the same payment and body, without ever asking for another quote.

    Implements PAID_ANSWERS.  Nothing here can reach createAction.  The quote
    window bounds when a send STARTS, never how long its answer takes.
    ``signing`` is the multipart switch's state (lib.headers.SIGNING_STATES):
    under ``auto`` an UNSIGNED 401 to a multipart send is answered once by
    presenting the same payment signed in the other form.  ``other_form``: this
    send presents the form other than the one the record was last presented in
    (``retry_payment`` under auto), so once it is sent the record shows the
    automatic fallback has tried both forms.  ``fallback=False``
    shuts the one fallback for this call.
    """
    from lib.headers import SIGNING_AUTO, signing_form
    body = base64.b64decode(record["body"]) if record["body"] is not None else None
    if sign_whole is None:
        sign_whole = bool(record.get("sign_whole_multipart_content_type", False))
    if signing is None:
        signing = record.get("multipart_signing")
    record["sign_whole_multipart_content_type"] = sign_whole
    if "transport" not in record:          # a record written by 1.1.5
        record.update(_transport_facts(record))
    multipart = record["transport"] == "multipart"
    if multipart:
        record["signing_form"] = signing_form(sign_whole)
    fallback_open = (fallback and multipart and signing == SIGNING_AUTO
                     and not record.get("signing_fallback_used"))
    last_error = fmt("no answer")
    unsent = None             # the last try's own words, when the wallet could not sign it
    retry_after = None
    ordinary_retries = 0
    unavailable_attempts = 0
    free_retry = False        # a 408/429/retryable or 202 answer: not an ordinary retry
    late_allowed = False      # the last send started inside the window and got no answer
    late_used = False
    first_send = True
    retry_limit = min(max(0, max_retries), len(PAYMENT_BACKOFF))

    def no_answer(started: float) -> None:
        nonlocal late_allowed
        record["answer_lost"] = True
        late_allowed = started < record["expires_at"]

    def wait(seconds: float) -> bool:
        if time.time() + seconds >= record["expires_at"]:
            return False
        time.sleep(seconds)
        return True

    while True:
        late = False
        if not first_send:
            if not free_retry:
                if ordinary_retries >= retry_limit:
                    break
                ordinary_retries += 1
            if retry_after is not None:
                asked = _ASKED_UNTIL.get(record["txid"], 0) > time.time()
                if not wait(retry_after) and not (asked and wait(UNNAMED_WAIT)):
                    break           # no wait of this helper's own ends in time either
                retry_after = None
            else:
                delay = PAYMENT_BACKOFF[ordinary_retries - 1]
                if time.time() + delay >= record["expires_at"] and not (late_allowed and not late_used):
                    break
                time.sleep(delay)
        _keep_wait(record, wait)
        first_send = False
        free_retry = False
        if not _window_open(record):
            if not (late_allowed and not late_used):
                break
            # Once: the last send started inside the window and its answer never
            # came.  A journalling door (nano-banana) answers it from its journal;
            # most doors answer ERR_QUOTE_EXPIRED, read as "may have taken it".
            late = late_used = True
        late_allowed = False
        started = time.time()
        # Counted, and ON DISK, before the send starts: a send that fails or is
        # killed may still have reached the door, so a record a kill leaves says
        # "sent, the door may have taken it"; one killed before this save was
        # truly never sent.  Every send passes here: the first presentation,
        # each re-presentation, retry-payment and a found payment.
        sending = {"sends": record.get("sends", 0) + 1}
        if other_form:
            sending["signing_fallback_used"] = True   # both forms tried, once this goes
        unsaved = _save_or_name(dict(record, **sending), path)
        if unsaved:
            message = fmt("Payment {}: a send starts only once the record says so on disk{}. {}.{}",
                          _txid(record["txid"]), unsaved, words(HELPER, "not_this_try"),
                          fmt(" {}", _retry_line(record, path)) if _window_open(record)
                          else own(""))
            log.error("%s", message)
            raise PaymentError(message)
        record.update(sending)
        other_form, unsent = False, None
        try:
            response = authenticated_request(
                method=record["method"], url=record["url"],
                headers=dict(record["headers"]), body=body,
                timeout=_paid_timeout(),
                _deadline=None if late else record["expires_at"],
                sign_whole_multipart_content_type=sign_whole,
                _paid=True, _again=functools.partial(_keep_wait, record, wait),
            )
        except QuoteWindowClosed as exc:
            if not getattr(exc, "after_send", False):
                record["sends"] -= 1                # nothing was sent on this try
            else:
                last_error = fmt("HTTP 401")
            break
        except Exception as exc:
            # The wallet has already broadcast. Local signing failures must
            # also retain the journal and can never restart payment creation.
            unsent = getattr(exc, "unsent", None)
            last_error = unsent or fmt("the send failed ({})", own(type(exc).__name__))
            if _never_left(exc):
                record["sends"] -= 1                # nothing was sent on this try
            else:
                no_answer(started)
            continue
        _hear_wait(record, response)
        status = response.status_code
        signed = bool(response.content) and getattr(response, "signature_verdict", None) == "signed"
        if 300 <= status < 400:
            target = response.headers.get("Location")
            record["last_answer"] = {"status": status, "signed": signed}
            raise _unresolved(record, path, fmt("the door answered HTTP {}, a redirect to {}, "
                                                "which this helper does not follow on a send; {}",
                                                status,
                                                _quoted(target) if target
                                                else fmt("no Location given"),
                                                words(HELPER, 'no_new', cap=False)))
        if not signed:
            if status in RETRY_SAME_STATUSES:
                record["last_answer"] = {"status": status, "signed": False}
                last_error = fmt("HTTP {}", status)
                unavailable_attempts += 1
                if unavailable_attempts >= MAX_UNAVAILABLE_ATTEMPTS:
                    break
                free_retry = True
                retry_after = _retry_after(response)
                continue
            if (status == 401 and fallback_open and _window_open(record)
                    and getattr(response, "signature_verdict", None) != "signed"):
                # auto: the door did not accept this request's signature (an
                # unsigned 401, after the one fresh handshake).  Present the SAME
                # payment and body once more, signed in the other form.  Once.
                record["last_answer"] = {"status": status, "signed": False}
                fallback_open = False
                sign_whole = not sign_whole
                record.update(sign_whole_multipart_content_type=sign_whole,
                              signing_form=signing_form(sign_whole),
                              signing_fallback_used=True)
                _save_or_name(record, path)
                last_error = fmt("HTTP 401 in both multipart signing forms")
                free_retry = True
                retry_after = 0
                continue
            if 400 <= status < 500:
                # Any 4xx stops, signed or not (a 401 here survived the one fresh
                # handshake). The record stays open for retry-payment by hand.
                record["last_answer"] = {"status": status, "signed": False}
                note = _multipart_note(record, sign_whole) if status == 401 else own("")
                unverified = getattr(response, "unverified", None)
                if unverified:                  # signed, and the wallet could not check it
                    raise _unresolved(record, path, fmt(
                        "the door answered HTTP {}, and {}; {}{}", status, unverified,
                        words(HELPER, 'no_new', cap=False), note))
                raise _unresolved(record, path, fmt("the door answered unsigned HTTP {}; {}{}",
                                                    status, words(HELPER, 'no_new', cap=False),
                                                    note))
            last_error = getattr(response, "unverified", None) or fmt(
                "the answer had no body or no verified BRC-104 signature")
            no_answer(started)
            continue
        # Only verified claim codes can establish a claimed payment outcome.
        try:
            parsed = response.json()
        except ValueError:
            parsed = None
        code = parsed.get("code") if isinstance(parsed, dict) else None
        server_message = (parsed.get("message", parsed.get("description"))
                          if isinstance(parsed, dict) else None)
        record["last_answer"] = {"status": status, "signed": True, "code": code,
                                 "message": server_message}
        _keep_door_routes(record, parsed)
        if 400 <= status < 500 and code == "ERR_QUOTE_EXPIRED":
            if record.get("answer_lost") or record.get("sends", 0) > 1:
                asked = _ask_door(record, path)
                if asked is not None:
                    return asked
            raise _expired_unclaimed(record, path, code, server_message)
        if status == 409 or (400 <= status < 500 and code == "ERR_PAYMENT_REPLAYED"):
            asked = _ask_door(record, path)
            if asked is not None:
                return asked
            raise _replayed(record, path, status, code, server_message)
        if status == 402:
            raise _unresolved(record, path, fmt("the door answered HTTP 402; {}",
                                                words(HELPER, "no_new", cap=False)))
        if status == 202:
            last_error = fmt("the door answered HTTP 202 (pending)")
            free_retry = True
            retry_after = max(1, _retry_after(response))
            continue
        # ``retryable`` is read on a 503 only.  Some doors also set it on a signed
        # 500 that carries an owed claim, where it means the owed refund can be
        # asked for again at its owed route; presenting the payment again cannot
        # help there, so on any status but 503 it is not read.
        retry_same = isinstance(parsed, dict) and (
            status in RETRY_SAME_STATUSES
            or (status == 503 and (parsed.get("retryable") is True or code in RETRY_SAME_CODES)))
        if retry_same:
            last_error = fmt("the door answered unavailable (HTTP {})", status)
            unavailable_attempts += 1
            if unavailable_attempts >= MAX_UNAVAILABLE_ATTEMPTS:
                break
            free_retry = True
            retry_after = _retry_after(response)
            continue
        return _answer(record, path, response, status, parsed, code, server_message, sign_whole)
    if record.get("sends", 0) >= 1:
        asked = _ask_door(record, path)
        if asked is not None:
            return asked
    raise _unresolved(record, path, unsent or (
        fmt("the sends ran out: {}", last_error) if _window_open(record)
        else fmt("sends ended ({})", last_error)))


def _ask_door(record: dict, path: Path):
    """A paid call ended with no signed final answer: at a door whose manifest names
    ``capabilities.paymentStatus``, ask it what happened to this payment
    (lib/payment_status.py).  None: nothing was settled, and 1.1.8's stop follows."""
    from lib import payment_status
    return payment_status.settle(record, path)


def _served_words(record: dict) -> str:
    """The request was served, and how much of what was paid came back."""
    back = _returned(record)
    if back is None:
        return words(HELPER, "served")
    return words(HELPER, "served_part" if back and type(record.get("satoshis")) is int
                 else "served_back", (back, record.get("satoshis")))


def _never_left(exc: Exception) -> bool:
    """The wallet could not take this send to sign, for its size, and no earlier part of it
    (one answered 401) reached the door: nothing was sent."""
    return bool(getattr(exc, "unsent", None)) and not getattr(exc, "after_send", False)


def _present_again(record: dict, path: Path, wait):
    """One more send of the SAME payment while its quote is open (the door's
    ``unconfirmed`` or ``not_known``), counted on disk before it starts as every send is.  A signed
    200, or a signed body carrying a refund, settles as 1.1.8 settles it; any other
    answer, or none, is None and the door is asked again.  Never asks the door
    itself, never calls createAction.  ``wait``: see ``_keep_wait``."""
    if not _window_open(record):
        return None
    _keep_wait(record, wait)
    sending = {"sends": record.get("sends", 0) + 1}
    if _save_or_name(dict(record, **sending), path):
        return None
    record.update(sending)
    body = base64.b64decode(record["body"]) if record["body"] is not None else None
    sign_whole = bool(record.get("sign_whole_multipart_content_type", False))
    try:
        response = authenticated_request(
            method=record["method"], url=record["url"], headers=dict(record["headers"]),
            body=body, timeout=_paid_timeout(), _deadline=record["expires_at"],
            sign_whole_multipart_content_type=sign_whole, _paid=True,
            _again=functools.partial(_keep_wait, record, wait))
    except QuoteWindowClosed as exc:
        if not getattr(exc, "after_send", False):
            record["sends"] -= 1                # nothing was sent on this try
        return None
    except Exception as exc:
        if _never_left(exc):
            record["sends"] -= 1                # nothing was sent on this try
        else:
            record["answer_lost"] = True
        return None
    _hear_wait(record, response)
    signed = bool(response.content) and getattr(response, "signature_verdict", None) == "signed"
    if not signed or 300 <= response.status_code < 400:
        return None
    try:
        parsed = response.json()
    except ValueError:
        parsed = None
    code = parsed.get("code") if isinstance(parsed, dict) else None
    server_message = (parsed.get("message", parsed.get("description"))
                      if isinstance(parsed, dict) else None)
    record["last_answer"] = {"status": response.status_code, "signed": True, "code": code,
                             "message": server_message}
    _keep_door_routes(record, parsed)
    from lib.refund import parse_refund
    if response.status_code == 200 or (isinstance(parsed, dict) and parse_refund(parsed)):
        return _answer(record, path, response, response.status_code, parsed, code,
                       server_message, sign_whole, ask=False)
    return None


def _answer(record: dict, path: Path, response, status: int, parsed, code, server_message,
            sign_whole: bool, ask: bool = True, recovered: str | None = None
            ) -> requests.Response:
    """A signed answer that is not a retry: a refund it carries is imported; a 200 or
    an imported refund closes the record; anything else stops (``terminal-unresolved``),
    after asking the door at a 5xx when ``ask``.  A 200 or a refund is the door's final
    word: its links replace those of earlier answers (``_final_routes``), unless the
    status route gave it (``recovered``), which keeps its own.  A 200 after a lost
    first answer says how it was got (``_say_recovered``)."""
    # Keep a journal when a refund cannot be imported, so it can be recovered.
    from lib.refund import parse_refund, process_refund
    refund = parse_refund(parsed) if isinstance(parsed, dict) else None
    served = status < 400
    if (status == 200 or refund) and recovered is None:
        _final_routes(record, parsed)
    if status == 200:
        _in_hand(record, path, parsed, response)
    if status == 200 and recovered is None and record.get("answer_lost"):
        recovered = PRESENTED_AGAIN
    taken_before = False
    if refund:
        try:
            result = process_refund(refund)
            taken_before = bool(result.get("taken_before"))
            if not result.get("accepted", False):
                raise PaymentError(words(WALLET, "refund_refused", time.time()))
            if not taken_before:
                response.refund_result = {
                    "processed": True, "accepted": True,
                    "satoshis": refund.satoshis, "txid": refund.txid,
                }
                if served:
                    _came_back(record, refund.txid, refund.satoshis, in_answer=True)
        except Exception as exc:
            record["response"] = _saved_answer(response)
            record.pop("refund_imported", None)     # of one saved here before it
            if served and _waits(record):
                _ungiven(record, path, response, recovered)
            else:
                record.pop("ungiven", None)
            record["terminal_at"] = time.time()
            command = _recovery_command(path, "import-refund")
            error = words(HELPER, "refund_failed", own(type(exc).__name__), cap=False)
            try:
                _save_pending(record, path)
            except OSError as save_exc:
                error = _refund_printed(path, save_exc, refund, error)
                command = None
            response.refund_result = {
                "processed": False, "accepted": False, "error": str(error),
                "path": str(path), "command": str(command) if command else None,
            }
            if command is None:     # the file at path is the record from before the send
                log.error("Payment %s: %s; %s", _txid(record["txid"]), error,
                          words(HELPER, "refund_keep", cap=False))
            else:
                log.error("Payment %s: %s. Saved response: %s. Import by hand: %s",
                          _txid(record["txid"]), error, own(path), command)
            _state(response, record, path, fmt("{}; {}", words(HELPER, "served"), error)
                   if served else error)
            _say_recovered(response, recovered if status == 200 else None, _first(record))
            return response
    if ask and status >= 500 and not refund:
        asked = _ask_door(record, path)
        if asked is not None:
            return asked
    if status == 200 or refund:
        # An answer below 400 was served, whatever came back beside it.
        state = "delivered" if served else "refunded"
        closed = _close_answered(record, path, state, status)
        _state(response, {**record, "state": state}, closed, fmt(
            "{}; record closed", _served_words(record) if served else own("payment refunded")))
        _say_recovered(response, recovered if status == 200 else None, _first(record))
    else:
        said = " ".join(str(x) for x in (code, server_message) if x)
        record.update(state="terminal-unresolved", terminal_at=time.time(),
                      server_code=code, server_status=status,
                      server_message=server_message)
        record["recovery_message"] = _stop_sentence(record, path)
        note = _multipart_note(record, sign_whole) if status == 401 else own("")
        error = _unresolved(record, path, fmt(
            "the door answered signed HTTP {}{}; {}{}", status,
            fmt(" {}", _quoted(said)) if said else own(""),
            words(HELPER, "no_new", cap=False), note))
        _save_or_name(record, path)
        _state(response, record, path, str(error))
    return response


# ---------------------------------------------------------------------------
# The record written BEFORE the wallet is asked to pay
# ---------------------------------------------------------------------------

# A listed action in one of these the wallet has sent: its coins are spent.
_SPENT_STATUSES = {"completed", "unproven", "sending"}
# Two looks beside the LISTS_* classes (see money_words): the script listed only
# in failed actions, and a run that has not asked the wallet.
LOOK_FAILED, LOOK_NOT = "only-failed", "not-looked"


def _wallet_lists(record: dict, window: int, keep: bool = True,
                  budget: float | None = None, matches=None) -> tuple[str, str, str]:
    """What the wallet lists now for the record's payee script (or for the action
    ``matches`` is true of: lib/action.py, which has no payee script): the class in
    one word (LISTS_*), for the sentences how deep it read (or why it could
    not be asked), and the look (one of LOOKS: LISTS_NOTHING split into
    nothing listed and LOOK_FAILED).  The one place an action's status is
    read; every reader of listActions comes here.  ``keep=False`` reads
    without writing anything to the record (one that holds its transaction).
    ``budget`` bounds the whole read in seconds (see STOP_LOOK_BUDGET); a read
    that runs out is LISTS_UNKNOWN.

    LISTS_SENT or LISTS_UNSENT: such an action is listed, and becomes the
    record's finding (its txid and status, and when: ``wallet_seen_at``).
    LISTS_NOTHING: no action, or only failed ones (a failed action will
    never be sent).  LISTS_UNKNOWN: the wallet could not be asked.

    A finding of a sent payment is never replaced by a later listing: its
    coins are spent and the door may hold it.  A later listing of it as
    failed is kept beside it (``wallet_failed_at``), so the sentences say
    both.  A finding of an UNSENT payment now listed only failed, or not at
    all, gives way: its status becomes ``failed`` or ``gone`` (the wallet
    dropped it and will never send it).
    """
    if not keep:
        record = {"locking_script": record.get("locking_script"),
                  "wallet_total": record.get("wallet_total")}
    try:
        scan, what = ((scan_actions, matches) if matches
                      else (scan_actions_paying, record["locking_script"]))
        actions, total, depth = scan(what, window, record.get("wallet_total"), budget)
    except Exception as exc:
        record.update(wallet_asked_at=time.time(), wallet_connect=_connect_seen(exc))
        return LISTS_UNKNOWN, type(exc).__name__, LISTS_UNKNOWN
    now = time.time()
    record.update(wallet_asked_at=now)
    record.setdefault("wallet_total", total)
    where = fmt("among the wallet's {} newest actions (read from both ends of its list)", depth)
    classes = [_status_class(action.get("status", "unknown")) for action in actions]
    held_sent = _found(record) == LISTS_SENT      # a sent finding already (1.1.7 wrote no time)
    for listed in (LISTS_SENT, LISTS_UNSENT):
        if listed in classes:
            if not (listed != LISTS_SENT and _found(record) == LISTS_SENT):
                action = actions[classes.index(listed)]
                record.update(wallet_answer="found", txid=action.get("txid"),
                              wallet_status=action.get("status", "unknown"),
                              wallet_actions=len(actions), wallet_seen_at=now)
                record.pop("wallet_failed_at", None)
                if listed == LISTS_SENT and not held_sent:    # the look that FIRST found it
                    record.setdefault("wallet_sent_seen_at", now)
            return listed, where, listed
    look = LOOK_FAILED if actions else LISTS_NOTHING
    if _found(record) == LISTS_SENT and look == LOOK_FAILED:
        record.setdefault("wallet_failed_at", now)
    elif _found(record) == LISTS_UNSENT:
        record.update(wallet_status="failed" if actions else "gone", wallet_seen_at=now)
    return LISTS_NOTHING, where, look


def _read_deep(record: dict, matches=None) -> tuple[str, str, str]:
    """THE ONE READ that says whether the wallet holds a transaction it did not answer with,
    for a payment and for an action alike: ``_wallet_lists``, as deep as a scan goes (the
    helper's own cap) and within STOP_LOOK_BUDGET.  It shows it, shows nothing, or it is
    not known (LISTS_UNKNOWN: the list could not be read, or not to its end in time).  After
    the wallet was asked and reached, it is asked again without the user's word only on a
    read that shows nothing."""
    from lib.metanet import SCAN_CAP
    return _wallet_lists(record, SCAN_CAP, budget=STOP_LOOK_BUDGET, matches=matches)


def _connect_seen(exc: BaseException):
    """What the helper saw of the connection to the wallet, from the exception's
    cause chain: "refused", "timed_out" (no answer to the connect), or None
    (another error: a wallet that could not be asked)."""
    from urllib3.exceptions import ConnectTimeoutError
    seen, chain = exc, []
    while seen is not None and len(chain) < 8 and seen not in chain:
        chain.append(seen)
        inner = seen.__cause__ or getattr(seen, "reason", None)    # never another failure's
        if inner is None and getattr(seen, "args", None) and isinstance(seen.args[0], BaseException):
            inner = seen.args[0]
        seen = inner if isinstance(inner, BaseException) else None
    if any(isinstance(e, ConnectionRefusedError) for e in chain):
        return "refused"
    if any(isinstance(e, (requests.ConnectTimeout, ConnectTimeoutError)) for e in chain):
        return "timed_out"
    return None


def _found(record: dict):
    """What the record's finding says the wallet listed: LISTS_SENT, LISTS_UNSENT,
    LISTS_NOTHING (an unsent payment it later dropped), or None."""
    if record.get("wallet_answer") != "found":
        return None
    return _status_class(record.get("wallet_status"))


def _ask_wallet(record: dict, answered: bool = False) -> str:
    """Ask the wallet (listActions, matched by the payee script) what it did. Read-only.

    A look whose nothing would settle the record is ``_read_deep``: one after a refusal
    (``answered``), and one for an unsent payment listed before.  Any other reads the
    newest WALLET_LOOKBACK and every action since the first look.

    Updates ``record`` and returns the look (one of LOOKS); the words are
    ``_money(record, look)``.  A finding is kept as ``_wallet_lists`` says.
    """
    listed, _, look = (_read_deep(record) if answered or _found(record) == LISTS_UNSENT
                       else _wallet_lists(record, WALLET_LOOKBACK))
    if record.get("wallet_answer") == "found":
        return look
    if listed == LISTS_UNKNOWN:
        record.update(wallet_answer="unavailable")
    elif answered:
        record.update(wallet_answer="none")
    else:
        record.update(wallet_answer="not-found-yet")
    return look


# While a wallet may be showing its owner an approval sheet, the helper waits
# for it as long as the quote lives, never less.  The createAction call itself
# waits for the time left in the quote (at this fleet's five-minute quote,
# about 295 seconds; 1.1.7 gave up at a fixed 120, which lost a payment its
# owner approved at about 150).  If that answer is lost sooner (a dropped
# connection, a wallet that cut the call), the wallet's newest actions are
# read every FIND_INTERVAL seconds until the quote ends: a payment approved
# late is presented within about this many seconds of appearing.
FIND_INTERVAL = 3
# The one line saying the helper is waiting appears once per request, after
# the wallet has been silent this many seconds (a wallet that pays without
# asking its owner answers well inside it).
APPROVAL_NOTICE_AFTER = 5
_TOLD: set = set()


def _say(record: dict, kind: str, line: own) -> None:
    """Each kind of line once per request, on stderr at once (a kill never reaches a later one)."""
    if (record.get("request_id"), kind) in _TOLD:
        return
    _TOLD.add((record.get("request_id"), kind))
    say("{}", line)


def _say_waiting(record: dict, look: str = LOOK_NOT) -> None:
    """What the helper is waiting on, in words true of what it knows."""
    until = words(HELPER, "keeps_looking", _when(record["expires_at"]), cap=False)
    if look == LISTS_UNKNOWN and _found(record) is None:
        from lib.metanet import wallet_url
        form = {"refused": "unreachable", "timed_out": "timed_out"}.get(
            record.get("wallet_connect"), "not_askable")
        _say(record, "unreachable",
             fmt("{}; {}.", words(WALLET, form, (own(wallet_url()), time.time())), until))
    elif look in (LISTS_UNSENT, LISTS_UNKNOWN) and _found(record) == LISTS_UNSENT:
        _say(record, "unsent", fmt("{} {}.", _money(record, look), capital(until)))
    else:
        _say(record, "waiting", fmt("{}; {}.", words(HELPER, "waiting", _record_amount(record)),
                                    until))


def _approval_notice(record: dict):
    """A timer that says, once, that the helper is waiting on the wallet."""
    import threading
    timer = threading.Timer(APPROVAL_NOTICE_AFTER, _say_waiting, args=(record,))
    timer.daemon = True
    timer.start()
    return timer


# A host name (or IP address) and port, and nothing else: such a host is written as
# it is; any other (a registry's URL can carry spaces or words in its host) is quoted.
_PLAIN_HOST = re.compile(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?")


def named_host(netloc: str):
    """A door's host for a sentence: a plain host as it is, anything else quoted."""
    return own(netloc) if _PLAIN_HOST.fullmatch(netloc or "") else netloc


def _host(record: dict):
    """The door's host, from the request's URL (``named_host``)."""
    from urllib.parse import urlparse
    netloc = urlparse(record.get("server") or record.get("url") or "").netloc
    return named_host(netloc) if netloc else own("the agent")


def _txid(value):
    """A txid for a sentence: a checked 64-hex txid as it is (the helper's); anything
    else as fmt renders it (quoted)."""
    return own(value) if valid_txid(value) else value


def _undelivered(record: dict, path: Path, why: str, look: str = LOOK_NOT,
                 detail: str = "") -> PaymentError:
    """A payment the wallet listed as sent that this helper did not present: one
    sentence.  ``why`` is one of WHY_FORMS, ``detail`` the source's words."""
    if not record.get("undelivered_why"):      # written once: a later look never rewrites it
        record["undelivered_why"] = why
        if detail:
            record["undelivered_detail"] = detail[:300]
    elif why != record["undelivered_why"]:     # a newer reason is kept beside the first
        record["undelivered_later_why"] = why
        if detail:
            record["undelivered_later_detail"] = detail[:300]
    record["UNDELIVERED"] = True
    record.setdefault("undelivered_at", time.time())
    sentence = _money(record, look)
    record["recovery_message"] = sentence
    # First in the file, so a reader cannot miss it; no state changes meaning.
    rest = {key: value for key, value in record.items() if key != "UNDELIVERED"}
    record.clear()
    record.update(UNDELIVERED=sentence, **rest)
    unsaved = _save_or_name(record, path)
    log.error("%s", sentence)
    return PaymentError(fmt("{} Record: {}.{}", sentence, own(path), unsaved))


def _present_payment(record: dict, intent_path: Path, payment: Payment,
                     max_attempts: int) -> requests.Response:
    """The transaction joins the record, renamed by its txid, and is presented."""
    headers = record["headers"]
    body = base64.b64decode(record["body"]) if record["body"] is not None else None
    original_body = body
    payment_json = json.dumps(payment, separators=(",", ":"))
    bodyless = record["method"].upper() in ("GET", "HEAD")
    if (len(payment_json) > MULTIPART_THRESHOLD and "multipart" in (record.get("transports") or [])
            and not bodyless):
        body, headers["content-type"] = build_multipart_body(
            payment_json, body, headers.get("content-type"))
    else:
        headers["x-bsv-payment"] = payment_json
    # From here the record answers by what was sent: a sentence written while no
    # transaction could be had (UNDELIVERED, "nothing to run again") is no longer
    # true, and earlier_answer never sees UNDELIVERED with a transaction.
    record.pop("UNDELIVERED", None)
    record.pop("recovery_message", None)
    record.update({
        "txid": payment.txid, "payment": payment, "state": "presenting",
        "headers": headers, "body": base64.b64encode(body).decode("ascii") if body is not None else None,
        "body_sha256": hashlib.sha256(original_body or b"").hexdigest(),
    })
    # How it travels, from the moment the transport is chosen.
    record.update(_transport_facts(record, payment_json, original_body))
    if isinstance(record.get("upload"), dict):      # its hosting is counted from here
        record["upload"] = {**record["upload"], "paid_at": time.time()}
    path = PENDING_DIR / f"{payment.txid}.json" if valid_txid(payment.txid) else intent_path
    try:
        _save_pending(record, path)
    except OSError as exc:
        say("{}. {}.", words(HELPER, "unsaved", (own(path), exc, _txid(payment.txid),
                                                  payment["derivationPrefix"],
                                                  own(payment["derivationSuffix"]),
                                                  _record_amount(record))),
            words(HELPER, "wallet_holds"))
        raise PaymentError(fmt("Payment {}: could not save the record {}: {}. The record of what "
                               "was asked stays at {}.", _txid(payment.txid), own(path), exc,
                               own(intent_path))) from exc
    if path != intent_path:
        intent_path.unlink(missing_ok=True)
    return _send_pending(record, path, max_attempts)


def _ended_why(record: dict) -> str:
    """Why a payment found sent was not presented, its quote over: ``late`` only if
    the wallet first listed it sent at or after the quote's end; else the quote
    ended before this helper presented it."""
    first = record.get("wallet_sent_seen_at")
    return ("late" if isinstance(first, (int, float)) and first >= record["expires_at"]
            else "quote_ended")


def _present_found(record: dict, path: Path, max_attempts: int,
                   look: str = LOOK_NOT) -> requests.Response:
    """Present the payment the wallet made and listed, whose answer never arrived.

    No BRC-100 call gives a listed action's bytes (see lib/beef.py), so they
    come from a public source and are kept only if they are this payment:
    the transaction hashes to the txid the wallet named, its output 0 pays the
    record's payee script the quoted amount, and its ancestry is complete.
    The same payment, presented once; never a new one.
    """
    from lib.beef import BeefError, TX_SOURCE_HOST, atomic_payment, fetch_beef
    txid = record["txid"]
    if not _window_open(record):
        raise _undelivered(record, path, _ended_why(record), look)
    try:
        raw = fetch_beef(txid, record["expires_at"], FIND_INTERVAL)
    except BeefError as exc:
        record["transaction_refused"] = f"{TX_SOURCE_HOST}: {exc}"[:300]
        raise _undelivered(record, path, "source_refused", look, str(exc)) from None
    if not record.get("undelivered_why"):
        record["undelivered_at"] = time.time()      # when the source last answered
    if raw is None:
        # fetch_beef gives up a few seconds before the quote ends.
        raise _undelivered(record, path, "not_had", look)
    try:
        atomic = atomic_payment(raw, txid, 0, record["locking_script"], record["satoshis"])
    except BeefError as exc:
        record["transaction_refused"] = f"{TX_SOURCE_HOST}: {exc}"[:300]
        raise _undelivered(record, path, "tx_refused", look, str(exc)) from None
    if not _window_open(record):
        raise _undelivered(record, path, "fetch_late", look)
    record.pop("undelivered_at", None)
    payment = Payment({
        "derivationPrefix": record["derivationPrefix"],
        "derivationSuffix": record["derivationSuffix"],
        "transaction": base64.b64encode(atomic).decode("ascii"),
    })
    payment.txid = txid
    record["transaction_source"] = TX_SOURCE_HOST
    log.info("Payment %s found in the wallet; its transaction from %s goes to the door now",
             txid, TX_SOURCE_HOST)
    return _present_payment(record, path, payment, max_attempts)


def _find_and_present(record: dict, path: Path, max_attempts: int, cause=None,
                      look: str | None = None, wait: bool = True) -> requests.Response:
    """A record holding no transaction: find the payment in the wallet and present it.

    Looks every FIND_INTERVAL seconds while the quote lives (``wait``),
    saying once that it is waiting.  A payment found inside the quote is
    presented, once; nothing here asks the wallet to pay.  ``cause`` is the
    lost createAction answer when called from ``paid_request``; ``look`` the
    look its caller made.  Every sentence about the money is ``_money``'s,
    from the latest look.
    """
    if look is None:
        look = _ask_wallet(record)
    _save_or_name(record, path)
    request = fmt("Request {}", checked(record["request_id"], HEX))

    def settled() -> bool:
        return _found(record) in (LISTS_SENT, LISTS_NOTHING)

    while wait and not settled() and time.time() + FIND_INTERVAL < record["expires_at"]:
        _say_waiting(record, look)
        time.sleep(FIND_INTERVAL)
        before = (record.get("wallet_answer"), record.get("wallet_status"))
        look = _ask_wallet(record)
        if (record.get("wallet_answer"), record.get("wallet_status")) != before:
            _save_or_name(record, path)
    if (_found(record) == LISTS_NOTHING and look in (LISTS_NOTHING, LOOK_FAILED)
            and _wallet_call(record) != STANDS):
        # An unsent finding the wallet no longer lists: earlier_answer closes it.
        closed = _close_record(record, path, NO_PAYMENT_STATE)
        raise PaymentError(fmt("{}: {} The record is closed ({}): {}.", request,
                               _money(record, look), own(NO_PAYMENT_STATE),
                               own(closed or path)))
    if cause is None and not _window_open(record):
        # The quote is over: what the record is now is earlier_answer's to say.
        looked: list = []
        answer, why = earlier_answer(record, time.time(), _lists_now_into(record, looked))
        look = looked[0] if looked else look
        if why == "no-payment":
            closed = _close_record(record, path, NO_PAYMENT_STATE)
            raise PaymentError(fmt("{}: {} The record is closed ({}): {}.", request,
                                   _money(record, look), own(NO_PAYMENT_STATE),
                               own(closed or path)))
        _save_or_name(record, path)
        if answer == WAIT or why in ("unsent", "unsent-unknown", "unknown", STANDS):
            raise PaymentError(fmt("{}: {} {}. Record: {}.", request,
                                   _stop_sentence(record, path, look),
                                   words(HELPER, 'presented_none'), own(path)))
    if _found(record) == LISTS_SENT and valid_txid(record.get("txid")):
        # The txid is on disk before anything is fetched.
        _save_or_name(record, path)
        if (_window_open(record) and look != LOOK_FAILED and not record.get("wallet_failed_at")
                and not record.get("UNDELIVERED")):     # its stop sentence is not the news
            _say(record, "found", _money(record, look))
        return _present_found(record, path, max_attempts, look)
    if cause is not None:
        lead = (words(WALLET, "error", (cause, record.get("terminal_at")))
                if getattr(cause, "answered", False) or getattr(cause, "stands", False)
                else words(HELPER, "lost_answer", cause))
        message = (fmt("{}. {} The record of what was asked ({}) is {}. Ask your wallet again "
                       "with: {}", lead, _money(record, look), _record_amount(record), own(path),
                       _recovery_command(path, 'retry-payment')))
    else:
        message = fmt("{}: {} {}.", request, _money(record, look), words(HELPER, 'presented_none'))
    record["recovery_message"] = str(message)
    unsaved = _save_or_name(record, path)
    log.error("%s%s", message, unsaved)
    raise PaymentError(fmt("{}{}{}", message,
                           fmt(" Record: {}.", own(path)) if cause is None else own(""), unsaved))


def _after_wallet_error(record: dict, path: Path, exc: Exception,
                        max_attempts: int) -> requests.Response:
    """createAction raised. Never call it again for this request: find, present or stop."""
    cause = exc.__cause__ if exc.__cause__ is not None else exc
    refused = getattr(cause, "refused", False)
    record["wallet_call"] = (STANDS if getattr(cause, "stands", False) else
                             "refused" if refused else "unreachable"
                             if getattr(cause, "unreachable", False) else "no-answer")
    txids = [txid for txid in getattr(cause, "txids", ()) if valid_txid(txid)]
    if txids:
        record["txids"] = txids
    look = None
    if refused:
        look = _ask_wallet(record, refused)
        if record.get("wallet_answer") == "none":
            # The wallet refused and confirms it made nothing: nothing to recover.
            record["wallet_error"] = str(cause)[:300]
            _close_record(record, path, "wallet-refused")
            raise PaymentError(fmt("{}. {}", words(WALLET, 'error', (cause, time.time())),
                                   _money(record, look)))
    record.update(state="wallet-answer-lost", wallet_error=str(cause)[:300],
                  terminal_at=time.time())
    _save_or_name(record, path)
    # A wallet that answered with a refusal is not waited on; a lost answer is.
    return _find_and_present(record, path, max_attempts, cause, look, wait=not refused)


class _RecordLock:
    """One lock per record (its request id), so no two runs present one payment;
    and one per request (``_request_lock``), so no two runs pay for it at once.

    ``flock`` on ``~/.x402/locks/<name>``: released by the system when the
    process ends, however it ends.  ``with`` never waits (a held lock is a
    ``False``); ``acquire(wait)`` waits up to ``wait`` seconds.  Where
    ``flock`` does not exist (Windows) no lock is taken.
    """

    def __init__(self, name: str):
        self.path = PENDING_DIR.parent / "locks" / f"{re.sub(r'[^0-9A-Za-z_-]', '_', str(name))}"
        self.fd = None

    def __enter__(self) -> bool:
        return self.acquire()

    def acquire(self, wait: float = 0) -> bool:
        import threading
        give_up = time.monotonic() + wait
        while True:
            held = self._try()
            if held or time.monotonic() >= give_up:
                return held
            threading.Event().wait(0.1)

    def _try(self) -> bool:
        try:
            import fcntl
        except ImportError:                     # no flock on this system: no lock
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        while True:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return False
            try:
                same = os.fstat(fd).st_ino == os.stat(self.path).st_ino
            except OSError:
                same = False
            if same:
                self.fd = fd
                return True
            os.close(fd)                        # unlinked by its last holder: take the new one

    def __exit__(self, *exc) -> None:
        if exc[0] is None and _HANDOVER[0] is not None and _HANDOVER[0].steps:
            _HANDOVER[0].locks.append(self)     # held until the answer is written
        else:
            self.release()

    def release(self) -> None:
        if self.fd is not None:
            try:
                self.path.unlink()
            except OSError:
                pass
            os.close(self.fd)
            self.fd = None


def _request_lock(identity: str, key: tuple) -> _RecordLock:
    """The lock of one request from one wallet identity: a `pay` holds it from before it
    asks for the 402 until its record is on disk."""
    return _RecordLock("request-" + hashlib.sha256(
        json.dumps([identity, *key]).encode("utf-8")).hexdigest())


def request_key(method: str, url: str, digest: str) -> tuple:
    """What makes two paid requests the same request: the door (scheme, host,
    port), the method, the path and query, and ``digest`` (``request_digest``)."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    port = port or {"https": 443, "http": 80}.get(scheme)
    return (scheme, (parts.hostname or "").lower(), port, method.upper(),
            parts.path or "/", parts.query, digest)


def request_digest(body, tag: str | None = None) -> str:
    """The sha256 that names a request's body for ``request_key``.

    A JSON body is read with its keys sorted at every depth, so the same body
    rebuilt in another key order is the same request (the bytes sent are not
    touched); any other body is its bytes; no body and an empty body are alike.
    ``tag`` adds what the body does not carry (``upload``: the file's sha256).
    """
    data = _normal_body(body) or b""
    try:
        data = json.dumps(json.loads(data), sort_keys=True,
                          separators=(",", ":")).encode("utf-8")
    except (ValueError, UnicodeDecodeError, RecursionError):
        pass
    if tag:
        data += b"\n" + tag.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _record_body(record: dict) -> bytes | None:
    """The caller's body a record was paid for (None if the record cannot say)."""
    if record.get("body") is None:
        return b""
    sent = base64.b64decode(record["body"])
    headers = record.get("headers") or {}
    if "payment" in record and "x-bsv-payment" not in headers:
        return _caller_body_from_envelope(sent, headers.get("content-type", ""))
    return sent


def _record_key(record: dict) -> tuple | None:
    if not isinstance(record.get("url"), str) or not isinstance(record.get("method"), str):
        return None
    digest = record.get("request_sha256")
    if not isinstance(digest, str):
        # Written before 1.1.8: the key is read from the body the record holds.
        body = _record_body(record) if "body" in record else None
        if body is not None:
            digest = request_digest(body)
        elif isinstance(record.get("body_sha256"), str):
            digest = record["body_sha256"]
        else:
            return None
    return request_key(record["method"], record["url"], digest)


def _tie(record: dict, identity: str, key: tuple = ()) -> str:
    """What a closed record holds of its wallet (``wallet_tie``), and of its wallet and its
    request together (``request_tie``): the sha256 of the JSON list of the wallet's identity
    key, the record's own id and, for the second, every part of the request's key
    (``request_key``).  Two records carry different ones, whoever paid and for whatever."""
    return hashlib.sha256(json.dumps(
        [identity, record.get("request_id"), *key]).encode("utf-8")).hexdigest()


def _another_wallet_s(record: dict) -> bool:
    """The record, open or closed, says it was paid from another wallet identity than the one
    asked now: compared before anything of it is read out."""
    if "wallet_tie" in record:
        return record["wallet_tie"] != _tie(record, _identity_now())
    return record.get("identity_key") not in (None, _identity_now())


def _is_of(record: dict, key: tuple, identity: str) -> bool:
    """THE one test that a record, open or closed, is of this request and paid from this
    wallet identity.  One closed before 1.1.13 has no tie: by the identity key, if it holds it."""
    if "request_tie" in record:
        return record["request_tie"] == _tie(record, identity, key)
    return record.get("identity_key") == identity and _record_key(record) == key


def _same_request(key: tuple, identity: str) -> list[tuple[Path, dict]]:
    """Records of this request, paid from this wallet identity, newest first: every
    one in pending/, and those closed as served-not-kept (the door served the
    payment and keeps no copy of the answer: only --pay-again buys it again) or as a
    paid upload whose result has not been given (``slot_of``)."""
    found = []
    entries = [*(PENDING_DIR.glob("*.json") if PENDING_DIR.is_dir() else ()),
               *(_closed_dir().glob("*.json") if _closed_dir().is_dir() else ())]
    for entry in entries:
        try:
            record = json.loads(entry.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        if (entry.parent != PENDING_DIR and record.get("state") != SERVED_UNKEPT
                and slot_of(record, time.time()) is None):
            continue
        try:
            same = _is_of(record, key, identity)
        except (ValueError, TypeError, KeyError):
            same = False
        if same:
            found.append((entry, record))
    found.sort(key=lambda item: item[1].get("created_at") or 0, reverse=True)
    return found


# ---------------------------------------------------------------------------
# One request, one payment: what an earlier record of the same request does
# ---------------------------------------------------------------------------

# The four answers.  RESUME: take the record over (no new quote, no new
# payment).  WAIT: a wallet may still be showing its owner a sheet for it.
# STOP: a payment exists, or the wallet holds an unsent one, and this helper
# can no longer deliver it.  IGNORE: it does not stand in the way.
RESUME, WAIT, STOP, IGNORE = "resume", "wait", "stop", "ignore"
# A createAction call that ended with no answer (a timeout, a killed run) may
# have left a sheet on its owner's screen: for this many seconds after the
# quote's end, pay waits instead of paying anew.
SHEET_GRACE = 900
# What the wallet lists NOW for a record's payee script, read as deep as it allows.
LISTS_SENT, LISTS_UNSENT, LISTS_NOTHING, LISTS_UNKNOWN = "sent", "unsent", "nothing", "cannot-ask"
# States a record is closed in; a record in pending/ holding one is a leftover.
SERVED_STATES = ("delivered", "refunded", "wallet-refused", NO_PAYMENT_STATE)
# Closed on the door's own word, asked after a paid call (lib/payment_status.py):
# it served the payment and keeps no copy of the answer; it credited nothing.
SERVED_UNKEPT = "served-not-kept"
STATUS_CLOSED_STATES = (SERVED_UNKEPT, "not-credited")
# Every state this helper writes in a record; a record file handed to retry-payment may
# say anything, and a state outside these is quoted.
RECORD_STATES = (*OPEN_STATES, *STOPPED_STATES, *SERVED_STATES, *STATUS_CLOSED_STATES,
                 REFUND_STATE, *ACTION_STATES)
# The forms of a request id (os.urandom hex) and a derivation suffix (base64) it draws.
HEX = re.compile("[0-9a-f]+")
BASE64 = re.compile("[A-Za-z0-9+/]+={0,2}")


def _status_word(status):
    """A wallet's status for a sentence: a BRC-100 status word as it is, anything else
    the wallet's own words (quoted, as fmt quotes any other string)."""
    known = (*_SPENT_STATUSES, "unsigned", "unprocessed", "nosend", "nonfinal", "failed",
             "gone", "unknown")
    return own(status) if status in known else status


def _status_class(status) -> str:
    """A listed action's status: sent; unsent (held, it may yet be sent); or
    nothing (failed: the wallet will never send it)."""
    if status in _SPENT_STATUSES:
        return LISTS_SENT
    if status in ("failed", "gone"):    # "gone": an unsent finding the wallet dropped
        return LISTS_NOTHING
    return LISTS_UNSENT


# The wallet's answer may stand beside a transaction it made (MetaNetClientError.stands).
STANDS = "stands"


def _wallet_call(record: dict) -> str:
    """How the one createAction call ended: ``refused`` (the wallet answered no),
    ``unreachable`` (the connection was never made), STANDS (an answer that may stand
    beside a transaction) or ``no-answer`` (a timeout, a dropped connection, a killed
    run, the wallet's own failure, or a record from before 1.1.8)."""
    call = record.get("wallet_call")
    return call if call in ("refused", "unreachable", STANDS) else "no-answer"


def earlier_answer(record: dict, now: float, lists_now) -> tuple[str, str]:
    """For an earlier record of the same request, at ``now``: one of RESUME,
    WAIT, STOP or IGNORE, and the reason in a word.  Nothing else decides it.

    ``lists_now()`` says what the wallet lists for the record's payee script
    now (LISTS_*); it is called at most once, and only for a record holding
    no transaction whose answer depends on it.  The reason ``no-payment``
    (IGNORE) means the record is to be closed as ``no-payment-found``.
    README, "One request, one payment", is this function as a table.
    """
    if record.get("bought_again_at") is not None:
        return IGNORE, "bought-again"
    if record.get("state") == SERVED_UNKEPT:
        return STOP, "served-unkept"               # the door served it; no copy is kept
    slot = slot_of(record, now)
    if slot is not None:                            # a paid upload, its result not given yet
        return {"no-slot": STOP, "slot-expired": IGNORE}.get(slot, RESUME), slot
    if record.get("closed_at") is not None:
        return IGNORE, "closed"
    if "ungiven" in record:
        return RESUME, "ungiven"                   # its answer is on disk, and is given from it
    if "response" in record:
        return IGNORE, "saved-refund"              # the door answered, with a refund
    state = record.get("state", "presenting")
    if state in SERVED_STATES:
        return IGNORE, "served"
    expires_at = record.get("expires_at")
    ended = now - expires_at if isinstance(expires_at, (int, float)) else float("inf")
    quote_open = ended < 0
    if "payment" in record:
        if state in STOPPED_STATES:
            return STOP, "door-answered"
        if record.get("UNDELIVERED"):
            return STOP, "undelivered"
        if not quote_open:
            return STOP, "sent-unsettled" if record.get("sends", 0) > 0 else "never-sent"
        return RESUME, "open"
    if record.get("UNDELIVERED"):
        return STOP, "undelivered"
    seen = _found(record)
    if seen == LISTS_SENT:
        return (RESUME, "open") if quote_open else (STOP, "found-sent")
    call = _wallet_call(record)
    if quote_open and call in ("no-answer", STANDS):
        return RESUME, "open"                       # the payment may yet appear
    listed = lists_now()
    if listed in (LISTS_SENT, LISTS_UNSENT):
        if quote_open:
            return RESUME, "open"
        return STOP, "found-sent" if listed == LISTS_SENT else "unsent"
    if call == STANDS:
        return STOP, STANDS                         # no list says that nothing was sent
    if listed == LISTS_NOTHING:
        if seen is not None or call != "no-answer" or ended >= SHEET_GRACE:
            return IGNORE, "no-payment"
        return WAIT, "sheet"
    # The wallet cannot be asked now.
    if seen == LISTS_UNSENT:
        return (RESUME, "open") if quote_open else (STOP, "unsent-unknown")
    if call == "unreachable":
        return IGNORE, "no-sheet"                   # it never got the call
    if call == "no-answer" and ended < SHEET_GRACE:
        return WAIT, "sheet"
    return STOP, "unknown"                          # refused, or no answer: not confirmed


# A look made before a stop speaks (earlier_answer's, or the one bounded read)
# holds the request's locks, so it has one overall time budget, about one wallet
# call's timeout: a deep read of a slow wallet (up to 207 calls) that runs past
# it is "could not be asked", and the stop still prints its sentence.
STOP_LOOK_BUDGET = 30


def _lists_now(record: dict) -> str:
    """What the wallet lists now for the record's payee script, read as deep as it allows."""
    return _read_deep(record)[0]


def _lists_now_into(record: dict, looked: list):
    """``lists_now`` for earlier_answer that also keeps the look, for the words."""
    def lists_now() -> str:
        listed, _, look = _read_deep(record)
        looked.append(look)
        return listed
    return lists_now


def _look(record: dict) -> str:
    """One bounded read, before a money sentence is printed by a run that has
    not asked the wallet: a record holding its transaction is not written to."""
    return _wallet_lists(record, WALLET_LOOKBACK, keep="payment" not in record,
                         budget=STOP_LOOK_BUDGET)[2]


# ---------------------------------------------------------------------------
# What the helper says about the buyer's money: one function, from what each
# source told it (the record, and this run's look), what it did itself, and
# what earlier_answer says happens next.  Never where the money is.
# ---------------------------------------------------------------------------

# A look at the wallet, in the words of the money sentences: the four LISTS_*
# values of _wallet_lists, with LISTS_NOTHING split in two (nothing listed at
# all, or the script listed only in failed actions), and LOOK_NOT when this
# run did not ask the wallet (LOOK_FAILED and LOOK_NOT are defined above).
LOOKS = (LISTS_SENT, LISTS_UNSENT, LISTS_NOTHING, LOOK_FAILED, LISTS_UNKNOWN, LOOK_NOT)
# The clock, for a sentence: the quote is open; it ended less than SHEET_GRACE
# ago; or longer ago.
CLOCK_OPEN, CLOCK_GRACE, CLOCK_LATER = "open", "grace", "later"

# A clause is one of four kinds, and there is no fifth: no clause says as a
# bare fact that a payment was or was not made, or where coins are.
SEEN = "seen"   # what a NAMED source said, and when (the source's own words quoted)
DID = "did"     # what this helper itself did, from its own record
DO = "do"       # what the buyer can do next: earlier_answer's verdict, never per case
IF = "if"       # a conditional that names its condition and concludes nothing alone
KINDS = (SEEN, DID, DO, IF)
# The tags: who speaks.  Each tag is of one kind.
WALLET, DOOR, SOURCE = "wallet", "door", "source"
HELPER, NEXT, COND = "helper", "next", "if"
CLAUSE_KIND = {WALLET: SEEN, DOOR: SEEN, SOURCE: SEEN, HELPER: DID, NEXT: DO, COND: IF}
# The DO form for each verdict of earlier_answer; a STOP's follows its reason.
NEXT_FOR = {RESUME: "resume", WAIT: "wait", STOP: "stop", IGNORE: "ignore"}
# A STOP whose record holds no payment: the wallet could not be asked (look again
# once it can), it holds one unsent (what the buyer can do there), or its answer may
# stand beside one (only the buyer's word pays anew).
STOP_FOR = {"unknown": "stop_ask", "unsent-unknown": "stop_ask", "unsent": "stop_unsent",
            STANDS: "stop_stands", "served-unkept": "buy_again"}
# A paid upload whose result has not been given (slot_of): what to do.
SLOT_FOR = {"slot": "slot", "stored": "stored", "slot-expired": "slot_expired",
            "no-slot": "no_slot"}


def next_form(verdict: tuple) -> str:
    """The DO form for earlier_answer's (answer, reason)."""
    answer, reason = verdict
    if reason in SLOT_FOR:
        return SLOT_FOR[reason]
    return STOP_FOR.get(reason, "stop") if answer == STOP else NEXT_FOR[answer]
# A look, as the listing earlier_answer reads (a run that did not look knows nothing).
_LISTED = {LISTS_SENT: LISTS_SENT, LISTS_UNSENT: LISTS_UNSENT, LISTS_NOTHING: LISTS_NOTHING,
           LOOK_FAILED: LISTS_NOTHING, LISTS_UNKNOWN: LISTS_UNKNOWN, LOOK_NOT: LISTS_UNKNOWN}
# Why a payment the wallet listed as sent was not presented: the record's
# ``undelivered_why``, one form each (not_had is the public source's word).
WHY_FORMS = ("late", "quote_ended", "not_had", "source_refused", "tx_refused", "fetch_late")


class History(NamedTuple):
    """What the record says each source said and this helper did, and nothing else.

    ``kind``: ``made`` (the record holds a transaction); ``sent`` (no
    transaction; the wallet listed a sent payment); ``unsent`` (it listed an
    unsent one); ``gone`` (it listed an unsent one that a later look found
    failed or no longer listed); ``none`` (it has listed nothing).  The
    times: ``made_at`` when the wallet was asked to pay, ``seen_at`` the look
    that gave the finding (or its going), ``failed_at`` a look that listed a
    sent finding failed, ``door_at`` the door's last answer, ``why_at`` the
    public source's, ``asked_at`` this run's look.  ``door`` is the door's
    final word (``expired``, ``expired-after``, ``replayed``,
    ``replayed-lost``, ``unresolved``, ``refunded``, ``delivered``) and
    ``said`` its words; ``found``: a made payment whose bytes came from the
    public source after the wallet listed it; ``lost``: a send's answer never
    arrived; ``why``/``why_detail``: one of WHY_FORMS, and its detail.
    """
    kind: str
    txid: str = ""
    status: str | None = None
    seen_at: float | None = None
    failed_at: float | None = None
    call: str = "no-answer"
    sends: int = 0
    door: str | None = None
    said: str = ""
    sats: object = None
    host: str = own("the agent")
    expires_at: float = 0.0
    made_at: float | None = None
    door_at: float | None = None
    found: bool = False
    lost: bool = False
    why: str | None = None
    why_detail: str = ""
    why_at: float | None = None
    routes: tuple = ()
    asked_at: float | None = None
    slot_until: float | None = None     # when a paid upload's place ends (_slot_until)
    back: int | None = None             # what came back beside a served answer (_returned)
    txids: tuple = ()                   # those the wallet's answer named


class Said(NamedTuple):
    """A money sentence: its text, its tags, and how it was made: ``parts`` is
    (connector, tag, form) per clause, the text being each connector followed by
    MONEY_CLAUSES[tag][form] of the history (capitalized at a sentence's start)."""
    text: str
    tags: frozenset
    parts: tuple = ()


def _history(record: dict, asked_at: float | None = None) -> History:
    """The record's history, for money_words; ``asked_at`` is this run's look."""
    state = record.get("state")
    door = None
    if "payment" in record or "transport" in record:
        kind = "made"
        if state in ("expired-unclaimed", "expired-after-send"):
            door = ("expired-after" if state == "expired-after-send" or record.get("answer_lost")
                    or record.get("sends", 0) > 1 else "expired")
        elif state == "replayed-unconfirmed":
            door = "replayed-lost" if record.get("answer_lost") else "replayed"
        elif state == "terminal-unresolved":
            door = "unresolved"
        elif state in ("refunded", "delivered"):
            door = _outcome(record)
        if "response" in record:
            door = "refund-saved"
    else:
        kind = {LISTS_SENT: "sent", LISTS_UNSENT: "unsent", LISTS_NOTHING: "gone",
                None: "none"}[_found(record)]
    said = " ".join(str(x) for x in (record.get("server_status"), record.get("server_code"),
                                      record.get("server_message")) if x)
    expires_at = record.get("expires_at")
    why = record.get("undelivered_why")
    routes = record.get("door_routes") or {}
    return History(
        kind=kind, txid=record["txid"] if valid_txid(record.get("txid")) else "",
        status=_status_word(record.get("wallet_status")), seen_at=record.get("wallet_seen_at"),
        failed_at=record.get("wallet_failed_at"), call=_wallet_call(record),
        sends=max(record.get("sends", 0) or 0, 1 if door in ("delivered", "refunded") else 0),
        door=door,
        said=f"HTTP {said}" if said else "", sats=record.get("satoshis"), host=_host(record),
        expires_at=expires_at if isinstance(expires_at, (int, float)) else 0.0,
        made_at=record.get("created_at"),
        door_at=record.get("terminal_at") or record.get("closed_at"),
        found=bool(record.get("transaction_source")), lost=bool(record.get("answer_lost")),
        why=(why if why in WHY_FORMS else "undelivered") if why or record.get("UNDELIVERED")
        else None,
        why_detail=str(record.get("undelivered_detail") or ""),
        why_at=record.get("undelivered_at"),
        routes=tuple(routes[key] for key in ("poll_url", "status_url", "owed_url") if key in routes),
        asked_at=asked_at, slot_until=_slot_until(record.get("upload") or {}),
        back=_returned(record) if door == "delivered" else None,
        txids=tuple(filter(valid_txid, record.get("txids") or ())))


def _clock(expires_at: float, now: float) -> str:
    if now < expires_at:
        return CLOCK_OPEN
    return CLOCK_GRACE if now - expires_at < SHEET_GRACE else CLOCK_LATER


def _utc(seconds, form: str = "%Y-%m-%d %H:%M:%S UTC") -> own | None:
    """``seconds`` since 1970 as a UTC time.  None for what is no time, whatever a record
    holds: a JSON true is no number, and a year has four digits."""
    if type(seconds) not in (int, float):
        return None
    try:
        utc = time.gmtime(seconds)
    except (ValueError, OverflowError, OSError):
        return None
    return own(time.strftime(form, utc)) if 1000 <= utc.tm_year <= 9999 else None


def _at(seconds) -> str:
    at = _utc(seconds)
    return fmt("at {}", at) if at else fmt("at a time not recorded")


def paid_when(record: dict) -> tuple[dict, own]:
    """When a record was made (its ``created_at``), as its payment's time or its action's:
    the fields ``paid_at`` (UTC) and ``paid_ago`` (by this machine's clock), and the words.
    A record that does not say has no field; a clock set back since then, no ``paid_ago``."""
    made = record.get("created_at")
    at = _utc(made, "%Y-%m-%dT%H:%M:%SZ")
    if at is None:
        return {}, _at(None)
    passed = time.time() - made
    if passed < 0:
        return {"paid_at": at}, fmt("at {}", at)
    ago = _ago(int(passed))
    return {"paid_at": at, "paid_ago": ago}, fmt("at {}, {} ago", at, ago)


def _ago(seconds: int) -> own:
    """A length of time, short: "14 s", "5 min", "7 h 12 min", "3 d", "3 d 5 h"."""
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86400
    if not hours:
        return fmt("{} min", minutes) if minutes else fmt("{} s", seconds)
    large, small = ((fmt("{} d", days), (hours % 24, own("h"))) if days else
                    (fmt("{} h", hours), (minutes % 60, own("min"))))
    return fmt("{} {} {}", large, *small) if small[0] else large


def _t(h: History) -> str:
    return fmt("payment {}", own(h.txid)) if h.txid else fmt("a payment")   # a checked 64-hex txid


def _amount(h: History) -> str:
    return fmt("{} sats to {}", h.sats, h.host)


def _times(n: int) -> str:
    return {1: fmt("once"), 2: fmt("twice")}.get(n) or fmt("{} times", n)


_ANY_PAYMENT = own("a payment for this request")


def _source_host() -> own:
    from lib.beef import TX_SOURCE_HOST
    return own(TX_SOURCE_HOST)


# Every clause about the buyer's money, by who speaks: tag -> form -> words,
# from the history ``h`` and, for a site's own clause, its argument ``x``.  A
# tag's kind is CLAUSE_KIND[tag].  money_words picks (tag, form) pairs and
# joins them with CONNECTORS; it writes no words of its own.  A site that
# says what this helper did, or what to do, takes its words from here too
# (``words``): no string outside this table names a payment, coins, a refund
# or an operator (tests/test_money_words.py walks every file for it).
MONEY_CLAUSES = {
    WALLET: {
        "answered": lambda h, x: (fmt("your wallet answered with {} of {} (asked {})", _t(h),
                                      _amount(h), _at(h.made_at))),
        "refused": lambda h, x: (fmt("your wallet answered that it refused to make the payment "
                                     "(asked {})", _at(h.made_at))),
        STANDS: lambda h, x: (fmt("your wallet {} (asked {})",
                                  fmt("named txid {} and gave no transaction to present",
                                      joined(" and ", map(own, h.txids))) if h.txids else
                                  own("gave no transaction this helper can present, and did "
                                      "not say that nothing was sent"),
                                  _at(h.made_at))),
        "listed_sent": lambda h, x: (fmt("your wallet listed {} of {} as sent (status {}, asked "
                                         "{})", _t(h), _amount(h), h.status, _at(h.seen_at))),
        "listed_unsent": lambda h, x: (fmt("your wallet listed {} for this request as not yet sent"
                                           " (status {}, asked {})", _t(h), h.status,
                                           _at(h.seen_at))),
        "gone_failed": lambda h, x: (fmt("your wallet had listed an unsent payment for this "
                                         "request, then listed it as failed (asked {})",
                                         _at(h.seen_at))),
        "gone_nowhere": lambda h, x: (fmt("your wallet had listed an unsent payment for this "
                                          "request, then no longer listed it (asked {})",
                                          _at(h.seen_at))),
        "failed_at": lambda h, x: fmt("your wallet later listed it as failed (asked {})",
                                      _at(h.failed_at)),
        "now_sent": lambda h, x: fmt("your wallet lists it as sent (asked {})", _at(h.asked_at)),
        "now_failed": lambda h, x: fmt("your wallet lists it as failed (asked {})",
                                       _at(h.asked_at)),
        "now_unsent": lambda h, x: fmt("your wallet lists it as not sent (asked {})",
                                       _at(h.asked_at)),
        "now_unlisted": lambda h, x: fmt("your wallet does not list it (asked {})",
                                         _at(h.asked_at)),
        "none": lambda h, x: (fmt("your wallet lists no payment for this request (asked {})",
                                  _at(h.asked_at))),
        "only_failed": lambda h, x: (fmt("your wallet lists a payment for this request only as "
                                         "failed (asked {})", _at(h.asked_at))),
        "unknown": lambda h, x: fmt("your wallet could not be asked ({})", _at(h.asked_at)),
        # x is (its txid or None, its status, when).
        "action_listed": lambda h, x: (fmt("your wallet lists an action with this description "
                                           "and these outputs ({}status {}, asked {})",
                                           fmt("txid {}, ", own(x[0])) if x[0] else own(""),
                                           _status_word(x[1]), _at(x[2]))),
        # A site's: x is (the wallet's address, when).
        "unreachable": lambda h, x: (fmt("your wallet at {} could not be reached ({}): it refused "
                                         "the connection", x[0], _at(x[1]))),
        "timed_out": lambda h, x: (fmt("your wallet at {} could not be reached ({}): it did not "
                                       "answer the connection", x[0], _at(x[1]))),
        "not_askable": lambda h, x: fmt("your wallet at {} could not be asked ({})", x[0],
                                        _at(x[1])),
        # x is (the wallet's words, when).
        "error": lambda h, x: fmt("your wallet answered ({}): {}", _at(x[1]), _quoted(x[0])),
        # x is (the satoshis, when).
        "refund_taken": lambda h, x: fmt("your wallet took in a refund of {} sats ({})", x[0],
                                         _at(x[1])),
        # x is when.
        "refund_refused": lambda h, x: fmt("your wallet did not take in the refund ({})", _at(x)),
        # x is (the one txid, the other, when).
        "refunds_refused": lambda h, x: fmt(
            "your wallet did not take in the refunds {} and {} ({})", x[0], x[1], _at(x[2])),
        # x is (the txid taken in, the txid refused, when).
        "refund_one_of_two": lambda h, x: fmt(
            "your wallet took in the refund {} and did not take in the refund {} ({})", x[0], x[1],
            _at(x[2])),
    },
    DOOR: {
        "expired": lambda h, x: (fmt("{} answered that the quote had expired ({})", h.host,
                                     _at(h.door_at))),
        "said": lambda h, x: fmt("{} answered {} ({})", h.host, _quoted(h.said), _at(h.door_at)),
        "refunded": lambda h, x: (fmt("{} answered with a refund, and your wallet took it in ({})",
                                      h.host, _at(h.door_at))),
        "delivered": lambda h, x: fmt("{} answered HTTP 200 ({})", h.host, _at(h.door_at)),
        "delivered_part": lambda h, x: (fmt("{} served the request ({}), and {} of the {} sats "
                                            "paid came back as a refund your wallet took in",
                                            h.host, _at(h.door_at), h.back, h.sats)),
        "delivered_back": lambda h, x: (fmt("{} served the request ({}), and a refund came back "
                                            "that your wallet took in", h.host, _at(h.door_at))),
        "refund_saved": lambda h, x: (fmt("{} answered with a refund ({}) that your wallet did not"
                                          " take in", h.host, _at(h.door_at))),
        # A site's: x is (the door's host, status, its words, when).
        "upload": lambda h, x: (fmt("{} answered /upload with HTTP {} ({}): {}", x[0], x[1],
                                    _at(x[3]), _quoted(x[2]))),
        # The door's answers to "what happened to this payment" (lib/payment_status.py).
        # x is (the door's words, when).
        "status_said": lambda h, x: (fmt("{} answered what happened to {} ({}): {}", h.host,
                                         _t(h), _at(x[1]), _quoted(x[0]))),
        "status_unread": lambda h, x: (fmt("{} answered what happened to {} in a form this "
                                           "helper does not read ({}): {}", h.host, _t(h),
                                           _at(x[1]), _quoted(x[0]))),
        "served_unkept": lambda h, x: (fmt("{} answered that it served {} and keeps no copy of "
                                           "the answer ({}): {}", h.host, _t(h), _at(x[1]),
                                           _quoted(x[0]))),
        "refunded_unkept": lambda h, x: (fmt("{} answered that it refunded {} and no longer "
                                             "keeps the receipt ({})", h.host, _t(h), _at(x[1]))),
        "copy_unknown": lambda h, x: (fmt("{} answered that it does not know {} now ({}); a kept "
                                          "answer is kept for a time, 24 hours at an "
                                          "x402agency.com service, and given to the wallet "
                                          "identity that paid", h.host, _t(h), _at(x))),
        "not_credited": lambda h, x: (fmt("{} answered that it did not credit {} and took "
                                          "nothing ({}): {}", h.host, _t(h), _at(x[1]),
                                          _quoted(x[0]))),
        "not_known": lambda h, x: (fmt("{} answered {}, each a minute or more after the last, "
                                       "that it does not know {} (last {})", h.host,
                                       _times(x[0]), _t(h), _at(x[1]))),
        "owed_open": lambda h, x: (fmt("{} answered that a refund for {} is owed at {} and did "
                                       "not settle it when asked ({})", h.host, _t(h), x[0],
                                       _at(x[1]))),
        # x is (the refund's satoshis, when).
        "refund_share": lambda h, x: (fmt("{} answered that it paid a refund of {} sats for {} "
                                          "and could not say whether that is the whole payment "
                                          "({})", h.host, x[0], _t(h), _at(x[1]))),
        # x is when the door said it.
        "served_unkept_on": lambda h, x: (fmt("{} answered on {} that it served {} and keeps no "
                                              "copy of the answer", h.host, x, _t(h))),
    },
    SOURCE: {
        "not_had": lambda h, x: (fmt("the public source {} did not have its transaction (asked "
                                     "until {})", _source_host(),
                                     _when(h.why_at) if h.why_at else fmt("the end"))),
    },
    HELPER: {
        "presented": lambda h, x: fmt("this helper presented it to {} {}", h.host, _times(h.sends)),
        "lost": lambda h, x: "and the answer to a send did not arrive",
        "not_presented": lambda h, x: fmt("this helper has not presented it to {}", h.host),
        "presenting": lambda h, x: fmt("this helper is presenting it to {} now", h.host),
        "no_txid": lambda h, x: "this helper holds no txid for it, so cannot present it",
        "not_asked": lambda h, x: "this run did not ask your wallet",
        "late": lambda h, x: (fmt("this helper learned of it only after the quote ended at {}, so "
                                  "did not present it", _when(h.expires_at))),
        "quote_ended": lambda h, x: (fmt("the quote ended at {} before this helper presented it",
                                         _when(h.expires_at))),
        "not_had": lambda h, x: "so this helper did not present it",
        "undelivered": lambda h, x: "this helper did not present it",
        "source_refused": lambda h, x: (fmt("this helper could not use what {} gave for it ({}), "
                                            "so did not present it", _source_host(),
                                            _quoted(h.why_detail))),
        "tx_refused": lambda h, x: (fmt("this helper refused the transaction {} gave ({}), so did "
                                        "not present it", _source_host(), _quoted(h.why_detail))),
        "fetch_late": lambda h, x: (fmt("the quote ended at {} while this helper fetched its "
                                        "transaction, so it did not present it",
                                        _when(h.expires_at))),
        # A site's own acts.
        "no_request": lambda h, x: "this run made no payment request",
        "no_new": lambda h, x: "this helper made no new payment request",
        "presented_none": lambda h, x: "this run presented nothing",
        "not_this_try": lambda h, x: "nothing was presented on this try",
        "lost_answer": lambda h, x: (fmt("this helper asked your wallet for the payment once and "
                                         "its answer did not arrive ({})", _quoted(x))),
        "waiting": lambda h, x: (fmt("waiting for your wallet (approve the payment if it asks): {}",
                                     x)),
        "keeps_looking": lambda h, x: (fmt("this helper keeps looking until the quote ends at {} "
                                           "and makes no second payment request", x)),
        "paying": lambda h, x: (fmt("paying {}: the record is {}; if this command is stopped, "
                                    "finish it with: {}", x[0], x[1], x[2])),
        "resuming": lambda h, x: (fmt("resuming payment {}: this request already has an open "
                                      "record, so this run makes no new payment request", x)),
        "another_run": lambda h, x: (fmt("another run of this helper is working on this request "
                                         "now (record {}); this run made no payment request", x)),
        "another_starting": lambda h, x: (fmt("another run of this helper has been starting a "
                                              "payment for this same request for {} seconds; this "
                                              "run made no payment request", x)),
        "another_begun": lambda h, x: ("another run of this helper is working on this same request "
                                       "now; this run presented nothing and made no payment "
                                       "request"),
        "another_asking": lambda h, x: (fmt("another run of this helper is asking the door what "
                                            "happened to a payment already made for this same "
                                            "request (record {}); this run made no payment "
                                            "request", x)),
        "asked_wait": lambda h, x: (fmt("{} asked for a wait: this helper presents the same "
                                        "payment again in {} seconds", h.host, x)),
        # `execute-action`, its result not written out; x is the txid.
        "action_sent": lambda h, x: (fmt("the transaction WAS SENT: txid {}, inscription {}_0",
                                         x, x)),
        "action_unsent": lambda h, x: (fmt("the transaction was MADE AND NOT SENT, as noSend "
                                           "asked: {}", fmt("txid {}", x) if x else
                                           own("the wallet named no txid"))),
        "action_unnamed": lambda h, x: ("this helper asked your wallet to make and send the "
                                        "transaction, and the wallet named no txid"),
        # x is when.
        "action_asked": lambda h, x: fmt("this helper asked your wallet for this action {}", x),
        # x is (when, the error).
        "action_no_answer": lambda h, x: (fmt("this helper asked your wallet for this action {}, "
                                              "and an answer did not arrive ({})", x[0], x[1])),
        "action_unasked": lambda h, x: "so it never got the request",
        "action_not_sent": lambda h, x: "the transaction was NOT SENT",
        "action_not_made": lambda h, x: "the transaction was NOT MADE",
        "action_not_asked": lambda h, x: "this run did not ask your wallet",
        # x is the txid, the only one named.
        "action_named": lambda h, x: fmt("your wallet has named txid {} for this action", own(x)),
        # x is the txid a record holds of a request before its own: the only one.
        "action_named_before": lambda h, x: (fmt("your wallet named txid {} for an earlier "
                                                 "request of this action", own(x))),
        # x is the txids of the requests before its own: which request each is of, and
        # whether each is this action's, is the wallet's to say.
        "action_named_earlier": lambda h, x: (fmt("your wallet's answers to earlier requests of "
                                                  "this action have named txid {}",
                                                  joined(" and ", map(own, x)))),
        # x is the txids: of several named, which are this action's is the wallet's to say.
        "action_named_some": lambda h, x: (fmt("your wallet's answers have named txid {}",
                                               joined(" and ", map(own, x)))),
        "action_unlisted": lambda h, x: (fmt("this helper could not read your wallet's list of "
                                             "actions to see whether it is there ({})", x)),
        # x is (the minutes, the record).
        "action_waiting": lambda h, x: (fmt("waiting for your wallet, up to {} minutes (approve "
                                            "the action if it asks): the record is {}", x[0],
                                            x[1])),
        "action_busy": lambda h, x: (fmt("another run of this helper is asking your wallet for "
                                         "this action now (record {}); this run did not ask", x)),
        # What `retry-payment` found for a request, or an action (record_for).
        "request_unrecorded": lambda h, x: (
            "this wallet has no record of this request here: this helper knows of no payment made "
            "for it from this wallet on this machine (a closed record is kept 30 days; one paid "
            "from another wallet is found from that wallet); this run presented nothing and made "
            "no payment request"),
        "request_unsaid": lambda h, x: (fmt(
            "no record here names this request from this wallet, and {} of the records here for "
            "its address, or that cannot be read, do not say which request they are of (an "
            "`upload`'s, or one closed before 1.1.13), so this helper cannot say whether it was paid for; this run "
            "presented nothing and made no payment request; the path `pay` or `upload` printed "
            "first names its record", x)),
        "action_unrecorded": lambda h, x: (
            "this action has no record here: this helper knows of no time it asked your wallet for "
            "it on this machine (a closed record is kept 30 days); this run did not ask"),
        "records_found": lambda h, x: (fmt("there are {} records here of what was asked, the "
                                           "newest first: {}; this run takes the newest", x[0],
                                           x[1])),
        "action_unsaved": lambda h, x: fmt("could not write the action's record {} ({})", x[0],
                                           x[1]),
        # x is SENT or MADE, in small letters.
        "action_second": lambda h, x: (fmt("--again: this run asks your wallet for this action "
                                           "anew, which makes a second transaction if the first "
                                           "was {}", x)),
        "status_wait": lambda h, x: (fmt("this helper has asked {} what happened to it {} of {} "
                                         "times and asks again in {} seconds", h.host, x[0], x[1],
                                         x[2])),
        "another_presenting": lambda h, x: (fmt("another run of this helper is working on this "
                                                "payment now (record {}); this run presented "
                                                "nothing and made no payment request", x)),
        "save_failed": lambda h, x: (fmt("could not write the payment record {} before asking the "
                                         "wallet; this run made no payment request: {}",
                                         x[0], x[1])),
        "quote_expired": lambda h, x: ("the quote expired before the wallet was asked; this run "
                                       "made no payment request"),
        # A cap on one call's price.  x is (the door, the price it quoted, the cap, the
        # name of what held it: the flag, or the environment's).
        "over_cap": lambda h, x: (fmt("{} quoted {} sats for this call, above the cap of {} "
                                      "sats ({}): this run did not ask your wallet to pay, paid "
                                      "nothing and made no payment request",
                                      x[0], x[1], x[2], x[3])),
        # x is the cap.
        "cap_unused": lambda h, x: (fmt("the cap of {} sats is for a new payment request: this "
                                        "run goes on from an earlier record of this request and "
                                        "makes none", x)),
        # x is (the flag or the environment's name, what it held).
        "cap_unread": lambda h, x: (fmt("{} must be a whole number of satoshis, 1 or more, and "
                                        "is {}: this run made no request", x[0], x[1])),
        # x is (the command, the word as it was given).
        "flag_unknown": lambda h, x: (fmt("{} knows no flag {}: this run made no request. {} "
                                          "takes --pay-again{} --max-sats N (or --max-sats=N){}",
                                          x[0], x[1], x[0],
                                          own("," if x[0] == "upload" else " and"),
                                          own(" and --public-base URL" if x[0] == "upload"
                                              else ". A body that begins with a dash goes "
                                                   "after --: pay POST <url> -- '-5'"))),
        "mark_misplaced": lambda h, x: ("pay takes -- after the method and the address, and one "
                                        "word after it, the body (pay POST <url> -- '-5'): this "
                                        "run made no request"),
        # x is (the command, the word past its last place, as it was given).
        "no_place": lambda h, x: (fmt("{} has no place for the word {}: this run made no "
                                      "request. {} takes {}; a flag begins with two dashes, as {}",
                                      x[0], x[1], x[0],
                                      own("a file, a server and a number of minutes"
                                          if x[0] == "upload" else
                                          "an action's JSON, quoted as one word"
                                          if x[0] == "execute-action" else
                                          "a method, an address and one body, quoted as one word"),
                                      own("--again" if x[0] == "execute-action"
                                          else "--max-sats N"))),
        "cap_on_action": lambda h, x: ("execute-action takes no --max-sats: what an action costs "
                                       "is for your wallet to show, and this run did not ask it"),
        "no_header": lambda h, x: (fmt("a {} request cannot carry a multipart payment and the door"
                                       " does not take one in the header; this run made no payment"
                                       " request", x)),
        "refund_printed": lambda h, x: "the refund was printed to stderr",
        "refund_keep": lambda h, x: ("the response was not saved; the refund is the JSON printed "
                                     "above: keep it"),
        "wallet_holds": lambda h, x: "your wallet answered with its transaction",
        "both_forms": lambda h, x: ("this payment was already presented in both multipart signing "
                                    "forms (media type only, and whole, boundary included), so "
                                    "auto has no form left to try; this run presented nothing"),
        "boundary": lambda h, x: ("could not draw a multipart boundary absent from the payload; "
                                  "this helper presented nothing"),
        "unsaved": lambda h, x: (fmt("could not write the payment record {} ({}). Payment {}: "
                                     "derivation prefix {}, suffix {}, {}", x[0], x[1], x[2], x[3],
                                     x[4], x[5])),
        "refund_unsaved": lambda h, x: (fmt("could not write the record {} ({}). The refund, to "
                                            "import by hand: {}", x[0], x[1], x[2])),
        "refund_failed": lambda h, x: fmt("this helper could not import the refund ({})", x),
        "refund_not_saved": lambda h, x: fmt("this helper did not save the refund ({})", x),
        "refund_txid_bad": lambda h, x: ("the refund's txid is not 64 hex, so this helper did not "
                                         "save it"),
        "no_refund": lambda h, x: "the saved answer holds no refund to import",
        "no_saved_answer": lambda h, x: (fmt("record {} ({}) holds no saved answer, so it has no"
                                             " refund to import", x[0], x[1])),
        "multipart_both": lambda h, x: (
            "this payment went in a multipart body and was presented signed in both forms "
            "(media type only, and whole, boundary included); the door took neither"),
        "multipart_form": lambda h, x: (fmt("this payment went in a multipart body whose content "
                                            "type was signed {}", x)),
        # A served answer's outcome; x is (the satoshis that came back, those paid).
        "served": lambda h, x: "the request was served",
        "served_part": lambda h, x: (fmt("the request was served, and {} of the {} sats paid "
                                         "came back as a refund", x[0], x[1])),
        "served_back": lambda h, x: "the request was served, and a refund came back",
        "first_lost": lambda h, x: "the first answer did not arrive",
        "first_unwritten": lambda h, x: "the first answer was not written out",
        "first_given": lambda h, x: "the first answer was given",
        "recovered_again": lambda h, x: ("this answer came by presenting the same payment again, "
                                         "and no second payment was made"),
        "recovered_kept": lambda h, x: ("this answer is the door's kept copy of it, got by asking "
                                        "the door what happened to the payment, and no second "
                                        "payment was made"),
        "recovered_asked": lambda h, x: ("this answer came from asking the door what happened to "
                                         "the payment, and no second payment was made"),
        # x is when, as paid_when says it.
        "earlier_payment": lambda h, x: fmt("this is the answer to the payment made {}", x),
        # A given answer asked for again (payment_status.give_again), with none to give.
        "no_route": lambda h, x: (fmt("{} offers no route that gives the kept answer to {}",
                                      h.host, _t(h))),
        "no_word": lambda h, x: (fmt("{} gave no answer this helper can use when asked for the "
                                     "kept answer to {} ({})", h.host, _t(h), _quoted(x))),
        # A refund against h.sats, what this record says was paid; x is the difference.
        "share_whole": lambda h, x: (fmt("this record says {} sats were paid, so the refund is "
                                         "the whole payment", h.sats)),
        "share_less": lambda h, x: (fmt("this record says {} sats were paid, so the refund is {} "
                                        "sats less than the payment", h.sats, x)),
        "share_more": lambda h, x: (fmt("this record says {} sats were paid, so the refund is {} "
                                        "sats more than the payment", h.sats, x)),
        "share_unknown": lambda h, x: ("this record does not say how much was paid, so this "
                                       "helper cannot say either"),
        # A paid upload whose result has not been given.
        "stored_resumed": lambda h, x: (fmt("an earlier `upload` of this file was paid for and "
                                            "the file is stored (record {}): this run gives its "
                                            "result and makes no payment", x)),
        "slot_resumed": lambda h, x: (fmt("an earlier `upload` of this file was paid for and the "
                                          "file is not known to be stored (record {}): this run "
                                          "sends it to the place that payment bought and makes no "
                                          "payment", x)),
        "unread": lambda h, x: (fmt("this helper presented payment {} for this request and cannot "
                                    "read its record now", _quoted(x) if not valid_txid(x)
                                    else own(x))),
        "asked_door": lambda h, x: (fmt("this helper asked {} what happened to it {} and made no "
                                        "new payment request", h.host, _times(x))),
    },
    NEXT: {
        "resume": lambda h, x: (fmt("until {}, `pay` and `retry-payment` take up this same record "
                                    "and never make a new payment", _when(h.expires_at))),
        "wait": lambda h, x: (fmt("if your wallet asks you to approve a payment for this request, "
                                  "reject it there; `pay` will not pay for this request again "
                                  "before {}", _when(h.expires_at + SHEET_GRACE))),
        "stop": lambda h, x: fmt("do not pay again: give this record to {}'s operator", h.host),
        "stop_ask": lambda h, x: ("do not pay again until your wallet can be asked; then run "
                                  "`retry-payment` on this record: it looks again"),
        "stop_unsent": lambda h, x: (fmt("do not pay again while your wallet shows this payment "
                                         "unsent: reject it there, and then {} a new "
                                         "payment; if your wallet sends it, give this record to "
                                         "{}'s operator", own("only --pay-again makes")
                                         if h.call == STANDS else own("`pay` makes"), h.host)),
        "stop_stands": lambda h, x: ("do not pay again: look in your wallet for the transaction, and "
                                     "reject any request for it still open there; "
                                     "`retry-payment` on this record looks again, and only "
                                     "--pay-again, on the user's word, makes a new payment"),
        "ignore": lambda h, x: "`pay` will make a new payment",
        "retry": lambda h, x: (fmt("until {}, `retry-payment` on this record presents this same "
                                   "payment again, never a new one", _when(h.expires_at))),
        "routes": lambda h, x: (fmt("{} named where to ask about this request: ask there first "
                                    "({}), with the same wallet identity", h.host,
                                    joined(" or ", map(_whole, h.routes)))),
        "import": lambda h, x: "if the operator returns a refund, import it with `import-refund`",
        "import_saved": lambda h, x: ("this record holds the door's refund: import it with "
                                      "`import-refund`"),
        # A site's.
        "pay_again": lambda h, x: ("to buy it again on purpose, knowing this command will not "
                                   "settle that record, add --pay-again"),
        # x is the price quoted.
        "raise_cap": lambda h, x: (fmt("to pay this price, give --max-sats {} or more; with no "
                                       "--max-sats and no X402_MAX_SATS there is no cap", x)),
        # x is (the price quoted, whether the flag's cap is below it too).
        "raise_env": lambda h, x: (fmt("X402_MAX_SATS is set in the environment, and a higher "
                                       "--max-sats does not raise it: of two caps the lower "
                                       "holds. To pay this price, {} must be {} or more, or not "
                                       "set", own("each of --max-sats and X402_MAX_SATS" if x[1]
                                                  else "X402_MAX_SATS"), x[0])),
        "retry_by_hand": lambda h, x: (fmt("while the quote is open (until {}), present this same "
                                           "payment again, never a new one: {}", x[0], x[1])),
        "import_cmd": lambda h, x: fmt("import its refund by hand: {}", x),
        "import_saved_cmd": lambda h, x: fmt("the refund is saved, not imported: import it with {}",
                                             x),
        "refund_file": lambda h, x: (fmt("{} holds a refund, not a payment: import it with {}",
                                         x[0], x[1])),
        "not_again": lambda h, x: "do not execute this action again",
        # x is how the wallet describes it.
        "action_look": lambda h, x: (fmt("reject any request for it still open in your wallet. "
                                         "Look in your wallet for the transaction{}", x)),
        "action_again": lambda h, x: ("to ask your wallet for it anew on purpose, on the user's "
                                      "word only, add --again"),
        "import_waiting": lambda h, x: (fmt("an earlier answer to this request holds a refund "
                                            "saved, not imported ({}): import it with {}", x[0],
                                            x[1])),
        "check_open": lambda h, x: (fmt("an earlier record is still open: {} (state {}, {}); check"
                                        " it before buying that request again: {}", x[0], x[1],
                                        x[2], x[3])),
        "one_form": lambda h, x: (fmt("to present this same payment again in one form while the "
                                      "quote window is open: {}", x)),
        "other_form": lambda h, x: (fmt("a door may read the other form ({}); to present this same"
                                        " payment in the other form, run retry-payment {} on this "
                                        "record, or set {} and run retry-payment on it", x[0], x[1],
                                        x[2])),
        "read_record": lambda h, x: fmt("read the record at {} before paying again", x),
        "ask_later": lambda h, x: (fmt("do not pay again: {} has not given its final word on it; "
                                       "this command asks it again later and never makes a new "
                                       "payment: {}", h.host, x)),
        "buy_again": lambda h, x: ("the record is closed; to buy this request again on purpose, "
                                   "run `pay` with --pay-again"),
        # x is (that it was served, and what came back; when this helper closed the record).
        "settled": lambda h, x: (fmt("{}, and it is settled ({}): buying it again is a new "
                                     "purchase, and your decision", x[0], _at(x[1]))),
        "ask_copy_later": lambda h, x: fmt("ask for it again later, with no payment: {}", x),
        # A paid upload's file (slot_of).
        "slot": lambda h, x: (fmt("{}`retry-upload` on this record, or the same `upload` of the "
                                  "unchanged file, sends it to the place this payment bought and "
                                  "never makes a new payment; only --pay-again buys another",
                                  fmt("until {}, ", _when(h.slot_until))
                                  if h.slot_until is not None else own(""))),
        "stored": lambda h, x: ("the file is stored: `retry-upload` on this record, or the same "
                                "`upload` of the unchanged file, gives its result and never "
                                "makes a new payment; only --pay-again buys another"),
        "slot_expired": lambda h, x: (fmt("the place this payment bought for the file expired {} "
                                          "(the earlier of its address's end and the end of the "
                                          "hosting paid for), so the file is not sent there; a "
                                          "new `upload` is a new purchase", _at(h.slot_until))),
        "no_slot": lambda h, x: (fmt("the paid answer named no place to put the file: give this "
                                     "record to {}'s operator; a plain `upload` of this file "
                                     "stops here, and only --pay-again buys another place",
                                     h.host)),
        "read_result": lambda h, x: fmt("get the stored file's result again, with no new "
                                        "payment: {}", x),
        "send_file": lambda h, x: (fmt("send the file to the place this payment bought, with no "
                                       "new payment: {}", x)),
        # An answer that could not be written out (handing_over).
        "get_answer": lambda h, x: (fmt("the payment is recorded; this command asks for its "
                                        "answer and pays nothing more: {}", x)),
        "read_job": lambda h, x: fmt("the job's result, and any refund it carries, are read with {}",
                                     x),
    },
    COND: {
        "network": lambda h, x: (fmt("if the network has {}, {}'s operator can take it in or "
                                     "refund it from this record",
                                     _t(h) if h.txid else _ANY_PAYMENT, h.host)),
        # x is SENT or MADE.
        "action_may_be": lambda h, x: (fmt("the transaction MAY STILL BE {} if your wallet is "
                                           "still working on it, or a request for it is approved "
                                           "there", x)),
    },
}
# The only words money_words adds between clauses: they claim nothing.
CONNECTORS = ("", " ", ", ", "; ", ". ", ", and ")


def _clause(tag: str, form: str, h: History, x=None) -> own:
    """MONEY_CLAUSES[tag][form]: a literal, or a ``fmt`` sentence (the source walk
    in tests/test_two_channels.py holds every form to one of the two)."""
    return own(MONEY_CLAUSES[tag][form](h, x))


def words(tag: str, form: str, x=None, h: History | None = None, cap: bool = True) -> own:
    """One clause of MONEY_CLAUSES, for a site (``cap``: its first letter a capital)."""
    text = _clause(tag, form, h or History("none"), x)
    return capital(text) if cap else text


def _compose(parts, h: History) -> str:
    """The text of (connector, tag, form) parts: a clause after "" or ". " starts a
    sentence (its first letter a capital, unless it starts with the host's name);
    the last ends with a period."""
    out = []
    for connector, tag, form in parts:
        clause = _clause(tag, form, h)
        if connector in ("", ". ") and not clause.startswith(h.host):   # a host keeps its case
            clause = capital(clause)
        out.append(fmt("{}{}", own(connector), clause))
    return fmt("{}.", joined("", out))


def money_words(h: History, look: str, clock: str, verdict: tuple) -> Said:
    """Every sentence the helper prints about the buyer's money comes from here.

    Its inputs: the history ``h`` (what each source said, and when, and what
    this helper did), the present ``look`` (one of LOOKS, made at
    ``h.asked_at``), the ``clock``, and ``verdict``: earlier_answer's answer
    and reason for this record now.  The sentence says, in order, what the
    wallet said, what this helper did, what the door and the public source
    said, what the wallet says now, and last what to do: NEXT_FOR[answer],
    never anything chosen per case.
    """
    answer, reason = verdict
    parts: list[tuple[str, str, str]] = []

    def clause(tag: str, form: str, connector: str = ". ") -> None:
        parts.append(("" if not parts else connector, tag, form))

    open_now = clock == CLOCK_OPEN
    # What the wallet said before: the record's answer or finding.
    if h.kind == "made":
        clause(WALLET, "listed_sent" if h.found else "answered")
    elif h.kind == "sent":
        clause(WALLET, "listed_sent")
    elif h.kind == "unsent":
        clause(WALLET, "listed_unsent")
    elif h.kind == "gone":
        clause(WALLET, "gone_failed" if h.status == "failed" else "gone_nowhere")
    elif h.call == "refused":
        clause(WALLET, "refused")
    if h.call == STANDS and h.kind in ("none", "unsent", "gone"):
        clause(WALLET, STANDS)
    if h.kind in ("sent", "made") and h.failed_at is not None and look != LOOK_FAILED:
        clause(WALLET, "failed_at", ", and ")
    # What this helper did, and what the door and the public source said.
    if h.kind == "made":
        clause(HELPER, "presented" if h.sends else "not_presented")
        if h.sends and h.lost:
            clause(HELPER, "lost", ", ")
        if h.door in ("expired", "expired-after"):
            clause(DOOR, "expired")
        elif h.door in ("refunded", "delivered"):
            clause(DOOR, h.door if h.back is None else "delivered_part" if h.back
                   and type(h.sats) is int else "delivered_back")
        elif h.door == "refund-saved":
            clause(DOOR, "refund_saved")
        elif h.door is not None:
            clause(DOOR, "said")
    elif h.kind == "sent":
        if h.why == "not_had":
            clause(SOURCE, "not_had")
            clause(HELPER, "not_had", ", ")
        elif h.why is not None:
            clause(HELPER, h.why)
        elif not h.txid:
            clause(HELPER, "no_txid")
        elif open_now and answer == RESUME and look == LISTS_SENT:
            clause(HELPER, "presenting")
        else:
            clause(HELPER, "not_presented")
    elif h.kind == "unsent":
        clause(HELPER, "not_presented")
    # What the wallet says now.
    if look == LISTS_UNKNOWN:
        clause(WALLET, "unknown")
    elif look == LOOK_NOT:
        if h.kind == "none" and h.call != "refused":
            clause(HELPER, "not_asked")
    elif h.kind == "made":
        clause(WALLET, {LISTS_SENT: "now_sent", LOOK_FAILED: "now_failed",
                     LISTS_UNSENT: "now_unsent", LISTS_NOTHING: "now_unlisted"}[look])
    elif h.kind == "sent" and look != LISTS_SENT:
        clause(WALLET, {LOOK_FAILED: "now_failed", LISTS_UNSENT: "now_unsent",
                     LISTS_NOTHING: "now_unlisted"}[look])
    elif h.kind == "none":
        clause(WALLET, "only_failed" if look == LOOK_FAILED else "none")
    # A payment that may exist, on a record pay passes over or stops on with a
    # payment in it: the conditional (never on one the door delivered or refunded).
    if ((answer == IGNORE and (h.kind != "none" or h.call == "no-answer" or look == LOOK_FAILED)
         and reason not in ("served", "saved-refund", *SLOT_FOR))
            or (answer == STOP and next_form(verdict) == "stop")) \
            and h.door not in ("delivered", "refunded"):
        clause(COND, "network")
    # What to do next: the verdict's.
    if answer == STOP and h.routes:
        clause(NEXT, "routes")
    if reason == "saved-refund" or (reason in SLOT_FOR and h.door == "refund-saved"):
        clause(NEXT, "import_saved")
    clause(NEXT, next_form(verdict))
    if answer == STOP and open_now and h.txid and (
            (h.kind == "sent" and reason == "undelivered") or
            (h.kind == "made" and h.door in ("replayed", "replayed-lost", "unresolved"))):
        clause(NEXT, "retry", "; ")
    if answer == STOP and h.kind == "made" and h.door == "expired":
        clause(NEXT, "import", "; ")
    return Said(_compose(parts, h), frozenset(tag for _, tag, _ in parts), tuple(parts))


def _money(record: dict, look: str = LOOK_NOT, now: float | None = None) -> str:
    """money_words for a record as it stands, at ``now``: the one way a site gets a
    money sentence.  The verdict is earlier_answer's for this record and look."""
    now = time.time() if now is None else now
    h = _history(record, asked_at=None if look == LOOK_NOT else now)
    verdict = earlier_answer(record, now, lambda: _LISTED[look])
    return money_words(h, look, _clock(h.expires_at, now), verdict).text


def _stop_sentence(record: dict, path: Path, look: str = LOOK_NOT) -> str:
    """The record's sentence at a stop: ``_money``'s, and for a record holding a
    transaction, what the file holds and where the door said to ask."""
    said = _money(record, look)
    if "payment" in record:
        said = fmt("{} Keep this file: it holds the txid, derivation prefix and suffix.{}", said,
                   fmt(" {}", _door_routes_line(record)) if record.get("door_routes") else own(""))
    return said


def _guard(key: tuple, identity: str, pay_again: bool,
           marked: list | None = None) -> Path | requests.Response | None:
    """Every earlier record of this request, newest first, through ``earlier_answer``.

    Called under the request's lock.  Returns the record to resume, the paid
    answer the door gave for a stopped record it was asked about again, or None
    to go on to a new quote; raises when an earlier record waits or stops.
    ``pay_again`` resumes nothing: it marks every record that would resume,
    wait or stop (``bought_again_at``) and goes on; ``marked`` takes their paths.
    """
    for path, record in _same_request(key, identity):
        _ENDING_RECORD[0] = None                # a stop in this turn names this record's links
        with _RecordLock(record.get("request_id") or path.stem) as held:
            if not held:                        # another run holds it: it is in flight
                if pay_again:
                    continue
                raise PaymentError(fmt("{}. Let that run finish. {}.",
                                       words(HELPER, "another_run", own(path)),
                                       words(NEXT, "pay_again")))
            try:                                # read again under the lock
                path, record = _current_record(path, record)
            except PaymentError:
                continue                        # closed or gone meanwhile
            looked: list = []
            answer, why = earlier_answer(record, time.time(), _lists_now_into(record, looked))
            if why == "served-unkept" and not pay_again:
                if "response" in record and not record.get("refund_imported"):
                    _say(record, "refund", fmt("{}.", words(NEXT, "import_waiting", (
                        own(path), _recovery_command(path, "import-refund")))))
                h = _history(record)
                raise PaymentError(fmt("Payment {}: {}. {}. {}. Record: {}.", _txid(record["txid"]),
                                       words(DOOR, "served_unkept_on", _when(
                                           (record.get("door_status") or {}).get("at")
                                           or record.get("closed_at") or 0), h=h),
                                       words(HELPER, "no_request"), words(NEXT, "buy_again", h=h),
                                       own(path)))
            if why in SLOT_FOR and not pay_again:
                # A paid upload whose result has not been given: gone on with, or said.
                if "response" in record and not record.get("refund_imported"):
                    _say(record, "refund", fmt("{}.", words(NEXT, "import_waiting", (
                        own(path), _recovery_command(path, "import-refund")))))
                from lib.upload import found_stored
                if answer == RESUME or (why == "slot-expired" and found_stored(record, path)):
                    return _slot_answer(record, path)
                if answer == STOP:              # the door was paid and named no place
                    stop = PaymentError(fmt("{} {}. Record: {}.", _money(record),
                                            words(HELPER, "no_request"), own(path)))
                    stop.upload = {"record": str(path), "command": None}
                    raise stop
                _say(record, why, fmt("{} Record: {}.", _money(record), own(path)))
                continue
            if answer == STOP and not pay_again:
                # A presented payment left open: a door that answers what happened to it
                # is asked again before anything is said; None is 1.1.8's stop below.
                asked = _ask_door(record, path)
                if asked is not None:
                    return asked
            # A stop prints a sentence about the money: from a look made now.
            look = (looked[0] if looked else _look(record) if answer == STOP and not pay_again
                    else LOOK_NOT)
            if why == "no-payment":
                closed = _close_record(record, path, NO_PAYMENT_STATE)
                _say(record, "closed", fmt("{} Record: {}.", _money(record, look),
                                           own(closed or path)))
                continue
            if ((why == "saved-refund" or why == "ungiven" and pay_again)
                    and not record.get("refund_imported")):
                # The buyer's refund waits in this record: said before anything else.
                _say(record, "refund", fmt("{}.", words(NEXT, "import_waiting", (
                    own(path), _recovery_command(path, "import-refund")))))
            if answer == IGNORE:
                continue
            if pay_again:
                record["bought_again_at"] = time.time()
                _save_or_name(record, path)
                if marked is not None:
                    marked.append(path)
                continue
            if why in ("found-sent", "undelivered") and valid_txid(record.get("txid")):
                # The record's sentence is written again from this look.
                _undelivered(record, path, _ended_why(record), look)
            else:
                _save_or_name(record, path)     # what the wallet listed, kept
        if answer == RESUME:
            return path
        raise PaymentError(
            fmt("An earlier record for this request is not settled ({}). {} Record: {}. {}. {}.",
                _record_amount(record), _stop_sentence(record, path, look), own(path),
                words(HELPER, 'no_request'), words(NEXT, 'pay_again')))
    _ENDING_RECORD[0] = None                    # no earlier record is this run's ending
    return None


# What `pay` answers to `execute-action`'s flag, before any request: both entry points say it.
NOT_AGAIN = "pay takes no --again: to buy this request again on purpose, give --pay-again"

# A cap on one call's price: `pay` and `upload` take the flag, and the environment holds
# one for every run; of the two the lower holds, and with neither there is none.
MAX_SATS_FLAG = "--max-sats"
MAX_SATS_ENV = "X402_MAX_SATS"
# How many words each command that asks the wallet to spend has a place for, its flags
# apart: `pay` a method, an address and a body, `upload` a file, a server and its minutes,
# `execute-action` its action.
PLACES = {"pay": 3, "upload": 3, "execute-action": 1}


class UsageError(PaymentError):
    """A command's words cannot be read: said before any request is made."""


def cap_words(args: list) -> tuple:
    """(``args`` without ``--max-sats`` and its number, that number as it was given, or
    None).  The flag stands anywhere among a command's words, its number the next word or
    after ``=``; where it stands more than once, the last one counts."""
    rest, given, at = [], None, 0
    while at < len(args):
        word = args[at]
        if word == MAX_SATS_FLAG:
            given, at = (args[at + 1] if at + 1 < len(args) else ""), at + 1
        elif isinstance(word, str) and word.startswith(MAX_SATS_FLAG + "="):
            given = word.split("=", 1)[1]
        else:
            rest.append(word)
        at += 1
    return rest, given


# What a dash is: the hyphen, and each sign it is turned into when a command is pasted
# from a page.
_DASH = "[-\u2010-\u2015\u2212\ufe58\ufe63\uff0d]"
# What stands before `pay`'s body when that body begins with a dash.
BODY_MARK = "--"


def marked_body(args: list) -> tuple:
    """(``args`` before the first ``--``, the words after it): what `pay` reads its flags
    from, and what it reads as the body.  With no ``--``, all of ``args`` and None."""
    if BODY_MARK not in args:
        return list(args), None
    at = args.index(BODY_MARK)
    return list(args[:at]), list(args[at + 1:])


def _is_minutes(word: str) -> bool:
    """Whether ``word`` is a whole number, as `upload` reads its minutes."""
    try:
        int(word)
    except ValueError:
        return False
    return True


def known_words(command: str, args: list, public_base: str | None = None,
                after: list | None = None) -> None:
    """Refuse a word that begins with a dash, of any of ``_DASH``'s kinds, blank space
    before it or none, among ``args``: what is left of a `pay`'s or an `upload`'s words
    once its own flags are taken out (``public_base``: the word taken as that flag's).
    Then a word past the command's last place (``placed``).  Read before any request, by
    both entry points.

    `pay` has no place for a word that begins with a dash: a body that begins with a dash is the one word
    after ``--`` (``after``: the words that stood there, None with no ``--``), and before
    it stand the method and the address and no body.  `upload` has two, neither of them
    free text: its file, the first word, when a file of that name is there, and its
    minutes, the third word, when it is a whole number."""
    for at, word in enumerate([*args, *([] if public_base is None else [public_base])]):
        if not re.match(rf"\s*{_DASH}", word):
            continue
        if command == "upload" and at < len(args) and (
                at == 0 and os.path.isfile(word) or at == 2 and _is_minutes(word)):
            continue
        raise UsageError(fmt("{}.", words(HELPER, "flag_unknown", (
            own(command), word), cap=False)))
    if after is not None and (len(after) != 1 or len(args) != 2):
        raise UsageError(fmt("{}.", words(HELPER, "mark_misplaced", cap=False)))
    placed(command, args)


def placed(command: str, args: list) -> None:
    """Refuse a word ``command`` has no place for: the first of ``args`` (its words, its
    flags taken out) past its last place (``PLACES``).  Read before any request."""
    if len(args) > PLACES[command]:
        raise UsageError(fmt("{}.", words(HELPER, "no_place", (
            own(command), args[PLACES[command]]), cap=False)))


class Cap(int):
    """The cap in force for one call, in satoshis: the lower of the flag's (``flag``) and
    the environment's (``env``), each None where it was not given."""

    def __new__(cls, flag: int | None, env: int | None):
        cap = super().__new__(cls, min(each for each in (flag, env) if each is not None))
        cap.flag, cap.env = flag, env
        return cap


def spending_cap(given: str | None = None) -> Cap | None:
    """The cap for a `pay` or an `upload`: the lower of ``given`` (the flag's number) and
    ``X402_MAX_SATS``, or the one that is there; None when neither is.  Both are read, and
    each that is there is a whole number of 1 or more, in the digits 0 to 9: anything else
    is a UsageError that names what held it, whatever the other holds."""
    read = []
    for name, value in ((MAX_SATS_FLAG, given), (MAX_SATS_ENV, os.environ.get(MAX_SATS_ENV))):
        try:
            cap = None if value is None else int(value) if re.fullmatch("[0-9]+", value) else 0
        except ValueError:                      # more digits than a number is read from
            cap = 0
        if cap is not None and cap < 1:
            raise UsageError(fmt("{}.", words(HELPER, "cap_unread", (own(name), value))))
        read.append(cap)
    return None if read == [None, None] else Cap(*read)


def _over_cap(quoted: int, cap: int, url: str, marked: list) -> PaymentError:
    """The stop for a quote above the cap, before anything is asked of the wallet that pays:
    the price, the cap and which of the two it is (the environment's where they are the
    same) in one line, and the first two as numbers (``quoted_sats``, ``max_sats``).  Its
    next step names each cap that stands below the price; a cap a caller of the library
    gave (a plain number) is read as the flag's.  Nothing of the request is on disk; the
    records a ``--pay-again`` run marked (``marked``) say again what they said before it."""
    from urllib.parse import urlparse
    for path in marked:
        try:
            record = json.loads(path.read_text())
            with _RecordLock(record.get("request_id") or path.stem) as held:
                if held:
                    record = json.loads(path.read_text())
                    if record.pop("bought_again_at", None) is not None:
                        _save_or_name(record, path)
        except (OSError, ValueError, AttributeError):
            continue                            # moved or closed meanwhile: left as it is
    _ENDING_RECORD[0] = None                    # the stop is no earlier record's
    flag, env = (cap.flag, cap.env) if isinstance(cap, Cap) else (cap, None)
    held = MAX_SATS_ENV if env is not None and (flag is None or env <= flag) else MAX_SATS_FLAG
    step = (words(NEXT, "raise_cap", quoted) if env is None or env >= quoted else
            words(NEXT, "raise_env", (quoted, flag is not None and flag < quoted)))
    stop = PaymentError(fmt("{}. {}.", words(HELPER, "over_cap", (
        named_host(urlparse(url).netloc), quoted, int(cap), own(held)), cap=False), step))
    stop.quoted_sats, stop.max_sats = quoted, int(cap)
    return stop


def request_args(args: list) -> tuple:
    """(method, url, body) as `pay` takes them: the url a full address, or a registry name."""
    from lib import registry
    return args[0].upper(), registry.resolve(args[1]), args[2] if len(args) > 2 else None


def record_for(args: list) -> str | Path:
    """The record `retry-payment` is asked about.  What it is given is one of three, told
    apart by its first word and by how many there are, so nothing can be read as two:

    - an action (what `execute-action` takes): the first word begins with ``{``, as no
      record's path this helper prints and no method does;
    - a record's path: one word;
    - a request (what `pay` takes): two words or more, the first a method, which has no
      ``/`` and no ``.`` in it.

    ``--pay-again``, ``--again`` and ``--max-sats`` with its number, copied from those
    commands, change nothing here; the words after ``--`` are the request's as they stand."""
    before, after = marked_body(args)
    words_given = [arg for arg in cap_words(before)[0] if arg not in ("--pay-again", "--again")]
    words_given += after or []
    if not words_given:
        raise PaymentError("Give retry-payment a record's path, a request as `pay` takes it, or "
                           "an action as `execute-action` takes it.")
    first = words_given[0]
    if first.lstrip().startswith("{"):
        from lib.action import record_of
        return record_of(json.loads(first))
    if len(words_given) == 1:
        return first
    if "/" in first or "." in first:
        raise PaymentError(fmt("{} is no method: a record's path is given alone, and a request "
                               "begins with its method.", first))
    return _record_of_request(*request_args(words_given))


def _record_of_request(method: str, url: str, body) -> Path:
    """The newest record of this request, open or closed, paid from this wallet identity.
    With none, a stop; and a stop while another run holds the request's lock: its record may
    not be written yet.  The wallet is asked who it is only when a run has left a request's
    lock here, or a record here is at the request's address."""
    key = request_key(method, url, request_digest(body))
    if any((PENDING_DIR.parent / "locks").glob("request-*")):
        with _request_lock(_identity_now(), key) as held:
            if not held:
                raise PaymentError(fmt("{}. Let that run finish.", words(HELPER, "another_begun")))
    found, unsaid = [], 0
    for folder in (PENDING_DIR, _closed_dir()):
        for entry in sorted(folder.glob("*.json")) if folder.is_dir() else ():
            try:
                record = json.loads(entry.read_text())
                if "action" in record or record.get("state") == REFUND_STATE:
                    continue
                if request_key(record["method"], record["url"], "")[:-1] != key[:-1]:
                    continue
                says = "request_tie" in record or (
                    record.get("identity_key") and _record_key(record) is not None)
                if says and _is_of(record, key, _identity_now()):
                    found.append((record.get("created_at") or 0, entry))
                elif not says or "upload" in record:
                    unsaid += 1
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                unsaid += 1
    if not found:
        raise PaymentError(fmt("{}.", words(HELPER, "request_unsaid" if unsaid else
                                            "request_unrecorded", unsaid)))
    return newest(found)


def newest(found: list) -> Path:
    """The path last ``created_at`` of these (created_at, path); of several, each is named."""
    paths = [path for _, path in sorted(found, key=lambda each: each[0], reverse=True)]
    if len(paths) > 1:
        say("{}.", words(HELPER, "records_found", (len(paths), joined(", ", [
            own(path) for path in paths]))))
    return paths[0]


@_ending
def retry_payment(path: str | Path, sign_whole: bool | None = None,
                  signing: str | None = None, resumed: bool = False) -> requests.Response:
    """Present a saved payment again, without making a payment.  A record closed as
    delivered is presented to no one: its door is asked for the answer it kept
    (``payment_status.give_again``).

    ``resumed``: a `pay` or `upload` took the record over and goes on from the answer;
    otherwise the answer of an upload's payment names the command that sends its file.

    Any record holding a transaction is presented while its quote window is
    open (the same bytes can never pay twice); after the window it refuses.
    The multipart signing form is read now: ``signing`` (off, on or auto) if
    given, else ``sign_whole`` if given (True is on, False is off), else the
    ``X402_SIGN_MULTIPART_BOUNDARY`` switch, else off.  Under auto a
    multipart record is presented first in the form other than the one it was
    last presented in (the record keeps only that last form, so after
    presentations by hand in both forms this may be a form the door has already
    refused); the last form tried is presented once more only if the door's
    last answer to the record was not an unsigned 401.  A record whose
    automatic fallback has tried both forms is refused under auto, with nothing
    presented.
    """
    from lib.headers import SIGNING_STATES, parse_signing_state
    if signing is not None:
        state = parse_signing_state(signing, default="")
        if state not in SIGNING_STATES:
            raise PaymentError(fmt("Unknown multipart signing form {}: use off, on or auto.",
                                   signing))
        signing = state
    try:
        response = _retry_open(Path(path).expanduser(), sign_whole, signing)
    except RecordClosed as closed:
        if (resumed or "upload" in closed.record or _outcome(closed.record) != "delivered"
                or not valid_txid(closed.record.get("txid"))):
            raise
        from lib.payment_status import give_again
        return give_again(closed.record, closed.path)
    if not resumed:
        _name_unsent_file(response)
    return response


def _retry_open(path: Path, sign_whole, signing) -> requests.Response:
    """``retry_payment`` on a record that is open; RecordClosed when it is not."""
    from lib.metanet import get_identity_key
    if path.is_file():
        record = _noted(json.loads(path.read_text()))
    else:                                   # renamed by its txid, or closed, since printed
        path, record = _current_record(path, {"request_id": path.stem})
    if isinstance(record.get("action"), dict):
        from lib.action import facts, said
        stop = PaymentError(said(record))
        stop.action = facts(record)
        raise stop
    if record.get("state") == REFUND_STATE:
        raise PaymentError(fmt("{}.", words(NEXT, "refund_file", (
            own(path), _recovery_command(path, "import-refund")))))
    if _another_wallet_s(record):
        _ENDING_RECORD[0] = None        # another identity's record: none of its links
        raise PaymentError("Use the wallet identity that created this payment to retry it.")
    if record.get("closed_at") is not None:
        raise RecordClosed(fmt("Record {} is closed ({}): nothing to present. {}", own(path),
                               checked(_outcome(record), RECORD_STATES), _money(record)),
                           path, record)
    if record["identity_key"] != get_identity_key():
        raise PaymentError("Use the wallet identity that created this payment to retry it.")
    with _RecordLock(record.get("request_id") or path.stem) as held:
        if not held:
            raise PaymentError(fmt("{}. Let that run finish.",
                                   words(HELPER, "another_presenting", own(path))))
        # Read again under the lock: the other run may have moved or closed it.
        path, record = _current_record(path, record)
        return _retry_locked(path, record, signing, sign_whole)


def _current_record(path: Path, record: dict) -> tuple[Path, dict]:
    """The record as it is on disk now: renamed by its txid, or closed, since it was read."""
    if path.is_file():
        return path, _noted(json.loads(path.read_text()))
    closed = _closed_dir() / path.name
    if closed.is_file():                    # a record keeps its name when it closes
        moved = json.loads(closed.read_text())
        if isinstance(moved.get("action"), dict):
            return closed, moved
        record = moved
    request_id = record.get("request_id")
    for folder in (PENDING_DIR, _closed_dir()):
        for entry in sorted(folder.glob("*.json")) if folder.is_dir() else ():
            try:
                found = json.loads(entry.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(found, dict) and request_id and found.get("request_id") == request_id:
                if folder == PENDING_DIR:
                    return entry, _noted(found)
                if _another_wallet_s(found):
                    # Another identity's closed record: compared before it is read out,
                    # so nothing of it (its txid, its links) is printed.
                    _ENDING_RECORD[0] = None
                    raise PaymentError(
                        "Use the wallet identity that created this payment to retry it.")
                _noted(found)
                raise RecordClosed(fmt("Record {} has been closed ({}) at {}: nothing to present. "
                                       "{}",
                                       path, checked(_outcome(found), RECORD_STATES), own(entry),
                                       _money(found)), entry, found)
    raise PaymentError(fmt("Record {} is gone: {}, and {}.", path,    # named, not found
                           words(HELPER, 'presented_none', cap=False),
                           words(HELPER, 'no_request', cap=False)))


def _identity_now() -> str:
    from lib.metanet import get_identity_key
    return get_identity_key()


def _retry_locked(path: Path, record: dict, signing, sign_whole) -> requests.Response:
    from lib.headers import (FORM_WHOLE, SIGNING_AUTO, SIGNING_OFF, SIGNING_ON,
                             multipart_signing_state)
    if "payment" not in record:
        # The wallet's answer was lost: find the payment and, inside the quote, present it.
        return _find_and_present(record, path, MAX_PAYMENT_ATTEMPTS)
    if "ungiven" in record:
        from lib.payment_status import give_saved
        return give_saved(record, path)
    if "response" in record:
        raise PaymentError(
            fmt("Payment {}: the door's answer is saved at {}; {}", _txid(record["txid"]),
                own(path),
                words(NEXT, "import_cmd", _recovery_command(path, "import-refund"), cap=False)))
    if not _window_open(record):
        if record.get("sends", 0) >= 1:
            # It was presented: a door that answers what happened to it is asked.
            asked = _ask_door(record, path)
            if asked is not None:
                return asked
        raise PaymentError(fmt("Payment {}: the quote window closed at {}, so it is not presented "
                               "again. {} Saved payment: {}.", _txid(record["txid"]),
                               _when(record["expires_at"]),
                               _stop_sentence(record, path, _look(record)),
                               own(path)))
    if signing is None:
        if sign_whole is None:
            signing = multipart_signing_state()
        else:
            signing = SIGNING_ON if sign_whole else SIGNING_OFF
    sign_whole = signing == SIGNING_ON
    other_form, fallback = False, True
    if "transport" not in record:          # a record written by 1.1.5
        record.update(_transport_facts(record))
    if signing == SIGNING_AUTO and record["transport"] == "multipart":
        # The record keeps only the form it was last presented in (see ``sends``
        # below); auto starts in the other one, which after presentations by hand
        # in both forms may be a form the door has already refused.
        if record.get("signing_fallback_used"):
            from lib.headers import SIGN_MULTIPART_BOUNDARY_ENV
            raise PaymentError(
                fmt("Payment {}: {}. {}. Saved payment: {}.", _txid(record["txid"]),
                    words(HELPER, "both_forms", cap=False),
                    words(NEXT, "one_form", fmt(
                        "{} --sign-multipart {}|{} (the {} switch: {}, {} or auto)",
                        _recovery_command(path, "retry-payment"), own(SIGNING_OFF),
                        own(SIGNING_ON), own(SIGN_MULTIPART_BOUNDARY_ENV), own(SIGNING_OFF),
                        own(SIGNING_ON))),
                    own(path)))
        tried_whole = (record.get("signing_form") == FORM_WHOLE if record.get("signing_form")
                       else bool(record.get("sign_whole_multipart_content_type")))
        sign_whole, other_form = not tried_whole, True
        last = record.get("last_answer") or {}
        # The door's last answer was an unsigned 401 to the last form tried:
        # present the other form only, never that one again.
        fallback = not (last.get("status") == 401 and not last.get("signed"))
    record["state"] = "presenting"
    # A record on disk may have been sent already (the save before a send is not
    # undone by a crash), so one that holds no count is taken as sent once; a 0 is the
    # count after a try the wallet did not sign: nothing was sent.
    record.setdefault("sends", 1)
    return _send_pending(record, path, MAX_PAYMENT_ATTEMPTS, sign_whole, signing,
                         other_form=other_form, fallback=fallback)


@_ending
def paid_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | str | None = None,
    max_payment_attempts: int = MAX_PAYMENT_ATTEMPTS,
    pay_again: bool = False,
    request_tag: str | None = None,
    upload: dict | None = None,
    max_sats: int | None = None,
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
    send.  Retryable answers have a separate six-send budget; a signed 202 is
    bounded by the window.  Every send must START within five minutes of the
    quote; each waits up to ``X402_PAID_TIMEOUT`` seconds (default 900) for
    its answer, and a send that started inside the window and got no answer is
    presented once more after it.

    Once per request: before a 402 is asked for, every earlier record of the
    SAME request (``request_key``; ``request_tag`` adds what the body does not
    carry) in ``~/.x402/pending/`` is answered by ``earlier_answer``: resumed
    (``retry_payment``: never a new createAction), waited on, a stop, or no
    bar.  ``pay_again`` resumes nothing and buys again on purpose (README, "One
    request, one payment").  The request's lock is held from that look until
    the new record is on disk, so two runs never both pay.  ``upload`` (the file a paid
    /upload is for) is kept in the record, which gains the place the paid answer names
    for it; a plain run of an upload whose result has not been given gets that answer
    again, from the record (``_slot_answer``).

    ``max_sats``: a cap on this call's price.  A quote above it is a stop, before the
    wallet is asked to pay (``_quote_and_pay``, where the quote is read).  A run that goes
    on from an earlier record makes no new payment request: no cap applies to it.
    """
    from lib.metanet import get_identity_key

    headers = {k.lower(): v for k, v in (headers or {}).items()}
    # Normalize once, then preserve exactly these bytes for every send and replay.
    body = _normal_body(body)
    if body is not None:
        headers.setdefault("content-type", "application/json")
    digest = request_digest(body, request_tag)
    key = request_key(method, url, digest)
    identity = get_identity_key()
    _ensure_dirs()
    try:
        prune_closed()                          # every run: before the guard reads closed/
    except Exception:
        pass
    # One run at a time from the guard until its record is on disk.
    request_lock = _request_lock(identity, key)
    if not request_lock.acquire(REQUEST_LOCK_WAIT):
        # A presented payment of this request, still open: that run asks the door about it.
        asking = [path for path, record in _same_request(key, identity)
                  if record.get("sends", 0) >= 1 and record.get("closed_at") is None]
        raise PaymentError(fmt("{}. Let that run finish.",
                               words(HELPER, "another_asking", own(asking[0])) if asking else
                               words(HELPER, 'another_starting', REQUEST_LOCK_WAIT)))
    marked: list = []
    try:
        resume = _guard(key, identity, pay_again, marked)
        if isinstance(resume, Path):
            request_lock.release()
            say("{}. {}.", words(HELPER, "resuming", own(resume)), words(NEXT, "pay_again"))
        if resume is not None and max_sats is not None:
            say("{}.", words(HELPER, "cap_unused", max_sats))
        if isinstance(resume, requests.Response):
            return resume                       # the door's answer for an earlier record
        if resume is not None:
            return retry_payment(resume, resumed=True)
        return _quote_and_pay(method, url, headers, body, digest, max_payment_attempts,
                              request_lock, upload, max_sats, marked)
    finally:
        request_lock.release()


def _quote_and_pay(method, url, headers, body, digest, max_payment_attempts, request_lock,
                   upload=None, max_sats=None, marked=()):
    """Ask for the 402, then pay it once (``_pay_once``) under the record's lock.  The quote
    read here is the one paid, and the one a cap (``max_sats``) is held against."""
    from urllib.parse import urlparse
    response = authenticated_request(method=method, url=url, headers=dict(headers), body=body)
    quote_time = time.time()
    if response.status_code != 402 or response.signature_verdict != "signed":
        return response
    payment_req = parse_402_response(response)
    if max_sats is not None and payment_req.satoshis > max_sats:
        raise _over_cap(payment_req.satoshis, max_sats, url, marked)
    # A GET or HEAD carries no body, so its payment can only go in the header
    # (as the reference's client decides): refuse BEFORE paying if the door
    # does not take a header payment.
    bodyless = method.upper() in ("GET", "HEAD")
    if bodyless and payment_req.transports and "header" not in payment_req.transports:
        raise PaymentError(fmt("{}.", words(HELPER, "no_header", own(method.upper()))))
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
    if time.time() >= expires_at:
        raise PaymentError(fmt("{}.", words(HELPER, 'quote_expired')))

    # 1. Decide everything the payment will be, and write it down, BEFORE the wallet pays.
    request_id = os.urandom(16).hex()
    with _RecordLock(request_id):
        return _pay_once(method, url, headers, body, payment_req, session, server_base,
                         expires_at, request_id, max_payment_attempts, digest, request_lock,
                         upload)


def _pay_once(method, url, headers, body, payment_req, session, server_base, expires_at,
              request_id, max_payment_attempts, digest, request_lock,
              upload=None) -> requests.Response:
    """Write the record, call createAction once, present what it made."""
    from urllib.parse import urlparse
    from lib.headers import SIGNING_ON, multipart_signing_state
    suffix = new_derivation_suffix()
    locking_script = payment_locking_script(
        payment_req.derivation_prefix, suffix, session.server_identity_key)
    signing = multipart_signing_state()
    sign_whole = signing == SIGNING_ON
    record = {
        "request_id": request_id, "state": "creating", "created_at": time.time(),
        "url": url, "method": method, "server": server_base,
        "server_identity_key": session.server_identity_key,
        "identity_key": session.client_identity_key, "expires_at": expires_at,
        "derivationPrefix": payment_req.derivation_prefix, "derivationSuffix": suffix,
        "satoshis": payment_req.satoshis, "locking_script": locking_script,
        "headers": headers, "body": base64.b64encode(body).decode("ascii") if body is not None else None,
        "body_sha256": hashlib.sha256(body or b"").hexdigest(), "request_sha256": digest,
        "sign_whole_multipart_content_type": sign_whole, "multipart_signing": signing,
        "transports": payment_req.transports, **({"upload": upload} if upload else {}),
    }
    intent_path = PENDING_DIR / f"{request_id}.json"
    try:
        _save_pending(record, intent_path)
    except OSError as exc:
        raise PaymentError(words(HELPER, "save_failed", (own(intent_path), exc))) from exc
    # The record is on disk: a later run of this request finds it from here on.
    request_lock.release()

    # 2. The one wallet call that pays.  Never repeated for this request.  It
    # waits as long as the quote lives: the wallet may be showing its owner a sheet.
    _PAID_HERE[0] = True
    # First, on one line, where the record is and how to finish if this run is
    # stopped (a kill never reaches a later line).
    say("{}", words(HELPER, "paying", (fmt("{} sats to {}", payment_req.satoshis,
                                            named_host(urlparse(server_base).netloc)),
                                  own(intent_path),
                                  _recovery_command(intent_path, "retry-payment"))))
    notice = _approval_notice(record)
    try:
        payment = create_payment(payment_req.derivation_prefix, session.server_identity_key,
                                 payment_req.satoshis, server_base, derivation_suffix=suffix,
                                 locking_script=locking_script,
                                 wallet_timeout=max(1.0, expires_at - time.time()))
    except PaymentError as exc:
        notice.cancel()
        return _after_wallet_error(record, intent_path, exc, max_payment_attempts)
    finally:
        notice.cancel()

    # 3. The transaction joins the record, renamed by txid (a 64-hex txid only).
    return _present_payment(record, intent_path, payment, max_payment_attempts)
