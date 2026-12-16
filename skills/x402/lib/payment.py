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
from typing import NamedTuple
from email.utils import parsedate_to_datetime
import re

from lib.metanet import get_public_key, create_action, find_actions_paying, scan_actions_paying  # noqa: F401
from lib.auth_request import authenticated_request, QuoteWindowClosed
from lib.handshake import get_or_create_session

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
     'Presents the SAME payment again after `Retry-After` (seconds or an HTTP date; 5 s without it), up to six sends, while the window is open',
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
     'Presents the SAME payment again after `Retry-After` (at least 1 s), as often as the quote window allows; keeps any `prediction_id`, `job_id`, `poll_url` or `owed_url` it names',
     'kept, with those fields'),
    ('A signed body carrying `refund` or `excessRefund`',
     'Imports the refund into the wallet, then as 200 below',
     'closed; if the wallet does not accept the refund, kept open with an `import-refund` command and the command exits non-zero'),
    ('Signed 200',
     'Returns the answer',
     'closed: moved to `~/.x402/closed/` without the request body, headers or payment transaction, kept 30 days'),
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
            raise PaymentError(f"{words(HELPER, 'boundary')}.")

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
    helper = Path(__file__).resolve().parents[1] / "scripts" / "brc31_helpers.py"
    return shlex.join([sys.executable, str(helper), command, str(path)])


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
        return ""
    except OSError as exc:
        tell(words(HELPER, "unsaved", (path, exc, record.get("txid") or "not yet made",
                                        record.get("derivationPrefix"),
                                        record.get("derivationSuffix"),
                                        _record_amount(record))) + ".")
        return f" (the record could not be written to {path}: {exc})"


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
)
# What _history reads that a closed record does not keep: the transaction (its
# BEEF carries your coins' ancestry; ``transport`` says one was made) and a saved
# refund answer (a record holding one is never closed: import-refund keeps it).
CLOSED_DROPS = ("payment", "response")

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
    """Move a finished record out of pending/, keeping its identifiers for the audit window."""
    closed = _closed_dir()
    try:
        closed.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(closed, 0o700)
        record.update(state=state, closed_at=time.time(), closed_status=status)
        kept = {key: record[key] for key in CLOSED_KEEPS if key in record}
        target = closed / path.name
        _save_pending(kept, target)
        if path.resolve() != target.resolve():
            path.unlink(missing_ok=True)
        return target
    except OSError as exc:
        log.warning("Could not close payment record %s: %s", path, exc)
        if path.parent.resolve() != closed.resolve():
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


OPEN_STATES = ("creating", "wallet-answer-lost", "presenting")
# A record holding no transaction whose quote has ended and whose wallet lists
# nothing paying its script is closed in this state: nothing was paid.
NO_PAYMENT_STATE = "no-payment-found"
# States a record holding a transaction ends in when the door did not serve it.
STOPPED_STATES = ("terminal-unresolved", "replayed-unconfirmed", "expired-unclaimed",
                  "expired-after-send", "window-closed")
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
    parts.append(f"{sats} sats" if sats is not None else "an amount not recorded")
    parts.append(f"to {server}" if server else "to a door not recorded")
    return " ".join(parts)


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
        lines.append(words(NEXT, "check_open", (entry, record.get("state", "presenting"),
                                                _record_amount(record),
                                                _recovery_command(entry, "retry-payment"))))
    return "\n".join(lines)


def _state(response, record: dict, path: Path, message: str) -> None:
    """Attach the payment's state to a returned response, for the caller."""
    response.payment_state = {
        "txid": record.get("txid"), "state": record.get("state", "presented"),
        "record": str(path), "message": message,
        **{key: record.get(key) for key in TRANSPORT_KEYS},
    }


def _window_open(record: dict) -> bool:
    return time.time() < record["expires_at"]


def _when(seconds: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(seconds))


def _retry_line(record: dict, path: Path) -> str:
    return words(NEXT, "retry_by_hand", (_when(record["expires_at"]),
                                         _recovery_command(path, "retry-payment")))


def _last_answer(record: dict) -> str:
    last = record.get("last_answer")
    if not last:
        return "no answer from the door arrived"
    said = " ".join(str(x) for x in (last.get("code"), last.get("message")) if x)
    return (f"the door's last answer was {'signed' if last.get('signed') else 'unsigned'} "
            f"HTTP {last.get('status')}" + (f" {_quoted(said)}" if said else ""))


# Fields a signed answer may carry that let the buyer find the job or the money
# again (nano-banana's journal 202, veo, kling, claude, the owed routes).
DOOR_ROUTE_KEYS = ("prediction_id", "job_id", "request_id", "claim_id",
                   "poll_url", "status_url", "owed_url")


def _keep_door_routes(record: dict, parsed) -> None:
    """Keep what a signed answer says about where this request can be found."""
    if not isinstance(parsed, dict):
        return
    from urllib.parse import urljoin
    routes = dict(record.get("door_routes") or {})
    for key in DOOR_ROUTE_KEYS:
        value = parsed.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            value = str(value)[:300]
            if key.endswith("_url"):
                value = urljoin(record.get("url") or "", value)
            routes[key] = value
    if routes:
        record["door_routes"] = routes


def _door_routes_line(record: dict) -> str:
    routes = record.get("door_routes") or {}
    if not routes:
        return ""
    return "The door named this request: " + ", ".join(
        f"{key} {_quoted(value)}" for key, value in routes.items()) + "."


def _door_stop(record: dict, path: Path, state: str, lead: str = "", **facts) -> PaymentError:
    """The door gave its last word on a payment: the record is kept in ``state``
    and the sentence is ``_money``'s, from the record as it now stands."""
    record.update(state=state, terminal_at=time.time(), **facts)
    message = f"{lead}{_stop_sentence(record, path)}"
    record["recovery_message"] = message
    unsaved = _save_or_name(record, path)
    error = PaymentError(f"Payment {record['txid']}: {message} Saved payment: {path}.{unsaved}")
    log.error("%s", error)
    return error


def _window_closed(record: dict, path: Path, reason: str) -> PaymentError:
    """The window closed with no final answer from the door. Never says 'unclaimed'."""
    return _door_stop(record, path, "window-closed",
                      f"{reason}; the quote window closed at {_when(record['expires_at'])} before "
                      f"the door gave a final answer; {_last_answer(record)}. ")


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
        message = (f"Payment {record['txid']}: {reason}. Saved payment: {path}. "
                   f"{record.get('recovery_message', '')}")
    elif not _window_open(record):
        return _window_closed(record, path, reason)
    else:
        unsaved = _save_or_name(record, path)
        message = (f"Payment {record['txid']}: {reason}. {_money(record)} Saved payment: "
                   f"{path}.{unsaved} Command: {_recovery_command(path, 'retry-payment')}")
    log.error(message)
    return PaymentError(message)


def import_refund(path: str | Path) -> dict:
    """Import a saved response's refund without sending another paid request."""
    from lib.metanet import get_identity_key
    from lib.refund import parse_refund, process_refund
    path = Path(path).expanduser()
    record = json.loads(path.read_text())
    if record.get("identity_key") and record["identity_key"] != get_identity_key():
        raise PaymentError("Use the wallet identity that created this payment to import its refund.")
    if record.get("refund_imported"):
        return {"accepted": True, "already_imported": True}
    refund = parse_refund(json.loads(base64.b64decode(record["response"]["body"])))
    if refund is None:
        raise PaymentError(f"{words(HELPER, 'no_refund')}.")
    result = process_refund(refund)
    if not result.get("accepted", False):
        raise PaymentError(f"{words(WALLET, 'refund_refused', time.time())}; the saved answer "
                           "is kept.")
    # Preserve the delivered response after import, but mark it as complete.
    record["refund_imported"] = True
    _save_pending(record, path)
    return result


