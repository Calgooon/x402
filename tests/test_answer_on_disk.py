"""A paid answer in hand is on disk before anything else is asked.

For an `upload` (and for `pay`), on every path a paid answer comes by (the first answer, the
payment route's `served`, an answer given later from the record), the run is ended at EVERY
call it makes after the answer: each wallet call, each request, each write of the result.
The calls are found by wrapping the stand-ins, so a call added later is a case too.  After
each, the plain command run again makes no second payment, the file goes to the place the
first payment bought (the quote over and the door silent by then: only the disk knows it), and every refund receipt is taken in or held by a record that
`import-refund` takes.

The same faked door as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest
import requests

import test_payment_status
from conftest import atomic_tx
from lib import auth_request, payment, session
from lib.refund import parse_refund
from test_paid_upload_unfinished import ENTRIES, KNOWN_HEADERS, Storage, _run, _slot_url
from test_payment_status import KEPT, RECEIPT, SERVER, SERVED, TXID, Door, _open, answer
from test_served_and_given import BESIDE, REPLAYED

LINK_BEEF, LINK_TXID = atomic_tx(b"at the link")
AT_LINK = dict(RECEIPT, transaction=LINK_BEEF, txid=LINK_TXID, satoshis=1)
NAMES = {base64.b64decode(r["transaction"]): r["txid"] for r in (RECEIPT, BESIDE, AT_LINK)}
OWED = {"claim_id": "c1", "owed_url": "/owed/c1"}
PLACE = _slot_url(1000)
PLACED = {"status": "success", "uploadURL": PLACE, "requiredHeaders": KNOWN_HEADERS, "amount": 5}


class Ended(BaseException):
    """The process ends here: no handler of the helper's sees it."""


class Always(list):
    """A queue whose last answer is given for ever."""

    def pop(self, at=0):
        return super().pop(at) if len(self) > 1 else self[0]


class World:
    """One door, wallet and storage; ``stop_at`` the call after the answer that ends the run."""

    def __init__(self, net, patch, folder, command, path, refuses, link):
        folder.mkdir()
        patch.setattr(session, "SESSION_DIR", folder / "sessions")
        if command == "upload":
            patch.setattr(test_payment_status, "URL", SERVER + "/upload")
        self.patch, self.door = patch, Door(net, patch, folder)
        self.storage = Storage(patch)
        file = folder / "report.txt"
        file.write_bytes(b"hello")
        self.url = test_payment_status.URL
        self.argv = (["upload", str(file), SERVER, "60"] if command == "upload"
                     else ["pay", "POST", self.url, "{}"])
        self.refuses, self.offered, self.taken = refuses, [], []
        self.in_hand, self.calls, self.stop_at = False, [], None
        given = dict(PLACED if command == "upload" else KEPT, refund=BESIDE)
        served = dict(SERVED, refund=RECEIPT, refund_owed=OWED,
                      answer={"status": 200, "body": given})
        if path == "served, not kept":
            served = {key: served[key] for key in ("txid", "state", "refund", "refund_owed")}
            served["answer_kept"] = False
        self.door.paid = Always([answer(200, dict(given, refund_owed=OWED)), REPLAYED]
                                if path == "first" else [REPLAYED])
        self.door.status = Always([answer(200, served)])
        self.door.quotes = 99                   # every unpaid request is quoted a price
        self.door.owed = Always([answer(200, {"settled": True, "refund": AT_LINK}) if link == "paid"
                                 else answer(503, {"code": "NOT_YET"})])
        for name in ("post", "get", "put", "request"):
            patch.setattr(requests, name, self._wrap(name, getattr(requests, name)))
        patch.setattr(auth_request, "_call", self._wrap("wallet", auth_request._call))

    def _wrap(self, name, call):
        def wrapped(*args, **kwargs):
            url = str(kwargs.get("url") or args[1 if name == "request" else 0])
            self._called(f"{name} {url[-40:]}")
            if url.endswith("/internalizeAction"):
                txid = NAMES[bytes(kwargs["json"]["tx"])]
                self.offered.append(txid)
                if self.refuses:
                    return type("Refused", (), {"ok": True, "status_code": 200, "text": "{}",
                                                "json": lambda _: {"accepted": False}})()
                self.taken.append(txid)
            result = call(*args, **kwargs)
            if name == "request":
                self.in_hand |= result.status_code == 200 and (
                    url == self.url or b'"served"' in result.content)
            return result
        return wrapped

    def _called(self, what):
        if not self.in_hand:
            return
        self.calls.append(what)
        if self.stop_at == len(self.calls) - 1:
            raise Ended

    def run(self, capsys, entry, stop_at=None, given=False):
        """The command, ended at call ``stop_at`` after the answer (``given``: the answer is
        in the record from the start).  None when it was ended, else (code, stdout, said)."""
        self.in_hand, self.calls, self.stop_at = given, [], stop_at
        with pytest.MonkeyPatch.context() as patch:
            world, stdout = self, sys.stdout

            class Written:
                def __getattr__(self, name):
                    return getattr(stdout, name)

                def write(self, text):
                    world._called("the result is written")
                    return stdout.write(text)
            patch.setattr(sys, "stdout", Written())
            try:
                return _run(patch, capsys, entry, *self.argv)
            except Ended:
                return None

    def goes_silent(self):
        """The quote is over and the door answers nothing about this payment again."""
        self.door.now[0] += payment.QUOTE_WINDOW + 100
        self.door.manifest = None
        self.door.paid = Always([requests.ConnectionError("silent")])
        self.door.status = Always([requests.ConnectionError("silent")])

    def held(self):
        """The receipts some record holds for `import-refund`."""
        found = set()
        for record in _open(None):
            if "response" in record and not record.get("refund_imported"):
                body = json.loads(base64.b64decode(record["response"]["body"]))
                kept = (body.get("answer") or {}).get("body")
                found |= {r.txid for r in map(parse_refund, (body, kept or {})) if r}
        return found


