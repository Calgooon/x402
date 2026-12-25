"""Two rules held over EVERY ending of `pay`, not one case at a time.

RULE 1: every ending carries the refund links (``claim_id``, ``owed_url``) that are
still owed, in both places a caller reads: the data channel (stdout, the
``refund_links`` field, on an answer and on a stop's error object) and the message
(1.1.8's routes line).  Those are the links the record keeps: every link an open
record was given; once the door's final word has come, only the links that word named
(a ``refund_owed`` beside it among them), none from an earlier answer that was not
final.  RULE 2: no ending exits non-zero after returning the answer when a plain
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
import logging
import re

import pytest
import requests

from conftest import FileResponse
from lib import payment, payment_status
from test_payment_status import (JOB, NOT_KNOWN, RECEIPT, SERVED, SERVER, TXID, URL, _closed,
                                 _open, answer, door)  # noqa: F401  (the fixture)
from test_payment_status_fold import OWED, OWED_LINK, UNKEPT, UNSETTLED
from test_reviewed_sequences import _helpers


def _main(monkeypatch, entry: str, *argv) -> int:
    """Run an entry point as its process runs: brc31_helpers.py's ``run`` (its stop
    printed as the JSON error object), cli.py's ``main``.  The exit code."""
    import sys
    if entry in ("cli", "cli -v"):
        import cli
        monkeypatch.setattr(sys, "argv", ["cli.py", *entry.split()[1:], *argv])
        level = logging.getLogger().level
        try:
            return cli.main()
        finally:
            logging.getLogger().setLevel(level)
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


def _plain(door) -> bool:
    """A plain run of the command's request (no flag): True when it stopped."""
    from lib.upload import UploadError
    try:
        door.plain()
    except (payment.PaymentError, UploadError):
        return True
    return False


def _first_unkept(door, owed):
    """A first run the door answers served, no answer kept (the record closes)."""
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.append(answer(200, _with(UNKEPT, owed)))
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}) if owed == "paid"
                     else UNSETTLED)
    assert _plain(door)


def _first_open(door, owed):
    """A first run whose questions run out: the record is left open."""
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.extend([answer(503, _with(OWED_503, owed), headers=SLOW)] * 30)
    assert _plain(door)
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
    "not_known": dict(
        covers="404 whose signed body says `state: \"not_known\"`",
        status=lambda o: [answer(404, _with(NOT_KNOWN, o))] * 30,
        paid=[answer(409, {"code": "ERR_PAYMENT_REPLAYED"})]),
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
# The endings only `upload` has, once the payment was answered.  ``put``: what storage
# does; ``place``: what the paid answer says of the file's place; ``get``: what a GET of an
# address answers; ``ends``: how it ends (UPLOAD_ENDS).
SLOT = "https://storage.example.test/bucket/cdn/id1"
SIGNED = "5ec7e7"                               # the signature of every place, never said
LIVE = SLOT + "?X-Amz-Signature=" + SIGNED
EXPIRED = LIVE + "&X-Amz-Date=19700101T000000Z&X-Amz-Expires=60"
UPLOAD_ROWS = {
    f"upload: {name}": dict(covers="upload", status=lambda o: [answer(200, _with(SERVED, o))],
                            **spec)
    for name, spec in {
        "storage's connection drops": dict(put=requests.ConnectionError("dropped")),
        "storage does not answer in time": dict(put=requests.Timeout("timed out")),
        "interrupted while sending": dict(put=KeyboardInterrupt()),
        "storage refuses the file": dict(put=503),
        "storage names another address": dict(put=302),
        "the answer names no place": dict(place={"status": "success"}, ends="no place"),
        "the answer is no object": dict(place="stored", ends="no place"),
        "the place has expired": dict(put=403, place={"uploadURL": EXPIRED}, ends="expired"),
        "the hosting paid for has ended": dict(put=403, ends="expired", place={
            "uploadURL": LIVE, "requiredHeaders": {
                "x-amz-meta-custom-time": "1970-01-01T00:10:00.000Z"}}),
        "the place has expired, the file there": dict(
            put=requests.Timeout("timed out"), place={"uploadURL": EXPIRED},
            get={SLOT: FileResponse(b"hello")}, ends="given"),
        "interrupted reading the manifest": dict(
            get={SERVER + "/.well-known/x402-info": KeyboardInterrupt()}, ends="interrupted"),
        "interrupted checking the address": dict(get={SLOT: KeyboardInterrupt()},
                                                 ends="interrupted"),
        "stored": dict(get={SLOT: 200}, ends="given"),
    }.items()}
