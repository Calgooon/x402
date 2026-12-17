"""Two rules held over EVERY ending of `pay`, not one case at a time.

RULE 1: an ending whose record keeps a refund link (``claim_id``, ``owed_url``) names
it in both places a caller reads: the data channel (stdout, the ``refund_links``
field, on an answer and on a stop's error object) and the message (1.1.8's routes
line).  RULE 2: no ending exits non-zero after returning the answer when a plain
`pay` run next would pay again.

One table: every row of ``payment_status.STATUS_ANSWERS`` (and the guard's stops on a
later `pay`), each with no ``refund_owed``, one paid when asked and one not paid,
through both entry points.  For each the test records the exit code, whether the
answer was returned, where the record is afterwards and what a plain `pay` run next
does, and holds both rules.  A row of the code's table with no row here fails.

The same faked door as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import json
import re

import pytest

from lib import payment, payment_status
from test_payment_status import (JOB, NOT_KNOWN, RECEIPT, SERVED, SERVER, TXID, URL, _closed,
                                 _open, answer, door)  # noqa: F401  (the fixture)
from test_payment_status_fold import OWED, OWED_LINK, UNKEPT, UNSETTLED
from test_reviewed_sequences import _helpers


def _main(monkeypatch, entry: str, *argv) -> int:
    """Run an entry point as its process runs: brc31_helpers.py's ``run`` (its stop
    printed as the JSON error object), cli.py's ``main``.  The exit code."""
    import sys
    if entry == "cli":
        import cli
        monkeypatch.setattr(sys, "argv", ["cli.py", *argv])
        return cli.main()
    monkeypatch.setattr(sys, "argv", ["brc31_helpers.py", *argv])
    helpers = _helpers()
    try:
        if hasattr(helpers, "run"):
            helpers.run()
        else:                       # before 1.1.9's fold: its __main__ block, as it ran
            try:
                helpers.main()
            except SystemExit:
                raise
            except Exception as e:
                helpers.data({"error": type(e).__name__, "message": str(e)})
                sys.exit(1)
    except SystemExit as exc:
        return exc.code or 0
    return 0

BODY = '{"input": "hello"}'
SLOW = {"Retry-After": "600"}
OWED_503 = {"txid": TXID, "state": "owed", "retryable": True}
UNAVAILABLE = {"txid": TXID, "state": "unavailable", "retryable": True}


def _with(body: dict, owed: str) -> dict:
    return dict(body, refund_owed=OWED) if owed != "none" else body


def _first_unkept(door, owed):
    """A first `pay` the door answers served, no answer kept (the record closes)."""
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(200, _with(UNKEPT, owed)))
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}) if owed == "paid"
                     else UNSETTLED)
    with pytest.raises(payment.PaymentError):
        payment.paid_request("POST", URL, body=BODY)


def _first_open(door, owed):
    """A first `pay` whose questions run out: the record is left open."""
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.extend([answer(503, _with(OWED_503, owed), headers=SLOW)] * 30)
    with pytest.raises(payment.PaymentError):
        payment.paid_request("POST", URL, body=BODY)
    door.status[:] = []
    door.owed[:] = []