def _retry_after(response, default: float = 5) -> float:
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


def _multipart_note(record: dict, sign_whole: bool) -> str:
    """One line for any 401 to a multipart send: the switch, and retry-payment with a form."""
    if record.get("transport") != "multipart" and not (record.get("headers") or {}).get(
            "content-type", "").lower().startswith("multipart/form-data"):
        return ""
    from lib.headers import SIGN_MULTIPART_BOUNDARY_ENV, SIGNING_OFF, SIGNING_ON
    if record.get("signing_fallback_used"):
        return (f"; {words(HELPER, 'multipart_both', cap=False)}. "
                + words(NEXT, "one_form", f"retry-payment --sign-multipart {SIGNING_OFF}|{SIGNING_ON} "
                        f"on this record (the {SIGN_MULTIPART_BOUNDARY_ENV} switch: {SIGNING_OFF}, "
                        f"{SIGNING_ON} or auto)"))
    form = "whole, boundary included" if sign_whole else "as its media type only"
    other = SIGNING_OFF if sign_whole else SIGNING_ON
    flip = (f"--sign-multipart {other}" if sign_whole
            else f"--sign-multipart {other} (or --sign-multipart-whole)")
    return (f"; {words(HELPER, 'multipart_form', form, cap=False)}: "
            + words(NEXT, "other_form", (
                f"the {SIGN_MULTIPART_BOUNDARY_ENV} switch: off signs the media type only, on "
                "signs it whole as the reference does, auto tries the other form once after an "
                "unsigned 401", flip, f"{SIGN_MULTIPART_BOUNDARY_ENV}={other}"), cap=False))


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
    last_error = "no answer"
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

    while True:
        late = False
        if not first_send:
            if not free_retry:
                if ordinary_retries >= retry_limit:
                    break
                ordinary_retries += 1
            if retry_after is not None:
                time.sleep(min(retry_after, max(0, record["expires_at"] - time.time())))
                retry_after = None
            else:
                delay = PAYMENT_BACKOFF[ordinary_retries - 1]
                if time.time() + delay >= record["expires_at"] and not (late_allowed and not late_used):
                    break
                time.sleep(delay)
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
            message = (f"Payment {record['txid']}: a send starts only once the record says so on "
                       f"disk{unsaved}. {words(HELPER, 'not_this_try')}."
                       + (f" {_retry_line(record, path)}" if _window_open(record) else ""))
            log.error(message)
            raise PaymentError(message)
        record.update(sending)
        other_form = False
        try:
            response = authenticated_request(
                method=record["method"], url=record["url"],
                headers=dict(record["headers"]), body=body,
                timeout=_paid_timeout(),
                _deadline=None if late else record["expires_at"],
                sign_whole_multipart_content_type=sign_whole,
                _paid=True,
            )
        except QuoteWindowClosed as exc:
            if not getattr(exc, "after_send", False):
                record["sends"] -= 1                # nothing was sent on this try
            break
        except Exception as exc:
            # The wallet has already broadcast. Local signing failures must
            # also retain the journal and can never restart payment creation.
            last_error = f"the send failed ({type(exc).__name__})"
            no_answer(started)
            continue
        status = response.status_code
        signed = bool(response.content) and getattr(response, "signature_verdict", None) == "signed"
        if 300 <= status < 400:
            target = response.headers.get("Location")
            record["last_answer"] = {"status": status, "signed": signed}
            raise _unresolved(record, path, f"the door answered HTTP {status}, a redirect to "
                              f"{_quoted(target) if target else 'no Location given'}, which "
                              "this helper does not follow on a send; "
                              f"{words(HELPER, 'no_new', cap=False)}")
        if not signed:
            if status in RETRY_SAME_STATUSES:
                record["last_answer"] = {"status": status, "signed": False}
                last_error = f"HTTP {status}"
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
                last_error = "HTTP 401 in both multipart signing forms"
                free_retry = True
                retry_after = 0
                continue
            if 400 <= status < 500:
                # Any 4xx stops, signed or not (a 401 here survived the one fresh
                # handshake). The record stays open for retry-payment by hand.
                record["last_answer"] = {"status": status, "signed": False}
                note = _multipart_note(record, sign_whole) if status == 401 else ""
                raise _unresolved(record, path, f"the door answered unsigned HTTP {status}; "
                                  f"{words(HELPER, 'no_new', cap=False)}{note}")
            last_error = "the answer had no body or no verified BRC-104 signature"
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
            raise _expired_unclaimed(record, path, code, server_message)
        if status == 409 or (400 <= status < 500 and code == "ERR_PAYMENT_REPLAYED"):
            raise _replayed(record, path, status, code, server_message)
        if status == 402:
            raise _unresolved(record, path, "the door answered HTTP 402; "
                              + words(HELPER, "no_new", cap=False))
        if status == 202:
            last_error = "the door answered HTTP 202 (pending)"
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
            last_error = f"the door answered unavailable (HTTP {status})"
            unavailable_attempts += 1
            if unavailable_attempts >= MAX_UNAVAILABLE_ATTEMPTS:
                break
            free_retry = True
            retry_after = _retry_after(response)
            continue
        # Keep a journal when a refund cannot be imported, so it can be recovered.
        from lib.refund import parse_refund, process_refund
        refund = parse_refund(parsed) if isinstance(parsed, dict) else None
        if refund:
            try:
                result = process_refund(refund)
                if not result.get("accepted", False):
                    raise PaymentError(words(WALLET, "refund_refused", time.time()))
                response.refund_result = {
                    "processed": True, "accepted": True,
                    "satoshis": refund.satoshis, "txid": refund.txid,
                }
            except Exception as exc:
                record["response"] = {
                    "status": status, "headers": dict(response.headers),
                    "body": base64.b64encode(response.content).decode("ascii"),
                }
                record["terminal_at"] = time.time()
                command = _recovery_command(path, "import-refund")
                error = words(HELPER, "refund_failed", type(exc).__name__, cap=False)
                try:
                    _save_pending(record, path)
                except OSError as save_exc:
                    # The refund exists only in this answer: print the refund
                    # (not the record) so it can still be imported.
                    tell(words(HELPER, "refund_unsaved", (path, save_exc, json.dumps({
                              "transaction": refund.transaction,
                              "derivationPrefix": refund.derivation_prefix,
                              "derivationSuffix": refund.derivation_suffix,
                              "senderIdentityKey": refund.sender_identity_key,
                              "satoshis": refund.satoshis, "txid": refund.txid}))))
                    error += (f"; the record could not be written to {path}; "
                              f"{words(HELPER, 'refund_printed', cap=False)}")
                    command = None
                response.refund_result = {
                    "processed": False, "accepted": False, "error": error,
                    "path": str(path), "command": command,
                }
                log.error("Payment %s: %s. Saved response: %s. Import by hand: %s",
                          record["txid"], error, path, command)
                _state(response, record, path, error)
                return response
        if status == 200 or refund:
            state = "refunded" if refund else "delivered"
            closed = _close_record(record, path, state, status)
            _state(response, record, closed or path, f"payment {state}; record closed")
        else:
            said = " ".join(str(x) for x in (code, server_message) if x)
            record.update(state="terminal-unresolved", terminal_at=time.time(),
                          server_code=code, server_status=status,
                          server_message=server_message)
            record["recovery_message"] = _stop_sentence(record, path)
            note = _multipart_note(record, sign_whole) if status == 401 else ""
            error = _unresolved(record, path, f"the door answered signed HTTP {status}"
                                + (f" {_quoted(said)}" if said else "")
                                + f"; {words(HELPER, 'no_new', cap=False)}{note}")
            _save_or_name(record, path)
            _state(response, record, path, str(error))
        return response
    raise _unresolved(record, path, (f"the sends ran out: {last_error}"
                                     if _window_open(record) else f"sends ended ({last_error})"))


