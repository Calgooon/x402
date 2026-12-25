"""One action, one request to the wallet (`execute-action`).

What an action is: what the wallet is asked, by the sha256 of its one form
(``_canonical``).  Its record, ``action-<sha256>.json``, is written in ``~/.x402/pending/`` before the
wallet is asked and moves to ``~/.x402/closed/`` once what came of it is known, as a payment's
does (``payment._save_pending``, ``_close_record``, ``_RecordLock``).  While it is open, or
closed as sent (or made, under ``noSend``), the action is not asked for again: only
``again``, the user's word, asks anew.  Every sentence is from ``payment.MONEY_CLAUSES``.

It is closed as NOT SENT only when the wallet was never reached, or when it answered an error
that is a refusal (``MetaNetClientError.refused``, as for a payment) AND its own list of
actions, read deep then as `pay` reads it (``payment._read_deep``), shows none that is this one
(``_is_listed``).  Every other ending but an answer in full leaves it open, with every txid the
wallet named.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from lib import payment
from lib.channels import fmt, joined, own, say
from lib.metanet import _call, wallet_url
from lib.payment import COND, HELPER, NEXT, WALLET, valid_txid, words

# How long the wallet's answer is waited for: the time `pay` gives a person to approve (its
# quote's five minutes; an action has no quote).
ACTION_WAIT = 300
ASKED, SENT, MADE, NOT_SENT = payment.ACTION_STATES
LABELS = ["app:x402"]
# What BRC-100's createAction takes an absent option to be.
DEFAULTS = {"signAndProcess": True, "acceptDelayedBroadcast": True, "randomizeOutputs": True,
            "returnTXIDOnly": False, "noSend": False, "knownTxids": [], "noSendChange": [],
            "sendWith": []}


class ActionStop(Exception):
    """`execute-action` ended with no transaction to name, or did not ask the wallet."""


def _plain(value):
    """``value`` with no null members, and each whole number written as one."""
    if isinstance(value, dict):
        return {key: _plain(each) for key, each in value.items() if each is not None}
    if isinstance(value, list):
        return [_plain(each) for each in value]
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _script(value) -> str:
    """A locking script as the wallet stores it: no space round it, in small letters."""
    return str(value or "").strip().lower()


def _canonical(params: dict) -> dict:
    """What the wallet is asked, in one form: two spellings of one action are one.  Options at
    their default are left out, labels are in order, scripts as the wallet stores them.  The
    order of the outputs stays: it makes another transaction."""
    asked = _plain(params)
    if isinstance(asked["options"], dict):
        asked["options"] = {key: value for key, value in asked["options"].items()
                            if key not in DEFAULTS or value != DEFAULTS[key]}
    if isinstance(asked["labels"], list):
        asked["labels"] = sorted(asked["labels"], key=str)
    for output in asked["outputs"] if isinstance(asked["outputs"], list) else ():
        if isinstance(output, dict) and "lockingScript" in output:
            output["lockingScript"] = _script(output["lockingScript"])
    return asked


def _asked(action: dict) -> tuple:
    """What the wallet is asked for ``action``, and the name of its record."""
    options, labels = action.get("options"), action.get("labels")
    description = action.get("description")
    params = {"description": "Agent action" if description is None else description,
              "outputs": action["outputs"] or [], "options": {} if options is None else options,
              "labels": LABELS if labels is None else labels}
    return params, "action-" + payment.request_digest(json.dumps(_canonical(params)))


def record_of(action: dict) -> Path:
    """The newest record of ``action``, open or closed; a stop when it has none."""
    if "outputs" not in action:
        raise payment.PaymentError("This JSON names no outputs: give retry-payment the action as "
                                   "execute-action takes it.")
    _, name = _asked(action)
    found = []
    for folder in (payment.PENDING_DIR, payment._closed_dir()):
        path = folder / f"{name}.json"
        if path.is_file():
            try:
                found.append((json.loads(path.read_text())["created_at"], path))
            except (OSError, ValueError, KeyError, TypeError):
                found.append((float("inf"), path))      # it is not passed over for an older one
    if not found:
        raise payment.PaymentError(fmt("{}.", words(HELPER, "action_unrecorded")))
    return payment.newest(found)


def execute(action: dict, again: bool = False) -> dict:
    """Ask the wallet for ``action`` once; its result, or ActionStop with what is known."""
    params, name = _asked(action)
    options = params["options"]
    no_send = isinstance(options, dict) and bool(options.get("noSend"))
    path = payment.PENDING_DIR / f"{name}.json"
    with payment._RecordLock(name) as held:
        if not held:
            raise ActionStop(fmt("{}. Let that run finish.",
                                 words(HELPER, "action_busy", own(path))))
        earlier = _earlier(path, no_send)
        if earlier and not again:
            stop = ActionStop(fmt("{} {}. Record: {}. {}.", _known(earlier),
                                  words(HELPER, "action_not_asked"), own(earlier[0][0]),
                                  words(NEXT, "action_again")))
            stop.action = facts(earlier[0][1])
            raise stop
        if earlier:
            say("{} {}.", _known(earlier),
                words(HELPER, "action_second", own("made" if no_send else "sent")))
        record = {"state": ASKED, "created_at": time.time(), "txids": list(dict.fromkeys(
                      txid for _, before in reversed(earlier) for txid in _txids(before))),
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
        if getattr(exc, "unreachable", False):
            raise _not_sent(record, path, earlier, exc, False) from exc
        if not (getattr(exc, "stands", False) or getattr(exc, "answered", False)):
            raise _not_known(earlier, record, path, words(HELPER, "action_no_answer", (
                payment._at(record["created_at"]),
                exc if str(exc) else type(exc).__name__))) from exc
        lead = words(WALLET, "error", (exc, time.time()))
        _name(record, path, exc.txids)
        if exc.refused:
            seen, listed = _is_listed(params)
            if seen == payment.LISTS_NOTHING:
                raise _not_sent(record, path, earlier, exc, True) from exc
            raise _not_known(earlier, record, path, fmt("{}. {}", lead, listed),
                             again=True) from exc    # the user can tell what the list cannot
        raise _not_known(earlier, record, path, lead) from exc
    finally:
        notice.cancel()
    txid = result.get("txid") if isinstance(result, dict) else None
    if valid_txid(txid):
        _name(record, None, [txid])
    elif not no_send:
        raise _not_known(earlier, record, path, words(HELPER, "action_unnamed"))
    _close(record, path, MADE if no_send else SENT)
    return {"txid": txid, "inscription_id": f"{txid}_0" if txid else None}


def _txids(record: dict) -> list:
    """Every txid the wallet named for the action, the newest last."""
    kept = record.get("txids")
    return [txid for txid in (*(kept if isinstance(kept, list) else ()), record.get("txid"))
            if valid_txid(txid)]


def _name(record: dict, path, txids) -> None:
    """The txids the wallet's answer names join the record: its own one first (``txid``).
    Written to ``path``, when given; if it cannot be, the record there is open all the same."""
    named = [txid for txid in txids if valid_txid(txid)]
    if not named:
        return
    record.update(txid=named[0], txids=list(dict.fromkeys((*record["txids"], *named))))
    if path is not None:
        try:
            payment._save_pending(record, path)
        except OSError:
            pass


def _is_listed(params: dict) -> tuple:
    """Whether the wallet's own list of actions, read deep now, shows this action: the look
    (LISTS_NOTHING, LISTS_UNKNOWN when it could not be read, else it does), and its words.

    An action in the list is this one when it has this description and holds every output
    asked for (satoshis and locking script, each as many times as asked; the wallet adds its
    own change).  Where the list tells no outputs, or not a script, it may be this one.
    One whose txid the wallet named for any action before is not: this request's is new."""
    known = set()
    for folder in (payment.PENDING_DIR, payment._closed_dir()):
        for file in folder.glob("action-*.json"):
            try:
                known.update(txid.lower() for txid in _txids(json.loads(file.read_text())))
            except (OSError, ValueError, AttributeError):
                continue
    wanted = [(output.get("satoshis"), _script(output.get("lockingScript")))
              for output in params["outputs"] if isinstance(output, dict)]

    def matches(action: dict) -> bool:
        if (action.get("description") != params["description"]
                or str(action.get("txid")).lower() in known):
            return False
        if not action.get("outputs") or not isinstance(action["outputs"], list):
            return True
        left = [(output.get("satoshis"), _script(output.get("lockingScript")))
                for output in action["outputs"] if isinstance(output, dict)]
        for satoshis, script in wanted:
            found = next((each for each in ((satoshis, script), (satoshis, "")) if each in left),
                         None)
            if found is None:
                return False
            left.remove(found)
        return True

    look = {}
    try:
        _, why, seen = payment._read_deep(look, matches=matches)
    except KeyboardInterrupt as exc:
        why, seen = type(exc).__name__, payment.LISTS_UNKNOWN
    if seen == payment.LISTS_NOTHING:
        return seen, own("")
    if seen == payment.LISTS_UNKNOWN:
        return seen, words(HELPER, "action_unlisted", why)
    txid = look.get("txid")
    return seen, words(WALLET, "action_listed", (txid if valid_txid(txid) else None,
                                           look.get("wallet_status", "failed"), time.time()))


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


