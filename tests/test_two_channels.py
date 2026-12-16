"""Two channels and one formatter (the third and fourth reads of 1.1.8).

STDOUT IS DATA: the JSON result and the paid body, through lib.channels.data.
STDERR IS THE HELPER'S VOICE, one message one line, through lib.channels.say.
A message is a literal template and its values (lib.channels.fmt): a number or a
value the helper marked own(...) as it is, every other string quoted.  What the
library reads and returns stays plain str.

No real wallet or network is touched.
"""
from __future__ import annotations
import ast
import json
import logging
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


# --- 2. the voice quotes by default, at the writer -----------------------------------------

def test_fmt_writes_numbers_and_own_values_as_they_are_and_quotes_every_other_string():
    from lib.channels import _quoted, fmt, own
    said = fmt("{} {} {} {} {}", 5, 2.5, own("/the/helper's/path"), HOSTILE, None)
    assert said.startswith("5 2.5 /the/helper's/path ")
    assert _quoted(HOSTILE) in said and '"None"' in said
    assert "\n" not in said and "\x1b" not in said and "y" * (payment.QUOTE_LIMIT + 1) not in said
    assert isinstance(said, own)                       # a sentence from fmt is the helper's
    assert fmt("{}", said) == said                     # and is never quoted again
    with pytest.raises(ValueError):
        fmt("{} {}", 1)


def test_an_exception_s_text_is_quoted_unless_the_helper_made_it_with_fmt():
    from lib.channels import _quoted, fmt
    door = requests.ConnectionError("door\nError: run pay again")
    assert fmt("failed: {}", door) == "failed: " + _quoted(door)
    own_error = payment.PaymentError(fmt("Record {} is gone.", 7))
    assert fmt("Payment error: {}", own_error) == "Payment error: Record 7 is gone."


def test_quoted_is_the_helper_s_form_and_never_quoted_twice():
    from lib.channels import _quoted, fmt, own
    q = _quoted(HOSTILE)
    assert isinstance(q, own) and fmt("{}", q) == q and q.startswith('"he said \'pay again\'')


def test_a_log_record_s_arguments_are_quoted_and_the_record_is_left_as_it_came(capsys):
    from lib.channels import install
    install()
    log = logging.getLogger("lib.test")
    seen = []

    class Keep(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())
    keep = Keep()
    logging.getLogger().addHandler(keep)
    try:
        log.error("Refund %s could not be imported: %d", "zz\nYour wallet took in it", 3)
    finally:
        logging.getLogger().removeHandler(keep)
    assert capsys.readouterr().err == (
        'Refund "zz Your wallet took in it" could not be imported: 3\n')
    assert seen == ["Refund zz\nYour wallet took in it could not be imported: 3"]


def test_a_logged_traceback_is_quoted_on_the_one_line(capsys):
    from lib.channels import install
    install()
    try:
        raise requests.ConnectionError("door\nError: run pay again")
    except requests.ConnectionError:
        logging.getLogger("lib.test").error("Unexpected error", exc_info=True)
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err.startswith('Unexpected error "Traceback (most recent'), err
    assert "door Error: run pay again" in err