# ---------------------------------------------------------------------------
# The record written BEFORE the wallet is asked to pay
# ---------------------------------------------------------------------------

# A listed action in one of these the wallet has sent: its coins are spent.
_SPENT_STATUSES = {"completed", "unproven", "sending"}
# Two looks beside the LISTS_* classes (see money_words): the script listed only
# in failed actions, and a run that has not asked the wallet.
LOOK_FAILED, LOOK_NOT = "only-failed", "not-looked"


def _wallet_lists(record: dict, window: int, keep: bool = True,
                  budget: float | None = None) -> tuple[str, str, str]:
    """What the wallet lists now for the record's payee script: the class in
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
        actions, total, depth = scan_actions_paying(
            record["locking_script"], window, record.get("wallet_total"), budget)
    except Exception as exc:
        record.update(wallet_asked_at=time.time(), wallet_refused_connection=_refused(exc))
        return LISTS_UNKNOWN, type(exc).__name__, LISTS_UNKNOWN
    now = time.time()
    record.update(wallet_asked_at=now)
    record.setdefault("wallet_total", total)
    where = f"among the wallet's {depth} newest actions (read from both ends of its list)"
    classes = [_status_class(action.get("status", "unknown")) for action in actions]
    for listed in (LISTS_SENT, LISTS_UNSENT):
        if listed in classes:
            if not (listed != LISTS_SENT and _found(record) == LISTS_SENT):
                action = actions[classes.index(listed)]
                record.update(wallet_answer="found", txid=action.get("txid"),
                              wallet_status=action.get("status", "unknown"),
                              wallet_actions=len(actions), wallet_seen_at=now)
                record.pop("wallet_failed_at", None)
                if listed == LISTS_SENT:
                    record.setdefault("wallet_sent_seen_at", now)
            return listed, where, listed
    look = LOOK_FAILED if actions else LISTS_NOTHING
    if _found(record) == LISTS_SENT and look == LOOK_FAILED:
        record.setdefault("wallet_failed_at", now)
    elif _found(record) == LISTS_UNSENT:
        record.update(wallet_status="failed" if actions else "gone", wallet_seen_at=now)
    return LISTS_NOTHING, where, look


def _refused(exc: Exception) -> bool:
    """The connection to the wallet was refused or never made (lib.metanet's
    ``unreachable``); any other error is a wallet that could not be asked."""
    return bool(getattr(exc, "unreachable", False)) or isinstance(exc, ConnectionRefusedError)


def _found(record: dict):
    """What the record's finding says the wallet listed: LISTS_SENT, LISTS_UNSENT,
    LISTS_NOTHING (an unsent payment it later dropped), or None."""
    if record.get("wallet_answer") != "found":
        return None
    return _status_class(record.get("wallet_status"))


def _ask_wallet(record: dict, answered: bool = False, window: int = WALLET_LOOKBACK) -> str:
    """Ask the wallet (listActions, matched by the payee script) what it did. Read-only.

    Updates ``record`` and returns the look (one of LOOKS); the words are
    ``_money(record, look)``.  A finding is kept as ``_wallet_lists`` says.
    """
    listed, _, look = _wallet_lists(record, window)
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
# What a terminal must never be sent, from any source: C0 controls but the line
# break, DEL, C1 controls, and the bidirectional controls (they can hide or
# reorder what follows them).
_NOT_FOR_TERMINAL = re.compile("[\x00-\x09\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f"
                               "\u202a-\u202e\u2066-\u2069]")


def terminal_text(text) -> str:
    """``text`` as it may reach a terminal: every control character removed."""
    return _NOT_FOR_TERMINAL.sub("", str(text))


def tell(line, stream=None) -> None:
    """The one writer of the helper's lines to the terminal (stderr by default)."""
    print(terminal_text(line), file=stream or sys.stderr, flush=True)


def _say(record: dict, kind: str, line: str) -> None:
    """Each kind of line once per request, on stderr at once (a kill never reaches a later one)."""
    if (record.get("request_id"), kind) in _TOLD:
        return
    _TOLD.add((record.get("request_id"), kind))
    tell(line)


def _say_waiting(record: dict, look: str = LOOK_NOT) -> None:
    """What the helper is waiting on, in words true of what it knows."""
    until = words(HELPER, "keeps_looking", _when(record["expires_at"]), cap=False)
    if look == LISTS_UNKNOWN and _found(record) is None:
        from lib.metanet import wallet_url
        form = "unreachable" if record.get("wallet_refused_connection") else "not_askable"
        _say(record, "unreachable",
             f"{words(WALLET, form, (wallet_url(), time.time()))}; {until}.")
    elif look in (LISTS_UNSENT, LISTS_UNKNOWN) and _found(record) == LISTS_UNSENT:
        _say(record, "unsent", f"{_money(record, look)} {until[:1].upper() + until[1:]}.")
    else:
        _say(record, "waiting", f"{words(HELPER, 'waiting', _record_amount(record))}; {until}.")


def _approval_notice(record: dict):
    """A timer that says, once, that the helper is waiting on the wallet."""
    import threading
    timer = threading.Timer(APPROVAL_NOTICE_AFTER, _say_waiting, args=(record,))
    timer.daemon = True
    timer.start()
    return timer


def _host(record: dict) -> str:
    from urllib.parse import urlparse
    return urlparse(record.get("server") or record.get("url") or "").netloc or "the agent"


