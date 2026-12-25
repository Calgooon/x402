"""Build and send BRC-31 authenticated HTTP requests (General messages).

This module is the main entry point for making authenticated requests.
It orchestrates the full BRC-31 general message flow:

    1. Ensure a session exists (handshake if needed)
    2. Generate per-message nonce + request ID
    3. Parse URL, collect signable headers, prepare body
    4. Serialize the request into BRC-31 binary format
    5. Sign the serialized payload via MetaNet Client wallet
    6. Attach BRC-104 auth headers alongside original headers
    7. Send the HTTP request via ``requests`` library
    8. Verify the response signature and attach a signature_verdict
    9. Return the Response (caller handles 200, 402, etc.)

Reference implementations:
    - TS SDK: ``AuthFetch.fetch()`` + ``AuthFetch.serializeRequest()``
    - TS SDK: ``SimplifiedFetchTransport.send()`` (general message branch)
    - Rust:   ``middleware/auth.rs`` verify_message_signature (server side)
"""

from __future__ import annotations

import logging
import base64
import time
import requests as _requests
from urllib.parse import urlparse

from lib.serialize import serialize_request, serialize_response
from lib.headers import filter_signable_headers, build_auth_headers
from lib.channels import capital, fmt, own, say
from lib.metanet import get_identity_key, create_signature, _call
from lib.nonce import generate_nonce, generate_request_id, nonce_to_base64
from lib.session import Session, clear_session
from lib.handshake import get_or_create_session

log = logging.getLogger(__name__)


# Protocol ID for BRC-31 general message signatures.
# Matches AUTH_PROTOCOL_ID in both TS SDK and Rust SDK.
AUTH_PROTOCOL = [2, "auth message signature"]


class AuthRequestError(Exception):
    """Raised when an authenticated request fails at the protocol level.

    This does NOT cover HTTP-level errors (4xx, 5xx) from the server.
    Those come back as normal ``requests.Response`` objects for the caller
    to interpret. This exception is for local failures: serialization,
    signing, wallet errors, etc.
    """
    pass


class QuoteWindowClosed(AuthRequestError):
    """A paid send was not sent: the quote window (or the run's bounds) closed before it
    could start.

    ``after_send`` is set when an earlier send of the same call (answered 401)
    did reach the door before the fresh handshake.
    """

    after_send = False


# The verdict of an answer the wallet did not take to check, for its size: neither a signature
# that checked nor one that did not.  ``response.unverified`` says it in words.
NOT_VERIFIED = "NOT VERIFIED"


def _too_large(call: str, what, size: int, so) -> own:
    """The wallet answered HTTP 413 to ``call``: ``what`` it was asked about, its size as
    signed, and what that means (``so``)."""
    return fmt("your wallet could not take a request this large (it answered HTTP 413 to /{}): "
               "{} is {} bytes as signed; {}", own(call), what, size, so)


def verify_response(response, session: Session, request_id_bytes: bytes) -> str:
    """Verify the response payload against the session identity and request ID."""
    h = {k.lower(): v for k, v in response.headers.items()}
    if not h.get("x-bsv-auth-signature"):
        return "UNSIGNED"
    try:
        if base64.b64decode(h["x-bsv-auth-request-id"], validate=True) != request_id_bytes:
            return "BAD SIGNATURE"
        if h["x-bsv-auth-identity-key"] != session.server_identity_key:
            return "BAD SIGNATURE"
        if h["x-bsv-auth-your-nonce"] != session.client_nonce_b64:
            return "BAD SIGNATURE"
        nonce = h["x-bsv-auth-nonce"]
        if len(base64.b64decode(nonce, validate=True)) != 32:
            return "BAD SIGNATURE"
        signable = [(k, v) for k, v in filter_signable_headers(response.headers)
                    if k != "content-type"]
        payload = serialize_response(request_id_bytes, response.status_code,
                                     signable, response.content or None)
        try:
            result = _call("verifySignature", {
                "data": list(payload),
                "signature": list(bytes.fromhex(h["x-bsv-auth-signature"])),
                "protocolID": AUTH_PROTOCOL,
                "keyID": f"{nonce} {session.client_nonce_b64}",
                "counterparty": session.server_identity_key,
            })
        except Exception as refused:
            if not getattr(refused, "too_large", False):
                raise
            response.unverified = _too_large(
                "verifySignature", fmt("the answer to check, HTTP {},", response.status_code),
                len(payload), fmt("this wallet could not verify it"))
            return NOT_VERIFIED
        return "signed" if result.get("valid") is True else "BAD SIGNATURE"
    except Exception:
        # Never expose wallet error payloads, keys, or auth metadata here.
        return "BAD SIGNATURE"


