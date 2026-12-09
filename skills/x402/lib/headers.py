"""BRC-31 header filtering and auth header construction.

This module implements the BRC-104 HTTP header conventions for BRC-31
mutual authentication:

1. filter_signable_headers — determines which headers are included in
   the signed payload for requests (matching SimplifiedFetchTransport
   and the Rust server's extract_signable_headers).

2. build_auth_headers — constructs the x-bsv-auth-* header dict that
   rides alongside a General (authenticated) HTTP request.

3. build_handshake_body — constructs the JSON body for handshake
   messages (initialRequest / initialResponse).

Header filtering rules (from TS SDK and Rust middleware):
    - Include x-bsv-* headers EXCEPT x-bsv-auth-* (auth headers carry
      the signature itself; signing them would be circular).
    - Include the ``authorization`` header.
    - Include the ``content-type`` header, but only the media-type part
      (strip parameters like charset, boundary, etc.).
    - Sort alphabetically by lowercase key.
"""


from __future__ import annotations

import os

# ---------------------------------------------------------------------------
# Constants — BRC-104 auth header names
# ---------------------------------------------------------------------------

AUTH_VERSION_HEADER = "x-bsv-auth-version"
AUTH_IDENTITY_KEY_HEADER = "x-bsv-auth-identity-key"
AUTH_MESSAGE_TYPE_HEADER = "x-bsv-auth-message-type"
AUTH_NONCE_HEADER = "x-bsv-auth-nonce"
AUTH_YOUR_NONCE_HEADER = "x-bsv-auth-your-nonce"
AUTH_SIGNATURE_HEADER = "x-bsv-auth-signature"
AUTH_REQUEST_ID_HEADER = "x-bsv-auth-request-id"
AUTH_INITIAL_NONCE_HEADER = "x-bsv-auth-initial-nonce"
AUTH_REQUESTED_CERTIFICATES_HEADER = "x-bsv-auth-requested-certificates"

AUTH_VERSION_VALUE = "0.1"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


# The one switch for the multipart signing form: its THREE STATES, named here
# and nowhere else (README.md, "Large payments", names the same three).
#
# A request's content type is part of what its signature covers.  For a
# multipart/form-data content type there are two forms:
#   media-type  the media type only, "multipart/form-data", parameters
#               stripped (the form x402agency.com doors read today);
#   whole       the content type whole, boundary included (the reference's
#               form, as ts-stack's AuthFetch and bsv-rs 0.9's AuthFetch sign).
# Every other content type is signed as its media type in every state.
#
# The switch, X402_SIGN_MULTIPART_BOUNDARY (or retry-payment's
# --sign-multipart FORM):
#   off   sign the media type only.  The DEFAULT (unset, "0", "off", or any
#         other value), as in 1.1.5.
#   on    sign whole ("1", "true", "yes", "on"; --sign-multipart-whole), as
#         in 1.1.5.
#   auto  sign the media type only; if a multipart paid request is answered
#         by an UNSIGNED 401, present the same payment once more signed whole,
#         then stop.  Never a second payment.
SIGN_MULTIPART_BOUNDARY_ENV = "X402_SIGN_MULTIPART_BOUNDARY"
SIGNING_OFF, SIGNING_ON, SIGNING_AUTO = "off", "on", "auto"
SIGNING_STATES = (SIGNING_OFF, SIGNING_ON, SIGNING_AUTO)
# The two forms, as a record names them.
FORM_MEDIA_TYPE, FORM_WHOLE = "media-type", "whole"
_ON_WORDS = ("1", "true", "yes", "on", FORM_WHOLE)
_OFF_WORDS = ("0", "false", "no", "off", FORM_MEDIA_TYPE)


def parse_signing_state(value: str | None, default: str = SIGNING_OFF) -> str:
    """One of SIGNING_STATES for a switch value.  Unknown words mean ``default``."""
    word = (value or "").strip().lower()
    if word in _ON_WORDS:
        return SIGNING_ON
    if word == SIGNING_AUTO:
        return SIGNING_AUTO
    if word in _OFF_WORDS:
        return SIGNING_OFF
    return default


def multipart_signing_state() -> str:
    """The switch's state now: off (the default), on or auto."""
    return parse_signing_state(os.environ.get(SIGN_MULTIPART_BOUNDARY_ENV))


def sign_whole_multipart_content_type() -> bool:
    """Whether the first multipart send is signed whole (the switch is on)."""
    return multipart_signing_state() == SIGNING_ON


def signing_form(whole: bool) -> str:
    """The record's name for a form: 'whole' or 'media-type'."""
    return FORM_WHOLE if whole else FORM_MEDIA_TYPE


