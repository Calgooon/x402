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
only payment it presents is the record's own (``payment._present_again``), on
``unconfirmed`` and, once in a run, on ``not_known``; neither leads to a new one.
"""
from __future__ import annotations

import base64
import binascii
import json
import math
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
    shortest_wait: float    # and one shorter (zero, negative) as this
    not_known_wait: float   # the wait before each question after `not_known`
    default_wait: float     # the wait when the door names none, or did not answer


BOUNDS = Bounds(questions=20, seconds=600, longest_wait=60, shortest_wait=1, not_known_wait=60,
                default_wait=5)

# What the helper does with each answer of the route.  README carries this table.
STATUS_ANSWERS = (
    ("`served` with `answer`",
     "Returns the kept answer as the paid answer, with the status the door kept (any below "
     "400; the same output a paid call prints); imports a `refund` beside it; redeems a "
     "`refund_owed` at its `owed_url` (paid there, now or before, the link is not kept), and "
     "one not paid when asked is kept in the record "
     "(`door_routes`) and in the `refund` result (`processed: false`, `owed_url`)",
     "closed as `delivered`, with or without a refund (the message says how many of the "
     "satoshis paid came back), once the answer is written on stdout"),
    ("`served`, `answer_kept: false`",
     "Says the door served this payment and keeps no copy of the answer, with its `detail`. "
     "For a job the door delivered (a `poll_url`), reads that link once: a signed 200 is the "
     "paid answer; anything else is this row, with the link. Imports a `refund` beside it (what "
     "came back of a payment charged on usage) and says how many satoshis. "
     "Pays again only on `--pay-again`: a plain `pay` for the same request stops, saying so, "
     "and asks for no quote; that stop lasts as long as the closed record is kept (30 days, "
     "then pruned)",
     "closed as `served-not-kept` (`delivered` on the link's answer); if the wallet does not "
     "take a refund beside it in, kept open as `served-not-kept` with an `import-refund` "
     "command, and a plain `pay` stops on it the same way, with no time limit, until that "
     "refund is imported or `--pay-again` buys the request again"),
    ("`job`",
     "Returns what the lost answer was, the job's acceptance (`state`, `job_id`, `poll_url`),"
     " as the paid answer, and says the one command that reads the job: `auth GET` on its "
     "`poll_url`. Needs a non-empty `job_id`. Never reads the poll link itself. Imports a "
     "`refund` beside it; redeems a `refund_owed` at its `owed_url` as `served` does",
     "closed as a paid job acceptance closes (`delivered`); if the wallet does not take a "
     "refund in, kept open with an `import-refund` command"),
    ("`unconfirmed`",
     "Presents the SAME payment again while the quote is open and after any wait the door asked "
     "for (below), then asks again. After the quote, with an `owed_url`: asks that link once "
     "(not the route again); a refund paid "
     "there is imported",
     "closed if that send is answered, or as `refunded` when the owed link's refund is "
     "imported; kept open otherwise, the stop naming the link"),
    ("`refunded`",
     "Imports `refund` (the receipt; one this wallet identity already took in is not asked "
     "again); with `refund_share: \"not_known\"` beside it, says how many satoshis came back, "
     "that the door could not say it was the whole payment, and which it is by what the record "
     "says was paid; with `receipt_kept: false`, says the door refunded this payment and no longer "
     "keeps the receipt",
     "closed as `refunded`; if the wallet does not take the refund in, kept open with an "
     "`import-refund` command"),
    ("`owed` (503), `refund_pending: true`, or `unavailable` (503)",
     "Asks again after `Retry-After` (at least 1 s), saying before each wait how many times "
     "it has asked and when it asks again",
     "kept"),
    ("`not_credited`",
     "Says the door did not credit this payment and took nothing; `pay` makes a new payment",
     "closed as `not-credited`"),
    ("404 whose signed body says `state: \"not_known\"`",
     "Presents the SAME payment again first, once in a run, while the quote is open and after any "
     "wait the door asked for (below); then asks again each minute within the bounds. If the "
     "door still does not know it, the stop names "
     "the operator and the `retry-payment` command that asks again later. Never leads to a new "
     "payment",
     "kept"),
    ("Any other signed 404 (no `state`)",
     "The route is absent on that build: reads the manifest again and does what 1.1.8 does",
     "as 1.1.8"),
    ("No signed answer (none, unsigned, or signed by a key other than the door's that was "
     "paid)",
     "Says nothing of it and asks again after 5 s",
     "kept"),
    ("A state this helper does not know, a field in a form it does not read, an answer that "
     "does not name this txid, a link to another host or not printable ASCII",
     "Stops at once and quotes the door; never pays, never closes",
     "kept"),
    ("The bounds run out (20 questions or 600 seconds in one run; a `Retry-After` longer than"
     " 60 s waits 60 s)",
     "Stops with the last answer, the `retry-payment` command that asks again later, and any "
     "route or refund link the door named",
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
    other host, no scheme-relative or backslash form, no dot segment; printable
    ASCII only (no space, control, format or bidirectional character), so the
    link printed in a command is the link asked."""
    server = _server(record)
    if server is None or not isinstance(link, str) or not link or len(link) > 2048:
        return None
    if any(not 0x21 <= ord(c) <= 0x7e or c == "\\" for c in link):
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
    return _named_route(record, _manifest(record))