def _undelivered(record: dict, path: Path, why: str, look: str = LOOK_NOT,
                 detail: str = "") -> PaymentError:
    """A payment the wallet listed as sent that this helper did not present: one
    sentence.  ``why`` is one of WHY_FORMS, ``detail`` the source's words."""
    if not record.get("undelivered_why"):      # written once: a later look never rewrites it
        record["undelivered_why"] = why
        if detail:
            record["undelivered_detail"] = detail[:300]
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
    return PaymentError(f"{sentence} Record: {path}.{unsaved}")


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
    path = PENDING_DIR / f"{payment.txid}.json" if valid_txid(payment.txid) else intent_path
    try:
        _save_pending(record, path)
    except OSError as exc:
        tell(words(HELPER, "unsaved", (path, exc, payment.txid, payment["derivationPrefix"],
                                       payment["derivationSuffix"], _record_amount(record)))
             + f". {words(HELPER, 'wallet_holds')}.")
        raise PaymentError(f"Payment {payment.txid}: could not save the record {path}: {exc}. "
                           f"The record of what was asked stays at {intent_path}.") from exc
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
    request = f"Request {record['request_id']}"

    def settled() -> bool:
        return _found(record) in (LISTS_SENT, LISTS_NOTHING)

    while wait and not settled() and time.time() + FIND_INTERVAL < record["expires_at"]:
        _say_waiting(record, look)
        time.sleep(FIND_INTERVAL)
        before = (record.get("wallet_answer"), record.get("wallet_status"))
        look = _ask_wallet(record)
        if (record.get("wallet_answer"), record.get("wallet_status")) != before:
            _save_or_name(record, path)
    if _found(record) == LISTS_NOTHING and look in (LISTS_NOTHING, LOOK_FAILED):
        # An unsent finding the wallet no longer lists: earlier_answer closes it.
        closed = _close_record(record, path, NO_PAYMENT_STATE)
        raise PaymentError(f"{request}: {_money(record, look)} The record is closed "
                           f"({NO_PAYMENT_STATE}): {closed or path}.")
    if cause is None and not _window_open(record):
        # The quote is over: what the record is now is earlier_answer's to say.
        looked: list = []
        answer, why = earlier_answer(record, time.time(), _lists_now_into(record, looked))
        look = looked[0] if looked else look
        if why == "no-payment":
            closed = _close_record(record, path, NO_PAYMENT_STATE)
            raise PaymentError(f"{request}: {_money(record, look)} The record is closed "
                               f"({NO_PAYMENT_STATE}): {closed or path}.")
        _save_or_name(record, path)
        if answer == WAIT or why in ("unsent", "unsent-unknown", "unknown"):
            raise PaymentError(f"{request}: {_stop_sentence(record, path, look)} "
                               f"{words(HELPER, 'presented_none')}. Record: {path}.")
    if _found(record) == LISTS_SENT and valid_txid(record.get("txid")):
        # The txid is on disk before anything is fetched.
        _save_or_name(record, path)
        if (_window_open(record) and look != LOOK_FAILED and not record.get("wallet_failed_at")
                and not record.get("UNDELIVERED")):     # its stop sentence is not the news
            _say(record, "found", _money(record, look))
        return _present_found(record, path, max_attempts, look)
    if cause is not None:
        lead = (words(WALLET, "error", (cause, record.get("terminal_at")))
                if record.get("wallet_call") == "refused"
                else words(HELPER, "lost_answer", cause))
        message = (f"{lead}. {_money(record, look)} The record of "
                   f"what was asked ({_record_amount(record)}) is {path}. Ask your wallet again "
                   f"with: {_recovery_command(path, 'retry-payment')}")
    else:
        message = f"{request}: {_money(record, look)} {words(HELPER, 'presented_none')}."
    record["recovery_message"] = message
    unsaved = _save_or_name(record, path)
    log.error("%s", message + unsaved)
    raise PaymentError(message + (f" Record: {path}." if cause is None else "") + unsaved)


def _after_wallet_error(record: dict, path: Path, exc: Exception,
                        max_attempts: int) -> requests.Response:
    """createAction raised. Never call it again for this request: find, present or stop."""
    cause = exc.__cause__ if exc.__cause__ is not None else exc
    answered = bool(getattr(cause, "answered", False))
    record["wallet_call"] = ("refused" if answered else "unreachable"
                             if getattr(cause, "unreachable", False) else "no-answer")
    look = None
    if answered:
        look = _ask_wallet(record, answered)
        if record.get("wallet_answer") == "none":
            # The wallet refused and confirms it made nothing: nothing to recover.
            record["wallet_error"] = str(cause)[:300]
            _close_record(record, path, "wallet-refused")
            raise PaymentError(f"{words(WALLET, 'error', (cause, time.time()))}. "
                               f"{_money(record, look)}")
    record.update(state="wallet-answer-lost", wallet_error=str(cause)[:300],
                  terminal_at=time.time())
    _save_or_name(record, path)
    # A wallet that answered with a refusal is not waited on; a lost answer is.
    return _find_and_present(record, path, max_attempts, cause, look, wait=not answered)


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
        self.release()

    def release(self) -> None:
        if self.fd is not None:
            try:
                self.path.unlink()
            except OSError:
                pass
            os.close(self.fd)
            self.fd = None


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


def _same_request(key: tuple, identity: str) -> list[tuple[Path, dict]]:
    """Records in pending/ of this request, paid from this wallet identity, newest first."""
    found = []
    if not PENDING_DIR.is_dir():
        return found
    for entry in PENDING_DIR.glob("*.json"):
        try:
            record = json.loads(entry.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("identity_key") != identity:
            continue
        try:
            same = _record_key(record) == key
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


def _status_class(status) -> str:
    """A listed action's status: sent; unsent (held, it may yet be sent); or
    nothing (failed: the wallet will never send it)."""
    if status in _SPENT_STATUSES:
        return LISTS_SENT
    if status in ("failed", "gone"):    # "gone": an unsent finding the wallet dropped
        return LISTS_NOTHING
    return LISTS_UNSENT


def _wallet_call(record: dict) -> str:
    """How the one createAction call ended: ``refused`` (the wallet answered no),
    ``unreachable`` (the connection was never made) or ``no-answer`` (a timeout,
    a dropped connection, a killed run, or a record from before 1.1.8)."""
    call = record.get("wallet_call")
    return call if call in ("refused", "unreachable") else "no-answer"


def earlier_answer(record: dict, now: float, lists_now) -> tuple[str, str]:
    """For an earlier record of the same request, at ``now``: one of RESUME,
    WAIT, STOP or IGNORE, and the reason in a word.  Nothing else decides it.

    ``lists_now()`` says what the wallet lists for the record's payee script
    now (LISTS_*); it is called at most once, and only for a record holding
    no transaction whose answer depends on it.  The reason ``no-payment``
    (IGNORE) means the record is to be closed as ``no-payment-found``.
    README, "One request, one payment", is this function as a table.
    """
    if record.get("closed_at") is not None:
        return IGNORE, "closed"
    if record.get("bought_again_at") is not None:
        return IGNORE, "bought-again"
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
    if quote_open and call == "no-answer":
        return RESUME, "open"                       # the payment may yet appear
    listed = lists_now()
    if listed in (LISTS_SENT, LISTS_UNSENT):
        if quote_open:
            return RESUME, "open"
        return STOP, "found-sent" if listed == LISTS_SENT else "unsent"
    if listed == LISTS_NOTHING:
        if seen is not None or call != "no-answer" or ended >= SHEET_GRACE:
            return IGNORE, "no-payment"
        return WAIT, "sheet"
    # The wallet cannot be asked now.
    if seen == LISTS_UNSENT:
        return (RESUME, "open") if quote_open else (STOP, "unsent-unknown")
    if call != "no-answer":
        return IGNORE, "no-sheet"                   # it refused, or never got the call
    return (WAIT, "sheet") if ended < SHEET_GRACE else (STOP, "unknown")


# A look made before a stop speaks (earlier_answer's, or the one bounded read)
# holds the request's locks, so it has one overall time budget, about one wallet
# call's timeout: a deep read of a slow wallet (up to 201 calls) that runs past
# it is "could not be asked", and the stop still prints its sentence.
STOP_LOOK_BUDGET = 30


def _lists_now(record: dict) -> str:
    """What the wallet lists now for the record's payee script, read as deep as it allows."""
    return _wallet_lists(record, _scan_cap(), budget=STOP_LOOK_BUDGET)[0]


def _scan_cap() -> int:
    from lib.metanet import SCAN_CAP
    return SCAN_CAP


def _lists_now_into(record: dict, looked: list):
    """``lists_now`` for earlier_answer that also keeps the look, for the words."""
    def lists_now() -> str:
        listed, _, look = _wallet_lists(record, _scan_cap(), budget=STOP_LOOK_BUDGET)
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
# once it can), or it holds one unsent (what the buyer can do there).
STOP_FOR = {"unknown": "stop_ask", "unsent-unknown": "stop_ask", "unsent": "stop_unsent"}


def next_form(verdict: tuple) -> str:
    """The DO form for earlier_answer's (answer, reason)."""
    answer, reason = verdict
    return STOP_FOR.get(reason, "stop") if answer == STOP else NEXT_FOR[answer]
# A look, as the listing earlier_answer reads (a run that did not look knows nothing).
_LISTED = {LISTS_SENT: LISTS_SENT, LISTS_UNSENT: LISTS_UNSENT, LISTS_NOTHING: LISTS_NOTHING,
           LOOK_FAILED: LISTS_NOTHING, LISTS_UNKNOWN: LISTS_UNKNOWN, LOOK_NOT: LISTS_UNKNOWN}
# Why a payment the wallet listed as sent was not presented: the record's
# ``undelivered_why``, one form each (not_had is the public source's word).
WHY_FORMS = ("late", "quote_ended", "not_had", "source_refused", "tx_refused", "fetch_late")
QUOTE_LIMIT = 200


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
    host: str = "the agent"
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
            door = state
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
        status=record.get("wallet_status"), seen_at=record.get("wallet_seen_at"),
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
        asked_at=asked_at)


