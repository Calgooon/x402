"""What happened to this payment: the door's one question, asked after a paid call.

When a paid call ends with no signed final answer (no answer, a client timeout,
a 5xx, a 409, ``ERR_QUOTE_EXPIRED`` to a payment presented again), the helper
asks the door that was paid ``GET /payments/{txid}``, with the wallet identity
that paid, and acts on its answer (README, "What happened to my payment").  It
asks ONLY when the door's manifest names ``capabilities.paymentStatus``; with no
such field ``settle`` returns None before anything else and the helper does
what 1.1.8 does.

THE RULES.  ``STATUS_ANSWERS`` is the table, row for row (README carries it;
tests/test_payment_status.py compares them).  ``BOUNDS`` is the one place every
"ask again" is bounded, by count and by total time; when they run out the
record stays open and the stop names the command that asks again later.  A
record is closed only on a final word: ``served``, ``refunded``,
``not_credited``, or ``job`` (the job's acceptance: what the lost answer was; the
helper does not read the job, and does not judge a job's state from a poll's
words).  Every refund receipt the door gives is imported once.  ``door_link`` is
the one check of a link a door names.  Nothing here calls createAction: the
only payment it presents is the record's own (``payment._present_again``), and
``not_known`` leads to no payment of any kind.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import time
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

import requests

from lib import payment
from lib.auth_request import authenticated_request
from lib.channels import fmt, own, say
from lib.payment import DOOR, HELPER, NEXT, PaymentError, words

# The manifest field, and the one route form this helper asks.
CAPABILITY = "paymentStatus"
ROUTE_FORM = "/payments/{txid}"
MANIFEST_PATH = "/.well-known/x402-info"
MANIFEST_TIMEOUT = 10
# How long one question (or one poll, or one owed redemption) waits for its answer.
ASK_TIMEOUT = 30


class Bounds(NamedTuple):
    """Every "ask again" in this module, bounded here and nowhere else."""
    questions: int          # questions in one run: the route, and a delivered job's one read
    seconds: float          # from the first question to the last, in one run
    longest_wait: float     # a door's Retry-After longer than this is waited as this
    not_known_wait: float   # the one wait before asking again after `not_known`
    default_wait: float     # the wait when the door names none, or did not answer


BOUNDS = Bounds(questions=20, seconds=600, longest_wait=60, not_known_wait=60, default_wait=5)

# What the helper does with each answer of the route.  README carries this table.
STATUS_ANSWERS = (
    ("`served` with `answer`",
     "Returns the kept answer as the paid answer (the same output a paid call prints); imports a `refund` beside it; redeems a `refund_owed` at its `owed_url`",
     "closed as `delivered` (or `refunded`, with a refund)"),
    ("`served`, `answer_kept: false`",
     "Says the door served this payment and keeps no copy of the answer, with its `detail`. For a job the door delivered (a `poll_url`), reads that link once: a signed 2xx is the paid answer; anything else is this row, with the link. Imports a `refund` beside it. Pays again only on `--pay-again`",
     "closed as `served-not-kept` (`delivered` on the link's answer)"),
    ("`job`",
     "Returns what the lost answer was, the job's acceptance (`state`, `job_id`, `poll_url`), as the paid answer, and says the one command that reads the job: `auth GET` on its `poll_url`. Never reads the poll link itself. Imports a `refund` beside it; redeems a `refund_owed` at its `owed_url`",
     "closed as a paid job acceptance closes (`delivered`); if the wallet does not take a refund in, kept open with an `import-refund` command"),
    ("`unconfirmed`",
     "Presents the SAME payment again while the quote is open, then asks again",
     "closed if that send is answered; kept open otherwise"),
    ("`refunded`",
     "Imports `refund` (the receipt); with `receipt_kept: false`, says the door refunded this payment and no longer keeps the receipt",
     "closed as `refunded`; if the wallet does not take the refund in, kept open with an `import-refund` command"),
    ("`owed` (503), `refund_pending: true`, or `unavailable` (503)",
     "Asks again after `Retry-After`",
     "kept"),
    ("`not_credited`",
     "Says the door did not credit this payment and took nothing; `pay` makes a new payment",
     "closed as `not-credited`"),
    ("404 whose signed body says `state: \"not_known\"`",
     "Asks once more after 60 seconds; a second `not_known` is the operator's case, as 1.1.8 says it. Never leads to a new payment",
     "kept"),
    ("Any other signed 404 (no `state`)",
     "The route is absent on that build: reads the manifest again and does what 1.1.8 does",
     "as 1.1.8"),
    ("No signed answer (none, unsigned, or signed by a key other than the door's that was paid)",
     "Says nothing of it and asks again after 5 s",
     "kept"),
    ("A state this helper does not know, a field in a form it does not read, a link to another host",
     "Stops at once and quotes the door; never pays, never closes",
     "kept"),
    ("The bounds run out (20 questions or 600 seconds in one run; a `Retry-After` longer than 60 s waits 60 s)",
     "Stops with the last answer and the `retry-payment` command that asks again later",
     "kept"),
)

_HEX64 = re.compile(r"[0-9a-f]{64}")
_KEY = re.compile(r"0[23][0-9a-fA-F]{64}")


# --- the one check of a link a door names ---------------------------------------------------

def door_link(record: dict, link) -> str | None:
    """``link`` as a URL on the door that was paid, or None.

    The one check of every link a door names (the route from its manifest, a
    job's ``poll_url``, an ``owed_url``): a path on the same scheme, host and
    port as the record's door, or a full URL naming exactly that door.  No
    other host, no scheme-relative or backslash form, no dot segment, no
    control or space character."""
    server = _server(record)
    if server is None or not isinstance(link, str) or not link or len(link) > 2048:
        return None
    if any(ord(c) < 0x21 or c in "\\\x7f" for c in link):
        return None
    paid = urlsplit(server)
    named = urlsplit(link)
    if named.scheme or named.netloc:
        if (named.scheme.lower(), named.netloc.lower()) != (paid.scheme.lower(),
                                                            paid.netloc.lower()):
            return None
    elif link.startswith("//"):
        return None
    if not named.path.startswith("/") or named.path.startswith("//") or named.fragment:
        return None
    if any(part in (".", "..") for part in named.path.split("/")):
        return None
    return f"{server}{named.path}" + (f"?{named.query}" if named.query else "")


def _server(record: dict) -> str | None:
    """The paid door's scheme://host[:port]."""
    base = record.get("server") or record.get("url")
    if not isinstance(base, str):
        return None
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


# --- the manifest ----------------------------------------------------------------------------

def status_route(record: dict) -> str | None:
    """The route's URL for this record when the door's manifest names
    ``capabilities.paymentStatus`` (read fresh each time: a refresh is a new read)."""
    server = _server(record)
    if server is None:
        return None
    try:
        answer = requests.get(server + MANIFEST_PATH, timeout=MANIFEST_TIMEOUT,
                              allow_redirects=False)
        if answer.status_code != 200:
            return None
        info = answer.json()
    except Exception:
        return None
    capabilities = info.get("capabilities") if isinstance(info, dict) else None
    route = capabilities.get(CAPABILITY) if isinstance(capabilities, dict) else None
    if route != ROUTE_FORM:
        return None
    return door_link(record, ROUTE_FORM.replace("{txid}", record["txid"].lower()))


# --- the budget --------------------------------------------------------------------------

class _Budget:
    """BOUNDS, spent: ``take`` before each question, ``wait`` between them."""

    def __init__(self):
        self.asked = 0
        self.started = time.time()

    def take(self) -> bool:
        if self.asked >= BOUNDS.questions or time.time() - self.started >= BOUNDS.seconds:
            return False
        self.asked += 1
        return True

    def wait(self, seconds: float) -> bool:
        seconds = min(max(0.0, seconds), BOUNDS.longest_wait)
        if time.time() + seconds - self.started >= BOUNDS.seconds:
            return False
        time.sleep(seconds)
        return True


class _Said(NamedTuple):
    """One signed answer of the door: its status, its JSON body (a dict), its
    Retry-After in seconds (None when not named), and the response."""
    status: int
    body: dict
    retry_after: float | None
    response: object


def _get(record: dict, url: str) -> _Said | None:
    """A GET to the door, with the wallet identity that paid; None unless the answer
    is signed by the door that was paid and its body is a JSON object."""
    try:
        response = authenticated_request("GET", url, timeout=ASK_TIMEOUT, _paid=True)
    except Exception:
        return None
    if getattr(response, "signature_verdict", None) != "signed" or not response.content:
        return None
    if response.headers.get("x-bsv-auth-identity-key") != record.get("server_identity_key"):
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    named = (response.headers.get("Retry-After") or "").strip()
    return _Said(response.status_code, body,
                 payment._retry_after(response) if named else None, response)


# --- the receipt ---------------------------------------------------------------------------

def receipt(value):
    """``value`` as a refund receipt (lib.refund.RefundInfo), or None.  The one
    shape ``refund`` has: the receipt of a paid refund, every field present."""
    from lib.refund import RefundInfo
    if not isinstance(value, dict):
        return None
    texts = ("transaction", "derivationPrefix", "derivationSuffix", "senderIdentityKey", "txid")
    if not all(isinstance(value.get(key), str) and value[key] for key in texts):
        return None
    sats = value.get("satoshis")
    if isinstance(sats, bool) or not isinstance(sats, int) or sats <= 0:
        return None
    if not _HEX64.fullmatch(value["txid"]) or not _KEY.fullmatch(value["senderIdentityKey"]):
        return None
    try:
        base64.b64decode(value["transaction"], validate=True)
    except (binascii.Error, ValueError):
        return None
    return RefundInfo(value["transaction"], value["derivationPrefix"], value["derivationSuffix"],
                      value["senderIdentityKey"], sats, value["txid"])


def _take_refund(record: dict, path: Path, said: _Said, refund) -> dict:
    """Import a route's receipt.  Refused or failed: the route's answer is saved in
    the record (``import-refund`` reads it there) and the record stays open."""
    from lib.refund import process_refund
    try:
        result = process_refund(refund)
        if result.get("accepted", False):
            return {"processed": True, "accepted": True, "satoshis": refund.satoshis,
                    "txid": refund.txid}
        failure = words(payment.WALLET, "refund_refused", time.time(), cap=False)
    except Exception as exc:
        failure = words(HELPER, "refund_failed", own(type(exc).__name__), cap=False)
    record["response"] = {"status": said.status, "headers": dict(said.response.headers),
                          "body": base64.b64encode(said.response.content).decode("ascii")}
    unsaved = payment._save_or_name(record, path)
    command = payment._recovery_command(path, "import-refund")
    return {"processed": False, "accepted": False, "error": str(fmt("{}{}", failure, unsaved)),
            "path": str(path), "command": str(command)}


def _redeem_owed(record: dict, path: Path, owed) -> dict | None:
    """``refund_owed`` beside ``served`` or ``job``: GET its ``owed_url`` on the door
    that was paid, as ``auth`` redeems an owed link, importing what it serves."""
    from lib.refund import import_served_refund
    if not isinstance(owed, dict):
        return None
    link = door_link(record, owed.get("owed_url"))
    if link is None:
        return None
    try:
        response = authenticated_request("GET", link, timeout=ASK_TIMEOUT, _paid=True)
    except Exception:
        return None
    return import_served_refund(response)


# --- the answer ----------------------------------------------------------------------------

def _h(record: dict):
    return payment._history(record)


def _note(record: dict, said: _Said | None, why: str = "") -> None:
    """What the door last said, kept in the record (and kept when it closes)."""
    record["door_status"] = {
        "state": str(said.body.get("state"))[:40] if said is not None else None,
        "status": said.status if said is not None else None,
        "at": time.time(), "asked": record.get("door_status", {}).get("asked", 0) + 1,
        **({"why": why} if why else {}),
    }


def _door_words(said: _Said | None) -> str:
    if said is None:
        return "no signed answer"
    parts = [f"HTTP {said.status}"]
    for key in ("state", "detail", "error", "description"):
        if isinstance(said.body.get(key), (str, int)):
            parts.append(f"{key} {said.body[key]}")
    return " ".join(parts)


def _open_stop(record: dict, path: Path, said: _Said | None, budget: _Budget,
               form: str = "status_said") -> PaymentError:
    """The bounds ran out, or the door answered in a form this helper does not read:
    the record stays open, and the stop names the command that asks again later."""
    _note(record, said, form)
    unsaved = payment._save_or_name(record, path)
    h = _h(record)
    return PaymentError(fmt("Payment {}: {}. {}. {}. Saved payment: {}.{}",
                            payment._txid(record["txid"]),
                            words(DOOR, form, (_door_words(said), time.time()), h=h),
                            words(HELPER, "asked_door", max(1, budget.asked), h=h),
                            words(NEXT, "ask_later",
                                  payment._recovery_command(path, "retry-payment"), h=h),
                            own(path), unsaved))


def _close(record: dict, path: Path, state: str, said: _Said, status=None) -> Path:
    _note(record, said)
    return payment._close_record(record, path, state, status) or path


def _answered(record: dict, path: Path, status: int, body, headers=None):
    """A response that carries a kept or polled answer as the paid answer."""
    response = requests.Response()
    response.status_code = status
    response.reason = "OK" if status < 400 else "ERR"
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    response.headers.update(headers or {"content-type": "application/json"})
    response.url = record.get("url")
    response.signature_verdict = "signed"
    return response


def settle(record: dict, path: Path):
    """Ask the door what happened to this payment, and act on it (STATUS_ANSWERS).

    Returns a response carrying the paid answer; raises PaymentError for a stop
    (the record closed on a final word, or kept open with the command to ask
    again); returns None when nothing here applies and 1.1.8's stop follows: the
    payment was never presented, the door names no ``paymentStatus``, the route
    is absent, the wallet is another identity, or it is the operator's case."""
    if not (payment.valid_txid(record.get("txid")) and "payment" in record
            and record.get("sends", 0) >= 1 and "response" not in record
            and not record.get("UNDELIVERED")):
        return None
    route = status_route(record)
    if route is None:
        return None
    from lib.metanet import get_identity_key
    try:
        if record.get("identity_key") != get_identity_key():
            return None
    except Exception:
        return None
    txid = record["txid"].lower()
    budget = _Budget()
    said = None
    not_known_once = False
    while True:
        if not budget.take():
            raise _open_stop(record, path, said, budget)
        said = _get(record, route)
        if said is None:
            # No signed answer from the door that was paid (an unsigned 404 among them).
            if not budget.wait(BOUNDS.default_wait):
                raise _open_stop(record, path, said, budget)
            continue
        state = said.body.get("state")
        if said.body.get("txid") not in (None, txid):
            raise _open_stop(record, path, said, budget, "status_unread")
        if said.status == 404:
            if state is None:
                status_route(record)            # the manifest again: the route is absent
                return None
            if state != "not_known":
                raise _open_stop(record, path, said, budget, "status_unread")
            if not_known_once:
                return _operator(record, path, said, "not_known", ("", time.time()))
            not_known_once = True
            if not budget.wait(BOUNDS.not_known_wait):
                raise _open_stop(record, path, said, budget)
            continue
        if said.status == 503 or state in ("owed", "unavailable"):
            if state not in (None, "owed", "unavailable") or said.status != 503:
                raise _open_stop(record, path, said, budget, "status_unread")
            if not budget.wait(BOUNDS.default_wait if said.retry_after is None
                               else said.retry_after):
                raise _open_stop(record, path, said, budget)
            continue
        if said.status != 200:
            raise _open_stop(record, path, said, budget, "status_unread")
        if state == "served":
            return _served(record, path, said, budget)
        if state == "job":
            return _job(record, path, said, budget)
        if state == "unconfirmed":
            if said.body.get("present_again") is True and payment._window_open(record):
                presented = payment._present_again(record, path)
                if presented is not None:
                    return presented
            if not budget.wait(BOUNDS.default_wait if said.retry_after is None
                               else said.retry_after):
                raise _open_stop(record, path, said, budget)
            continue
        if state == "refunded":
            return _refunded(record, path, said, budget)
        if state == "not_credited":
            closed = _close(record, path, "not-credited", said)
            h = _h(record)
            raise PaymentError(fmt("Payment {}: {}. {}. Record: {}.", payment._txid(record["txid"]),
                                   words(DOOR, "not_credited",
                                         (said.body.get("detail") or "", time.time()), h=h),
                                   words(NEXT, "ignore", h=h), own(closed)))
        raise _open_stop(record, path, said, budget, "status_unread")


def _operator(record: dict, path: Path, said: _Said, form: str, x) -> None:
    """The operator's case, as 1.1.8 says it: one line of what the door answered,
    then 1.1.8's stop (returns None)."""
    _note(record, said, form)
    payment._save_or_name(record, path)
    say("{}.", words(DOOR, form, x, h=_h(record)))
    return None


def _refund_fields(record: dict, path: Path, said: _Said, budget: _Budget, answered=None):
    """``refund`` and ``refund_owed`` beside ``served`` or ``job``: (refund result or
    None, a stop to raise or None).  A ``refund`` that is not a receipt is never
    imported.  One the paid answer's own body carries too (the same refund txid) is
    left to that body, which imports it as any paid answer's refund: once."""
    result = None
    if "refund" in said.body:
        refund = receipt(said.body["refund"])
        if refund is None:
            return None, _open_stop(record, path, said, budget, "status_unread")
        if _refund_txid(answered) != refund.txid:
            result = _take_refund(record, path, said, refund)
    if "refund_owed" in said.body:
        owed = said.body["refund_owed"]
        redeemed = _redeem_owed(record, path, owed)
        if redeemed is None and door_link(record, (owed or {}).get("owed_url")
                                          if isinstance(owed, dict) else None) is None:
            return result, _open_stop(record, path, said, budget, "status_unread")
        if redeemed is None:
            say("{}.", words(DOOR, "owed_open", (
                door_link(record, owed["owed_url"]), time.time()), h=_h(record)))
        result = result or redeemed
    return result, None


def _refund_txid(response) -> str | None:
    """The txid of the refund a paid answer's own body carries, if any."""
    from lib.refund import parse_refund
    body = _json(response) if response is not None else None
    refund = parse_refund(body) if isinstance(body, dict) else None
    return refund.txid if refund is not None else None


def _served(record: dict, path: Path, said: _Said, budget: _Budget):
    answer = said.body.get("answer")
    kept = isinstance(answer, dict) and answer.get("status") == 200 and "body" in answer
    if not kept and said.body.get("answer_kept") is not False:
        raise _open_stop(record, path, said, budget, "status_unread")
    link = None
    if kept:
        response = _answered(record, path, answer["status"], answer["body"])
    elif "poll_url" in said.body:
        # A job the door delivered: its poll link holds the answer while the job lives.
        link = door_link(record, said.body["poll_url"])
        if link is None:
            raise _open_stop(record, path, said, budget, "status_unread")
        response = _read_once(record, path, budget, link)
    else:
        response = None
    refund, stop = _refund_fields(record, path, said, budget, response)
    if stop is not None:
        raise stop
    if _waiting(refund):
        # The refund waits in the record to be imported: the record stays open.
        if response is None:
            raise PaymentError(fmt("Payment {}: {}. {}. Saved: {}.", payment._txid(record["txid"]),
                                   words(DOOR, "served_unkept", (said.body.get("detail") or "",
                                                                 time.time()), h=_h(record)),
                                   words(NEXT, "import_saved_cmd", own(refund["command"])),
                                   own(path)))
        return _finish(record, path, said, response, refund)
    if response is None:
        closed = _close(record, path, "served-not-kept", said)
        h = _h(record)
        then = words(NEXT, "buy_again", h=h)
        if link:                                # the link did not answer: it is named
            then = fmt("{}. {}", words(NEXT, "read_job", _read_command(link), h=h), then)
        raise PaymentError(fmt("Payment {}: {}. {}. Record: {}.", payment._txid(record["txid"]),
                               words(DOOR, "served_unkept", (said.body.get("detail") or "",
                                                             time.time()), h=h),
                               then, own(closed)))
    return _finish(record, path, said, response, refund)


def _waiting(refund) -> bool:
    """A refund the wallet did not take in, saved in the record with its command."""
    return refund is not None and not refund.get("accepted") and bool(refund.get("command"))


def _finish(record: dict, path: Path, said: _Said, response, refund):
    """The paid answer in hand: settled as 1.1.8 settles a signed 200 (a refund in it
    imported, the record closed), unless a refund waits in the record to be imported,
    which keeps it open."""
    _note(record, said)
    if refund is not None:
        response.refund_result = refund
    if _waiting(refund):
        payment._save_or_name(record, path)
        payment._state(response, record, path, refund["error"])
        return response
    settled = payment._answer(record, path, response, 200, _json(response), None, None, False,
                              ask=False)
    if refund is not None and getattr(settled, "refund_result", None) is None:
        settled.refund_result = refund
    return settled


def _json(response):
    try:
        return response.json()
    except ValueError:
        return None


def _read_command(link: str) -> str:
    """The one command that reads a job: ``auth GET`` on its poll link (``auth``
    imports a refund the poll carries)."""
    return payment._helper_command("auth", "GET", link)


def _read_once(record: dict, path: Path, budget: _Budget, link: str):
    """A delivered job's answer from its poll link, read ONCE: a signed 2xx is the
    answer; anything else, or no question left, is None."""
    if not budget.take():
        return None
    polled = _get(record, link)
    if polled is None or not 200 <= polled.status < 300:
        return None
    return _answered(record, path, polled.status, polled.response.content,
                     {"content-type": "application/json"})


def _job(record: dict, path: Path, said: _Said, budget: _Budget):
    """``job``: the lost answer was the job's acceptance.  It is given back as the
    paid answer and closes the record as a paid job acceptance closes it; the one
    command that reads the job is said.  This helper never reads the job here: a
    poll's words are the door's upstream's, and no list of them is guessed."""
    link = None
    if "poll_url" in said.body:
        link = door_link(record, said.body["poll_url"])
        if link is None:
            raise _open_stop(record, path, said, budget, "status_unread")
    job_id = said.body.get("job_id")
    if job_id is not None and not (isinstance(job_id, str) and job_id):
        raise _open_stop(record, path, said, budget, "status_unread")
    refund, stop = _refund_fields(record, path, said, budget)
    if stop is not None:
        raise stop
    accepted = {"state": "job", **({"job_id": job_id} if job_id else {}),
                **({"poll_url": link} if link else {})}
    if link:
        say("{}.", words(NEXT, "read_job", _read_command(link), h=_h(record)))
    return _finish(record, path, said, _answered(record, path, 200, accepted), refund)


def _refunded(record: dict, path: Path, said: _Said, budget: _Budget):
    """``refunded``: import the receipt; ``receipt_kept: false`` closes with no import."""
    if "refund" in said.body:
        refund = receipt(said.body["refund"])
        if refund is None:
            raise _open_stop(record, path, said, budget, "status_unread")
        result = _take_refund(record, path, said, refund)
        if not result.get("accepted"):
            raise PaymentError(fmt("Payment {}: {}. Saved: {}.", payment._txid(record["txid"]),
                                   words(NEXT, "import_saved_cmd", own(result["command"])),
                                   own(path)))
        record["state"] = "refunded"
        closed = _close(record, path, "refunded", said, said.status)
        raise PaymentError(fmt("Payment {}: {} Record: {}.", payment._txid(record["txid"]),
                               payment._money(record), own(closed)))
    if said.body.get("receipt_kept") is not False:
        raise _open_stop(record, path, said, budget, "status_unread")
    closed = _close(record, path, "refunded", said, said.status)
    h = _h(record)
    raise PaymentError(fmt("Payment {}: {}. {}. Record: {}.", payment._txid(record["txid"]),
                           words(DOOR, "refunded_unkept", ("", time.time()), h=h),
                           words(NEXT, "ignore", h=h), own(closed)))
