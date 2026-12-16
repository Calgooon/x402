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
     'Stops; the door says the quote expired before it took the payment',
     'kept as `expired-unclaimed`'),
    ('4xx `ERR_QUOTE_EXPIRED` to a payment presented again (after a lost answer, or by `retry-payment`)',
     "Stops. Says the door may already have taken an earlier send (most doors check the quote before the payment), so you may have paid; never pays again; names the door's status or owed route if an earlier answer gave one, else the operator",
     'kept as `expired-after-send`'),
    ('409, or `ERR_PAYMENT_REPLAYED` (x402agency.com doors: presented twice, or still being processed; reference: its wallet did not newly accept)',
     'Stops. After a send whose answer was lost: says the door took the first send, so you have paid and the answer was lost, and what to do',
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
     "Stops. Names the door's last answer, or that none arrived; if a send started, says the door may have taken the payment and names any status or owed route the door gave; if none started, says it was never presented",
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
            raise PaymentError("Could not draw a multipart boundary absent from the payload; "
                               "no payment was presented.")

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
        print(f"Could not write the payment record {path} ({exc}). Payment "
              f"{record.get('txid') or 'not yet made'}: derivation prefix "
              f"{record.get('derivationPrefix')}, suffix {record.get('derivationSuffix')}, "
              f"{record.get('satoshis')} sats to {record.get('server')}.", file=sys.stderr)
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
)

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
        lines.append(
            f"An earlier payment record is still open: {entry} (state "
            f"{record.get('state', 'presenting')}, {_record_amount(record)}). Do not pay for "
            f"that request again; check it with: {_recovery_command(entry, 'retry-payment')}")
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
    return (f"While the quote window is open (until {_when(record['expires_at'])}), this same "
            f"payment can be presented again, never a new one. Retry the same payment by hand: "
            f"{_recovery_command(path, 'retry-payment')}")


def _last_answer(record: dict) -> str:
    last = record.get("last_answer")
    if not last:
        return "no answer from the door arrived"
    said = " ".join(str(x) for x in (last.get("code"), last.get("message")) if x)
    return (f"the door's last answer was {'signed' if last.get('signed') else 'unsigned'} "
            f"HTTP {last.get('status')}" + (f" ({said})" if said else ""))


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
        f"{key} {value}" for key, value in routes.items()) + "."


def _what_to_do(record: dict) -> str:
    """Where the buyer goes next: the door's own route if it named one, else the operator."""
    routes = record.get("door_routes") or {}
    urls = [routes[key] for key in ("poll_url", "status_url", "owed_url") if key in routes]
    if urls:
        return (f"{_door_routes_line(record)} What to do: ask the door there ({' or '.join(urls)}), "
                "with the same wallet identity; if it cannot answer, give the door's operator this "
                "file's txid, derivation prefix and suffix.")
    named = f"{_door_routes_line(record)} " if routes else ""
    return (f"{named}What to do: give the door's operator this file's txid, derivation prefix and "
            "suffix.")


def _window_closed(record: dict, path: Path, reason: str) -> PaymentError:
    """The window closed with no final answer from the door. Never says 'unclaimed'."""
    if record.get("sends", 0) > 0:
        sent = ("The wallet made this payment and it was sent, so the door may have taken it. "
                "No new payment was made, and none will be.")
    else:
        sent = ("The wallet made this payment, but it was never presented to the door: no send "
                "started inside the window. The door holds no claim to it; its coins sit at the "
                "door's derived key and come back only by the door's refund. No new payment was "
                "made, and none will be.")
    message = (
        f"the quote window closed at {_when(record['expires_at'])} before the door gave a final "
        f"answer; {_last_answer(record)}. {sent} Keep this file: it holds the txid, derivation "
        f"prefix and suffix. {_what_to_do(record)}")
    record.update(state="window-closed", terminal_at=time.time(), recovery_message=message)
    unsaved = _save_or_name(record, path)
    error = PaymentError(f"Payment {record['txid']}: {reason}; {message} Saved payment: {path}.{unsaved}")
    log.error("%s", error)
    return error


