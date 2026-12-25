"""MetaNet Client HTTP wrapper.

Provides a Python interface to the MetaNet Client wallet application
running locally on macOS. MetaNet Client implements the BRC-100 wallet
interface and exposes it via HTTP at localhost:3321.

The wallet URL is configurable with the ``X402_WALLET_URL`` environment
variable (default ``http://localhost:3321``), so the same helper can drive a
second wallet daemon (e.g. ``http://localhost:3322``). Every wallet call
(identity, signatures, createAction, internalizeAction) goes through
:func:`wallet_url`.

All methods make synchronous HTTP calls using the requests library.
"""
from __future__ import annotations

import requests
import json
import os
import time


DEFAULT_WALLET_URL = "http://localhost:3321"

# Per-process cache of the wallet identity key, keyed by wallet URL.
# One getPublicKey call per command is enough; switching X402_WALLET_URL
# mid-process looks up the new wallet's key instead of reusing the old one.
_identity_cache: dict[str, str] = {}


def wallet_url() -> str:
    """Return the wallet base URL, read from the environment on each call.

    ``X402_WALLET_URL`` wins; ``METANET_URL`` is honoured for compatibility
    with older local patches; otherwise ``http://localhost:3321``.
    """
    url = (
        os.environ.get("X402_WALLET_URL")
        or os.environ.get("METANET_URL")
        or DEFAULT_WALLET_URL
    )
    return url.rstrip("/")

COMMON_HEADERS = {
    "Origin": "http://localhost",
    "Content-Type": "application/json",
}


class MetaNetClientError(Exception):
    """Raised when MetaNet Client returns an error or is unreachable.

    ``answered`` is True only when the wallet sent back an error (an HTTP
    error status or an error body).  That alone does not say nothing was
    done: its own list of actions, read deep, does (``payment._read_deep``).  When
    it is False the answer was lost (a timeout, a dropped connection, an
    unreadable body) and the wallet may have acted, unless ``unreachable``
    is True: the connection was never made, so the wallet never got the call.
    ``failed``: the answer does not say what the wallet did: an HTTP 5xx, its own
    failure, or an error that is no object.
    ``stands``: the answer may stand beside a transaction the wallet made
    (``_beside_a_transaction``), whatever its list shows; ``txids``: those it names.
    An error's, or a success's that gives createAction no transaction to use (one that
    gives a transaction's bytes and no txid stands too).
    ``refused``: THE ONE TEST, for an action and a payment, of an error that says no.
    ``status``: the HTTP status the wallet answered with, when it answered an error.
    ``too_large``: that status is 413: the wallet did not take a request of this size.
    """

    def __init__(self, message: str, answered: bool = False, unreachable: bool = False,
                 failed: bool = False, stands: bool = False, txids: tuple = (),
                 status: int | None = None):
        super().__init__(message)
        self.answered = answered
        self.unreachable = unreachable
        self.failed = failed
        self.stands = stands
        self.txids = txids
        self.status = status

    @property
    def refused(self) -> bool:
        return self.answered and not (self.stands or self.failed)

    @property
    def too_large(self) -> bool:
        return self.status == 413


from lib.channels import _quoted, fmt, own  # noqa: E402,F401

def _never_connected(exc: BaseException) -> bool:
    """The connection was never made (refused, or no answer to the connect)."""
    from urllib3.exceptions import ConnectTimeoutError
    seen = exc
    for _ in range(4):
        if isinstance(seen, (requests.ConnectTimeout, ConnectTimeoutError, ConnectionRefusedError)):
            return True
        inner = getattr(seen, "reason", None)
        if inner is None and getattr(seen, "args", None) and isinstance(seen.args[0], BaseException):
            inner = seen.args[0]
        if inner is None or inner is seen:
            return False
        seen = inner
    return False


REVIEW_ACTIONS = (5, "5", "WERR_REVIEW_ACTIONS", "ERR_REVIEW_ACTIONS")    # its code, or its name


