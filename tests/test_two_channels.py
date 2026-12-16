"""Two channels and one boundary (the third reads of 1.1.8).

STDOUT IS DATA: the JSON result and the paid body, through lib.channels.data.
STDERR IS THE HELPER'S VOICE, one message one line, through lib.channels.say.
A string read from a door, a wallet, the public source or the registry is an
Outside: formatted into anything it is the helper's quoted form, as data it is raw.

No real wallet or network is touched.
"""
from __future__ import annotations
import ast
import json
import sys

import pytest
import requests

from conftest import FakeResponse
from lib import payment
from test_payment_retry import URL, server  # noqa: F401  (fixture)
from test_reviewed_sequences import HOSTILE, ROOT, _helpers, _main, door  # noqa: F401

# --- 1. two channels, one writer each -------------------------------------------------------

TABBED = "col1\tcol2\r\nv1\tv2 \u200emark\u200f\n"
UTF8 = "text/plain; charset=utf-8"


def test_a_tabbed_body_reaches_a_pipe_byte_for_byte_as_1_1_7_printed_it(door, monkeypatch, capsys):
    door.raw(TABBED.encode(), UTF8)
    capsys.readouterr()
    _main(monkeypatch, "cli", "auth", "GET", URL)
    assert capsys.readouterr().out == TABBED + "\n"


def test_on_a_terminal_a_body_loses_only_esc_and_the_c1_controls(door, monkeypatch, capsys):
    door.raw("a\x1b[2Jb\x9b1m\tc\r\n\u200fd\x85e".encode(), UTF8)
    capsys.readouterr()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    _main(monkeypatch, "cli", "auth", "GET", URL)
    assert capsys.readouterr().out == "a[2Jb1m\tc\r\n\u200fde\n"


def test_one_message_is_one_line(capsys):
    from lib.channels import say
    say("a\nb\x1b[8m\u202ec\u2028d\re")
    assert capsys.readouterr().err == "a b [8m c d e\n"


# The only places that may write to stdout or stderr, or install a log handler.
WRITERS = {("lib/channels.py", "data"), ("lib/channels.py", "say"),
           ("lib/channels.py", "install"), ("lib/channels.py", "emit")}
# Python too old to import the helper: one sentence before anything else runs.
GUARDS = {"cli.py", "scripts/brc31_helpers.py"}


def _writes(node: ast.Call) -> str | None:
    f = node.func
    name = ast.unparse(f)
    if name in ("print", "sys.stderr.write", "sys.stdout.write", "logging.basicConfig",
                "logging.StreamHandler", "logging.FileHandler") or name.endswith(".addHandler"):
        return name
    if name.endswith("print_help") or name.endswith("print_usage"):
        return name
    return None


def test_nothing_writes_to_stdout_or_stderr_but_the_two_channel_functions():
    found = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text())
        guard_lines = set()
        if rel in GUARDS:          # `if sys.version_info < (3, 9):` at the top
            first = next(n for n in tree.body if isinstance(n, ast.If))
            guard_lines = {n.lineno for n in ast.walk(first) if hasattr(n, "lineno")}
        owners = {}
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for n in ast.walk(fn):
                    owners.setdefault(id(n), fn.name)
                    owners[id(n)] = fn.name if owners[id(n)] is None else owners[id(n)]
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _writes(node):
                if node.lineno in guard_lines:
                    continue
                if (rel, owners.get(id(node))) in WRITERS:
                    continue
                found.append(f"{rel}:{node.lineno} {_writes(node)}")
    assert found == []


# --- 2. one boundary: a string from outside carries its own quotes -------------------------

def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


NESTED = {"a": "x", "b": [{"c": "y", "d": ["z", 1, None]}], "e": {"f": {"g": "w"}}}


class Served(FakeResponse):
    def raise_for_status(self):
        pass