def _expired_after_send(record: dict, path: Path, code=None, server_message=None) -> PaymentError:
    """ERR_QUOTE_EXPIRED to a payment presented before: the door may have taken it."""
    message = (
        "the door answered that the quote expired, but this payment had been presented to it "
        "before, and the door may already have taken that earlier send: most doors check the "
        "quote before they look at the payment, so a door that took the first send answers "
        "exactly this. You may have paid. No new payment was made, and none will be: do not pay "
        "again for this request. Keep this file: it holds the txid, derivation prefix and "
        f"suffix. {_what_to_do(record)}")
    record.update(state="expired-after-send", terminal_at=time.time(),
                  server_code=code, server_message=server_message,
                  recovery_message=message)
    unsaved = _save_or_name(record, path)
    error = PaymentError(f"Payment {record['txid']}: {message} Saved payment: {path}.{unsaved}")
    log.error("%s", error)
    return error


def _expired_unclaimed(record: dict, path: Path, code=None, server_message=None) -> PaymentError:
    """ERR_QUOTE_EXPIRED to the FIRST send of a payment: the door took nothing."""
    if record.get("answer_lost") or record.get("sends", 0) > 1:
        return _expired_after_send(record, path, code, server_message)
    message = (
        "the door answered that the quote expired, so it did not take this payment; "
        "the sats sit at the door's derived key and come back only by the door's refund: "
        "keep this file and give the door's operator its txid, derivation prefix and suffix; "
        "import returned refund data with import-refund."
    )
    record.update(state="expired-unclaimed", terminal_at=time.time(),
                  server_code=code, server_message=server_message,
                  recovery_message=message)
    unsaved = _save_or_name(record, path)
    error = PaymentError(f"Payment {record['txid']}: {message} Saved payment: {path}.{unsaved}")
    log.error("%s", error)
    return error


def _replayed(record: dict, path: Path, status: int, code, server_message) -> PaymentError:
    said = f"HTTP {status} {code or ''}".rstrip()
    if record.get("answer_lost"):
        message = (
            f"the door answered {said}: it took the first send of this payment. You have paid; "
            "the answer to that send was lost on the way back. No new payment was made, and none "
            "will be. Keep this file: it holds the txid, derivation prefix and suffix. What to do: "
            "if the door has a status or owed route for this request, ask it there; otherwise give "
            "the door's operator this file's txid, derivation prefix and suffix."
            + (f" {_door_routes_line(record)}" if record.get("door_routes") else ""))
    else:
        message = (
            f"the door answered {said}: it will not take this payment on this send (an earlier "
            "send of it was taken or is still being processed, or the door's wallet did not "
            "accept it: the reference door's 409). No new payment was made, and none will be. "
            "Keep this file: it holds the txid, derivation prefix and suffix the operator needs "
            "to find the payment or refund it.")
    record.update(state="replayed-unconfirmed", terminal_at=time.time(), server_code=code,
                  server_status=status, server_message=server_message, recovery_message=message)
    unsaved = _save_or_name(record, path)
    tail = f" {_retry_line(record, path)}" if _window_open(record) else ""
    error = PaymentError(f"Payment {record['txid']}: {message} Saved payment: {path}.{unsaved}{tail}")
    log.error("%s", error)
    return error