def _clock(expires_at: float, now: float) -> str:
    if now < expires_at:
        return CLOCK_OPEN
    return CLOCK_GRACE if now - expires_at < SHEET_GRACE else CLOCK_LATER


def _quoted(text, limit: int = QUOTE_LIMIT) -> str:
    """A source's own words, quoted: on one line, no control characters, no
    double quote of its own (it cannot close the quote and speak on), cut at
    ``limit`` characters."""
    import unicodedata
    clean = "".join(" " if unicodedata.category(c)[0] in "CZ" and c != " " else c
                    for c in str(text))
    clean = " ".join(clean.split()).replace('"', "'")
    if len(clean) > limit:
        clean = clean[:limit] + "..."
    return f'"{clean}"'


def _at(seconds) -> str:
    return f"at {_when(seconds)}" if isinstance(seconds, (int, float)) else "at a time not recorded"


def _t(h: History) -> str:
    return f"payment {h.txid}" if h.txid else "a payment"


def _amount(h: History) -> str:
    return f"{h.sats} sats to {h.host}"


def _times(n: int) -> str:
    return {1: "once", 2: "twice"}.get(n, f"{n} times")


_ANY_PAYMENT = "a payment for this request"


def _source_host() -> str:
    from lib.beef import TX_SOURCE_HOST
    return TX_SOURCE_HOST


