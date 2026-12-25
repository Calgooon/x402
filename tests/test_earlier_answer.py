"""One function decides what an earlier record of the same request does to `pay`.

`payment.earlier_answer(record, now, lists_now)` answers RESUME, WAIT, STOP or
IGNORE.  This file enumerates every combination of the record members the
helper itself writes and that the function reads, crossed with the clock and
with what the wallet lists now; drops the families the helper can never write
(each with its reason); and asserts the ONE answer a table written by hand
from the rule gives.  Records written by 1.1.7, 1.1.5 and 1.1.4, and refund.py's
unimported refund, are rows of the same table, and README's table is checked
against it, row for row.
"""
from __future__ import annotations
import itertools
import re
from pathlib import Path

import pytest

from lib import payment
from lib.payment import IGNORE, RESUME, STOP, WAIT

EXP = 10_000.0
GRACE = payment.SHEET_GRACE
TXID = "ab" * 32
STOPPED = ("terminal-unresolved", "replayed-unconfirmed", "expired-unclaimed",
           "expired-after-send", "window-closed")
SERVED = ("delivered", "refunded", "wallet-refused", "no-payment-found")
UNKEPT = "served-not-kept"          # closed on the door's word: served, no copy of the answer

# --- the axes: every value the helper can write, and the clock, and the wallet now ---

AXES = {
    # None: a record written before records had a state (1.1.4).
    "state": (None, "creating", "wallet-answer-lost", "presenting", *STOPPED, *SERVED, UNKEPT),
    "payment": (False, True),
    # What the wallet last listed: (wallet_answer, wallet_status, txid as listed).
    "wallet": (None, ("not-found-yet",), ("unavailable",), ("none",),
               *(("found", status, txid) for status in ("unproven", "unsigned", "failed")
                 for txid in (TXID, ""))),
    "call": (None, "no-answer", "unreachable", "refused", payment.STANDS),
    "sends": (0, 2),
    # "ungiven": saved beside a served answer that has not been written yet (_ungiven).
    "refund": (None, "saved", "imported", "ungiven"),
    "undelivered": (False, True),
    "bought_again": (False, True),
    "closed": (False, True),
    # A paid upload whose result has not been given (slot_of): its place, or its file stored.
    "slot": (None, "live", "expired", "stored", "none"),
    "clock": ("open", "at-end", "grace", "grace-end", "late"),
    "now": (payment.LISTS_SENT, payment.LISTS_UNSENT, payment.LISTS_NOTHING,
            payment.LISTS_UNKNOWN),
}
NOW = {"open": EXP - 10, "at-end": EXP, "grace": EXP + 60, "grace-end": EXP + GRACE,
       "late": EXP + GRACE + 3600}


def _listed(f):
    """What the wallet last listed, in the table's words: sent, unsent, failed or None."""
    w = f["wallet"]
    if not w or w[0] != "found":
        return None
    return {"unproven": "sent", "unsigned": "unsent", "failed": "failed"}[w[1]]


def _in_hand(f):
    """An upload's paid answer in hand, its record not closed yet (payment._in_hand)."""
    return (f["state"] == "delivered" and f["slot"] not in (None, "none") and f["payment"]
            and f["sends"] and not f["closed"])


# --- the families the helper never writes, each with the reason ---