def _manifest(record: dict):
    """What the paid door's manifest says now; None when it could not be read."""
    server = _server(record)
    if server is None:
        return None
    try:
        answer = requests.get(server + MANIFEST_PATH, timeout=MANIFEST_TIMEOUT,
                              allow_redirects=False)
        if answer.status_code != 200:
            return None
        return answer.json()
    except Exception:
        return None


def _named_route(record: dict, info) -> str | None:
    capabilities = info.get("capabilities") if isinstance(info, dict) else None
    route = capabilities.get(CAPABILITY) if isinstance(capabilities, dict) else None
    if route != ROUTE_FORM:
        return None
    return door_link(record, ROUTE_FORM.replace("{txid}", record["txid"].lower()))


# --- the budget --------------------------------------------------------------------------

class _Budget:
    """BOUNDS, spent: ``take`` before each question, ``wait`` between them (each
    wait said first on the message channel)."""

    def __init__(self, record: dict):
        self.record = record
        self.asked = 0
        self.started = time.time()

    def take(self) -> bool:
        if self.asked >= BOUNDS.questions or time.time() - self.started >= BOUNDS.seconds:
            return False
        self.asked += 1
        return True

    def wait(self, seconds: float) -> bool:
        seconds = min(max(BOUNDS.shortest_wait, seconds), BOUNDS.longest_wait)
        return self._sleep(seconds, "status_wait", (self.asked, BOUNDS.questions, round(seconds)))

    def wait_to_present(self, seconds: float) -> bool:
        """The time a door asked for before the payment is presented again
        (``payment._keep_wait``): within the quote too, else False and nothing waited."""
        seconds = min(seconds, BOUNDS.longest_wait)
        return (time.time() + seconds < self.record["expires_at"]
                and self._sleep(seconds, "asked_wait", math.ceil(seconds)))

    def _sleep(self, seconds: float, form: str, x) -> bool:
        if time.time() + seconds - self.started >= BOUNDS.seconds:
            return False
        say("{}.", words(HELPER, form, x, h=_h(self.record)))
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