# Every clause about the buyer's money, by who speaks: tag -> form -> words,
# from the history ``h`` and, for a site's own clause, its argument ``x``.  A
# tag's kind is CLAUSE_KIND[tag].  money_words picks (tag, form) pairs and
# joins them with CONNECTORS; it writes no words of its own.  A site that
# says what this helper did, or what to do, takes its words from here too
# (``words``): no string outside this table names a payment, coins, a refund
# or an operator (tests/test_money_words.py walks every file for it).
MONEY_CLAUSES = {
    WALLET: {
        "answered": lambda h, x: (f"your wallet answered with {_t(h)} of {_amount(h)} "
                                  f"(asked {_at(h.made_at)})"),
        "refused": lambda h, x: ("your wallet answered that it refused to make the payment "
                                 f"(asked {_at(h.made_at)})"),
        "listed_sent": lambda h, x: (f"your wallet listed {_t(h)} of {_amount(h)} as sent "
                                     f"(status {h.status}, asked {_at(h.seen_at)})"),
        "listed_unsent": lambda h, x: (f"your wallet listed {_t(h)} for this request as not yet "
                                       f"sent (status {h.status}, asked {_at(h.seen_at)})"),
        "gone_failed": lambda h, x: ("your wallet had listed an unsent payment for this request, "
                                     f"then listed it as failed (asked {_at(h.seen_at)})"),
        "gone_nowhere": lambda h, x: ("your wallet had listed an unsent payment for this request, "
                                      f"then no longer listed it (asked {_at(h.seen_at)})"),
        "failed_at": lambda h, x: f"your wallet later listed it as failed (asked {_at(h.failed_at)})",
        "now_sent": lambda h, x: f"your wallet lists it as sent (asked {_at(h.asked_at)})",
        "now_failed": lambda h, x: f"your wallet lists it as failed (asked {_at(h.asked_at)})",
        "now_unsent": lambda h, x: f"your wallet lists it as not sent (asked {_at(h.asked_at)})",
        "now_unlisted": lambda h, x: f"your wallet does not list it (asked {_at(h.asked_at)})",
        "none": lambda h, x: ("your wallet lists no payment for this request "
                              f"(asked {_at(h.asked_at)})"),
        "only_failed": lambda h, x: ("your wallet lists a payment for this request only as "
                                     f"failed (asked {_at(h.asked_at)})"),
        "unknown": lambda h, x: f"your wallet could not be asked ({_at(h.asked_at)})",
        # A site's: x is (the wallet's address, when).
        "unreachable": lambda h, x: (f"your wallet at {x[0]} could not be reached ({_at(x[1])}): "
                                     "it refused the connection"),
        "not_askable": lambda h, x: f"your wallet at {x[0]} could not be asked ({_at(x[1])})",
        # x is (the wallet's words, when).
        "error": lambda h, x: f"your wallet answered ({_at(x[1])}): {_quoted(x[0])}",
        # x is when.
        "refund_refused": lambda h, x: f"your wallet did not take in the refund ({_at(x)})",
    },
    DOOR: {
        "expired": lambda h, x: (f"{h.host} answered that the quote had expired "
                                 f"({_at(h.door_at)})"),
        "said": lambda h, x: f"{h.host} answered {_quoted(h.said)} ({_at(h.door_at)})",
        "refunded": lambda h, x: (f"{h.host} answered with a refund, and your wallet took it in "
                                  f"({_at(h.door_at)})"),
        "delivered": lambda h, x: f"{h.host} answered HTTP 200 ({_at(h.door_at)})",
        "refund_saved": lambda h, x: (f"{h.host} answered with a refund ({_at(h.door_at)}) that "
                                      "your wallet did not take in"),
        # A site's: x is (the door's host, status, its words, when).
        "upload": lambda h, x: (f"{x[0]} answered /upload with HTTP {x[1]} ({_at(x[3])}): "
                                f"{_quoted(x[2])}"),
    },
    SOURCE: {
        "not_had": lambda h, x: (f"the public source {_source_host()} did not have its transaction "
                                 f"(asked until {_when(h.why_at) if h.why_at else 'the end'})"),
    },
    HELPER: {
        "presented": lambda h, x: f"this helper presented it to {h.host} {_times(h.sends)}",
        "lost": lambda h, x: "and the answer to a send did not arrive",
        "not_presented": lambda h, x: f"this helper has not presented it to {h.host}",
        "presenting": lambda h, x: f"this helper is presenting it to {h.host} now",
        "no_txid": lambda h, x: "this helper holds no txid for it, so cannot present it",
        "not_asked": lambda h, x: "this run did not ask your wallet",
        "late": lambda h, x: (f"this helper learned of it only after the quote ended at "
                              f"{_when(h.expires_at)}, so did not present it"),
        "quote_ended": lambda h, x: (f"the quote ended at {_when(h.expires_at)} before this "
                                     "helper presented it"),
        "not_had": lambda h, x: "so this helper did not present it",
        "undelivered": lambda h, x: "this helper did not present it",
        "source_refused": lambda h, x: (f"this helper could not use what {_source_host()} gave "
                                        f"for it ({_quoted(h.why_detail)}), so did not present it"),
        "tx_refused": lambda h, x: (f"this helper refused the transaction {_source_host()} gave "
                                    f"({_quoted(h.why_detail)}), so did not present it"),
        "fetch_late": lambda h, x: (f"the quote ended at {_when(h.expires_at)} while this helper "
                                    "fetched its transaction, so it did not present it"),
        # A site's own acts.
        "no_request": lambda h, x: "this run made no payment request",
        "no_new": lambda h, x: "this helper made no new payment request",
        "presented_none": lambda h, x: "this run presented nothing",
        "not_this_try": lambda h, x: "nothing was presented on this try",
        "lost_answer": lambda h, x: ("this helper asked your wallet for the payment once and its "
                                     f"answer did not arrive ({_quoted(x)})"),
        "waiting": lambda h, x: ("waiting for your wallet (approve the payment if it asks): "
                                 f"{x}"),
        "keeps_looking": lambda h, x: (f"this helper keeps looking until the quote ends at {x} "
                                       "and makes no second payment request"),
        "paying": lambda h, x: (f"paying {x[0]}: the record is {x[1]}; if this command is "
                                f"stopped, finish it with: {x[2]}"),
        "resuming": lambda h, x: (f"resuming payment {x}: this request already has an open "
                                  "record, so this run makes no new payment request"),
        "another_run": lambda h, x: (f"another run of this helper is working on this request now "
                                     f"(record {x}); this run made no payment request"),
        "another_starting": lambda h, x: (f"another run of this helper has been starting a payment "
                                          f"for this same request for {x} seconds; this run made "
                                          "no payment request"),
        "another_presenting": lambda h, x: (f"another run of this helper is working on this "
                                            f"payment now (record {x}); this run presented "
                                            "nothing and made no payment request"),
        "save_failed": lambda h, x: ("could not write the payment record "
                                     f"{x[0]} before asking the wallet; this run made no payment "
                                     f"request: {x[1]}"),
        "quote_expired": lambda h, x: ("the quote expired before the wallet was asked; this run "
                                       "made no payment request"),
        "no_header": lambda h, x: (f"a {x} request cannot carry a multipart payment and the door "
                                   "does not take one in the header; this run made no payment "
                                   "request"),
        "refund_printed": lambda h, x: "the refund was printed to stderr",
        "wallet_holds": lambda h, x: "your wallet answered with its transaction",
        "both_forms": lambda h, x: ("this payment was already presented in both multipart signing "
                                    "forms (media type only, and whole, boundary included), so "
                                    "auto has no form left to try; this run presented nothing"),
        "boundary": lambda h, x: ("could not draw a multipart boundary absent from the payload; "
                                  "this helper presented nothing"),
        "unsaved": lambda h, x: (f"could not write the payment record {x[0]} ({x[1]}). Payment "
                                 f"{x[2]}: derivation prefix {x[3]}, suffix {x[4]}, {x[5]}"),
        "refund_unsaved": lambda h, x: (f"could not write the record {x[0]} ({x[1]}). The "
                                        f"refund, to import by hand: {x[2]}"),
        "refund_failed": lambda h, x: f"this helper could not import the refund ({x})",
        "refund_not_saved": lambda h, x: f"this helper did not save the refund ({x})",
        "refund_txid_bad": lambda h, x: ("the refund's txid is not 64 hex, so this helper did not "
                                         "save it"),
        "no_refund": lambda h, x: "the saved answer holds no refund to import",
        "multipart_both": lambda h, x: (
            "this payment went in a multipart body and was presented signed in both forms "
            "(media type only, and whole, boundary included); the door took neither"),
        "multipart_form": lambda h, x: (f"this payment went in a multipart body whose content "
                                        f"type was signed {x}"),
    },
    NEXT: {
        "resume": lambda h, x: (f"until {_when(h.expires_at)}, `pay` and `retry-payment` take up "
                                "this same record and never make a new payment"),
        "wait": lambda h, x: ("if your wallet asks you to approve a payment for this request, "
                              "reject it there; `pay` will not pay for this request again before "
                              f"{_when(h.expires_at + SHEET_GRACE)}"),
        "stop": lambda h, x: f"do not pay again: give this record to {h.host}'s operator",
        "stop_ask": lambda h, x: ("do not pay again until your wallet can be asked; then run "
                                  "`retry-payment` on this record: it looks again"),
        "stop_unsent": lambda h, x: ("do not pay again while your wallet shows this payment "
                                     "unsent: reject it there, and then `pay` makes a new payment; "
                                     f"if your wallet sends it, give this record to {h.host}'s "
                                     "operator"),
        "ignore": lambda h, x: "`pay` will make a new payment",
        "retry": lambda h, x: (f"until {_when(h.expires_at)}, `retry-payment` on this record "
                               "presents this same payment again, never a new one"),
        "routes": lambda h, x: (f"{h.host} named where to ask about this request: ask there first "
                                f"({' or '.join(_quoted(r) for r in h.routes)}), with the same "
                                "wallet identity"),
        "import": lambda h, x: "if the operator returns a refund, import it with `import-refund`",
        "import_saved": lambda h, x: ("this record holds the door's refund: import it with "
                                      "`import-refund`"),
        # A site's.
        "pay_again": lambda h, x: ("to buy it again on purpose, knowing this command will not "
                                   "settle that record, add --pay-again"),
        "retry_by_hand": lambda h, x: (f"while the quote is open (until {x[0]}), present this same "
                                       f"payment again, never a new one: {x[1]}"),
        "import_cmd": lambda h, x: f"import its refund by hand: {x}",
        "import_saved_cmd": lambda h, x: f"the refund is saved, not imported: import it with {x}",
        "import_waiting": lambda h, x: (f"an earlier answer to this request holds a refund saved, "
                                        f"not imported ({x[0]}): import it with {x[1]}"),
        "check_open": lambda h, x: (f"an earlier record is still open: {x[0]} (state {x[1]}, "
                                    f"{x[2]}); check it before buying that request again: {x[3]}"),
        "one_form": lambda h, x: (f"to present this same payment again in one form while the "
                                  f"quote window is open: {x}"),
        "other_form": lambda h, x: (f"a door may read the other form ({x[0]}); to present this "
                                    f"same payment in the other form, run retry-payment {x[1]} on "
                                    f"this record, or set {x[2]} and run retry-payment on it"),
        "read_record": lambda h, x: f"read the record at {x} before paying again",
    },
    COND: {
        "network": lambda h, x: (f"if the network has {_t(h) if h.txid else _ANY_PAYMENT}, "
                                 f"{h.host}'s operator can take it in or refund it from this "
                                 "record"),
    },
}
# The only words money_words adds between clauses: they claim nothing.
CONNECTORS = ("", " ", ", ", "; ", ". ", ", and ")


def words(tag: str, form: str, x=None, h: History | None = None, cap: bool = True) -> str:
    """One clause of MONEY_CLAUSES, for a site (``cap``: its first letter a capital)."""
    text = MONEY_CLAUSES[tag][form](h or History("none"), x)
    return text[:1].upper() + text[1:] if cap else text