def _beside_a_transaction(status: int, data) -> tuple[bool, tuple]:
    """Whether a wallet's answer that gave no transaction may stand beside one it made, and
    the txids it names: it names one, says how one was sent, or is the review-actions error
    or a timeout."""
    if not isinstance(data, dict):
        return status == 408, ()
    parts = [part for part in (data, data.get("error")) if isinstance(part, dict)]
    results = [part[key] for part in parts for key in ("sendWithResults", "reviewActionResults")
               if part.get(key)]
    named = [part.get("txid") for part in parts] + [
        each.get("txid") for result in results if isinstance(result, list)
        for each in result if isinstance(each, dict)]
    review = any(part.get(key) in REVIEW_ACTIONS for part in parts for key in ("code", "name"))
    txids = tuple(dict.fromkeys(txid for txid in named if isinstance(txid, str) and txid))
    return bool(status == 408 or results or any(named) or review), txids


def _call(method_name: str, params: dict, timeout: float = 30) -> dict:
    """Make a POST request to MetaNet Client.

    Args:
        method_name: API method (e.g. "getPublicKey", "createSignature").
            This becomes the URL path: POST {wallet_url()}/{method_name}
        params: JSON body params to send.
        timeout: Seconds to wait. Defaults to 30, but transaction-building
            calls (createAction, internalizeAction) use a longer timeout
            because the wallet may block on a user-approval dialog or be
            busy internalizing a prior transaction.

    Returns:
        Parsed JSON response dict.

    Raises:
        MetaNetClientError: if the request fails, times out, or the
            wallet returns an error response.
    """
    base = wallet_url()
    url = f"{base}/{method_name}"
    try:
        resp = requests.post(
            url,
            headers=COMMON_HEADERS,
            json=params,
            timeout=timeout,
        )
    except requests.ConnectionError as e:
        raise MetaNetClientError(
            fmt("Cannot connect to MetaNet Client at {} (or the connection dropped). Is the "
                "application running?", own(base)),
            unreachable=_never_connected(e),
        ) from e
    except requests.Timeout as e:
        raise MetaNetClientError(
            fmt("MetaNet Client request to /{} timed out. The wallet may be waiting for user "
                "approval.", own(method_name))
        ) from e
    except requests.RequestException as e:
        raise MetaNetClientError(
            fmt("HTTP error calling MetaNet Client /{}: {}", own(method_name), e)
        ) from e

    # Parse the response body
    try:
        data = resp.json()
    except (json.JSONDecodeError, ValueError) as e:
        raise MetaNetClientError(
            fmt("MetaNet Client /{} returned invalid JSON (HTTP {}): {}", own(method_name),
                resp.status_code, _quoted(resp.text)),
            stands=resp.status_code == 408, status=None if resp.ok else resp.status_code,
        ) from e

    # Check for error responses from the wallet
    if not resp.ok:
        stands, txids = _beside_a_transaction(resp.status_code, data)
        said = data if isinstance(data, dict) else {}
        error_msg = said.get("message") or said.get("error") or resp.text
        raise MetaNetClientError(
            fmt("MetaNet Client /{} returned HTTP {}: {}", own(method_name), resp.status_code,
                _quoted(error_msg)),
            answered=True, failed=resp.status_code >= 500 or not isinstance(data, dict),
            stands=stands, txids=txids, status=resp.status_code,
        )

    # Some wallet errors come back as 200 with an error field, or with isError
    if isinstance(data, dict) and (data.get("error") or data.get("isError") is True):
        stands, txids = _beside_a_transaction(resp.status_code, data)
        raise MetaNetClientError(
            fmt("MetaNet Client /{} error: {}", own(method_name),
                _quoted(data.get("error") or data.get("message") or resp.text)),
            answered=True, stands=stands, txids=txids,
        )

    return data


def get_identity_key() -> str:
    """Get the wallet's identity public key (66-char hex compressed).

    Calls POST /getPublicKey with {"identityKey": true}. The result is
    cached per process and per wallet URL.

    Returns:
        Hex public key string, e.g. "03abc..."
    """
    base = wallet_url()
    cached = _identity_cache.get(base)
    if cached:
        return cached
    result = _call("getPublicKey", {"identityKey": True})
    pubkey = result.get("publicKey")
    if not pubkey or not isinstance(pubkey, str):
        raise MetaNetClientError(
            fmt("Unexpected getPublicKey response (missing 'publicKey'): {}", result)
        )
    _identity_cache[base] = pubkey
    return pubkey