# Each row: (the door's answers to the route on the run under test, given the refund_owed
# variant), and a first run before it (the guard's rows).  ``covers`` is the row of
# STATUS_ANSWERS (or the guard's stop) it stands for.
ROWS = {
    "served with answer": dict(
        covers="`served` with `answer`",
        status=lambda o: [answer(200, _with(SERVED, o))]),
    "served, not kept": dict(
        covers="`served`, `answer_kept: false`",
        status=lambda o: [answer(200, _with(UNKEPT, o))]),
    "job": dict(
        covers="`job`",
        status=lambda o: [answer(200, _with(JOB, o))]),
    "unconfirmed": dict(
        covers="`unconfirmed`",
        status=lambda o: [answer(200, _with({"txid": TXID, "state": "unconfirmed",
                                             "present_again": True}, o))],
        paid=[answer(200, {"ok": "presented again"})]),
    "refunded": dict(
        covers="`refunded`",
        status=lambda o: [answer(200, _with({"txid": TXID, "state": "refunded",
                                             "refund": RECEIPT}, o))]),
    "owed": dict(
        covers="`owed` (503), `refund_pending: true`, or `unavailable` (503)",
        status=lambda o: [answer(503, _with(OWED_503, o), headers=SLOW)] * 30),
    "not_credited": dict(
        covers="`not_credited`",
        status=lambda o: [answer(200, _with({"txid": TXID, "state": "not_credited",
                                             "detail": "nothing was taken"}, o))]),
    "not_known twice": dict(
        covers="404 whose signed body says `state: \"not_known\"`",
        status=lambda o: [answer(404, _with(NOT_KNOWN, o))] * 2),
    "route absent": dict(
        covers="Any other signed 404 (no `state`)",
        status=lambda o: [answer(404, {"error": "not found"})]),
    "no signed answer": dict(
        covers="No signed answer (none, unsigned, or signed by a key other than the door's "
               "that was paid)",
        status=lambda o: [answer(200, _with(SERVED, o), signed=False)] * 30),
    "unknown state": dict(
        covers="A state this helper does not know, a field in a form it does not read, an "
               "answer that does not name this txid, a link to another host or not printable "
               "ASCII",
        status=lambda o: [answer(200, _with({"txid": TXID, "state": "pondering"}, o))]),
    "bounds run out": dict(
        covers="The bounds run out (20 questions or 600 seconds in one run; a `Retry-After` "
               "longer than 60 s waits 60 s)",
        status=lambda o: [answer(503, _with(UNAVAILABLE, o), headers=SLOW)] * 30),
    "guard: served, not kept": dict(
        covers="guard: served-not-kept", first=_first_unkept, status=lambda o: []),
    "guard: open, asked again, answered": dict(
        covers="guard: an open record asked again", first=_first_open,
        status=lambda o: [answer(200, _with(SERVED, o))]),
    "guard: open, asked again, runs out": dict(
        covers="guard: an open record asked again", first=_first_open,
        status=lambda o: [answer(503, _with(OWED_503, o), headers=SLOW)] * 30),
}
GUARD_STOPS = ("guard: served-not-kept", "guard: an open record asked again")
# What each row ends as, whatever the refund_owed beside it and through either entry
# point: (exit code, the answer returned, the record afterwards, a plain `pay` next).
ANSWERED = (0, True, "closed delivered", "pays")
OPEN = (1, False, "open presenting", "no payment")
UNKEPT_STOP = (1, False, "closed served-not-kept", "no payment")
AS_1_1_8 = (1, False, "open replayed-unconfirmed", "no payment")
EXPECTED = {
    "served with answer": ANSWERED, "served, not kept": UNKEPT_STOP, "job": ANSWERED,
    "unconfirmed": ANSWERED, "refunded": (1, False, "closed refunded", "pays"),
    "owed": OPEN, "not_credited": (1, False, "closed not-credited", "pays"),
    "not_known twice": AS_1_1_8, "route absent": AS_1_1_8, "no signed answer": OPEN,
    "unknown state": OPEN, "bounds run out": OPEN, "guard: served, not kept": UNKEPT_STOP,
    "guard: open, asked again, answered": ANSWERED, "guard: open, asked again, runs out": OPEN,
}
OWED_VARIANTS = ("none", "paid", "unpaid")


def test_every_ending_of_the_code_has_a_row():
    """A new row of STATUS_ANSWERS (an ending added later) with no row here fails."""
    assert set(EXPECTED) == set(ROWS)
    covered = {row["covers"] for row in ROWS.values()}
    assert covered == {row[0] for row in payment_status.STATUS_ANSWERS} | set(GUARD_STOPS)


def _documents(text: str) -> list:
    """Every JSON value printed on stdout, in order."""
    decoder, found, at = json.JSONDecoder(), [], 0
    while at < len(text):
        if text[at].isspace():
            at += 1
            continue
        try:
            value, at = decoder.raw_decode(text, at)
        except ValueError:
            at = text.index("\n", at) + 1 if "\n" in text[at:] else len(text)
            continue
        found.append(value)
    return found