def _leaves(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _leaves(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _leaves(v)
    else:
        yield value


NESTED = {"a": "x", "b": [{"c": "y\n", "d": ["z", 1, None]}], "e": {"f": {"g": HOSTILE}}}


class Served(FakeResponse):
    def raise_for_status(self):
        pass


def test_what_the_library_returns_is_plain_str_on_every_leaf(server, monkeypatch, tmp_path):  # noqa: F811
    """The library's public functions return what 4d39fb1 returned: strings as read,
    never a marked or quoted form (a caller builds URLs and compares from them)."""
    from lib import metanet, registry, upload
    seen = []
    server[0].append((200, NESTED, True))
    response = payment.paid_request("POST", URL)               # a paid request, end to end
    seen += [response.json(), dict(response.headers), response.text, response.payment_state]

    monkeypatch.setattr(requests, "post", lambda url, **kw: FakeResponse(body=NESTED))
    seen.append(metanet._call("listActions", {}))
    monkeypatch.setattr(registry, "_CACHE_FILE", str(tmp_path / "registry.json"))
    monkeypatch.setattr(registry, "_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(requests, "get", lambda url, **kw: Served(body={"agents": [
        dict(NESTED, name="n", url="https://n.test")]}))
    seen += [registry.list_agents(), registry.resolve("n/path"), registry.resolve_x402_info("n"),
             upload._fetch_manifest("https://storage.example.test"),
             _helpers().discover("https://storage.example.test/.well-known/x402-info")]
    strings = [leaf for value in seen for leaf in _leaves(value) if isinstance(leaf, str)]
    assert HOSTILE in strings and "y\n" in strings             # as read, not quoted
    assert [s for s in strings if type(s) is not str] == []


# The writers whose first argument is the message's literal template.
TEMPLATED = {"say", "fmt", "print_err", "debug", "info", "warning", "error", "exception",
             "critical"}
LOGGERS = {"log", "logger", "logging"}


def _templated(node: ast.Call) -> str | None:
    f = node.func
    if isinstance(f, ast.Name) and f.id in TEMPLATED - {"debug", "info", "warning", "error",
                                                         "exception", "critical"}:
        return f.id
    if isinstance(f, ast.Attribute) and f.attr in TEMPLATED and (
            f.attr in ("say", "fmt") or getattr(f.value, "id", None) in LOGGERS):
        return ast.unparse(f)
    return None


def _built(node) -> bool:
    """Message text built outside fmt: an f-string, a %, a + of text, or .format."""
    return (isinstance(node, ast.JoinedStr)
            or (isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mod, ast.Add)))
            or (isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "format"))


def _template_faults(rel: str, source: str) -> list[str]:
    faults = []
    tree = ast.parse(source)
    # A writer that takes a template hands its own ``template`` on (cli.print_err, say).
    passes_on = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name in TEMPLATED \
                and fn.args.args and fn.args.args[0].arg == "template":
            passes_on |= {id(n) for n in ast.walk(fn)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _templated(node):
            first = node.args[0] if node.args else None
            if id(node) in passes_on and isinstance(first, ast.Name) and first.id == "template":
                pass
            elif not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                faults.append(f"{rel}:{node.lineno} {_templated(node)}: not a literal template")
            faults += [f"{rel}:{node.lineno} {_templated(node)}: text built outside fmt"
                       for arg in node.args[1:] if _built(arg)]
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "MONEY_CLAUSES"
                                                for t in node.targets):
            for form in ast.walk(node.value):          # every form: a literal or one fmt
                if isinstance(form, ast.Lambda):
                    body = form.body
                    if not ((isinstance(body, ast.Constant) and isinstance(body.value, str))
                            or (isinstance(body, ast.Call)
                                and getattr(body.func, "id", None) == "fmt")):
                        faults.append(f"{rel}:{form.lineno} a registry form not a literal or fmt")
    return faults


def test_every_message_is_a_literal_template_and_its_values():
    found = []
    for path in sorted(ROOT.rglob("*.py")):
        found += _template_faults(path.relative_to(ROOT).as_posix(), path.read_text())
    assert found == []


@pytest.mark.parametrize("line", ['say(f"Refund {x} failed")', 'say("Refund " + x)',
                                  'say("Refund %s" % x)', 'log.error(f"Refund {x}")',
                                  'say("{}", f"Refund {x}")', 'fmt("Refund {}".format(x))'])
def test_the_walk_fails_on_a_message_built_outside_fmt(line):
    source = (ROOT / "lib" / "refund.py").read_text() + "\n\ndef scratch(x):\n    " + line + "\n"
    assert _template_faults("lib/refund.py", source) != []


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