def _take_refund(record: dict, path: Path, said: _Said, refund, answered=None,
                 how: str | None = None) -> dict | None:
    """Import a route's receipt.  Refused or failed: the route's answer is saved in
    the record (``import-refund`` reads it there) and the record stays open.  None:
    this wallet identity took that refund in before, and the wallet was not asked.
    ``answered``: the served answer handed over beside it, and ``how`` it was got: saved
    with the refund until it is given."""
    from lib.refund import process_refund
    try:
        result = process_refund(refund)
        if result.get("taken_before"):
            return None
        if result.get("accepted", False):
            return {"processed": True, "accepted": True, "satoshis": refund.satoshis,
                    "txid": refund.txid}
        failure = words(payment.WALLET, "refund_refused", time.time(), cap=False)
    except Exception as exc:
        failure = words(HELPER, "refund_failed", own(type(exc).__name__), cap=False)
    record["response"] = payment._saved_answer(said.response)
    if answered is not None:
        payment._ungiven(record, path, answered, how)
    elif how is not None:                   # served, no copy kept: a plain `pay` stops on it
        record["state"] = payment.SERVED_UNKEPT
    try:
        payment._save_pending(record, path)
    except OSError as exc:
        return {"processed": False, "accepted": False, "path": str(path), "command": None,
                "error": str(payment._refund_printed(path, exc, refund, failure))}
    command = payment._recovery_command(path, "import-refund")
    return {"processed": False, "accepted": False, "error": str(failure),
            "path": str(path), "command": str(command)}


def _redeem_owed(record: dict, link: str) -> dict | None:
    """``refund_owed`` beside ``served`` or ``job``: GET its checked ``owed_url`` on the
    door that was paid, as ``auth`` redeems an owed link, importing what it serves;
    None unless the answer is signed by the record's own door key and carries a refund
    (``TAKEN_BEFORE`` for one this wallet identity took in before)."""
    from lib.refund import import_served_refund
    said = _get(record, link)
    return import_served_refund(said.response, taken=True) if said is not None else None


def _keep_routes(record: dict, named: dict) -> None:
    """Keep where a door said this request (or its refund) can be found, as 1.1.8
    keeps a door's routes (kept when the record closes): a link only if it passes
    ``door_link``."""
    payment._keep_door_routes(record, {
        key: value for key, value in named.items() if key in payment.DOOR_ROUTE_KEYS
        and (not key.endswith("_url") or door_link(record, value) is not None)})


# --- the answer ----------------------------------------------------------------------------

def _h(record: dict):
    return payment._history(record)


def _note(record: dict, said: _Said | None, why: str = "", final: _Said | None = None) -> None:
    """What the door last said, kept in the record (and kept when it closes), with
    any route or refund link it named.  ``final``: the door's final word, whose links
    (and a ``refund_owed`` beside it) replace those of earlier answers."""
    if final is not None:
        _final_links(record, final)     # only the final word's links: none of said's
    elif said is not None:
        _keep_routes(record, said.body)
        if isinstance(said.body.get("refund_owed"), dict):
            _keep_routes(record, said.body["refund_owed"])
    record["door_status"] = {
        "state": str(said.body.get("state"))[:40] if said is not None else None,
        "status": said.status if said is not None else None,
        "at": time.time(), "asked": record.get("door_status", {}).get("asked", 0) + 1,
        **({"why": why} if why else {}),
    }


def _final_links(record: dict, final: _Said) -> None:
    """The door's final word: the record keeps only the links it names."""
    payment._final_routes(record)
    _keep_routes(record, final.body)
    if isinstance(final.body.get("refund_owed"), dict):
        _keep_routes(record, final.body["refund_owed"])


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


def _close(record: dict, path: Path, state: str, said: _Said, status=None,
           final: _Said | None = None) -> Path:
    """Close on the door's final word (``final``, else ``said``): its links only."""
    _note(record, said, final=final or said)
    return payment._close_record(record, path, state, status) or path


def _answered(record: dict, path: Path, status: int, body, headers=None):
    """A response that carries a kept or polled answer as the paid answer: bytes as they
    came, anything else as JSON."""
    response = requests.Response()
    response.status_code = status
    response.reason = "OK" if status < 400 else "ERR"
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    response.headers.update(headers or {"content-type": "application/json"})
    if headers is None:
        response.encoding = "utf-8"             # made here, or cut from the route's answer
    response.url = record.get("url")
    response.signature_verdict = "signed"
    return response