IMPOSSIBLE = [
    ("a transaction in creating or wallet-answer-lost: the transaction joins a record "
     "together with state presenting (_present_payment)",
     lambda f: f["payment"] and f["state"] in ("creating", "wallet-answer-lost")),
    ("no transaction in presenting or a stopped state: those are written by _send_pending, "
     "which runs only on a record holding its transaction; a record with no state is 1.1.4's, "
     "and 1.1.4 wrote records only with a transaction",
     lambda f: not f["payment"] and f["state"] in (None, "presenting", *STOPPED)),
    ("a closed state in pending/: _close_record writes it only into closed/, or beside "
     "its closed_at (an upload's record that cannot be moved); a record carrying one is IGNORE "
     "through closed_at, below; an upload's paid answer with a place is on disk as delivered "
     "before the record closes (_in_hand): a row",
     lambda f: f["state"] in (*SERVED, UNKEPT) and not f["closed"] and not _in_hand(f)),
    ("a transaction with a wallet answer other than a sent payment with its txid: only a "
     "found, sent payment with a txid is presented (_find_and_present)",
     lambda f: f["payment"] and f["wallet"] is not None
     and not (_listed(f) == "sent" and f["wallet"][2] == TXID)),
    ("sends, or a saved refund, on a record with no transaction: both are written by "
     "_send_pending only (refund.py's own record of a served refund, refund-not-imported, is "
     "a row: LEGACY below; a closed served-not-kept record keeps its sends, not its "
     "transaction: its own family below)",
     lambda f: not f["payment"] and (f["sends"] or f["refund"])
     and f["state"] not in ("refund-not-imported", UNKEPT)),
    ("a saved refund with no send, or outside presenting: it is saved from a door's answer "
     "to a send, while the record is presenting, and retry-payment refuses such a record "
     "(a record with no state is 1.1.4's, which counted no sends: a row); one saved with an "
     "answer not yet given may come from the door's route, asked after a stop",
     lambda f: f["refund"] and f["state"] is not None and f["state"] != "refund-not-imported"
     and not (_in_hand(f) and f["sends"] and f["refund"] != "ungiven") and (not f["sends"] or f["state"] not in (
         ("presenting", *STOPPED) if f["refund"] == "ungiven" else ("presenting",)))),
    ("an answer not given on a record with no state: 1.1.10 writes it only while it hands an "
     "answer over, on a record in presenting",
     lambda f: f["refund"] == "ungiven" and f["state"] is None),
    ("an answer not given on an upload's record: that record keeps the answer itself "
     "(slot_of), so it is never marked (_waits)",
     lambda f: f["refund"] == "ungiven" and f["slot"]),
    ("UNDELIVERED with a transaction: _present_payment removes UNDELIVERED when the "
     "transaction joins (test_review3_fix1_...); or without a found sent payment and its "
     "txid: _undelivered is written only for such a payment",
     lambda f: f["undelivered"] and (f["payment"] or not (
         _listed(f) == "sent" and f["wallet"][2] == TXID))),
    ("wallet_answer none in pending/: it is written only by a read that closes the record "
     "in the same step, with no save between",
     lambda f: f["wallet"] == ("none",)),
    ("wallet_call in creating: it is written together with wallet-answer-lost",
     lambda f: f["state"] == "creating" and f["call"] is not None),
    ("a record with no state holding what 1.1.8 writes: a 1.1.4 record gains a state "
     "before any wallet answer, call or send is written to it",
     lambda f: f["state"] is None and (f["wallet"] is not None or f["call"] is not None
                                       or f["undelivered"])),
    ("a closed_at with a state that is not a closed state: _close_record sets both at once",
     lambda f: f["closed"] and f["state"] not in (*SERVED, UNKEPT)),
    ("served-not-kept with anything but its closed record's members: _close_record keeps no "
     "transaction, wallet look, call, saved refund or UNDELIVERED for it, and it is written "
     "only for a record that was presented",
     lambda f: f["state"] == UNKEPT and (f["payment"] or f["wallet"] is not None
                                         or f["call"] is not None or f["refund"] is not None
                                         or f["undelivered"] or not f["sends"])),
    ("a place for an upload's file on a record that holds no paid answer: _in_hand writes it "
     "only from one, which is on disk as delivered, or saves the refund in it",
     lambda f: f["slot"] and f["slot"] != "none" and not (
         f["state"] in ("delivered", "refunded") and f["closed"] or _in_hand(f)
         or f["refund"] and f["state"] == "presenting")),
    ("an upload's paid answer that named no place, on a record not closed as delivered: any "
     "other record of an upload is a row of its own state",
     lambda f: f["slot"] == "none" and f["state"] != "delivered"),
]

# --- the table, written by hand from the rule; the first row that matches answers ---


def _open(f):
    return f["clock"] == "open"


def _late(f):                                       # the quote ended 15 minutes ago or more
    return f["clock"] in ("grace-end", "late")


def _no_answer(f):
    return f["call"] in (None, "no-answer")


def _stands(f):
    return f["call"] == payment.STANDS