def reset_identity_cache() -> None:
    """Forget cached identity keys (used by tests)."""
    _identity_cache.clear()


def get_public_key(
    protocol_id: list,
    key_id: str,
    counterparty: str,
    for_self: bool = False,
) -> str:
    """Derive a public key via BRC-42 key derivation.

    Calls POST /getPublicKey with protocol, keyID, and counterparty params.

    Args:
        protocol_id: Protocol identifier, e.g. [2, "auth message signature"]
            or [2, "wallet payment"]. The first element is the security level
            (integer), the second is the protocol name (string).
        key_id: String key identifier, e.g. "{nonce1} {nonce2}" for auth
            or "{derivationPrefix} {derivationSuffix}" for payments.
        counterparty: Hex public key of the other party (66-char compressed).
        for_self: If True, derive for self instead of counterparty.

    Returns:
        Hex public key string (66-char compressed).
    """
    result = _call("getPublicKey", {
        "protocolID": protocol_id,
        "keyID": key_id,
        "counterparty": counterparty,
        "forSelf": for_self,
    })
    pubkey = result.get("publicKey")
    if not pubkey or not isinstance(pubkey, str):
        raise MetaNetClientError(
            fmt("Unexpected getPublicKey response (missing 'publicKey'): {}", result)
        )
    return pubkey


def create_signature(
    data: bytes,
    protocol_id: list,
    key_id: str,
    counterparty: str,
) -> bytes:
    """Sign data with a derived key via BRC-42 + ECDSA.

    Calls POST /createSignature. MetaNet Client expects the data as a JSON
    number array [0-255] and returns the signature as a JSON number array.

    Args:
        data: Raw bytes to sign (the serialized message payload).
        protocol_id: Protocol identifier, e.g. [2, "auth message signature"].
        key_id: String key identifier, e.g. "{nonce1} {nonce2}".
        counterparty: Hex public key of the other party (66-char compressed).

    Returns:
        Signature as raw bytes (DER-encoded ECDSA signature).
    """
    # Convert bytes to JSON number array for the wallet
    data_array = list(data)

    result = _call("createSignature", {
        "data": data_array,
        "protocolID": protocol_id,
        "keyID": key_id,
        "counterparty": counterparty,
    })

    sig_array = result.get("signature")
    if sig_array is None:
        raise MetaNetClientError(
            fmt("Unexpected createSignature response (missing 'signature'): {}", result)
        )
    if not isinstance(sig_array, list):
        raise MetaNetClientError(
            fmt("Unexpected createSignature response ('signature' is not an array): {}",
                own(str(type(sig_array))))
        )

    # Convert JSON number array back to bytes
    return bytes(sig_array)