def settle(record: dict, path: Path):
    """Ask the door what happened to this payment, and act on it (STATUS_ANSWERS).

    Returns a response carrying the paid answer; raises PaymentError for a stop
    (the record closed on a final word, or kept open with the command to ask
    again); returns None when nothing here applies and 1.1.8's stop follows: the
    record holds a saved refund (no answer of the route may close it), the
    payment was never presented, the door names no ``paymentStatus``, the route
    is absent, or the wallet is another identity."""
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
    budget = _Budget(record)
    said = None
    not_known = 0               # how many times the door has said so in this run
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
        # Every answer names this txid; only the route-absent 404 (no `state`) names none.
        if said.body.get("txid") != txid and not (said.status == 404 and state is None
                                                  and "txid" not in said.body):
            raise _open_stop(record, path, said, budget, "status_unread")
        if said.status == 404:
            if state is None:
                status_route(record)            # the manifest again: the route is absent
                return None
            if state != "not_known":
                raise _open_stop(record, path, said, budget, "status_unread")
            not_known += 1
            if not_known == 1:                  # the same payment first, before any question
                presented = payment._present_again(record, path, budget.wait_to_present)
                if presented is not None:
                    return presented
            if not budget.wait(BOUNDS.not_known_wait):
                raise (_operator(record, path, said, not_known) if not_known > 1
                       else _open_stop(record, path, said, budget))
            continue
        if said.status == 503 or state in ("owed", "unavailable"):
            if state not in (None, "owed", "unavailable") or said.status != 503:
                raise _open_stop(record, path, said, budget, "status_unread")
            _keep_routes(record, said.body)         # a later question may get no answer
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
                presented = payment._present_again(record, path, budget.wait_to_present)
                if presented is not None:
                    return presented
            elif not payment._window_open(record) and "owed_url" in said.body:
                # It can no longer be presented, and the door redeems it only when asked
                # at its owed link: asked there once, not the route again.
                return _owed_after_quote(record, path, said, budget)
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


def _operator(record: dict, path: Path, said: _Said, times: int) -> PaymentError:
    """The door said ``times`` times, to the end of the bounds, that it does not know the
    payment: the stop is the record's own (the operator, once its quote is over) and the
    command that asks again later; the record stays open."""
    _note(record, said, "not_known")
    unsaved = payment._save_or_name(record, path)
    h = _h(record)
    return PaymentError(fmt("Payment {}: {}. {} Saved payment: {}.{} {}",
                            payment._txid(record["txid"]),
                            words(DOOR, "not_known", (times, time.time()), h=h),
                            payment._stop_sentence(record, path, payment._look(record)),
                            own(path), unsaved,
                            words(NEXT, "ask_later",
                                  payment._recovery_command(path, "retry-payment"), h=h)))


def _share_line(record: dict, refund) -> str:
    """The door paid ``refund`` and could not say whether it is the whole payment: said,
    beside what this record says was paid, when it does."""
    h = _h(record)
    paid = record.get("satoshis")
    if type(paid) is not int:
        form, difference = "share_unknown", None
    else:
        difference = abs(paid - refund.satoshis)
        form = ("share_whole" if not difference else
                "share_less" if refund.satoshis < paid else "share_more")
    return fmt("{}. {}.", words(DOOR, "refund_share", (refund.satoshis, time.time()), h=h,
                                    cap=False),
               words(HELPER, form, difference, h=h))


def _refund_closes(record: dict, path: Path, said: _Said, carried: _Said, refund,
                   share: bool = False):
    """A receipt the door gave for this payment (``carried`` the answer it came in):
    imported, the record closes as ``refunded``; not taken in, it stays open with its
    import command.  ``share``: the door could not say it is the whole payment, and the
    stop says so (``_share_line``).  The stop to raise."""
    share_line = fmt("{} ", _share_line(record, refund)) if share else own("")
    _final_links(record, carried)
    result = _take_refund(record, path, carried, refund)
    if result is not None and not result.get("accepted"):
        return PaymentError(fmt("Payment {}: {}{}. Saved: {}.", payment._txid(record["txid"]),
                                share_line, _import_line(result), own(path)))
    # Taken in now, or by this wallet identity before (not asked again): closed either way.
    record["state"] = "refunded"
    closed = _close(record, path, "refunded", said, carried.status, final=carried)
    return PaymentError(fmt("Payment {}: {}{} Record: {}.", payment._txid(record["txid"]),
                            share_line, payment._money(record), own(closed)))