ROWS.update(UPLOAD_ROWS)
GUARD_STOPS = ("guard: served-not-kept", "guard: an open record asked again")
# What each row ends as, whatever the refund_owed beside it and through either entry
# point: (exit code, the answer returned, the record afterwards, a plain `pay` next).
ANSWERED = (0, True, "closed delivered", "pays")
OPEN = (1, False, "open presenting", "no payment")
UNKEPT_STOP = (1, False, "closed served-not-kept", "no payment")
AS_1_1_8 = (1, False, "open replayed-unconfirmed", "no payment")
UPLOAD_ENDS = {
    # The place lives: the next plain `upload` sends the file there.
    "live": (1, False, "closed delivered", "no payment"),
    # The paid answer named none: the next plain `upload` stops.
    "no place": (1, False, "closed delivered", "no payment"),
    # It has expired: the next one is a purchase, and the ending has said so beside the
    # payment already made.
    "expired": (1, False, "closed delivered", "pays"),
    # The file is stored and the run was stopped before its whole result: the next one
    # gives it.
    "interrupted": (0, True, "closed delivered", "no payment"),
    # The result was given: the next one is a purchase, as of any answer.
    "given": ANSWERED,
}
EXPECTED = {
    "served with answer": ANSWERED, "served, not kept": UNKEPT_STOP, "job": ANSWERED,
    "unconfirmed": ANSWERED, "refunded": (1, False, "closed refunded", "pays"),
    "owed": OPEN, "not_credited": (1, False, "closed not-credited", "pays"),
    "not_known": OPEN, "route absent": AS_1_1_8, "no signed answer": OPEN,
    "unknown state": OPEN, "bounds run out": OPEN, "guard: served, not kept": UNKEPT_STOP,
    "guard: open, asked again, answered": ANSWERED, "guard: open, asked again, runs out": OPEN,
    **{row: UPLOAD_ENDS[spec.get("ends", "live")] for row, spec in UPLOAD_ROWS.items()},
}
OWED_VARIANTS = ("none", "paid", "unpaid")
# The door's first answer on the run under test, before the 409: not final, and naming a
# refund link (the door's 503 when its wallet server did not confirm the payment).  An
# open record keeps it; the door's final word, naming none, drops it.
EARLIER = answer(503, {"code": "ERR_PAYMENT_UNCONFIRMED", "retryable": True,
                       "claim_id": "earlier" + TXID, "owed_url": "/owed/earlier" + TXID})


# EVERY command of both scripts, by whether it can reach a payment.  A command that can
# is in the table (COMMANDS below runs every ending it can have); one that cannot says
# why.  A command added later and named in neither fails test_every_command_is_named.
PAYING = ("pay", "retry-payment", "upload")
NOT_PAYING = {
    "list": "reads the registry",
    "identity": "asks the wallet its identity key",
    "discover": "reads a door's manifest",
    "handshake": "opens a session",
    "session": "lists or clears sessions",
    "auth": "an authenticated request with no payment (imports a refund a door serves)",
    "retry-upload": "sends a paid upload's file again to the place its payment bought",
    "import-refund": "imports a saved refund: money comes in, none goes out",
    "execute-action": "a wallet action the caller confirmed, with no door and no payment's "
                      "record: every ending of it is in tests/test_action_and_kept_copy.py",
}
# What reaching a payment looks like in a command's code.
PAYS = ("paid_request", "retry_payment", "do_upload", "_pay_from_args")
# brc31_helpers.py's `upload` and `retry-payment` paths, `cli.py upload`: the endings each
# can have.  `retry-payment` is not run through the guard (that is `pay`'s look at earlier
# records), so its rows are STATUS_ANSWERS' rows.
GUARD_ROWS = {row for row, spec in ROWS.items() if "first" in spec}
# Where `upload` ends otherwise than `pay`: a job's acceptance is not an upload's answer
# (no link to PUT the file to), so nothing is returned and the stop says the payment was
# delivered, as 1.1.8 says of any paid /upload answer it cannot use: (exit, answered,
# record, next).  Every other row ends as `pay` does.
UPLOAD = {"job": UPLOAD_ENDS["no place"]}