def create_action(
    outputs: list[dict],
    description: str,
    accept_delayed_broadcast: bool = False,
    randomize_outputs: bool = True,
    labels: list[str] | None = None,
    timeout: float = 120,
) -> dict:
    """Create a transaction via MetaNet Client.

    Calls POST /createAction. The wallet builds, signs, and (optionally)
    broadcasts a transaction with the specified outputs.

    Args:
        outputs: List of output dicts, each with:
            - "lockingScript": hex-encoded locking script (e.g. P2PKH)
            - "satoshis": integer amount in satoshis
        description: Human-readable description of the transaction purpose.
        accept_delayed_broadcast: If False (default), broadcast immediately.
            If True, the wallet may delay broadcasting.
        randomize_outputs: If True (default), wallet may reorder outputs.
            Set to False for BRC-29 payments to ensure payment is at index 0.
        timeout: Seconds to wait for the wallet's answer (it may be showing
            its owner an approval sheet). ``paid_request`` passes the time
            left in the quote.

    Returns:
        Dict with at minimum:
            - "txid": transaction ID hex string
            - "tx": raw transaction as bytes (converted from JSON number array)
            - other fields the wallet may include (e.g. "sendWithResults")

    Note:
        The wallet returns "tx" as a JSON number array. This function converts
        it to bytes. For BRC-29 payments, the caller should base64-encode the
        tx bytes for the x-bsv-payment header.

    Raises:
        MetaNetClientError: as ``_call`` does, and when a success carries no usable
            transaction; that error keeps the txid the wallet named (``stands``).
    """
    params = {
        "description": description,
        "outputs": outputs,
        "options": {
            "acceptDelayedBroadcast": accept_delayed_broadcast,
            "randomizeOutputs": randomize_outputs,
        },
    }
    if labels:
        params["labels"] = labels
    result = _call("createAction", params, timeout=timeout)

    def unusable(message: own) -> MetaNetClientError:
        stands, txids = _beside_a_transaction(200, result)      # or it gives one, unnamed
        return MetaNetClientError(message, stands=stands or bool(result.get("tx")), txids=txids)

    if "txid" not in result:
        raise unusable(fmt("Unexpected createAction response (missing 'txid'): {}", result))

    # Convert tx from JSON number array to bytes. Some wallet builds
    # serialize the byte array as an object with numeric string keys
    # ({"0": 1, "1": 1, ...}) — accept both forms.
    tx = result.get("tx")
    if not tx:
        raise unusable(fmt("createAction returned no transaction data. Response: {}", result))
    if not isinstance(tx, (list, dict)):
        raise unusable(fmt("Unexpected createAction response ('tx' is not an array): {}",
                           own(str(type(tx)))))
    try:
        result["tx"] = bytes(tx if isinstance(tx, list) else [tx[str(i)] for i in range(len(tx))])
    except (KeyError, ValueError, TypeError) as exc:
        raise unusable(fmt("Unexpected createAction response ('tx' not convertible to bytes): {}",
                           exc)) from exc

    return result


LIST_PAGE = 50
SCAN_CAP = 5000
# Seconds between a read of the list that missed something and the next one.
SCAN_AGAIN_AFTER = 1


class _Missed(MetaNetClientError):
    """A page that was not whole, or did not agree with the first count."""


def scan_actions_paying(locking_script: str, window: int = 50,
                        since_total: int | None = None,
                        budget: float | None = None) -> tuple[list[dict], int, int]:
    """``scan_actions`` for the actions that pay ``locking_script``.  A BRC-29 payee script
    is unique to its derivation prefix and suffix, so a match is that payment."""
    want = locking_script.lower()
    return scan_actions(lambda action: any(
        str(o.get("lockingScript", "")).lower() == want
        for o in action.get("outputs") or [] if isinstance(o, dict)), window, since_total, budget)


def scan_actions(matches, window: int = 50, since_total: int | None = None,
                 budget: float | None = None) -> tuple[list[dict], int, int]:
    """Ask the wallet which of its newest actions ``matches`` is true of. Read-only.

    BRC-100 ``listActions`` with no label filter (a label filter asks the
    user's permission in MetaNet Client, once per label), with the outputs'
    locking scripts.  BRC-100 promises no order, so the newest ``depth``
    actions are read from BOTH ends of the list (oldest-first and
    newest-first wallets alike).  ``depth`` is ``window``; when
    ``since_total`` is the wallet's action count at an earlier lookup, it is
    every action since then plus ``window``, so a later lookup reaches back to
    the record's time however busy the wallet has been (capped at
    ``SCAN_CAP`` per end).

    It answers "no match" only when every page came back whole and agreed: the
    count a whole number, the same on every page as at first; each page as many
    entries as were asked for, each an object; and the one entry that two pages
    which meet share, the same action in both.  Else the read starts again from
    its first count, within the same ``budget``.

    ``budget`` (seconds) bounds the whole scan, every new start included: each
    call waits only for what is left of it, and a scan that runs out raises
    MetaNetClientError, as a wallet that cannot be asked does.  With no budget
    there is one read, and one that missed something raises.

    Returns ``(matching actions, the wallet's action count, depth read)``.
    """
    give_up = None if budget is None else time.monotonic() + budget

    def ask(params: dict) -> dict:
        if give_up is None:
            return _call("listActions", params)
        left = give_up - time.monotonic()
        if left <= 0:
            raise MetaNetClientError(
                fmt("the wallet's listing did not finish within {} seconds",
                    own(format(budget, 'g'))))
        return _call("listActions", params, timeout=min(30, left))

    while True:
        try:
            return _scan_once(ask, matches, window, since_total)
        except _Missed:
            if give_up is None:
                raise
            time.sleep(max(0, min(SCAN_AGAIN_AFTER, give_up - time.monotonic())))