def _import_line(refund: dict) -> str:
    """How a refund the wallet did not take in is imported: its command, or (its
    record could not be written) the error that says it was printed."""
    if refund.get("command"):
        return words(NEXT, "import_saved_cmd", own(refund["command"]))
    return own(refund["error"])


def _owed_after_quote(record: dict, path: Path, said: _Said, budget: _Budget):
    """``unconfirmed`` with an ``owed_url``, after the quote: the payment cannot be
    presented again, so its owed link is asked once.  A receipt there is imported
    and closes the record; anything else stops with the record open, naming it."""
    link = door_link(record, said.body["owed_url"])
    if link is None:
        raise _open_stop(record, path, said, budget, "status_unread")
    owed = _get(record, link) if budget.take() else None
    refund = receipt(owed.body.get("refund")) if owed is not None else None
    if refund is not None:
        raise _refund_closes(record, path, said, owed, refund)
    say("{}.", words(DOOR, "owed_open", (link, time.time()), h=_h(record)))
    raise _open_stop(record, path, said, budget)


def _refund_fields(record: dict, path: Path, said: _Said, budget: _Budget, answered=None,
                   how: str | None = None):
    """``refund`` and ``refund_owed`` beside ``served`` or ``job``: (refund result or
    None, a stop to raise or None).  A ``refund`` that is not a receipt is never
    imported.  One the paid answer's own body carries too (the same refund txid) is
    left to that body, which imports it as any paid answer's refund: once.  ``answered``:
    the answer handed over (None: there is none), and ``how`` it was got."""
    result, parsed = None, _json(answered) if answered is not None else None
    if isinstance(said.body.get("refund_owed"), dict):
        _keep_routes(record, said.body["refund_owed"])      # on disk before it is asked
    payment._in_hand(record, path, parsed, said.response, answered)
    if "refund" in said.body:
        refund = receipt(said.body["refund"])
        if refund is None:
            return None, _open_stop(record, path, said, budget, "status_unread")
        if _refund_txid(answered) != refund.txid:
            result = _take_refund(record, path, said, refund, answered, how)
            if not _waiting(result):        # taken in: the answer's own may still wait
                payment._in_hand(record, path, parsed, answered)
    if "refund_owed" in said.body:
        owed = said.body["refund_owed"]
        link = door_link(record, owed.get("owed_url")) if isinstance(owed, dict) else None
        if link is None:
            return result, _open_stop(record, path, said, budget, "status_unread")
        redeemed = _redeem_owed(record, link)
        if redeemed is not None and (redeemed.get("taken_before") or redeemed.get("processed")):
            # Paid at the link, now or before: nothing is owed there, so the link is not
            # kept (the final word's refund_owed is read for links after this).
            del said.body["refund_owed"]
            redeemed = None if redeemed.get("taken_before") else redeemed
        elif redeemed is None:
            # Not paid when asked: the link is kept in the record (kept on close) and
            # is in the refund result on the data channel.
            _keep_routes(record, owed)
            say("{}.", words(DOOR, "owed_open", (link, time.time()), h=_h(record)))
            redeemed = {"processed": False, "owed_url": link}
            if result is not None:
                result["owed_url"] = link
        result = result or redeemed
    return result, None


def _refund_txid(response) -> str | None:
    """The txid of the refund a paid answer's own body carries, if any."""
    from lib.refund import parse_refund
    body = _json(response) if response is not None else None
    refund = parse_refund(body) if isinstance(body, dict) else None
    return refund.txid if refund is not None else None