def _commands():
    """Every command of both scripts, read from their dispatch."""
    import ast
    from pathlib import Path
    root = Path(payment.__file__).resolve().parents[1]
    cli_tree = ast.parse((root / "cli.py").read_text())
    found = {"cli": {}, "helpers": {}}
    funcs = {n.name: ast.get_source_segment((root / "cli.py").read_text(), n)
             for n in ast.walk(cli_tree) if isinstance(n, ast.FunctionDef)}
    for node in ast.walk(cli_tree):
        if isinstance(node, ast.Dict) and node.keys and all(
                isinstance(k, ast.Constant) for k in node.keys) and any(
                k.value == "pay" for k in node.keys):
            for key, value in zip(node.keys, node.values):
                found["cli"][key.value] = funcs[value.id]
    text = (root / "scripts" / "brc31_helpers.py").read_text()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare) and getattr(
                node.test.left, "id", None) == "cmd":
            (right,) = node.test.comparators
            names = [right.value] if isinstance(right, ast.Constant) else [
                e.value for e in right.elts]
            branch = "\n".join(ast.get_source_segment(text, b) for b in node.body)
            for name in names:
                found["helpers"][name] = branch
    return found


def test_every_command_is_named_and_every_one_that_can_pay_is_in_the_table():
    """A command that can reach a payment, added later and not in the table, fails."""
    for script, commands in _commands().items():
        assert set(commands) <= set(PAYING) | set(NOT_PAYING), script
        for name, code in commands.items():
            pays = any(word in code for word in PAYS)
            assert pays == (name in PAYING), (script, name)
    assert {command for _, _, _, command in CASES} == set(PAYING)


def test_every_ending_of_the_code_has_a_row():
    """A new row of STATUS_ANSWERS (an ending added later) with no row here fails."""
    assert set(EXPECTED) == set(ROWS)
    covered = {row["covers"] for row in ROWS.values()}
    assert covered == {row[0] for row in payment_status.STATUS_ANSWERS} | set(GUARD_STOPS) | {"upload"}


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
    uploaded = any(d.get("status") == "success" and "publicURL" in d for d in docs)
    if entry == "helpers":
        (doc,) = docs
        answered = uploaded or ("error" not in doc and doc.get("status", 999) < 400)
        message = doc.get("message") or (doc.get("payment") or {}).get("message") or ""
    else:
        said = re.search(r"Response: (\d+) signed", err)
        answered = uploaded or (bool(said) and int(said.group(1)) < 400)
        message = err + "".join(str((d.get("payment") or {}).get("message", "")) +
                                str(d.get("message", "")) for d in docs)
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
    """A plain run of the same request (`pay`, or `upload` for an upload), run next: does
    it pay?"""
    before = len(door.actions)
    door.quotes = 1
    door.txids.append("34" * 32)
    door.paid.append(answer(200, {"ok": "bought again"}))
    door.status[:] = [answer(503, OWED_503, headers=SLOW)] * 30
    if not hasattr(door, "plain"):
        door.plain = lambda: payment.paid_request("POST", URL, body=BODY)
    _plain(door)
    return "pays" if len(door.actions) > before else "no payment"


UPLOADED = {"uploadURL": LIVE, "requiredHeaders": {}, "amount": 5}