def _unresolved(record: dict, path: Path, reason: str) -> PaymentError:
    """A stop. A door's own answer is never rewritten as an expired quote."""
    state = record.get("state")
    if state in ("terminal-unresolved", "replayed-unconfirmed", "expired-unclaimed",
                 "expired-after-send", "window-closed"):
        message = (f"Payment {record['txid']}: {reason}. Saved payment: {path}. "
                   f"{record.get('recovery_message', '')}")
        if state not in ("expired-unclaimed", "expired-after-send", "window-closed") and _window_open(record):
            message += f" {_retry_line(record, path)}"
    elif not _window_open(record):
        return _window_closed(record, path, reason)
    else:
        unsaved = _save_or_name(record, path)
        message = (f"Payment {record['txid']}: {reason}. Saved payment: {path}.{unsaved} "
                   f"{_retry_line(record, path)}")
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
        raise PaymentError("Saved response has no importable refund.")
    result = process_refund(refund)
    if not result.get("accepted", False):
        raise PaymentError("Wallet did not accept refund; saved response retained.")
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
        return (f"; this payment went in a multipart body and was presented signed in both forms "
                f"(media type only, and whole, boundary included); the door took neither. To "
                f"present this same payment again in one form while the quote window is open: "
                f"retry-payment --sign-multipart {SIGNING_OFF}|{SIGNING_ON} on this record (the "
                f"{SIGN_MULTIPART_BOUNDARY_ENV} switch: {SIGNING_OFF}, {SIGNING_ON} or auto)")
    form = "whole, boundary included" if sign_whole else "as its media type only"
    other = SIGNING_OFF if sign_whole else SIGNING_ON
    flip = (f"--sign-multipart {other}" if sign_whole
            else f"--sign-multipart {other} (or --sign-multipart-whole)")
    return (f"; this payment went in a multipart body whose content type was signed {form}: a "
            f"door may read the other form (the {SIGN_MULTIPART_BOUNDARY_ENV} switch: off signs "
            f"the media type only, on signs it whole as the reference does, auto tries the other "
            f"form once after an unsigned 401); to present this same payment in the other form, "
            f"run retry-payment {flip} on this record, or set "
            f"{SIGN_MULTIPART_BOUNDARY_ENV}={other} and run retry-payment on it")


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
            message = (f"Payment {record['txid']}: not presented on this try: a send starts only "
                       f"once the record says so on disk{unsaved}. Nothing was sent on this try. "
                       f"{_retry_line(record, path)}")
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
            last_error = f"paid request failed ({type(exc).__name__})"
            no_answer(started)
            continue
        status = response.status_code
        signed = bool(response.content) and getattr(response, "signature_verdict", None) == "signed"
        if 300 <= status < 400:
            target = response.headers.get("Location", "no Location given")
            record["last_answer"] = {"status": status, "signed": signed}
            raise _unresolved(record, path, f"the door answered HTTP {status}, a redirect to "
                              f"{target}; a paid send never follows a redirect; no new payment created")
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
                raise _unresolved(record, path, f"paid request returned unsigned HTTP "
                                  f"{status}; no new payment created{note}")
            last_error = "paid response missing a body or verified BRC-104 signature"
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
            raise _unresolved(record, path, "paid request returned HTTP 402; no new payment created")
        if status == 202:
            last_error = "payment outcome still pending (HTTP 202)"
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
            last_error = f"payment unavailable (HTTP {status})"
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
                    raise PaymentError("Wallet did not accept refund")
                response.refund_result = {
                    "processed": True, "accepted": True,
                    "satoshis": refund.satoshis, "txid": refund.txid,
                }
            except Exception as exc:
                record["response"] = {
                    "status": status, "headers": dict(response.headers),
                    "body": base64.b64encode(response.content).decode("ascii"),
                }
                command = _recovery_command(path, "import-refund")
                error = f"refund internalization failed ({type(exc).__name__})"
                try:
                    _save_pending(record, path)
                except OSError as save_exc:
                    # The refund exists only in this answer: print the refund
                    # (not the record) so it can still be imported.
                    print(f"Could not write the payment record {path} ({save_exc}). "
                          "The refund, to import by hand: " + json.dumps({
                              "transaction": refund.transaction,
                              "derivationPrefix": refund.derivation_prefix,
                              "derivationSuffix": refund.derivation_suffix,
                              "senderIdentityKey": refund.sender_identity_key,
                              "satoshis": refund.satoshis, "txid": refund.txid}),
                          file=sys.stderr)
                    error += f"; the record could not be written to {path}; the refund was printed to stderr"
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
                          recovery_message=(
                              f"The door answered signed HTTP {status}" + (f" ({said})" if said else "")
                              + " and did not confirm delivery or refund; keep this file and give the "
                              "door's operator its txid, derivation prefix and suffix."),
                          server_code=code, server_status=status,
                          server_message=server_message)
            note = _multipart_note(record, sign_whole) if status == 401 else ""
            error = _unresolved(record, path, f"returned signed HTTP {status}"
                                + (f" ({said})" if said else "") + f"; no new payment created{note}")
            _save_or_name(record, path)
            _state(response, record, path, str(error))
        return response
    raise _unresolved(record, path, (f"identical-payment retries exhausted: {last_error}"
                                     if _window_open(record) else f"sends ended ({last_error})"))