def _kept_answer(said: _Said) -> dict | None:
    """The answer the door kept, beside ``served``: one whose status is below 400, which
    is returned with that status.  Its body is that member's text, cut from the signed
    answer as it came: never parsed and written again."""
    answer = said.body.get("answer")
    status = answer.get("status") if isinstance(answer, dict) else None
    if not (type(status) is int and 200 <= status < 400 and "body" in answer):
        return None
    content = said.response.content
    try:
        text = content.decode(json.detect_encoding(content))
    except UnicodeDecodeError:
        text = said.response.text
    return {"status": status, "body": _member(_member(text, "answer"), "body").encode("utf-8")}


def _member(text: str, name: str) -> str | None:
    """The text of the member ``name`` of the JSON object ``text``, which has been read as
    JSON before; of one named twice the last, as a reader of the JSON sees it."""
    read, space, found = json.JSONDecoder().raw_decode, re.compile(r"[ \t\n\r]*"), None
    at = space.match(text).end()
    while text[at] != "}":                      # at the object's start, or a comma
        at = space.match(text, at + 1).end()
        if text[at] == "}":
            break
        key, at = read(text, at)
        start = space.match(text, space.match(text, at).end() + 1).end()
        _, at = read(text, start)
        if key == name:
            found = text[start:at]
        at = space.match(text, at).end()
    return found


def give_again(record: dict, path: Path):
    """A paid answer given before, asked for again: the door's kept copy, or its job's link
    (not read here), as the paid answer.  One question; with nothing to give, one line.
    The record is closed and stays as it is: nothing is written to it, presented or paid.
    A refund in the door's answer that this wallet identity has not taken in is taken in."""
    from lib.handshake import get_or_create_session
    from lib.refund import import_served_refund, parse_refund
    h = _h(record)

    def stop(why, later: bool = False) -> PaymentError:
        ask = fmt(" {}.", words(NEXT, "ask_copy_later", payment._recovery_command(
            path, "retry-payment"))) if later else own("")
        return PaymentError(fmt("Record {} is closed ({}): {}. {}.{}", own(path),
                                own("delivered"), why, words(NEXT, "settled", (
                                    payment._served_words(record), record.get("closed_at"))), ask))

    manifest = _manifest(record)
    if manifest is None:
        raise stop(words(HELPER, "no_word", fmt("its manifest could not be read"), h=h, cap=False),
                   later=True)
    route = _named_route(record, manifest)
    if route is None:
        raise stop(words(HELPER, "no_route", h=h, cap=False))
    try:
        if not record.get("server_identity_key"):   # closed before 1.1.12: the door's key now
            record = {**record, "server_identity_key":
                      get_or_create_session(_server(record)).server_identity_key}
        said = _get(record, route)
    except Exception:                               # no handshake: no answer either
        said = None
    body = said.body if said is not None else {}
    state = body.get("state")
    if said is not None and said.status == 404 and state is None:
        raise stop(words(HELPER, "no_route", h=h, cap=False))
    named = said is not None and body.get("txid") == record["txid"].lower()
    if named and said.status == 404 and state == "not_known":
        raise stop(words(DOOR, "copy_unknown", time.time(), h=h, cap=False))
    final = named and said.status == 200 and state in ("served", "job")
    kept = _kept_answer(said) if final else None
    link = door_link(record, body.get("poll_url")) if final else None
    if kept is not None:
        response, how = _answered(record, path, kept["status"], kept["body"]), payment.DOOR_KEPT_COPY
    elif link is not None:
        how = payment.DOOR_ASKED
        response = _answered(record, path, 200, {
            "state": state, **({"job_id": body["job_id"]} if isinstance(body.get("job_id"), str) else {}),
            "poll_url": link})
        say("{}.", words(NEXT, "read_job", _read_command(link), h=h))
    elif final and "poll_url" not in body and body.get("answer_kept") is False:
        raise stop(words(DOOR, "served_unkept", (body.get("detail") or "", time.time()), h=h,
                         cap=False))
    else:
        raise stop(words(HELPER, "no_word", _door_words(said), h=h, cap=False), later=True)
    taken = [refund["txid"] for refund in record.get("refunds") or ()]
    for carrier in (said.response, response):
        refund = parse_refund(_json(carrier)) if isinstance(_json(carrier), dict) else None
        if refund is not None and refund.txid not in taken:
            taken.append(refund.txid)
            result = import_served_refund(carrier)
            if result is not None:
                response.refund_result = result
    payment._state(response, {**record, "state": "delivered"}, path,
                   fmt("{}; record closed", payment._served_words(record)))
    payment.got_again_by(path, "retry-payment")
    payment._say_recovered(response, how, payment.FIRST_GIVEN)
    return response