def _count(answer) -> int:
    """The wallet's action count, as a listActions answer gives it."""
    total = answer.get("totalActions") if isinstance(answer, dict) else None
    if type(total) is not int or total < 0:
        raise _Missed(fmt("Unexpected listActions response (no count in 'totalActions'): {}",
                          answer), answered=True)
    return total


def _named(action: dict):
    """What says that two pages hold the same action: its txid, else its reference, else all
    of it.  An empty or all-zero txid, as an action not signed yet may carry, is no name."""
    txid = action.get("txid")
    return txid if txid and str(txid).strip("0") else action.get("reference") or action


def _changed(total: int) -> _Missed:
    return _Missed(fmt("The wallet's list changed while it was read, or a page of it was not "
                       "whole ({} actions at first)", total), answered=True)


def _scan_once(ask, matches, window: int, since_total: int | None) -> tuple[list[dict], int, int]:
    """One read of ``scan_actions``, from its count to its last page."""
    total = _count(ask({"labels": [], "limit": 1}))
    depth = window
    if isinstance(since_total, int):
        depth = max(window, total - since_total + window)
    depth = min(depth, SCAN_CAP, total)
    # (start, end) pages: the tail read downward from the end, then the head read
    # upward from the start, as far as the tail.  Two that meet share one entry.
    pages = []
    low, end = total - depth, total
    while end > low:
        start = max(low, end - LIST_PAGE)
        pages.append((start, end))
        end = start + 1 if start > low else low
    begin, top = 0, depth if low > depth else low + 1 if low else 0
    while begin < top:
        end = min(begin + LIST_PAGE, top)
        pages.append((begin, end))
        begin = end - 1 if end < top else top
    edges = {}      # each page's first and last place in the list, and the action there
    for start, stop in pages:
        result = ask({
            "labels": [],
            "offset": start,
            "limit": stop - start,
            "includeOutputs": True,
            "includeOutputLockingScripts": True,
        })
        actions = result.get("actions") if isinstance(result, dict) else None
        actions = actions if isinstance(actions, list) else []
        entries = [a for a in actions if isinstance(a, dict)]
        found = [a for a in entries if matches(a)]
        if found:
            return found, total, depth
        if _count(result) != total or not len(entries) == len(actions) == stop - start:
            raise _changed(total)
        for place, entry in ((start, entries[0]), (stop - 1, entries[-1])):
            if edges.setdefault(place, _named(entry)) != _named(entry):
                raise _changed(total)
    return [], total, depth


def find_actions_paying(locking_script: str, window: int = 50) -> list[dict]:
    """The matching actions among the wallet's newest ``window`` (both ends)."""
    return scan_actions_paying(locking_script, window)[0]


def internalize_action(
    tx_bytes: bytes,
    outputs: list,
    description: str = "Incoming payment",
) -> dict:
    """Internalize an incoming transaction into the wallet.

    This is the receiving side of a BRC-29 payment. The wallet records
    the specified outputs as owned, allowing the user to spend them later.

    Used for refunds: when a server returns a payment after failing to
    deliver a service.

    Args:
        tx_bytes: Raw transaction bytes (BEEF format).
        outputs: List of output specs, each with:
            - "outputIndex": int (which output in the tx belongs to us)
            - "protocol": "wallet payment"
            - "paymentRemittance": {
                "derivationPrefix": str,
                "derivationSuffix": str,
                "senderIdentityKey": str (66-char hex, the PAYER's key)
              }
        description: Human-readable description (min 5 chars).

    Returns:
        Dict with "accepted": bool and possibly other fields.

    Raises:
        MetaNetClientError: if the wallet rejects the internalization.
    """
    result = _call("internalizeAction", {
        "tx": list(tx_bytes),       # JSON number array, same as createAction
        "outputs": outputs,
        "description": description,
    }, timeout=120)
    return result