def _ending(entry: str, code: int, out: str, err: str) -> dict:
    """What the caller of ``entry`` saw: the answer (or not), the refund_links field and
    the message."""
    docs = [d for d in _documents(out) if isinstance(d, dict)]
    links = {}
    for doc in docs:
        links.update(doc.get("refund_links") or {})
        links.update((doc.get("payment") or {}).get("refund_links") or {})
    if entry == "helpers":
        (doc,) = docs
        answered = "error" not in doc and doc.get("status", 999) < 400
        message = doc.get("message") or (doc.get("payment") or {}).get("message") or ""
    else:
        said = re.search(r"Response: (\d+) signed", err)
        answered = bool(said) and int(said.group(1)) < 400
        message = err + "".join(str((d.get("payment") or {}).get("message", "")) for d in docs)
    return {"exit": code, "answered": answered, "links": links, "message": message}


def _record():
    """Where the record is after the run, and the refund links it keeps."""
    found = [("open", r) for r in _open(None) if r.get("txid") == TXID] + [
        ("closed", r) for r in _closed(None) if r.get("txid") == TXID]
    assert len(found) == 1
    where, record = found[0]
    routes = record.get("door_routes") or {}
    return f"{where} {record.get('state')}", {k: v for k, v in routes.items()
                                              if k in ("claim_id", "owed_url")}


def _next_plain_pay(door) -> str:
    """A plain `pay` of the same request, run next: does it pay?"""
    before = len(door.actions)
    door.quotes = 1
    door.txids.append("34" * 32)
    door.paid.append(answer(200, {"ok": "bought again"}))
    door.status[:] = [answer(503, OWED_503, headers=SLOW)] * 30
    try:
        payment.paid_request("POST", URL, body=BODY)
    except payment.PaymentError:
        pass
    return "pays" if len(door.actions) > before else "no payment"


CASES = [(row, owed, entry) for row in ROWS for owed in OWED_VARIANTS
         for entry in ("helpers", "cli")]


@pytest.mark.parametrize("row,owed,entry", CASES)
def test_every_ending_names_its_refund_links_and_never_invites_a_second_purchase(
        door, monkeypatch, capsys, row, owed, entry):
    spec = ROWS[row]
    if "first" in spec:
        spec["first"](door, owed)
    else:
        door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.paid.extend(spec.get("paid", []))
    door.status.extend(spec["status"](owed))
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}) if owed == "paid"
                     else UNSETTLED)
    capsys.readouterr()
    code = _main(monkeypatch, entry, "pay", "POST", URL, BODY)
    captured = capsys.readouterr()
    seen = _ending(entry, code, captured.out, captured.err)
    where, kept = _record()
    then = _next_plain_pay(door)
    facts = (row, owed, entry, seen["exit"], seen["answered"], where, then)
    # RULE 2: never a non-zero exit after the answer when a plain `pay` next would pay.
    assert not (seen["exit"] != 0 and seen["answered"] and then == "pays"), facts
    # RULE 1: a refund link the record keeps is on stdout, in the one field, and in the
    # message.
    for key, value in kept.items():
        assert seen["links"].get(key) == value, facts
        assert value in seen["message"], facts
    # And a non-zero exit only where the next plain `pay` stops, or nothing was taken,
    # or it was refunded.
    if seen["exit"] != 0 and then == "pays":
        assert where in ("closed not-credited", "closed refunded"), facts
    assert (seen["exit"], seen["answered"], where, then) == EXPECTED[row], facts


# --- the same two rules on `retry-payment`, and on a refund the wallet refuses ---------

@pytest.mark.parametrize("entry", ["helpers", "cli"])
def test_retry_payment_s_stop_names_the_refund_link_on_both_channels(
        door, monkeypatch, capsys, entry):
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.extend([answer(503, dict(OWED_503, owed_url=OWED_LINK), headers=SLOW)] * 30)
    with pytest.raises(payment.PaymentError):
        payment.paid_request("POST", URL, body=BODY)
    door.now[0] += 3600
    door.status[:] = [answer(503, OWED_503, headers=SLOW)] * 30
    capsys.readouterr()
    code = _main(monkeypatch, entry, "retry-payment", str(payment.PENDING_DIR / f"{TXID}.json"))
    captured = capsys.readouterr()
    seen = _ending(entry, code, captured.out, captured.err)
    assert code == 1 and seen["links"] == {"owed_url": SERVER + OWED_LINK}
    assert SERVER + OWED_LINK in seen["message"]