# ---------------------------------------------------------------------------
# The record written BEFORE the wallet is asked to pay
# ---------------------------------------------------------------------------

# A listed action in one of these the wallet has sent: its coins are spent.
_SPENT_STATUSES = {"completed", "unproven", "sending"}


def _unsent_line(record: dict) -> str:
    held = f"payment {record['txid']}" if valid_txid(record.get("txid")) else "an unsent payment"
    return (f"your wallet holds {held} for this request but has not sent "
            f"it (status {record.get('wallet_status')}): nothing is paid yet, and the coins it "
            "would spend stay yours but are held by the wallet until it sends or aborts it; "
            "the helper never presents a payment the wallet has not sent")


def _wallet_lists(record: dict, window: int) -> tuple[str, str]:
    """What the wallet lists now for the record's payee script, in one word, and
    for the sentences how deep it read (or why it could not be asked).  The one
    place an action's status is read; every reader of listActions comes here.

    LISTS_SENT or LISTS_UNSENT: such an action is listed, and becomes the
    record's finding (its txid and status).  LISTS_NOTHING: no action, or only
    failed ones (a failed action will never be sent).  LISTS_UNKNOWN: the
    wallet could not be asked.  Neither of the last two changes a finding, and
    a finding of a sent payment is never replaced by a later listing: its
    coins are spent and the door may hold it, so a wallet that later lists it
    failed, or a read that does not reach it, does not make it unpaid.
    """
    try:
        actions, total, depth = scan_actions_paying(
            record["locking_script"], window, record.get("wallet_total"))
    except Exception as exc:
        record.update(wallet_asked_at=time.time())
        return LISTS_UNKNOWN, type(exc).__name__
    record.update(wallet_asked_at=time.time())
    record.setdefault("wallet_total", total)
    where = f"among the wallet's {depth} newest actions (read from both ends of its list)"
    classes = [_status_class(action.get("status", "unknown")) for action in actions]
    for listed in (LISTS_SENT, LISTS_UNSENT):
        if listed in classes:
            if not (listed != LISTS_SENT and _found(record) == LISTS_SENT):
                action = actions[classes.index(listed)]
                record.update(wallet_answer="found", txid=action.get("txid"),
                              wallet_status=action.get("status", "unknown"),
                              wallet_actions=len(actions))
            return listed, where
    return LISTS_NOTHING, where


def _found(record: dict):
    """What the record's finding says the wallet listed: LISTS_SENT, LISTS_UNSENT, or None."""
    if record.get("wallet_answer") != "found":
        return None
    return _status_class(record.get("wallet_status"))


def _ask_wallet(record: dict, answered: bool = False, window: int = WALLET_LOOKBACK) -> str:
    """Ask the wallet (listActions, matched by the payee script) what it did. Read-only.

    Updates ``record`` and returns one line saying what is known.  A record
    that already says ``found`` is never downgraded by a later miss.
    """
    listed, how = _wallet_lists(record, window)
    if listed == LISTS_UNKNOWN:
        if record.get("wallet_answer") == "found":
            return (f"the wallet could not be asked again ({how}); an earlier "
                    f"lookup found payment {record.get('txid')} (status {record.get('wallet_status')})")
        record.update(wallet_answer="unavailable")
        return (f"the wallet could not be asked what it did ({how}); "
                "whether it made this payment is UNKNOWN; do not pay again for this request")
    if listed == LISTS_NOTHING:
        if record.get("wallet_answer") == "found":
            return (f"an earlier lookup found payment {record.get('txid')} (status "
                    f"{record.get('wallet_status')}); this lookup did not list it as sent or "
                    f"held {how}, and the earlier finding stands")
        if answered:
            record.update(wallet_answer="none")
            return f"no action pays this payment's script {how}: it made no payment"
        record.update(wallet_answer="not-found-yet")
        return (f"not found {how} YET; the wallet may still be completing it (an approval "
                "prompt may be on screen). Do not pay again: approve or reject in the wallet, "
                "then run retry-payment on this record")
    if _found(record) == LISTS_UNSENT:
        return _unsent_line(record)
    return (f"the wallet made payment {record.get('txid')} (status {record.get('wallet_status')}; "
            "its inputs are spent and the payment output pays the door's derived key), but its "
            "answer was lost before the transaction reached the helper, so it was never "
            "presented to the door")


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