CASES = [(command, path) for command in ("upload", "pay")
         for path in ("first", "route", "given later")] + [("pay", "served, not kept")]


@ENTRIES
@pytest.mark.parametrize("refuses", [True, False], ids=["refused", "taken in"])
@pytest.mark.parametrize("link", ["not paid", "paid"])
@pytest.mark.parametrize("command,path", CASES)
def test_a_run_ended_at_any_call_after_the_answer_goes_on_from_its_payment(
        net, tmp_path, capsys, entry, command, path, link, refuses):
    def world(patch, name):
        made = World(net, patch, tmp_path / name, command, path, refuses, link)
        if path == "given later":               # a run that had the answer and did not give it
            made.run(capsys, entry)
            assert made.calls
            again = len(made.calls)
            made.patch.undo()
            made = World(net, patch, tmp_path / (name + "-later"), command, path, refuses, link)
            assert made.run(capsys, entry, stop_at=again - 1) is None
        return made

    later = path == "given later"
    with pytest.MonkeyPatch.context() as patch:
        whole = world(patch, "whole")
        whole.run(capsys, entry, given=later)
        calls = list(whole.calls)
    assert calls and any("internalize" in call or later for call in calls)
    failed = []
    for at, call in enumerate(calls):
        with pytest.MonkeyPatch.context() as patch:
            this = world(patch, str(at))
            assert this.run(capsys, entry, stop_at=at, given=later) is None
            # The first call after an answer arrives checks its signature: not in hand before.
            if command == "upload" and (at or later):
                this.goes_silent()
            code, out, said = this.run(capsys, entry)
            right = len(this.door.actions) == 1
            if command == "upload":
                right &= code == 0 and out["status"] == "success" and {
                    put[0] for put in this.storage.puts} == {PLACE}
            elif path == "served, not kept":
                right &= code == 1 and "--pay-again" in said
            else:
                right &= code == 0 and KEPT["result"]["title"] in said
            given = {BESIDE["txid"]} if path == "first" else {BESIDE["txid"], RECEIPT["txid"]}
            if path == "served, not kept":
                given = {RECEIPT["txid"]}
            right &= given <= this.held() | set(this.taken)
            if not right:
                failed.append((at, call, len(this.door.actions), code))
    assert not failed, failed


@ENTRIES
@pytest.mark.parametrize("refuses", [True, False], ids=["the first refused", "the first taken in"])
@pytest.mark.parametrize("stopped", ["after the first offer", "at the second offer"])
def test_import_refund_takes_every_receipt_a_stopped_run_left_in_the_record(
        net, tmp_path, monkeypatch, capsys, entry, refuses, stopped):
    """One taken in before the stop is not offered again."""
    this = World(net, monkeypatch, tmp_path / "one", "upload", "route", refuses, "not paid")
    this.run(capsys, entry)
    offers = [at for at, call in enumerate(this.calls) if "internalize" in call]
    this = World(net, monkeypatch, tmp_path / "two", "upload", "route", refuses, "not paid")
    assert this.run(capsys, entry, stop_at=(
        offers[0] + 1 if stopped == "after the first offer" else offers[-1])) is None
    this.refuses, this.stop_at = False, None
    command = ["import-refund", str(payment.PENDING_DIR / f"{TXID}.json")]
    assert _run(monkeypatch, capsys, "helpers", *command)[0] == 0
    assert this.taken == [RECEIPT["txid"], BESIDE["txid"]] and not this.held()
    assert this.offered == [RECEIPT["txid"]] * refuses + this.taken
    this.goes_silent()
    assert this.run(capsys, entry)[0] == 0 and len(this.door.actions) == 1