TABLE = [
    ("Closed as `served-not-kept` (the door served the payment and keeps no copy of the "
     "answer), not bought again on purpose", STOP,
     lambda f: f["state"] == UNKEPT and not f["bought_again"]),
    ("An `upload` paid for and answered with a place for its file, the file not known to be "
     "stored, that place not expired, not bought again on purpose", RESUME,
     lambda f: f["slot"] == "live" and not f["bought_again"]),
    ("An `upload` whose file is stored and whose result has not been given, the hosting paid "
     "for not over, not bought again on purpose", RESUME,
     lambda f: f["slot"] == "stored" and not f["bought_again"]),
    ("An `upload` paid for whose answer named no place for its file and carried no new "
     "refund, not bought again on purpose", STOP,
     lambda f: f["slot"] == "none" and not f["bought_again"]),
    ("Closed (`closed_at`), an `upload` answered with a place that has expired, or already "
     "bought again on purpose (`bought_again_at`)", IGNORE,
     lambda f: f["closed"] or f["bought_again"] or _in_hand(f)),
    ("Served, its answer saved with a refund and not given yet (`ungiven`), not bought again "
     "on purpose", RESUME,
     lambda f: f["refund"] == "ungiven"),
    ("Served, and its answer given: a saved refund (imported or not)", IGNORE,
     lambda f: f["refund"] in ("saved", "imported")),
    ("A transaction the door answered and did not take (`terminal-unresolved`, "
     "`replayed-unconfirmed`, `expired-unclaimed`, `expired-after-send`, `window-closed`)", STOP,
     lambda f: f["payment"] and f["state"] in STOPPED),
    ("A transaction in `presenting`, its quote over", STOP,
     lambda f: f["payment"] and not _open(f)),
    ("A transaction in `presenting`, its quote open", RESUME,
     lambda f: f["payment"]),
    ("No transaction; the wallet's payment was found and could not be delivered "
     "(`UNDELIVERED`)", STOP,
     lambda f: f["undelivered"]),
    ("No transaction; the wallet listed the payment as sent, earlier or now; its quote open",
     RESUME,
     lambda f: _open(f) and (_listed(f) == "sent" or (
         not _no_answer(f) and not _stands(f) and f["now"] == payment.LISTS_SENT))),
    ("No transaction; the wallet listed the payment as sent, earlier or now; its quote over",
     STOP,
     lambda f: not _open(f) and (_listed(f) == "sent" or f["now"] == payment.LISTS_SENT)),
    ("No transaction, its quote open, and the wallet call ended with no answer (a timeout, a "
     "dropped connection, a killed run, the wallet's own HTTP 5xx) or with an answer that may "
     "stand beside a transaction", RESUME,
     lambda f: _open(f) and (_no_answer(f) or _stands(f))),
    ("No transaction, its quote open, and the wallet holds an unsent payment for it (or listed "
     "one and cannot be asked now)", RESUME,
     lambda f: _open(f) and (f["now"] == payment.LISTS_UNSENT or (
         _listed(f) == "unsent" and f["now"] == payment.LISTS_UNKNOWN))),
    ("No transaction, its quote over, and the wallet holds an unsent payment for it", STOP,
     lambda f: not _open(f) and f["now"] == payment.LISTS_UNSENT),
    ("No transaction, its quote over, the wallet's answer may stand beside a transaction (an "
     "error or a success that gives no usable transaction, but names one, gives its bytes or says how one was "
     "sent; the review-actions error; a timeout, HTTP 408), and the wallet lists nothing or cannot be asked", STOP, _stands),
    ("No transaction, its quote over, and the wallet listed an unsent payment and cannot be "
     "asked now", STOP,
     lambda f: not _open(f) and _listed(f) == "unsent" and f["now"] == payment.LISTS_UNKNOWN),
    ("No transaction, and the wallet (read as deep as it allows) lists nothing for it, and: "
     "the call was refused or never reached the wallet; or the wallet once listed a payment "
     "it did not send and lists it no longer; or the quote ended 15 minutes ago or more", IGNORE,
     lambda f: f["now"] == payment.LISTS_NOTHING and (
         not _no_answer(f) or _listed(f) is not None or _late(f))),
    ("No transaction, its quote ended less than 15 minutes ago, the call ended with no answer, "
     "and the wallet lists nothing or cannot be asked", WAIT,
     lambda f: _no_answer(f) and not _late(f)),
    ("No transaction, the call never reached the wallet, and the wallet cannot be asked now", IGNORE,
     lambda f: f["call"] == "unreachable"),
    ("No transaction, the call was refused, and the wallet cannot be asked now", STOP,
     lambda f: f["call"] == "refused"),
    ("No transaction, its quote ended 15 minutes ago or more, the call ended with no answer, "
     "and the wallet cannot be asked now", STOP,
     lambda f: True),
]
CLOSES = TABLE[18][0]          # the row whose record is closed as no-payment-found


def _expected(f):
    for label, answer, matches in TABLE:
        if matches(f):
            return label, answer
    raise AssertionError(f"no row for {f}")


# --- a record holding exactly the members a combination names ---

