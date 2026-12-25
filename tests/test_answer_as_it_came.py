"""1.1.13: a paid answer's text is never rewritten.

THE FIRST GIVING is what 1.1.12 printed, byte for byte: `brc31_helpers.py` prints the agent's
own text in ``body``; `cli.py` prints a JSON body spread over lines and any other as it came.
Each expected text below was printed by 1.1.12.  THE KEPT COPY is the text of the ``body``
member of the route's signed answer, cut from that answer as it came; `cli.py` prints it as
it prints a first giving.

The same faked door and wallet as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import json

import pytest
import requests

from lib import payment, payment_status
from test_every_ending import _main
from test_paid_upload_unfinished import ENTRIES
from test_payment_status import RECEIPT, TXID, URL, answer, door  # noqa: F401  (the fixture)
from test_payment_status_fold import _refusing_wallet
from test_served_and_given import PAY, REPLAYED

JSON, TEXT = "application/json", "text/plain; charset=utf-8"
# What the agent answered, its type, the kept copy as the route writes it (None: the route
# keeps no such answer), and what `cli.py` prints for either.
ROWS = {
    "a string of digits": ('"123"', JSON, '"123"', '"123"'),
    "a string": ('"hello"', JSON, '"hello"', '"hello"'),
    "text 1.10": ("1.10", TEXT, "1.10", "1.1"),
    "text 1.50": ("1.50", TEXT, "1.50", "1.5"),
    "text 1e3": ("1e3", TEXT, "1e3", "1000.0"),
    "text true between spaces": ("  true\n", TEXT, "true", "true"),
    "text that is no JSON": ("Hello, world\n", TEXT, None, "Hello, world\n"),
    "a cut JSON": ('{"a": 1', JSON, None, '{"a": 1'),
    "minus zero": ('{"n": -0}', JSON, '{"n":-0}', '{\n  "n": 0\n}'),
    "an escaped slash": (r'{"a": "b\/c"}', JSON, r'{"a":"b\/c"}', '{\n  "a": "b/c"\n}'),
    "a text cut inside a surrogate pair": (
        r'{"a": "cut \ud83d"}', JSON, r'{"a":"cut \ud83d"}', '{\n  "a": "cut \\ud83d"\n}'),
    "a large integer": ('{"n": 123456789012345678901234567890}', JSON,
                        '{"n":123456789012345678901234567890}',
                        '{\n  "n": 123456789012345678901234567890\n}'),
    "a long decimal": ('{"n": 3.141592653589793238462643383279}', JSON,
                       '{"n":3.141592653589793238462643383279}',
                       '{\n  "n": 3.141592653589793\n}'),
    "a member named twice": ('{"a": 1, "a": 2}', JSON, '{"a":1,"a":2}', '{\n  "a": 2\n}'),
    "letters beyond ASCII": ('{"a": "5€ über price 5€"}', JSON, '{"a":"5€ über price 5€"}',
                             '{\n  "a": "5\\u20ac \\u00fcber price 5\\u20ac"\n}'),
    "spaces and trailing zeros": ('{"b": [1, 2.50],\n "a": "x"}', JSON, '{"b":[1,2.50],"a":"x"}',
                                  '{\n  "b": [\n    1,\n    2.5\n  ],\n  "a": "x"\n}'),
}
ROW = pytest.mark.parametrize("row", ROWS)
KEPT_ROW = pytest.mark.parametrize("row", [row for row in ROWS if ROWS[row][2] is not None])


@pytest.fixture
def typed(door, monkeypatch):  # noqa: F811
    """The door, each answer's type read as the HTTP library reads it.  The library's guess
    at an encoding nobody set is wrong for every text here, whichever version is installed:
    a text comes out right only where its encoding is set before it is read."""
    door.type = JSON
    monkeypatch.setattr(requests.Response, "apparent_encoding", "utf-16")

    def request(method, url, **kwargs):
        response = door._request(method, url, **kwargs)
        response.headers["content-type"] = (
            door.type if url == URL and kwargs["headers"].get("x-bsv-payment") else JSON)
        response.encoding = requests.utils.get_encoding_from_headers(response.headers) or "utf-8"
        return response
    monkeypatch.setattr(requests, "request", request)
    return door


def _run(monkeypatch, capsys, entry, *argv):
    """(exit code, stdout as it was written)."""
    capsys.readouterr()
    code = _main(monkeypatch, entry, *argv)
    return code, capsys.readouterr().out


def _served(text: str, more: str = "") -> bytes:
    """The route's answer: the kept body between members that look like it."""
    return (f'{{"body": 0, "answer" : {{"note":{{"body":"]}}\\""}}, "body" :\n {text} , '
            f'"status":200}}, "kept_at":1,"state":"served","txid":"{TXID}"{more}}}').encode()


def _printed(entry: str, said: str, text: str, spread: str) -> bool:
    """The body on stdout: in the script's JSON object, or first and alone."""
    if entry == "helpers":
        return f'\n  "body": {json.dumps(text)}' in said
    return said.startswith(spread + "\n")


@ENTRIES
@ROW
def test_the_first_giving_is_what_1_1_12_printed(typed, monkeypatch, capsys, entry, row):
    sent, typed.type, _, spread = ROWS[row]
    typed.paid.append(answer(200, sent.encode()))
    code, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and _printed(entry, said, sent, spread), said


@ENTRIES
@KEPT_ROW
def test_the_kept_copy_is_the_route_s_own_text(typed, monkeypatch, capsys, entry, row):
    sent, typed.type, kept, spread = ROWS[row]
    typed.paid.append(answer(200, sent.encode()))
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 0
    typed.status.append(answer(200, _served(kept)))
    code, said = _run(monkeypatch, capsys, entry, "retry-payment",
                         str(payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"))
    assert code == 0 and _printed(entry, said, kept, spread), said


@ENTRIES
@KEPT_ROW
def test_a_pay_that_ends_in_the_kept_copy_prints_the_same_text(
        typed, monkeypatch, capsys, entry, row):
    _, _, kept, spread = ROWS[row]
    typed.paid.append(REPLAYED)
    typed.status.append(answer(200, _served(kept)))
    code, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and _printed(entry, said, kept, spread), said


@ENTRIES
def test_a_kept_copy_saved_until_it_is_given_keeps_its_text(typed, monkeypatch, capsys, entry):
    _, _, kept, spread = ROWS["letters beyond ASCII"]
    _refusing_wallet(monkeypatch)
    typed.paid.append(REPLAYED)
    typed.status.append(answer(200, _served(kept, f', "refund": {json.dumps(RECEIPT)}')))
    with monkeypatch.context() as patch:
        def gone(text):
            raise BrokenPipeError()
        patch.setattr("sys.stdout", type("Gone", (), {
            "write": staticmethod(gone), "flush": staticmethod(lambda: None)})())
        assert _main(patch, entry, *PAY) == 1
    code, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 0 and _printed(entry, said, kept, spread), said


@pytest.mark.parametrize("text,member", [
    ('{"answer":{"body":1.10}}', "1.10"), (' { "x":[{}] ,"answer" : { "body" : "a}" } } ', '"a}"'),
    ('{"answer":{"body":1},"answer":{"body":2,"body":[ 3 ]}}', "[ 3 ]"),
    ('{"\\u0061nswer":{"b\\u006fdy":{"body":4}}}', '{"body":4}')])
def test_the_member_cut_is_the_one_a_reader_of_the_json_sees(text, member):
    assert payment_status._member(payment_status._member(text, "answer"), "body") == member
    assert json.loads(member) == json.loads(text)["answer"]["body"]