def _served(record: dict, path: Path, said: _Said, budget: _Budget):
    answer = _kept_answer(said)
    kept = answer is not None
    if not kept and said.body.get("answer_kept") is not False:
        raise _open_stop(record, path, said, budget, "status_unread")
    link = None
    how = payment.DOOR_KEPT_COPY if kept else payment.DOOR_ASKED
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
    refund, stop = _refund_fields(record, path, said, budget, response, how)
    if stop is not None:
        raise stop
    if _waiting(refund):
        # The refund waits in the record to be imported: the record stays open.
        if response is None:
            # Served, with no copy kept: the record stays open for the import, in the
            # closed kind's state, so a plain `pay` stops on it as on the closed one.
            record["state"] = payment.SERVED_UNKEPT
            _note(record, said, final=said)
            payment._save_or_name(record, path)
            raise PaymentError(fmt("Payment {}: {}. {}. {}. Saved: {}.",
                                   payment._txid(record["txid"]),
                                   words(DOOR, "served_unkept", (said.body.get("detail") or "",
                                                                 time.time()), h=_h(record)),
                                   _import_line(refund), words(NEXT, "buy_again", h=_h(record)),
                                   own(path)))
        return _finish(record, path, said, response, refund, how)
    if response is None:
        closed = _close(record, path, payment.SERVED_UNKEPT, said)
        h = _h(record)
        then = words(NEXT, "buy_again", h=h)
        if refund is not None and refund.get("accepted"):
            then = fmt("{}. {}", words(payment.WALLET, "refund_taken",
                                       (refund["satoshis"], time.time()), h=h), then)
        if link:                                # the link did not answer: it is named
            then = fmt("{}. {}", words(NEXT, "read_job", _read_command(link), h=h), then)
        raise PaymentError(fmt("Payment {}: {}. {}. Record: {}.", payment._txid(record["txid"]),
                               words(DOOR, "served_unkept", (said.body.get("detail") or "",
                                                             time.time()), h=h),
                               then, own(closed)))
    return _finish(record, path, said, response, refund, how)


def _waiting(refund) -> bool:
    """A refund the wallet did not take in (saved with its command, or printed when
    its record could not be written): the record stays open."""
    return refund is not None and refund.get("accepted") is False


def _finish(record: dict, path: Path, said: _Said, response, refund,
            how: str = payment.DOOR_KEPT_COPY):
    """The paid answer in hand: settled as 1.1.8 settles a signed 200 (a refund in it
    imported, the record closed), unless a refund waits in the record to be imported,
    which keeps it open.  The door's word is final: the record keeps only the links it
    and the answer name.  The answer says how it was got (``how``): the door's kept
    copy, or (a job) by asking the door."""
    _note(record, said, final=said)
    payment._keep_door_routes(record, _json(response))
    return _hand_over(record, path, response, refund, how)