class _AsUpload(list):
    """A queue of the door's answers, as a storage door gives them: a paid answer (and a
    kept one) is an upload's answer, its link to PUT the file to."""
    place = UPLOADED

    def pop(self, index=-1):
        status, body, signed, extra = super().pop(index)
        if isinstance(body, dict) and status == 200 and "ok" in body:
            body = UPLOADED
        elif isinstance(body, dict) and isinstance(body.get("answer"), dict):
            body = dict(body, answer={"body": self.place, "status": 200})
        return status, body, signed, extra


def _addresses(monkeypatch, outcomes: dict) -> None:
    """What a GET of each address answers (an error raised, or a status) once the file
    has been sent; until then, and for any other address, the door's fixture answers."""
    from conftest import FakeResponse
    door_get, storage_put, sent = requests.get, requests.put, []

    def put(url, **kwargs):
        sent.append(url)
        return storage_put(url, **kwargs)
    monkeypatch.setattr(requests, "put", put)

    def get(url, **kwargs):
        if not sent or url not in outcomes:
            return door_get(url, **kwargs)
        if isinstance(outcomes[url], BaseException):
            raise outcomes[url]
        outcome = outcomes[url]
        return outcome if isinstance(outcome, FakeResponse) else FakeResponse(outcome)
    monkeypatch.setattr(requests, "get", get)


def _storage(monkeypatch, outcome) -> None:
    """What storage does with the next file: an error raised, or a status answered."""
    from conftest import FakeResponse

    def put(url, **kwargs):
        # As the HTTP library logs every request it makes, at its debug level.
        logging.getLogger("urllib3.connectionpool").debug(
            '%s://%s:%s "%s %s %s" %s %s', "https", "storage", 443, "PUT", url, "HTTP/1.1", 0, 0)
        if isinstance(outcome, BaseException):
            raise outcome
        return FakeResponse(outcome)
    monkeypatch.setattr(requests, "put", put)


def _as_command(command, door, monkeypatch, tmp_path) -> list:
    """Set the door up for ``command``: its plain run, and the argv it is run with."""
    if command == "upload":
        import test_payment_status
        from lib import upload
        monkeypatch.setattr(test_payment_status, "URL", SERVER + "/upload")
        door.paid, door.status = _AsUpload(door.paid), _AsUpload(door.status)
        _storage(monkeypatch, 200)
        stored = tmp_path / "stored.txt"
        stored.write_bytes(b"hello")
        door.plain = lambda: upload.do_upload(str(stored), SERVER, verify=False)
        return ["upload", str(stored), SERVER]
    door.plain = lambda: payment.paid_request("POST", URL, body=BODY)
    if command == "retry-payment":
        return ["retry-payment", str(payment.PENDING_DIR / f"{TXID}.json")]
    return ["pay", "POST", URL, BODY]


def _first_retry(door, owed):
    """The record a `pay` left open, after its quote: `retry-payment` asks the door."""
    _first_open(door, owed)
    (record,) = [r for r in _open(None) if r.get("txid") == TXID]
    door.now[0] = record["expires_at"] + 3600


# `retry-payment` after the quote presents nothing and marks nothing: the record stays
# open as it was, and a plain `pay` stops on it.
RETRY = {"unconfirmed": OPEN, "route absent": OPEN}
CASES = [(row, owed, entry, command) for command in PAYING for row in ROWS
         if not (command == "retry-payment" and row in GUARD_ROWS)
         and not (command != "upload" and row in UPLOAD_ROWS)
         for owed in OWED_VARIANTS for entry in ("helpers", "cli", "cli -v")
         if entry != "cli -v" or owed == "none"]            # every ending once with -v