def _compose(parts, h: History) -> str:
    """The text of (connector, tag, form) parts: a clause after "" or ". " starts a
    sentence (its first letter a capital, unless it starts with the host's name);
    the last ends with a period."""
    out = []
    for connector, tag, form in parts:
        clause = MONEY_CLAUSES[tag][form](h, None)
        if connector in ("", ". ") and not clause.startswith(h.host):   # a host keeps its case
            clause = clause[:1].upper() + clause[1:]
        out.append(connector + clause)
    return "".join(out) + "."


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

    def say(tag: str, form: str, connector: str = ". ") -> None:
        parts.append(("" if not parts else connector, tag, form))

    open_now = clock == CLOCK_OPEN
    # What the wallet said before: the record's answer or finding.
    if h.kind == "made":
        say(WALLET, "listed_sent" if h.found else "answered")
    elif h.kind == "sent":
        say(WALLET, "listed_sent")
    elif h.kind == "unsent":
        say(WALLET, "listed_unsent")
    elif h.kind == "gone":
        say(WALLET, "gone_failed" if h.status == "failed" else "gone_nowhere")
    elif h.call == "refused":
        say(WALLET, "refused")
    if h.kind in ("sent", "made") and h.failed_at is not None and look != LOOK_FAILED:
        say(WALLET, "failed_at", ", and ")
    # What this helper did, and what the door and the public source said.
    if h.kind == "made":
        say(HELPER, "presented" if h.sends else "not_presented")
        if h.sends and h.lost:
            say(HELPER, "lost", ", ")
        if h.door in ("expired", "expired-after"):
            say(DOOR, "expired")
        elif h.door in ("refunded", "delivered"):
            say(DOOR, h.door)
        elif h.door == "refund-saved":
            say(DOOR, "refund_saved")
        elif h.door is not None:
            say(DOOR, "said")
    elif h.kind == "sent":
        if h.why == "not_had":
            say(SOURCE, "not_had")
            say(HELPER, "not_had", ", ")
        elif h.why is not None:
            say(HELPER, h.why)
        elif not h.txid:
            say(HELPER, "no_txid")
        elif open_now and answer == RESUME and look == LISTS_SENT:
            say(HELPER, "presenting")
        else:
            say(HELPER, "not_presented")
    elif h.kind == "unsent":
        say(HELPER, "not_presented")
    # What the wallet says now.
    if look == LISTS_UNKNOWN:
        say(WALLET, "unknown")
    elif look == LOOK_NOT:
        if h.kind == "none" and h.call != "refused":
            say(HELPER, "not_asked")
    elif h.kind == "made":
        say(WALLET, {LISTS_SENT: "now_sent", LOOK_FAILED: "now_failed",
                     LISTS_UNSENT: "now_unsent", LISTS_NOTHING: "now_unlisted"}[look])
    elif h.kind == "sent" and look != LISTS_SENT:
        say(WALLET, {LOOK_FAILED: "now_failed", LISTS_UNSENT: "now_unsent",
                     LISTS_NOTHING: "now_unlisted"}[look])
    elif h.kind == "none":
        say(WALLET, "only_failed" if look == LOOK_FAILED else "none")
    # A payment that may exist, on a record pay passes over or stops on with a
    # payment in it: the conditional (never on one the door delivered or refunded).
    if ((answer == IGNORE and (h.kind != "none" or h.call == "no-answer" or look == LOOK_FAILED)
         and reason not in ("served", "saved-refund"))
            or (answer == STOP and next_form(verdict) == "stop")) \
            and h.door not in ("delivered", "refunded"):
        say(COND, "network")
    # What to do next: the verdict's.
    if answer == STOP and h.routes:
        say(NEXT, "routes")
    if reason == "saved-refund":
        say(NEXT, "import_saved")
    say(NEXT, next_form(verdict))
    if answer == STOP and open_now and h.txid and (
            (h.kind == "sent" and reason == "undelivered") or
            (h.kind == "made" and h.door in ("replayed", "replayed-lost", "unresolved"))):
        say(NEXT, "retry", "; ")
    if answer == STOP and h.kind == "made" and h.door == "expired":
        say(NEXT, "import", "; ")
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
        said += " Keep this file: it holds the txid, derivation prefix and suffix."
        if record.get("door_routes"):
            said += f" {_door_routes_line(record)}"
    return said


def _guard(key: tuple, identity: str, pay_again: bool) -> Path | None:
    """Every earlier record of this request, newest first, through ``earlier_answer``.

    Called under the request's lock.  Returns the record to resume, or None
    to go on to a new quote; raises when an earlier record waits or stops.
    ``pay_again`` resumes nothing: it marks every record that would resume,
    wait or stop (``bought_again_at``) and goes on.
    """
    for path, record in _same_request(key, identity):
        with _RecordLock(record.get("request_id") or path.stem) as held:
            if not held:                        # another run holds it: it is in flight
                if pay_again:
                    continue
                raise PaymentError(f"{words(HELPER, 'another_run', path)}. Let that run finish. "
                                   f"{words(NEXT, 'pay_again')}.")
            try:                                # read again under the lock
                path, record = _current_record(path, record)
            except PaymentError:
                continue                        # closed or gone meanwhile
            looked: list = []
            answer, why = earlier_answer(record, time.time(), _lists_now_into(record, looked))
            # A stop prints a sentence about the money: from a look made now.
            look = (looked[0] if looked else _look(record) if answer == STOP and not pay_again
                    else LOOK_NOT)
            if why == "no-payment":
                closed = _close_record(record, path, NO_PAYMENT_STATE)
                _say(record, "closed", f"{_money(record, look)} Record: {closed or path}.")
                continue
            if why == "saved-refund" and not record.get("refund_imported"):
                # The buyer's refund waits in this record: said before anything else.
                _say(record, "refund", words(NEXT, "import_waiting", (
                    path, _recovery_command(path, "import-refund"))) + ".")
            if answer == IGNORE:
                continue
            if pay_again:
                record["bought_again_at"] = time.time()
                _save_or_name(record, path)
                continue
            if why in ("found-sent", "undelivered") and valid_txid(record.get("txid")):
                # The record's sentence is written again from this look.
                _undelivered(record, path, _ended_why(record), look)
            else:
                _save_or_name(record, path)     # what the wallet listed, kept
        if answer == RESUME:
            return path
        raise PaymentError(
            f"An earlier record for this request is not settled ({_record_amount(record)}). "
            f"{_stop_sentence(record, path, look)} Record: {path}. "
            f"{words(HELPER, 'no_request')}. {words(NEXT, 'pay_again')}.")
    return None