def _build(f) -> dict:
    record = {"request_id": "r1", "url": "https://door.test/x", "method": "POST",
              "identity_key": "02" + "aa" * 32, "satoshis": 5, "server": "https://door.test",
              "locking_script": "76a914" + "22" * 20 + "88ac", "expires_at": EXP,
              "created_at": EXP - 300}
    if f["state"] is not None:
        record["state"] = f["state"]
    if f["payment"]:
        record.update(payment={"transaction": "AQID"}, txid=TXID)
    if f["wallet"]:
        record["wallet_answer"] = f["wallet"][0]
        if f["wallet"][0] == "found":
            record.update(wallet_status=f["wallet"][1], txid=f["wallet"][2])
    if f["call"]:
        record["wallet_call"] = f["call"]
    if f["sends"]:
        record["sends"] = f["sends"]
    if f["refund"]:
        record["response"] = {"status": 200, "headers": {}, "body": ""}
        if f["refund"] == "imported":
            record["refund_imported"] = True
        elif f["refund"] == "ungiven":
            record["ungiven"] = {"status": 200, "headers": {}, "body": "", "recovered": None}
    if f["undelivered"]:
        record = {"UNDELIVERED": "Your wallet made payment ...", **record}
    if f["bought_again"]:
        record["bought_again_at"] = EXP - 5
    if f["closed"]:
        record["closed_at"] = EXP - 5
    if f["slot"] == "stored":
        record["upload"] = {"stored_at": EXP - 200, "hosted_until": EXP * 9}
    elif f["slot"] == "none":
        record["upload"] = {"file": "/f"}
    elif f["slot"]:
        record["upload"] = {"uploadURL": "https://storage.test/b/k", "expires_at":
                            EXP * 9 if f["slot"] == "live" else EXP - 200}
    return record


def _combinations():
    names = list(AXES)
    for values in itertools.product(*AXES.values()):
        yield dict(zip(names, values))


def test_every_state_has_one_answer_from_the_table():
    counts = {"generated": 0, "impossible": 0, "asserted": 0}
    by_family = {reason: 0 for reason, _ in IMPOSSIBLE}
    by_row = {label: 0 for label, _, _ in TABLE}
    for f in _combinations():
        counts["generated"] += 1
        family = next((reason for reason, never in IMPOSSIBLE if never(f)), None)
        if family:
            by_family[family] += 1
            counts["impossible"] += 1
            continue
        asked = []

        def lists_now(f=f):
            asked.append(1)
            return f["now"]

        got = payment.earlier_answer(_build(f), NOW[f["clock"]], lists_now)
        label, want = _expected(f)
        assert got[0] == want, (label, f, got)
        assert (got[1] == "no-payment") == (label == CLOSES), (label, f, got)
        assert len(asked) <= 1 and not (asked and f["payment"]), f
        counts["asserted"] += 1
        by_row[label] += 1
    print(counts, by_family, by_row)
    assert counts["generated"] == counts["impossible"] + counts["asserted"]
    assert all(by_row.values()), [label for label, n in by_row.items() if not n]
    assert all(by_family.values()), [reason for reason, n in by_family.items() if not n]


# --- records written by 1.1.7, 1.1.5, 1.1.4 and refund.py, as they wrote them, are rows too ---

def _features(record: dict, clock: str, now: str) -> dict:
    """A record's members, read as the table reads them."""
    answer = record.get("wallet_answer")
    response = record.get("response")
    return {
        "state": record.get("state"), "payment": "payment" in record,
        "wallet": None if answer is None else (answer,) if answer != "found" else (
            answer, record.get("wallet_status"), record.get("txid") or ""),
        "call": record.get("wallet_call"), "sends": record.get("sends", 0),
        "refund": None if response is None else "imported" if record.get(
            "refund_imported") else "saved",
        "undelivered": "UNDELIVERED" in record, "bought_again": "bought_again_at" in record,
        "closed": "closed_at" in record, "slot": None, "clock": clock, "now": now,
    }


BASE_117 = {"request_id": "9f" * 16, "created_at": EXP - 300, "url": "https://door.test/x",
            "method": "POST", "server": "https://door.test", "server_identity_key": "02" + "5e" * 32,
            "identity_key": "02" + "aa" * 32, "expires_at": EXP, "derivationPrefix": "p",
            "derivationSuffix": "s", "satoshis": 462233, "locking_script": "76a914" + "22" * 20
            + "88ac", "headers": {"content-type": "application/json"}, "body": "e30=",
            "body_sha256": "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
            "sign_whole_multipart_content_type": False, "multipart_signing": "off"}