def _not_known(earlier: list, record: dict, path: Path, lead, again=False) -> ActionStop:
    """No answer that says what came of it: the record stays open.  ``again``: name --again."""
    before = [found for found in earlier if found[1].get("state") != ASKED]
    return ActionStop(fmt("{}{}. {} Record: {}.{}", fmt("{} ", _known(before)) if before else
                          own(""), lead, _open_words(record), own(path),
                          fmt(" {}.", words(NEXT, "action_again")) if again else own("")))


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


def facts(record: dict) -> dict:
    """An action's report on stdout, beside its message: the txid the wallet named for this
    record's own request, or None, and when it was asked (``payment.paid_when``)."""
    txid = record.get("txid")
    return {"txid": txid if valid_txid(txid) else None, **payment.paid_when(record)[0]}


def said(record: dict) -> own:
    """What an action's record knows, and what to do."""
    state = record["state"]
    lead = words(HELPER, "action_asked", payment.paid_when(record)[1])
    if state in (SENT, MADE):
        txid = record.get("txid")
        named = own(txid) if valid_txid(txid) else None
        form = "action_sent" if state == SENT and named else "action_unsent"
        return fmt("{}. {}. {}{}.", lead, words(HELPER, form, named),
                   _named(record, txid), words(NEXT, "not_again"))
    if state == NOT_SENT:
        return fmt("{}. {}.", lead, words(HELPER, "action_not_made" if record["action"]["no_send"]
                                          else "action_not_sent"))
    return fmt("{}. {}", lead, _open_words(record))


def _named(record: dict, said=None) -> own:
    """The txids the wallet named, but the one already ``said``.  A record with no txid of
    its own holds only those of earlier requests, and they are said so: to the run that
    asked and to every run after it."""
    txids = list(dict.fromkeys(_txids(record)))
    left = [txid for txid in txids if txid != said]
    if not left:
        return own("")
    if not valid_txid(record.get("txid")):
        return fmt("{}. ", words(HELPER, "action_named_before", *left) if len(left) == 1
                   else words(HELPER, "action_named_earlier", left))
    return fmt("{}. ", words(HELPER, "action_named", *left) if len(txids) == 1
               else words(HELPER, "action_named_some", left))


def _open_words(record: dict) -> own:
    kept = record["action"]
    named = kept["description"]
    return fmt("{}. {}{}. {}.", words(COND, "action_may_be", own(
        "MADE" if kept["no_send"] else "SENT")), _named(record), words(NEXT, "action_look", fmt(
            " (described as {})", str(named)) if named else own("")), words(NEXT, "not_again"))