def _say(record: dict, kind: str, line: str) -> None:
    """Each kind of line once per request, on stderr at once (a kill never reaches a later one)."""
    if (record.get("request_id"), kind) in _TOLD:
        return
    _TOLD.add((record.get("request_id"), kind))
    print(line, file=sys.stderr, flush=True)


def _say_waiting(record: dict) -> None:
    """What the helper is waiting on, in words true of what it knows."""
    until = (f"this helper keeps looking until the quote ends at {_when(record['expires_at'])} "
             "and will not pay twice")
    if record.get("wallet_answer") == "unavailable":
        from lib.metanet import wallet_url
        _say(record, "unreachable", f"Your wallet at {wallet_url()} is unreachable (it dropped "
             f"or refused the connection); {until}.")
    elif _found(record) == LISTS_UNSENT:
        held = f"payment {record['txid']}" if valid_txid(record.get("txid")) else "a payment"
        _say(record, "unsent", f"Your wallet holds {held} but has not sent it (status "
             f"{record.get('wallet_status')}); {until}.")
    else:
        _say(record, "waiting", f"Waiting for your wallet (approve the payment if it asks): "
             f"{record.get('satoshis')} sats to {_host(record)}; {until}.")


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


def _undelivered(record: dict, path: Path, why: str) -> PaymentError:
    """A payment the wallet made that this helper did not deliver: one plain sentence."""
    host = _host(record)
    sentence = (f"Your wallet made payment {record.get('txid')} of {record.get('satoshis')} sats "
                f"to {host}, and it was not delivered because {why}; the money is not lost: "
                f"{host}'s operator can take it in from this payment's record, and there is "
                f"nothing to run again.")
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
        print(f"Could not write the payment record {path} ({exc}). Payment {payment.txid}: "
              f"derivation prefix {payment['derivationPrefix']}, suffix "
              f"{payment['derivationSuffix']}, {record['satoshis']} sats to {record['server']}. "
              "The wallet holds its transaction.", file=sys.stderr)
        raise PaymentError(f"Payment {payment.txid}: could not save recovery file {path}: {exc}. "
                           f"The record of what was asked stays at {intent_path}.") from exc
    if path != intent_path:
        intent_path.unlink(missing_ok=True)
    return _send_pending(record, path, max_attempts)


def _present_found(record: dict, path: Path, max_attempts: int) -> requests.Response:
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
        raise _undelivered(record, path, f"the quote ran out at {_when(record['expires_at'])} "
                           "before the wallet's answer reached this helper")
    try:
        raw = fetch_beef(txid, record["expires_at"], FIND_INTERVAL)
    except BeefError as exc:
        record["transaction_refused"] = f"{TX_SOURCE_HOST}: {exc}"[:300]
        raise _undelivered(record, path, f"the answer {TX_SOURCE_HOST} gave was refused "
                           f"({exc})") from None
    if raw is None:
        raise _undelivered(record, path, f"its transaction could not be had from {TX_SOURCE_HOST} "
                           f"before the quote ran out at {_when(record['expires_at'])}")
    try:
        atomic = atomic_payment(raw, txid, 0, record["locking_script"], record["satoshis"])
    except BeefError as exc:
        record["transaction_refused"] = f"{TX_SOURCE_HOST}: {exc}"[:300]
        raise _undelivered(record, path, f"the transaction {TX_SOURCE_HOST} gave was refused "
                           f"({exc})") from None
    if not _window_open(record):
        raise _undelivered(record, path, f"the quote ran out at {_when(record['expires_at'])} "
                           "while its transaction was being fetched")
    payment = Payment({
        "derivationPrefix": record["derivationPrefix"],
        "derivationSuffix": record["derivationSuffix"],
        "transaction": base64.b64encode(atomic).decode("ascii"),
    })
    payment.txid = txid
    record["transaction_source"] = TX_SOURCE_HOST
    log.info("Payment %s found in the wallet; presenting it (transaction from %s)",
             txid, TX_SOURCE_HOST)
    return _present_payment(record, path, payment, max_attempts)