def retry_payment(path: str | Path, sign_whole: bool | None = None,
                  signing: str | None = None) -> requests.Response:
    """Present a saved payment again, without making a payment.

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
    from lib.metanet import get_identity_key
    from lib.headers import SIGNING_STATES, parse_signing_state
    if signing is not None:
        state = parse_signing_state(signing, default="")
        if state not in SIGNING_STATES:
            raise PaymentError(f"Unknown multipart signing form {signing!r}: use off, on or auto.")
        signing = state
    path = Path(path).expanduser()
    if path.is_file():
        record = json.loads(path.read_text())
    else:                                   # renamed by its txid, or closed, since printed
        path, record = _current_record(path, {"request_id": path.stem})
    if record.get("closed_at") is not None:
        raise PaymentError(f"Record {path} is closed ({record.get('state')}): nothing to "
                           f"present. {_money(record)}")
    if record["identity_key"] != get_identity_key():
        raise PaymentError("Use the wallet identity that created this payment to retry it.")
    with _RecordLock(record.get("request_id") or path.stem) as held:
        if not held:
            raise PaymentError(f"{words(HELPER, 'another_presenting', path)}. Let that run "
                               "finish.")
        # Read again under the lock: the other run may have moved or closed it.
        path, record = _current_record(path, record)
        return _retry_locked(path, record, signing, sign_whole)


def _current_record(path: Path, record: dict) -> tuple[Path, dict]:
    """The record as it is on disk now: renamed by its txid, or closed, since it was read."""
    if path.is_file():
        return path, json.loads(path.read_text())
    request_id = record.get("request_id")
    for folder in (PENDING_DIR, _closed_dir()):
        for entry in sorted(folder.glob("*.json")) if folder.is_dir() else ():
            try:
                found = json.loads(entry.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(found, dict) and request_id and found.get("request_id") == request_id:
                if folder == PENDING_DIR:
                    return entry, found
                raise PaymentError(f"Record {path} has been closed ({found.get('state')}) at "
                                   f"{entry}: nothing to present. {_money(found)}")
    raise PaymentError(f"Record {path} is gone: {words(HELPER, 'presented_none', cap=False)}, "
                       f"and {words(HELPER, 'no_request', cap=False)}.")


def _retry_locked(path: Path, record: dict, signing, sign_whole) -> requests.Response:
    from lib.headers import (FORM_WHOLE, SIGNING_AUTO, SIGNING_OFF, SIGNING_ON,
                             multipart_signing_state)
    if "payment" not in record:
        # The wallet's answer was lost: find the payment and, inside the quote, present it.
        return _find_and_present(record, path, MAX_PAYMENT_ATTEMPTS)
    if "response" in record:
        raise PaymentError(
            f"Payment {record['txid']}: the door's answer is saved at {path}; "
            f"{words(NEXT, 'import_cmd', _recovery_command(path, 'import-refund'), cap=False)}")
    if not _window_open(record):
        raise PaymentError(f"Payment {record['txid']}: the quote window closed at "
                           f"{_when(record['expires_at'])}, so it is not presented again. "
                           f"{_stop_sentence(record, path, _look(record))} "
                           f"Saved payment: {path}.")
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
                f"Payment {record['txid']}: {words(HELPER, 'both_forms', cap=False)}. "
                + words(NEXT, "one_form", f"{_recovery_command(path, 'retry-payment')} "
                        f"--sign-multipart {SIGNING_OFF}|{SIGNING_ON} (the "
                        f"{SIGN_MULTIPART_BOUNDARY_ENV} switch: {SIGNING_OFF}, {SIGNING_ON} or "
                        f"auto)") + f". Saved payment: {path}.")
        tried_whole = (record.get("signing_form") == FORM_WHOLE if record.get("signing_form")
                       else bool(record.get("sign_whole_multipart_content_type")))
        sign_whole, other_form = not tried_whole, True
        last = record.get("last_answer") or {}
        # The door's last answer was an unsigned 401 to the last form tried:
        # present the other form only, never that one again.
        fallback = not (last.get("status") == 401 and not last.get("signed"))
    record["state"] = "presenting"
    # A record on disk may have been sent already (the save before a send is not
    # undone by a crash), so the next send is never treated as the first.
    record["sends"] = max(record.get("sends", 0), 1)
    return _send_pending(record, path, MAX_PAYMENT_ATTEMPTS, sign_whole, signing,
                         other_form=other_form, fallback=fallback)


def paid_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | str | None = None,
    max_payment_attempts: int = MAX_PAYMENT_ATTEMPTS,
    pay_again: bool = False,
    request_tag: str | None = None,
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
    the new record is on disk, so two runs never both pay.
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
    # One run at a time from the guard until its record is on disk.
    request_lock = _RecordLock("request-" + hashlib.sha256(
        json.dumps([identity, *key]).encode("utf-8")).hexdigest())
    if not request_lock.acquire(REQUEST_LOCK_WAIT):
        raise PaymentError(f"{words(HELPER, 'another_starting', REQUEST_LOCK_WAIT)}. Let that "
                           "run finish.")
    try:
        resume = _guard(key, identity, pay_again)
        if resume is not None:
            request_lock.release()
            tell(f"{words(HELPER, 'resuming', resume)}. {words(NEXT, 'pay_again')}.")
            return retry_payment(resume)
        return _quote_and_pay(method, url, headers, body, digest, max_payment_attempts,
                              request_lock)
    finally:
        request_lock.release()


def _quote_and_pay(method, url, headers, body, digest, max_payment_attempts, request_lock):
    """Ask for the 402, then pay it once (``_pay_once``) under the record's lock."""
    from urllib.parse import urlparse
    response = authenticated_request(method=method, url=url, headers=dict(headers), body=body)
    quote_time = time.time()
    if response.status_code != 402 or response.signature_verdict != "signed":
        return response
    payment_req = parse_402_response(response)
    # A GET or HEAD carries no body, so its payment can only go in the header
    # (as the reference's client decides): refuse BEFORE paying if the door
    # does not take a header payment.
    bodyless = method.upper() in ("GET", "HEAD")
    if bodyless and payment_req.transports and "header" not in payment_req.transports:
        raise PaymentError(f"{words(HELPER, 'no_header', method.upper())}.")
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
    try:
        prune_closed()
    except Exception:
        pass
    if time.time() >= expires_at:
        raise PaymentError(f"{words(HELPER, 'quote_expired')}.")

    # 1. Decide everything the payment will be, and write it down, BEFORE the wallet pays.
    request_id = os.urandom(16).hex()
    with _RecordLock(request_id):
        return _pay_once(method, url, headers, body, payment_req, session, server_base,
                         expires_at, request_id, max_payment_attempts, digest, request_lock)


def _pay_once(method, url, headers, body, payment_req, session, server_base, expires_at,
              request_id, max_payment_attempts, digest, request_lock) -> requests.Response:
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
        "transports": payment_req.transports,
    }
    intent_path = PENDING_DIR / f"{request_id}.json"
    try:
        _save_pending(record, intent_path)
    except OSError as exc:
        raise PaymentError(f"{words(HELPER, 'save_failed', (intent_path, exc))}") from exc
    # The record is on disk: a later run of this request finds it from here on.
    request_lock.release()

    # 2. The one wallet call that pays.  Never repeated for this request.  It
    # waits as long as the quote lives: the wallet may be showing its owner a sheet.
    # First, on one line, where the record is and how to finish if this run is
    # stopped (a kill never reaches a later line).
    tell(words(HELPER, "paying", (f"{payment_req.satoshis} sats to {urlparse(server_base).netloc}",
                                  intent_path, _recovery_command(intent_path, "retry-payment"))))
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

    if len(sys.argv) > 2 and sys.argv[1] == "--live":
        # A real payment to a door you name: python3 -m lib.payment --live <url>
        door_url = sys.argv[2]
        print(f"\n=== Live test: paid_request to {door_url} ===")
        try:
            resp = paid_request("POST", door_url)
            print(f"Response: HTTP {resp.status_code}")
            print(f"Headers: {dict(resp.headers)}")
            print(f"Body: {resp.text[:500]}")
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