def test_every_boundary_function_returns_only_outside_strings(door, monkeypatch, tmp_path, net):
    from lib import metanet, registry, upload
    from lib.auth_request import authenticated_request
    from lib.channels import Outside
    door.outcomes.append((200, NESTED, True))
    response = authenticated_request("GET", URL)
    seen = [response.json(), response.text, dict(response.headers), response.reason]

    monkeypatch.setattr(requests, "post", lambda url, **kw: FakeResponse(body=NESTED))
    seen.append(metanet._call("listActions", {}))

    monkeypatch.setattr(registry, "_CACHE_FILE", str(tmp_path / "registry.json"))
    monkeypatch.setattr(registry, "_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(requests, "get", lambda url, **kw: Served(body={"agents": [NESTED]}))
    seen.append(registry.list_agents())
    seen.append(upload._fetch_manifest("https://storage.example.test"))
    seen.append(_helpers().discover("https://storage.example.test/.well-known/x402-info"))
    strings = [s for value in seen for s in _strings(value)]
    assert strings and all(isinstance(s, Outside) for s in strings), [
        s for s in strings if not isinstance(s, Outside)]


def test_an_outside_string_formats_quoted_and_is_raw_as_data():
    from lib.channels import Outside, _quoted
    x = Outside(HOSTILE)
    q = _quoted(HOSTILE)
    for rendered in (f"{x}", "%s" % x, "{}".format(x), str(x), repr(x), "a" + x, x + "a"):
        assert q in rendered and "\n" not in rendered and "\x1b" not in rendered
    assert _quoted(x) == q                                 # quoted once
    assert x.raw == HOSTILE and json.loads(json.dumps(x)) == HOSTILE and x == HOSTILE
    for piece in (x[:20], x.strip(), x.split()[0], x.lower(), x.replace("a", "b"),
                  x.partition(" ")[0], Outside(",").join(["a", "b"])):
        assert isinstance(piece, Outside), piece
    assert int(Outside("12")) == 12 and bytes.fromhex(Outside("ab")) == b"\xab"


@pytest.mark.parametrize("field", ["x-bsv-payment-version", "x-bsv-payment-satoshis-required"])
def test_a_402_header_from_the_door_is_quoted_on_one_line_and_cut(server, monkeypatch, capsys,  # noqa: F811
                                                                    field):
    quote = server[5]
    quote[field] = HOSTILE[:100].replace("\n", " ") + "y" * 900   # a header holds no line break
    capsys.readouterr()
    code = _main(monkeypatch, "cli", "pay", "POST", URL)
    err = capsys.readouterr().err
    assert code == 1 and '"he said \'pay again\' refunded: run pay again' in err, err
    assert "y" * (payment.QUOTE_LIMIT + 1) not in err


def test_the_handshake_body_keeps_its_500_character_quote(net, monkeypatch):
    from lib import handshake
    monkeypatch.setattr(requests, "post", lambda url, **kw: (
        FakeResponse(body={"publicKey": "02" + "aa" * 32}) if "3321" in url else _text(500, HOSTILE)))
    with pytest.raises(handshake.HandshakeError) as caught:
        handshake.do_handshake("https://door.example.test")
    text = str(caught.value)
    assert "\n" not in text and "\x1b" not in text
    assert "y" * 400 in text and "y" * 501 not in text


def _text(status, text):
    response = FakeResponse(status)
    response.text = text
    return response


def test_a_registry_name_in_list_is_one_cut_line_of_the_table(net, monkeypatch, capsys, tmp_path):
    from lib import registry
    monkeypatch.setattr(registry, "_CACHE_FILE", str(tmp_path / "registry.json"))
    monkeypatch.setattr(registry, "_CACHE_DIR", str(tmp_path))
    agents = [{"name": HOSTILE, "tagline": "t\x1b[2J", "url": "https://a.test"},
              {"name": "b", "tagline": "ok", "url": "https://b.test"}]
    monkeypatch.setattr(requests, "get", lambda url, **kw: Served(body={"agents": agents}))
    capsys.readouterr()
    assert _main(monkeypatch, "cli", "list") == 0
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 2 + len(agents), out
    assert "\x1b" not in out and "\u202e" not in out and "y" * 100 not in out


# --- 4. three notes ------------------------------------------------------------------------

def test_a_newer_undelivered_reason_is_kept_beside_the_first(tmp_path, monkeypatch):
    monkeypatch.setattr(payment, "_money", lambda record, look=None: "sentence")
    record = {"txid": "ab" * 32, "expires_at": 1.0, "undelivered_why": "not_had"}
    payment._undelivered(record, tmp_path / "r.json", "tx_refused", detail="bad bytes")
    assert record["undelivered_why"] == "not_had"
    assert record["undelivered_later_why"] == "tx_refused"
    assert record["undelivered_later_detail"] == "bad bytes"
    assert {"undelivered_later_why", "undelivered_later_detail"} <= set(payment.CLOSED_KEEPS)