def authenticated_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | str | None = None,
    session: Session | None = None,
    _allow_session_refresh: bool = True,
    timeout: float = 300,
    _deadline: float | None = None,
    sign_whole_multipart_content_type: bool | None = None,
    _paid: bool = False,
    _again=None,
) -> _requests.Response:
    """Make an authenticated BRC-31 request.

    This is the Python equivalent of ``AuthFetch.fetch()`` from the TS SDK.
    It performs the complete signing flow and sends the request. The caller
    is responsible for inspecting the response (status code, headers, body).

    Args:
        method: HTTP method (GET, POST, etc.).
        url: Full URL to request, e.g. "https://example.com/api/resource?q=1".
        headers: Optional extra headers. Only these are allowed (matching
            SimplifiedFetchTransport):
            - ``content-type`` (media-type only is signed; params stripped)
            - ``authorization``
            - ``x-bsv-*`` (excluding ``x-bsv-auth-*``)
            Auth headers (``x-bsv-auth-*``) must NOT be passed here; they
            are generated automatically.
        body: Request body. ``str`` is encoded to UTF-8 bytes; ``bytes``
            used as-is; ``None`` means no body.
        session: Optional existing session. If None, will load from disk
            or perform a handshake to create one.

    Returns:
        ``requests.Response`` object. The caller inspects status, headers,
        and body. Common outcomes:
        - 200: success
        - 402: payment required (caller should use payment.py)
        - 401: session expired or invalid (caller may retry with fresh session)
        ``_again``: called with a 401 before the one re-send, and waits what it asked for.

    Raises:
        AuthRequestError: If the request cannot be constructed or signed
            (wallet unreachable, serialization error, etc.).
        lib.metanet.MetaNetClientError: If the wallet call fails.
    """
    if headers is None:
        headers = {}

    # -----------------------------------------------------------------------
    # 1. Parse URL
    # -----------------------------------------------------------------------
    parsed = urlparse(url)
    server_base = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path or None
    query = f"?{parsed.query}" if parsed.query else None

    # -----------------------------------------------------------------------
    # 2. Get or create session (handshake if needed)
    # -----------------------------------------------------------------------
    try:
        my_identity_key = get_identity_key()
    except Exception as e:
        raise AuthRequestError(fmt("Failed to get identity key: {}", e)) from e

    # A session belongs to the wallet that opened it. Never sign over a
    # session another identity opened: the server would bind the request
    # (and any BRC-29 payment) to the wrong key.
    if session is not None and session.client_identity_key != my_identity_key:
        log.info(
            "Supplied session for %s belongs to another identity; ignoring it.",
            server_base,
        )
        session = None

    if session is None:
        try:
            session = get_or_create_session(server_base)
        except Exception as e:
            raise AuthRequestError(
                fmt("Failed to establish BRC-31 session with {}: {}", server_base, e)
            ) from e

    # -----------------------------------------------------------------------
    # 3. Body handling
    # -----------------------------------------------------------------------
    # Normalize JSON bodies to compact form (no extra whitespace) so the
    # bytes we sign match what the server will reconstruct via
    # JSON.parse -> JSON.stringify on its side.
    body_bytes: bytes | None = None
    if isinstance(body, str):
        import json as _json
        try:
            body_bytes = _json.dumps(
                _json.loads(body), separators=(",", ":")
            ).encode("utf-8")
        except (_json.JSONDecodeError, ValueError):
            body_bytes = body.encode("utf-8")
    elif isinstance(body, bytes):
        body_bytes = body
    # else: body is None -> body_bytes stays None

    # If body is present but no content-type, default to application/json.
    # This matches the TS SDK behavior where a missing content-type with
    # a body triggers an error; we're slightly more lenient by defaulting.
    if body_bytes is not None and not _has_content_type(headers):
        headers["content-type"] = "application/json"

    # -----------------------------------------------------------------------
    # 4. Generate per-message nonce and request ID
    # -----------------------------------------------------------------------
    msg_nonce_bytes = generate_nonce()
    msg_nonce_b64 = nonce_to_base64(msg_nonce_bytes)

    request_id_bytes = generate_request_id()
    request_id_b64 = nonce_to_base64(request_id_bytes)

    # -----------------------------------------------------------------------
    # 5. Filter and sort signable headers
    # -----------------------------------------------------------------------
    if sign_whole_multipart_content_type is None:
        from lib.headers import sign_whole_multipart_content_type as _switch
        sign_whole_multipart_content_type = _switch()
    signable_headers = filter_signable_headers(
        headers, whole_multipart=sign_whole_multipart_content_type)

    # -----------------------------------------------------------------------
    # 6. Serialize the request into BRC-31 binary format
    # -----------------------------------------------------------------------
    try:
        serialized = serialize_request(
            request_id_bytes=request_id_bytes,
            method=method.upper(),
            path=path,
            query=query,
            signable_headers=signable_headers,
            body=body_bytes,
        )
    except Exception as e:
        raise AuthRequestError(fmt("Failed to serialize request: {}", e)) from e

    # -----------------------------------------------------------------------
    # 7. Sign the serialized payload
    #
    # key_id format: "{per_message_nonce_b64} {server_session_nonce_b64}"
    # counterparty: server's identity key from the session
    # protocol_id: [2, "auth message signature"]
    # -----------------------------------------------------------------------
    key_id = f"{msg_nonce_b64} {session.server_nonce_b64}"

    try:
        signature = create_signature(
            data=serialized,
            protocol_id=AUTH_PROTOCOL,
            key_id=key_id,
            counterparty=session.server_identity_key,
        )
    except Exception as e:
        if getattr(e, "too_large", False):
            said = _too_large("createSignature", fmt("the request to sign"), len(serialized),
                              fmt("this wallet could not sign it, and it was not sent"))
            unsigned = AuthRequestError(fmt("{}.", capital(said)))
            unsigned.unsent = said              # the clause, for a caller's own sentence
            raise unsigned from e
        raise AuthRequestError(fmt("Failed to sign request: {}", e)) from e

    # -----------------------------------------------------------------------
    # 8. Build BRC-104 auth headers
    # -----------------------------------------------------------------------
    auth_headers = build_auth_headers(
        identity_key=my_identity_key,
        message_type="general",
        nonce_b64=msg_nonce_b64,
        your_nonce_b64=session.server_nonce_b64,
        signature_hex=signature.hex(),
        request_id_b64=request_id_b64,
    )

    # -----------------------------------------------------------------------
    # 9. Merge headers: original + auth (auth takes precedence on conflict)
    # -----------------------------------------------------------------------
    merged_headers = {**headers, **auth_headers}

    # -----------------------------------------------------------------------
    # 10. Send the HTTP request
    # -----------------------------------------------------------------------
    if _deadline is not None:
        remaining = _deadline - time.time()
        if remaining <= 0:
            raise QuoteWindowClosed("Payment quote window expired before send.")
    # A paid send never follows a redirect: the payment would go to whatever
    # host the Location names.  The caller sees the 3xx and stops.
    extra = {"allow_redirects": False} if _paid else {}
    try:
        response = _requests.request(
            method=method.upper(),
            url=url,
            headers=merged_headers,
            data=body_bytes,
            timeout=timeout,
            **extra,
        )
    except _requests.RequestException as e:
        raise AuthRequestError(fmt("HTTP request failed: {}", e)) from e

    # -----------------------------------------------------------------------
    # 11. One-shot session recovery on 401
    #
    # A 401 means the server rejected our BRC-31 auth — almost always because
    # its side of the session expired or was evicted while ours was still
    # cached locally. Clear the stale session, force a fresh handshake, and
    # retry the *same* request exactly once. This re-signs and re-sends an
    # identical request (same body, same x-bsv-payment header if present), so
    # it never creates a new payment — it's safe to retry.
    # -----------------------------------------------------------------------
    response.signature_verdict = verify_response(response, session, request_id_bytes)
    if response.signature_verdict != "signed":
        say("Response: {} {}", response.status_code, own(response.signature_verdict))
    if response.signature_verdict == NOT_VERIFIED:
        say("{}.", capital(response.unverified))

    if response.status_code == 401 and _allow_session_refresh:
        if _again is not None:
            _again(response)
        log.info(
            "Got 401 from %s — clearing stale session and re-handshaking once.",
            server_base,
        )
        try:
            clear_session(server_base, client_identity_key=my_identity_key)
        except Exception:
            pass  # best-effort; a fresh handshake will overwrite it anyway
        try:
            return authenticated_request(
                method,
                url,
                headers=headers,
                body=body,
                session=None,                 # force get_or_create_session -> handshake
                timeout=timeout,
                _deadline=_deadline,
                _allow_session_refresh=False,  # only retry once; avoid loops
                sign_whole_multipart_content_type=sign_whole_multipart_content_type,
                _paid=_paid,
            )
        except AuthRequestError as exc:       # QuoteWindowClosed too
            exc.after_send = True             # the send answered 401 did reach the door
            raise

    return response


def _has_content_type(headers: dict[str, str]) -> bool:
    """Check whether any header key is 'content-type' (case-insensitive)."""
    for key in headers:
        if key.lower() == "content-type":
            return True
    return False