LEGACY = [
    # 1.1.7: a run killed while the wallet was asked (state creating, nothing else).
    ("1.1.7 killed run", dict(BASE_117, state="creating")),
    # 1.1.7: a lost answer, the payment found sent: the 462,233-sat record.
    ("1.1.7 found sent", dict(BASE_117, state="wallet-answer-lost", wallet_answer="found",
                              txid=TXID, wallet_status="unproven",
                              wallet_error="MetaNet Client request to /createAction timed out.")),
    # 1.1.7: the same, its quote over and looked at by 1.1.8 (no first-seen time, the
    # neutral reason).
    ("1.1.7 found sent, looked at after its quote", dict(
        BASE_117, state="wallet-answer-lost", wallet_answer="found", txid=TXID,
        wallet_status="unproven", wallet_seen_at=EXP + 60, UNDELIVERED="said",
        undelivered_why="quote_ended", undelivered_at=EXP + 60)),
    # 1.1.7: a lost answer, nothing found yet; and one whose wallet could not be asked.
    ("1.1.7 not found yet", dict(BASE_117, state="wallet-answer-lost",
                                 wallet_answer="not-found-yet", wallet_error="timed out")),
    ("1.1.7 unavailable", dict(BASE_117, state="wallet-answer-lost",
                               wallet_answer="unavailable", wallet_error="refused")),
    # 1.1.5: a presenting record holding its payment, sent once (test_review_folds).
    ("1.1.5 presenting", {"url": "https://door.test/x", "method": "POST", "txid": TXID,
                          "payment": {"transaction": "AQID"}, "state": "presenting",
                          "expires_at": EXP, "sends": 1, "satoshis": 9,
                          "server": "https://door.test"}),
    ("1.1.5 replayed", {"url": "https://door.test/x", "method": "POST", "txid": TXID,
                        "payment": {"transaction": "AQID"}, "state": "replayed-unconfirmed",
                        "expires_at": EXP, "sends": 1, "recovery_message": "the door answered 409"}),
    # 1.1.4: no state at all.
    ("1.1.4 no state", {"url": "https://door.test/x", "txid": TXID, "expires_at": EXP,
                        "payment": {"transaction": "AQID"}}),
    # 1.1.4: a saved refund (no state, no sends: 1.1.4 counted none).
    ("1.1.4 saved refund", {"url": "https://door.test/x", "txid": TXID, "expires_at": EXP,
                            "payment": {"transaction": "AQID"},
                            "response": {"status": 200, "headers": {}, "body": ""}}),
    # refund.py: a served refund the wallet did not take (save_served_refund).
    ("refund not imported", {"state": "refund-not-imported", "refund_txid": TXID,
                             "satoshis": 5, "identity_key": "02" + "aa" * 32,
                             "url": "https://door.test/x",
                             "response": {"status": 200, "body": ""}}),
]


@pytest.mark.parametrize("name,record", LEGACY, ids=[name for name, _ in LEGACY])
def test_older_records_are_rows_of_the_same_table(name, record):
    for clock, now in itertools.product(NOW, AXES["now"]):
        f = _features(record, clock, now)
        assert not any(never(f) for _, never in IMPOSSIBLE), (name, f)
        label, want = _expected(f)
        got = payment.earlier_answer(dict(record), NOW[clock], lambda: now)
        assert got[0] == want, (name, clock, now, label, got)


# --- README's table is this table ---

def test_the_readme_table_is_this_table():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    section = readme.split("### One request, one payment", 1)[1].split("\n### ", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("| ")][1:]
    cells = [[cell.strip() for cell in row.strip("|").split(" | ")] for row in rows]
    assert [(cell[0], cell[1]) for cell in cells] == [
        (label, f"**{answer.upper()}**") for label, answer, _ in TABLE]
    assert re.search(r"15 minutes", section) and "--pay-again" in section


def test_a_1_1_7_found_sent_record_gets_no_first_seen_time_and_the_neutral_reason(monkeypatch):
    """neon 8 Fix 3: a 1.1.8 look after the quote at a record 1.1.7 found sent."""
    record = dict(dict(LEGACY)["1.1.7 found sent"])
    monkeypatch.setattr(payment.time, "time", lambda: EXP + 60)
    monkeypatch.setattr(payment, "scan_actions_paying", lambda *a, **k: (
        [{"txid": TXID, "status": "unproven"}], 1, 1))
    assert payment._wallet_lists(record, 50)[0] == payment.LISTS_SENT
    assert "wallet_sent_seen_at" not in record
    assert payment._ended_why(record) == "quote_ended"