def _find_and_present(record: dict, path: Path, max_attempts: int, cause=None,
                      finding: str | None = None, wait: bool = True) -> requests.Response:
    """A record holding no transaction: find the payment in the wallet and present it.

    Looks every FIND_INTERVAL seconds while the quote lives (``wait``),
    saying once that it is waiting.  A payment found inside the quote is
    presented, once; nothing here asks the wallet to pay.  ``cause`` is the
    lost createAction answer when called from ``paid_request``.
    """
    if finding is None:
        finding = _ask_wallet(record)
    _save_or_name(record, path)

    def sent() -> bool:
        return _found(record) == LISTS_SENT

    while wait and not sent() and time.time() + FIND_INTERVAL < record["expires_at"]:
        _say_waiting(record)
        time.sleep(FIND_INTERVAL)
        before = (record.get("wallet_answer"), record.get("wallet_status"))
        finding = _ask_wallet(record)
        if (record.get("wallet_answer"), record.get("wallet_status")) != before:
            _save_or_name(record, path)
    if cause is None and not _window_open(record):
        # The quote is over: what the record is now is earlier_answer's to say.
        answer, why = earlier_answer(record, time.time(), lambda: _lists_now(record))
        if why == "no-payment":
            _close_record(record, path, NO_PAYMENT_STATE)
            raise PaymentError(f"Request {record['request_id']}: the wallet lists no payment "
                               f"for it and its quote ended at {_when(record['expires_at'])}, "
                               f"so the record is closed ({NO_PAYMENT_STATE}). Nothing was paid "
                               "for it.")
        _save_or_name(record, path)
        if answer == WAIT:
            raise PaymentError(
                f"Request {record['request_id']}: the wallet lists no payment for it yet, but it "
                "may still be asking you to approve it: reject it there, or wait until "
                f"{_wait_until(record)} and run this again. Nothing was presented and nothing "
                f"was paid. Record: {path}.")
        if why in ("unsent", "unsent-unknown", "unknown"):
            raise PaymentError(f"Request {record['request_id']}: {_stop_sentence(record, why, path)} "
                               f"Nothing was presented. Record: {path}.")
    if _found(record) == LISTS_SENT and valid_txid(record.get("txid")):
        # The txid is on disk before anything is fetched.
        _save_or_name(record, path)
        _say(record, "found", f"The wallet's answer was lost; found payment {record['txid']}; "
             "presenting it.")
        return _present_found(record, path, max_attempts)
    if _found(record) == LISTS_UNSENT:
        message = (f"Request {record['request_id']}: {_unsent_line(record)}. Nothing was "
                   "presented, and the wallet will not be asked to pay again for this request.")
        unsaved = _save_or_name(record, path)
        log.error("%s", message + unsaved)
        raise PaymentError(f"{message} Record: {path}.{unsaved}")
    if cause is not None:
        message = (f"Failed to create payment transaction: the wallet's answer was lost ({cause}); "
                   f"{finding}. No second payment will be made for this request. The record of "
                   f"what was asked ({_record_amount(record)}) is {path}. Ask the wallet again, "
                   f"without paying: {_recovery_command(path, 'retry-payment')}")
    else:
        message = (f"Request {record['request_id']}: {finding}. This record holds no "
                   "transaction the wallet has shown, so there is nothing to present; nothing "
                   "was or will be paid again for this request. If the wallet made the payment, "
                   "the door's operator can take it in from this record.")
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
    finding = None
    if answered:
        finding = _ask_wallet(record, answered)
        if record.get("wallet_answer") == "none":
            # The wallet refused and confirms it made nothing: nothing to recover.
            record["wallet_error"] = str(cause)[:300]
            _close_record(record, path, "wallet-refused")
            raise PaymentError(f"Failed to create payment transaction: {cause}. "
                               "The wallet refused and made no payment.")
    record.update(state="wallet-answer-lost", wallet_error=str(cause)[:300],
                  terminal_at=time.time())
    _save_or_name(record, path)
    # A wallet that answered with a refusal is not waited on; a lost answer is.
    return _find_and_present(record, path, max_attempts, cause, finding, wait=not answered)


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
    if status == "failed":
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