@pytest.mark.parametrize("row,owed,entry,command", CASES)
def test_every_ending_names_its_refund_links_and_never_invites_a_second_purchase(
        door, monkeypatch, capsys, tmp_path, row, owed, entry, command):
    spec = ROWS[row]
    argv = _as_command(command, door, monkeypatch, tmp_path)
    if command == "retry-payment":
        _first_retry(door, owed)
    elif "first" in spec:
        spec["first"](door, owed)
    if "first" not in spec and command != "retry-payment":
        door.paid.append(EARLIER)
    if "first" not in spec or command == "retry-payment":
        door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.paid.extend(spec.get("paid", []))
    door.status.extend(spec["status"](owed))
    door.owed.append(answer(200, {"settled": True, "refund": RECEIPT}) if owed == "paid"
                     else UNSETTLED)
    if row in UPLOAD_ROWS:
        door.status.place = spec.get("place", UPLOADED)
        _storage(monkeypatch, spec.get("put", 200))
        _addresses(monkeypatch, spec.get("get", {}))
    capsys.readouterr()
    code = _main(monkeypatch, entry, *argv)
    captured = capsys.readouterr()
    seen = _ending(entry, code, captured.out, captured.err)
    where, kept = _record()
    if command == "upload":
        assert SIGNED not in captured.out + captured.err    # the place's signature
    if row in UPLOAD_ROWS and spec.get("ends") != "given":
        # The payment, its record and the next step, on stdout and in the message.
        record = str(payment.PENDING_DIR.parent / "closed" / f"{TXID}.json")
        resend = None if "place" in spec else str(
            payment._recovery_command(record, "retry-upload"))
        last_word = {"no place": "--pay-again", "expired": "a new `upload` is a new purchase"}
        (named,) = [d["upload"] for d in _documents(captured.out) if "upload" in d]
        assert named == {"record": record, "command": resend}
        assert record in seen["message"]
        assert f"payment {TXID}" in seen["message"] or spec.get("ends") == "interrupted"
        assert (resend or last_word[spec["ends"]]) in seen["message"]
        _storage(monkeypatch, 200)
    then = _next_plain_pay(door)
    facts = (command, row, owed, entry, seen["exit"], seen["answered"], where, then)
    # RULE 2: never a non-zero exit after the answer when a plain `pay` next would pay.
    assert not (seen["exit"] != 0 and seen["answered"] and then == "pays"), facts
    # RULE 1: the refund links still owed (the ones the record keeps) are on stdout, in
    # the one field, and in the message; a record closed on a final word that named no
    # refund link carries none.
    for key, value in kept.items():
        assert seen["links"].get(key) == value, facts
        assert value in seen["message"], facts
    if where.startswith("closed") and owed == "none":
        assert seen["links"] == {}, facts
    # The routes line starts as its own sentence.
    assert not re.search(r"[^.!?\s]\s+The door named this request", seen["message"]), facts
    # And a non-zero exit only where the next plain `pay` stops, or nothing was taken,
    # or it was refunded.
    if seen["exit"] != 0 and then == "pays" and row not in {
            "upload": {**UPLOAD, **UPLOAD_ROWS}}.get(command, {}):
        assert where in ("closed not-credited", "closed refunded"), facts
    expected = {"upload": UPLOAD, "retry-payment": RETRY}.get(command, {}).get(row, EXPECTED[row])
    assert (seen["exit"], seen["answered"], where, then) == expected, facts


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
    assert '"ok":true' in captured.out.replace('\\"', '"').replace('": ', '":')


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


@pytest.mark.parametrize("entry", ["helpers", "cli"])
def test_retry_payment_on_another_identity_s_record_names_none_of_its_links(
        door, monkeypatch, capsys, use_wallet, entry):
    door.paid.append(answer(409, {"code": "ERR_PAYMENT_REPLAYED"}))
    door.status.extend([answer(503, dict(OWED_503, owed_url=OWED_LINK), headers=SLOW)] * 30)
    with pytest.raises(payment.PaymentError):
        payment.paid_request("POST", URL, body=BODY)
    use_wallet("http://localhost:3322")
    capsys.readouterr()
    code = _main(monkeypatch, entry, "retry-payment", str(payment.PENDING_DIR / f"{TXID}.json"))
    captured = capsys.readouterr()
    assert code == 1 and "wallet identity that created this payment" in captured.err + captured.out
    assert OWED_LINK not in captured.out + captured.err and door.asked() != []