def give_saved(record: dict, path: Path):
    """An answer saved on disk and not yet given (``payment._ungiven``), given from there as
    the first run would have given it.  Its refund is offered to the wallet once more; no
    door is asked, and nothing is paid."""
    def saved(kept):
        return _answered(record, path, kept["status"], base64.b64decode(kept["body"]),
                         kept["headers"])
    response, how = saved(record["ungiven"]), record["ungiven"]["recovered"]
    if how == payment.DOOR_KEPT_COPY:
        response.encoding = "utf-8"             # as it was cut (_kept_answer)
    record["answered"] = True
    waiting, refund = payment._waiting_refund(record), None
    if waiting is not None and waiting.txid != _refund_txid(response):
        # It came beside the answer.  One in the answer's own body is taken in with it.
        beside = saved(record["response"])
        refund = _take_refund(record, path, _Said(beside.status_code, {}, None, beside),
                              waiting, response, how)
    return _hand_over(record, path, response, refund, how)


def _hand_over(record: dict, path: Path, response, refund, how: str | None):
    """The paid answer, with what became of a refund beside it (``_finish``)."""
    if refund is not None:
        response.refund_result = refund
    if _waiting(refund):
        # On disk before the wallet is asked again, with the links the final word names.
        payment._save_or_name(record, path)
        # The answer's own receipt, when it is another one, is offered now too; one the
        # wallet does not take in is saved in a file of its own, with its command.
        from lib.refund import import_served_refund
        other = (import_served_refund(response)
                 if refund.get("txid") != _refund_txid(response) else None)
        # Given when the call returns, outside ``handing_over``.
        more = not payment._waits(record) and record.pop("ungiven", None) is not None
        if other is not None and other["accepted"]:
            payment._came_back(record, other["txid"], other["satoshis"], in_answer=True)
            more = True
        if more:
            payment._save_or_name(record, path)
        said = fmt("{}; {}", payment._served_words(record), own(refund["error"]))
        if _waiting(other):
            said = fmt("{}. {}. {}", said, _import_line(refund), _import_line(other))
        payment._state(response, record, path, said)
        payment._say_recovered(response, how, payment._first(record))
        return response
    if refund is not None and refund.get("accepted"):
        payment._came_back(record, refund["txid"], refund["satoshis"], in_answer=False)
    settled = payment._answer(record, path, response, 200, _json(response), None, None, False,
                              ask=False, recovered=how)
    if refund is not None and getattr(settled, "refund_result", None) is None:
        settled.refund_result = refund
    elif refund is not None and "owed_url" in refund:
        settled.refund_result = {**settled.refund_result, "owed_url": refund["owed_url"]}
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
    """A delivered job's answer from its poll link, read ONCE: a signed 200 is the
    answer (a 202 is not final); anything else, or no question left, is None."""
    if not budget.take():
        return None
    polled = _get(record, link)
    if polled is None or polled.status != 200:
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
    if not (isinstance(job_id, str) and job_id):
        raise _open_stop(record, path, said, budget, "status_unread")
    accepted = {"state": "job", "job_id": job_id,
                **({"poll_url": link} if link else {})}
    response = _answered(record, path, 200, accepted)
    refund, stop = _refund_fields(record, path, said, budget, response, payment.DOOR_ASKED)
    if stop is not None:
        raise stop
    if link:
        say("{}.", words(NEXT, "read_job", _read_command(link), h=_h(record)))
    return _finish(record, path, said, response, refund, payment.DOOR_ASKED)


def _refunded(record: dict, path: Path, said: _Said, budget: _Budget):
    """``refunded``: import the receipt; ``receipt_kept: false`` closes with no import."""
    if "refund" in said.body:
        refund = receipt(said.body["refund"])
        if refund is None:
            raise _open_stop(record, path, said, budget, "status_unread")
        share = said.body.get("refund_share")
        if share not in (None, "not_known"):
            raise _open_stop(record, path, said, budget, "status_unread")
        raise _refund_closes(record, path, said, said, refund, share is not None)
    if said.body.get("receipt_kept") is not False:
        raise _open_stop(record, path, said, budget, "status_unread")
    closed = _close(record, path, "refunded", said, said.status)
    h = _h(record)
    raise PaymentError(fmt("Payment {}: {}. {}. Record: {}.", payment._txid(record["txid"]),
                           words(DOOR, "refunded_unkept", ("", time.time()), h=h),
                           words(NEXT, "ignore", h=h), own(closed)))