def _lists_now(record: dict) -> str:
    """What the wallet lists now for the record's payee script, read as deep as it allows."""
    from lib.metanet import SCAN_CAP
    return _wallet_lists(record, SCAN_CAP)[0]


def _named(record: dict) -> str:
    """'payment <txid>', or 'a payment' when the wallet gave no txid."""
    return f"payment {record['txid']}" if valid_txid(record.get("txid")) else "a payment"


def _wait_until(record: dict) -> str:
    return _when(record["expires_at"] + SHEET_GRACE)


def _stop_sentence(record: dict, why: str, path: Path) -> str:
    """The record's one true sentence, for the reason ``earlier_answer`` gave."""
    host, sats = _host(record), record.get("satoshis")
    if why == "undelivered":
        return record["UNDELIVERED"]
    if why == "door-answered":
        said = record.get("recovery_message") or (
            f"The door did not take payment {record.get('txid')} ({record.get('state')}); keep "
            "this file and give the door's operator its txid, derivation prefix and suffix.")
        if (record.get("state") in ("terminal-unresolved", "replayed-unconfirmed")
                and isinstance(record.get("expires_at"), (int, float)) and _window_open(record)):
            said += f" {_retry_line(record, path)}"
        return said
    if why == "sent-unsettled":
        return (f"Your wallet made {_named(record)} of {sats} sats to {host}, and it was sent, so "
                f"{host} may have taken it; no answer settled it before its quote ended. Keep this "
                f"file: it holds the txid, derivation prefix and suffix. {_what_to_do(record)}")
    if why in ("never-sent", "found-sent"):
        return (f"Your wallet made {_named(record)} of {sats} sats to {host}, and it was never "
                f"sent to {host}; the money is not lost: {host}'s operator can take it in from "
                "this payment's record.")
    if why == "unsent":
        line = _unsent_line(record)
        return line[0].upper() + line[1:] + "."
    if why == "unsent-unknown":
        return (f"Your wallet last listed {_named(record)} for this request as not sent (status "
                f"{record.get('wallet_status')}) and could not be asked again now; nothing is paid "
                "unless it sends it.")
    return ("Whether your wallet made the payment for this request is unknown: its createAction "
            "call ended with no answer and the wallet could not be asked now. Run the same command "
            "again once the wallet answers: it will look again.")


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
                raise PaymentError(
                    f"Another run of this helper is working on this request now (record {path}); "
                    "this one made no payment. Let that run finish. To buy this request again on "
                    "purpose, add --pay-again.")
            try:                                # read again under the lock
                path, record = _current_record(path, record)
            except PaymentError:
                continue                        # closed or gone meanwhile
            answer, why = earlier_answer(record, time.time(), lambda: _lists_now(record))
            if why == "no-payment":
                _close_record(record, path, NO_PAYMENT_STATE)
                continue
            if answer == IGNORE:
                continue
            if pay_again:
                record["bought_again_at"] = time.time()
                _save_or_name(record, path)
                continue
            if why == "found-sent" and valid_txid(record.get("txid")):
                _undelivered(record, path, f"its quote ended at {_when(record['expires_at'])}")
                why = "undelivered"
            else:
                _save_or_name(record, path)     # what the wallet listed, kept
        if answer == RESUME:
            return path
        if answer == WAIT:
            raise PaymentError(
                f"The wallet may still be asking you to approve an earlier payment for this "
                f"request ({_record_amount(record)}; record {path}): reject it there, or wait "
                f"until {_wait_until(record)}. This run made no payment. To buy this request "
                "again on purpose, add --pay-again.")
        raise PaymentError(
            f"{_stop_sentence(record, why, path)} This request was not paid again: the earlier "
            f"payment's record is {path}. To buy it again on purpose, knowing the earlier payment "
            "is not coming back by this command, add --pay-again.")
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
        raise PaymentError(f"Record {path} is closed ({record.get('state')}): nothing to present "
                           "and nothing to pay.")
    if record["identity_key"] != get_identity_key():
        raise PaymentError("Use the wallet identity that created this payment to retry it.")
    with _RecordLock(record.get("request_id") or path.stem) as held:
        if not held:
            raise PaymentError(f"Another run of this helper is working on this payment now "
                               f"(record {path}); nothing was presented by this one, and nothing "
                               "was paid. Let that run finish.")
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
                                   f"{entry}: nothing to present and nothing to pay.")
    raise PaymentError(f"Record {path} is gone: nothing was presented and nothing was paid.")


