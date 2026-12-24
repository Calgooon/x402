"""One action, one request to the wallet (`execute-action`).

What an action is: what the wallet is asked, by its sha256 (``request_digest``: keys in any
order).  Its record, ``action-<sha256>.json``, is written in ``~/.x402/pending/`` before the
wallet is asked and moves to ``~/.x402/closed/`` once what came of it is known, as a payment's
does (``payment._save_pending``, ``_close_record``, ``_RecordLock``).  While it is open, or
closed as sent (or made, under ``noSend``), the action is not asked for again: only
``again``, the user's word, asks anew.  Every sentence is from ``payment.MONEY_CLAUSES``.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from lib import payment
from lib.channels import fmt, joined, own, say
from lib.metanet import _call, wallet_url
from lib.payment import COND, HELPER, NEXT, WALLET, words

# How long the wallet's answer is waited for: the time `pay` gives a person to approve (its
# quote's five minutes; an action has no quote).
ACTION_WAIT = 300
ASKED, SENT, MADE, NOT_SENT = payment.ACTION_STATES


class ActionStop(Exception):
    """`execute-action` ended with no transaction to name, or did not ask the wallet."""


def execute(action: dict, again: bool = False) -> dict:
    """Ask the wallet for ``action`` once; its result, or ActionStop with what is known."""
    options = action.get("options", {})
    params = {"description": action.get("description", "Agent action"),
              "outputs": action["outputs"], "options": options,
              "labels": action.get("labels", ["app:x402"])}
    no_send = isinstance(options, dict) and bool(options.get("noSend"))
    name = "action-" + payment.request_digest(json.dumps(params))
    path = payment.PENDING_DIR / f"{name}.json"
    with payment._RecordLock(name) as held:
        if not held:
            raise ActionStop(fmt("{}. Let that run finish.",
                                 words(HELPER, "action_busy", own(path))))
        earlier = _earlier(path, no_send)
        if earlier and not again:
            raise ActionStop(fmt("{} {}. Record: {}. {}.", _known(earlier),
                                 words(HELPER, "action_not_asked"), own(earlier[0][0]),
                                 words(NEXT, "action_again")))
        if earlier:
            say("{} {}.", _known(earlier),
                words(HELPER, "action_second", own("made" if no_send else "sent")))
        record = {"state": ASKED, "created_at": time.time(),
                  "action": {"description": params["description"], "no_send": no_send}}
        try:
            payment._ensure_dirs()
            payment._save_pending(record, path)
        except OSError as exc:
            raise ActionStop(fmt("{}. {}.", words(HELPER, "action_unsaved", (own(path), exc)),
                                 words(HELPER, "action_not_asked"))) from exc
        return _ask(params, record, path, earlier)


def _ask(params: dict, record: dict, path: Path, earlier: list) -> dict:
    """The one wallet call, its record on disk; each ending closes the record or leaves it."""
    no_send = record["action"]["no_send"]
    notice = threading.Timer(payment.APPROVAL_NOTICE_AFTER, lambda: say(
        "{}.", words(HELPER, "action_waiting", (ACTION_WAIT // 60, own(path)))))
    notice.daemon = True
    notice.start()
    try:
        result = _call("createAction", params, timeout=ACTION_WAIT)
    except (Exception, KeyboardInterrupt) as exc:
        notice.cancel()
        refused = getattr(exc, "answered", False)
        if getattr(exc, "failed", False):       # its own failure does not say what it did
            raise _not_known(earlier, record, path, words(WALLET, "error", (
                exc, time.time()))) from exc
        if refused or getattr(exc, "unreachable", False):
            raise _not_sent(record, path, earlier, exc, refused) from exc
        raise _not_known(earlier, record, path, words(HELPER, "action_no_answer", (
            payment._at(record["created_at"]), exc if str(exc) else type(exc).__name__))) from exc
    finally:
        notice.cancel()
    txid = result.get("txid") if isinstance(result, dict) else None
    if payment.valid_txid(txid):
        record["txid"] = txid
    elif not no_send:
        raise _not_known(earlier, record, path, words(HELPER, "action_unnamed"))
    _close(record, path, MADE if no_send else SENT)
    return {"txid": txid, "inscription_id": f"{txid}_0" if txid else None}


def _close(record: dict, path: Path, state: str) -> Path:
    """The record in ``closed/``; when it cannot be moved, closed where it is; when that
    cannot be written either, it stays open on disk and the action is not asked again."""
    closed = payment._close_record(record, path, state)
    if closed is None:
        record.update(state=state, closed_at=time.time())
        try:
            payment._save_pending(record, path)
        except OSError:
            pass
    return closed or path


def _not_sent(record, path, earlier, exc, refused) -> ActionStop:
    """The wallet refused, or never got the request: what an earlier request left stands."""
    if refused:
        lead = words(WALLET, "error", (exc, time.time()))
    else:
        form = {"refused": "unreachable"}.get(payment._connect_seen(exc), "timed_out")
        lead = fmt("{}, {}", words(WALLET, form, (own(wallet_url()), time.time())),
                   words(HELPER, "action_unasked", cap=False))
    said = fmt("{}. {}.", lead, words(HELPER, "action_not_made" if record["action"]["no_send"]
                                              else "action_not_sent"))
    if not earlier:
        return ActionStop(fmt("{} Record: {}.", said, own(_close(record, path, NOT_SENT))))
    try:
        if earlier[0][0] == path:
            payment._save_pending(earlier[0][1], path)
        else:
            path.unlink()
    except OSError:                         # the open record stays: still not asked again
        pass
    return ActionStop(fmt("{} {} Record: {}.", said, _known(earlier), own(earlier[0][0])))


def _not_known(earlier: list, record: dict, path: Path, lead) -> ActionStop:
    """No answer that says what came of it: the record stays open."""
    before = [found for found in earlier if found[1].get("state") != ASKED]
    return ActionStop(fmt("{}{}. {} Record: {}.", fmt("{} ", _known(before)) if before else own(""),
                          lead, _open_words(record), own(path)))


def _earlier(path: Path, no_send: bool) -> list:
    """The records of this action that say it was, or may have been, sent: the open one
    first.  One that cannot be read says it may have been."""
    found = []
    for file in (path, payment._closed_dir() / path.name):
        if not file.exists():
            continue
        try:
            record = json.loads(file.read_text())
            record["action"]["no_send"], record["state"]
        except (OSError, ValueError, KeyError, TypeError):
            record = {"state": ASKED, "action": {"description": None, "no_send": no_send}}
        if record["state"] != NOT_SENT:
            found.append((file, record))
    return found


def _known(earlier: list) -> own:
    return joined(" ", [said(record) for _, record in earlier])


def said(record: dict) -> own:
    """What an action's record knows, and what to do."""
    state, at = record["state"], payment._at(record.get("created_at"))
    lead = words(HELPER, "action_asked", at)
    if state in (SENT, MADE):
        txid = record.get("txid")
        named = own(txid) if payment.valid_txid(txid) else None
        form = "action_sent" if state == SENT and named else "action_unsent"
        return fmt("{}. {}. {}.", lead, words(HELPER, form, named), words(NEXT, "not_again"))
    if state == NOT_SENT:
        return fmt("{}. {}.", lead, words(HELPER, "action_not_made" if record["action"]["no_send"]
                                          else "action_not_sent"))
    return fmt("{}. {}", lead, _open_words(record))


def _open_words(record: dict) -> own:
    kept = record["action"]
    named = kept["description"]
    return fmt("{}. {}. {}.", words(COND, "action_may_be", own(
        "MADE" if kept["no_send"] else "SENT")), words(NEXT, "action_look", fmt(
            " (described as {})", str(named)) if named else own("")), words(NEXT, "not_again"))