def signed_content_type(value: str, whole_multipart: bool = False) -> str:
    """The content-type value a request signature covers."""
    media_type = value.split(";")[0].strip()
    if whole_multipart and media_type.lower() == "multipart/form-data":
        return value
    return media_type


def filter_signable_headers(headers: dict[str, str],
                            whole_multipart: bool = False) -> list[tuple[str, str]]:
    """Filter and sort headers for BRC-31 signature.

    Rules (matching SimplifiedFetchTransport and Rust extract_signable_headers):
    - Include ``x-bsv-*`` headers (excluding ``x-bsv-auth-*``)
    - Include the ``authorization`` header
    - Include the ``content-type`` header (media type only — strip params)
    - Sort alphabetically by key (lowercase)
    - All keys are lowercased in the output

    Args:
        headers: dict of header name -> value.  Keys may be any case.

    Returns:
        Sorted list of ``(lowercase_key, value)`` tuples.
    """
    result: list[tuple[str, str]] = []

    for key, value in headers.items():
        lower = key.lower()

        # Exclude x-bsv-auth-* — these carry the auth metadata itself.
        if lower.startswith("x-bsv-auth-"):
            continue

        # Include any other x-bsv-* header (e.g. x-bsv-payment).
        if lower.startswith("x-bsv-"):
            result.append((lower, value))
            continue

        # Include authorization verbatim.
        if lower == "authorization":
            result.append((lower, value))
            continue

        # Include content-type but strip parameters (e.g. "; charset=utf-8"),
        # except a multipart boundary under the reference's form (above).
        if lower == "content-type":
            result.append((lower, signed_content_type(value, whole_multipart)))
            continue

        # All other headers are silently excluded.

    result.sort(key=lambda pair: pair[0])
    return result


def build_auth_headers(
    identity_key: str,
    message_type: str,
    nonce_b64: str,
    your_nonce_b64: str | None = None,
    signature_hex: str = "",
    request_id_b64: str | None = None,
    initial_nonce_b64: str | None = None,
) -> dict[str, str]:
    """Build BRC-31 auth headers dict.

    Args:
        identity_key: 66-char hex compressed public key.
        message_type: ``"initialRequest"``, ``"initialResponse"``, or ``"general"``.
        nonce_b64: base64-encoded nonce for this message.
        your_nonce_b64: base64-encoded peer's nonce (general messages and initialResponse).
        signature_hex: hex-encoded DER signature.
        request_id_b64: base64-encoded request ID (general messages only).
        initial_nonce_b64: base64-encoded initial nonce (initialResponse only).

    Returns:
        Dict of auth header names -> values.  Only headers that have a
        meaningful value are included (no ``None``/empty entries).
    """
    h: dict[str, str] = {
        AUTH_VERSION_HEADER: AUTH_VERSION_VALUE,
        AUTH_IDENTITY_KEY_HEADER: identity_key,
        AUTH_MESSAGE_TYPE_HEADER: message_type,
        AUTH_NONCE_HEADER: nonce_b64,
    }

    if your_nonce_b64 is not None:
        h[AUTH_YOUR_NONCE_HEADER] = your_nonce_b64

    if signature_hex:
        h[AUTH_SIGNATURE_HEADER] = signature_hex

    if request_id_b64 is not None:
        h[AUTH_REQUEST_ID_HEADER] = request_id_b64

    if initial_nonce_b64 is not None:
        h[AUTH_INITIAL_NONCE_HEADER] = initial_nonce_b64

    return h


def build_handshake_body(
    identity_key: str,
    message_type: str,
    nonce_b64: str,
    signature_hex: str = "",
    your_nonce_b64: str | None = None,
    initial_nonce_b64: str | None = None,
) -> dict:
    """Build the JSON body for handshake messages.

    The handshake body mirrors the auth headers as a JSON object.
    Fields that are ``None`` or empty are omitted.

    Args:
        identity_key: 66-char hex compressed public key.
        message_type: ``"initialRequest"`` or ``"initialResponse"``.
        nonce_b64: base64-encoded nonce.
        signature_hex: hex-encoded DER signature (empty string if unsigned).
        your_nonce_b64: peer's nonce (echoed back in initialResponse).
        initial_nonce_b64: initial nonce (initialResponse only).

    Returns:
        Dict suitable for ``json.dumps()``.
    """
    body: dict = {
        "version": AUTH_VERSION_VALUE,
        "messageType": message_type,
        "identityKey": identity_key,
        "nonce": nonce_b64,
    }

    if your_nonce_b64 is not None:
        body["yourNonce"] = your_nonce_b64

    if initial_nonce_b64 is not None:
        body["initialNonce"] = initial_nonce_b64

    if signature_hex:
        body["signature"] = signature_hex

    return body