def _retry_locked(path: Path, record: dict, signing, sign_whole) -> requests.Response:
    from lib.headers import (FORM_WHOLE, SIGNING_AUTO, SIGNING_OFF, SIGNING_ON,
                             multipart_signing_state)
    if "payment" not in record:
        # The wallet's answer was lost: find the payment and, inside the quote, present it.
        return _find_and_present(record, path, MAX_PAYMENT_ATTEMPTS)
    if "response" in record:
        raise PaymentError(
            f"Payment {record['txid']}: response already saved at {path}; "
            f"import its refund by hand: {_recovery_command(path, 'import-refund')}")
    if not _window_open(record):
        message = record.get("recovery_message") or (
            "the quote window has closed; no new payment was made. Keep this file and give "
            "the door's operator its txid, derivation prefix and suffix.")
        raise PaymentError(f"Payment {record['txid']}: the quote window closed at "
                           f"{_when(record['expires_at'])}, so it is not presented again. "
                           f"{message} Saved payment: {path}.")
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
                f"Payment {record['txid']}: this payment was already presented in both "
                f"multipart signing forms (media type only, and whole, boundary included), "
                f"so auto has no form left to try; nothing was presented. To present it "
                f"again in one form while the quote window is open: "
                f"{_recovery_command(path, 'retry-payment')} --sign-multipart "
                f"{SIGNING_OFF}|{SIGNING_ON} (the {SIGN_MULTIPART_BOUNDARY_ENV} switch: "
                f"{SIGNING_OFF}, {SIGNING_ON} or auto). Saved payment: {path}.")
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
        raise PaymentError(f"Another run of this helper has been starting a payment for this same "
                           f"request for {REQUEST_LOCK_WAIT} seconds; this one made no payment. "
                           "Let that run finish.")
    try:
        resume = _guard(key, identity, pay_again)
        if resume is not None:
            request_lock.release()
            print(f"Resuming payment {resume}: this request already has an open payment record, "
                  "so no new payment is made. To buy this request again on purpose, add "
                  "--pay-again.", file=sys.stderr, flush=True)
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
        raise PaymentError(f"A {method.upper()} request cannot carry a multipart payment and "
                           "the door does not take one in the header; no payment created.")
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
        raise PaymentError("Quote expired before payment creation; no payment created.")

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
        raise PaymentError(f"Could not write the payment record {intent_path} before paying; "
                           f"no payment created: {exc}") from exc
    # The record is on disk: a later run of this request finds it from here on.
    request_lock.release()

    # 2. The one wallet call that pays.  Never repeated for this request.  It
    # waits as long as the quote lives: the wallet may be showing its owner a sheet.
    # First, on one line, where the record is and how to finish if this run is
    # stopped (a kill never reaches a later line).
    print(f"Paying {payment_req.satoshis} sats to {urlparse(server_base).netloc}: the record is "
          f"{intent_path}; if this command is stopped, finish it with: "
          f"{_recovery_command(intent_path, 'retry-payment')}", file=sys.stderr, flush=True)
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