def _refusing(monkeypatch):
    from test_payment_status_fold import _refusing_wallet
    _refusing_wallet(monkeypatch)


@pytest.mark.parametrize("entry", ["helpers", "cli"])
def test_a_refund_refused_beside_a_delivered_answer_exits_0_and_names_its_import(
        door, monkeypatch, capsys, entry):
    _refusing(monkeypatch)
    door.paid.append(answer(200, {"ok": True, "refund": RECEIPT}))
    code = _main(monkeypatch, entry, "pay", "POST", URL, BODY)
    captured = capsys.readouterr()
    assert code == 0 and "import-refund" in captured.out + captured.err
    assert '"ok": true' in captured.out.replace('\\"', '"')


def test_served_not_kept_with_a_refund_refused_stays_open_and_a_plain_pay_stops(
        door, monkeypatch):
    _refusing(monkeypatch)
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(200, dict(UNKEPT, refund=RECEIPT)))
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL, body=BODY)
    assert "import-refund" in str(stop.value) and "--pay-again" in str(stop.value)
    (record,) = _open(None)
    assert record["state"] == payment.SERVED_UNKEPT and "response" in record
    assert _next_plain_pay(door) == "no payment"


@pytest.mark.parametrize("entry", ["helpers", "cli"])
def test_an_owed_refund_beside_an_answer_has_its_own_words_never_not_saved(
        door, monkeypatch, capsys, entry):
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(200, dict(SERVED, refund_owed=OWED)))
    door.owed.append(UNSETTLED)
    code = _main(monkeypatch, entry, "pay", "POST", URL, BODY)
    captured = capsys.readouterr()
    assert code == 0 and "did not save the refund" not in captured.err
    assert f"is owed at {SERVER}{OWED_LINK}" in captured.err.replace('"', "")
    assert '"processed": false' in captured.out and SERVER + OWED_LINK in captured.out


# --- the small rules --------------------------------------------------------------------

def test_a_link_longer_than_the_kept_copy_is_asked_whole_and_its_copy_is_marked_cut(
        door, capsys):
    long_link = "/owed/upstream" + TXID + "x" * 400
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(200, dict(SERVED, refund_owed={"claim_id": "c1",
                                                             "owed_url": long_link})))
    door.owed.append(UNSETTLED)
    result = payment.paid_request("POST", URL, body=BODY)
    assert door.asked(SERVER + long_link)                      # the whole link, asked
    assert [r[1] for r in door.requests if "/owed/" in r[1]] == [SERVER + long_link]
    assert result.refund_result["owed_url"] == SERVER + long_link
    (record,) = _closed(None)
    kept = record["door_routes"]["owed_url"]
    assert kept.endswith(payment.CUT_MARK) and kept.startswith(SERVER + long_link[:200])
    assert result.refund_links["owed_url"] == kept


def test_a_signed_not_known_that_names_no_txid_is_not_read(door):
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(404, {"state": "not_known"}))
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL, body=BODY)
    assert "does not read" in str(stop.value) and len(door.asked()) == 1
    assert _open(None)[0]["state"] == "presenting"


def test_import_refund_on_a_closed_record_with_no_answer_stops_with_words(door):
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(200, UNKEPT))
    with pytest.raises(payment.PaymentError):
        payment.paid_request("POST", URL, body=BODY)
    closed = payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"
    with pytest.raises(payment.PaymentError) as stop:
        payment.import_refund(closed)
    assert "holds no saved answer" in str(stop.value) and "served-not-kept" in str(stop.value)


def test_a_closed_served_not_kept_record_is_pruned_at_30_days_by_the_next_pay(door):
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(200, UNKEPT))
    with pytest.raises(payment.PaymentError):
        payment.paid_request("POST", URL, body=BODY)
    assert _next_plain_pay(door) == "no payment"                # inside the 30 days
    door.now[0] += payment.CLOSED_RETENTION_SECONDS + 1
    assert _next_plain_pay(door) == "pays"
    assert [r for r in _closed(None) if r.get("txid") == TXID] == []
