"""1.1.6: the multipart signing switch's three states, the one fallback, the
record of how a payment travelled, and the boundary as the reference makes it.

Each state of the switch (off, on, auto) runs against three local stub doors:
one that reads only the media-type form, one that reads only the whole form,
one that reads both.  Every run makes exactly one createAction.  No real
wallet or network is touched.
"""
from __future__ import annotations
import base64
import hashlib
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest
import requests

from lib import auth_request, headers as headers_mod, payment
from lib.headers import filter_signable_headers
from lib.serialize import serialize_request
from test_helper_gaps import helper
from test_payment_retry import TXID, URL, server  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
OK = (200, {"ok": True}, True)
UNSIGNED_401 = (401, {"code": "ERR_AUTH"}, False)
SIGNED_401 = (401, {"code": "ERR_INVALID_AUTH"}, True)
MEDIA, WHOLE = "media-type", "whole"
DOORS = {"media-type door": (MEDIA,), "whole door": (WHOLE,), "both-forms door": (MEDIA, WHOLE)}
BODY = '{"input": "hello"}'


def _forms_of(method, url, sent, data):
    """Which signing forms this request's signature verifies under."""
    signed = bytes.fromhex(sent["x-bsv-auth-signature"])
    plain = {k: v for k, v in sent.items() if not k.startswith("x-bsv-auth-")}
    found = set()
    for form, whole in ((MEDIA, False), (WHOLE, True)):
        payload = serialize_request(base64.b64decode(sent["x-bsv-auth-request-id"]), method,
                                    urlparse(url).path or None, None,
                                    filter_signable_headers(plain, whole_multipart=whole), data)
        if hashlib.sha256(payload).digest() == signed:
            found.add(form)
    return found


@pytest.fixture
def door(server, monkeypatch):
    """A stub door over the fixture: answers each paid send by the form it reads.

    ``door.reads`` is the tuple of forms it accepts (``()``: none); ``door.refuse``
    is the answer to a request it does not accept (an unsigned 401 by default).
    ``door.sends`` lists (content type, the form the helper signed, body) per paid send.
    """
    outcomes, actions, calls, _, _, _ = server
    monkeypatch.setattr(auth_request, "create_signature", lambda data, **kw: hashlib.sha256(data).digest())
    inner = requests.request

    class Door:
        reads = (MEDIA, WHOLE)
        refuse = UNSIGNED_401
        sends = []

    def request(method, url, headers, data, timeout, **options):
        if calls:   # every call after the first (the 402) is a paid send
            forms = _forms_of(method, url, headers, data)
            whole_only = forms == {WHOLE}
            signed_as = WHOLE if whole_only else MEDIA
            Door.sends.append((headers.get("content-type"), signed_as, data))
            outcomes.append(OK if forms & set(Door.reads) else Door.refuse)
        return inner(method, url, headers, data, timeout, **options)

    monkeypatch.setattr(requests, "request", request)
    Door.actions = actions
    Door.calls = calls
    return Door


def _pay(monkeypatch, switch, multipart=True):
    if switch is None:
        monkeypatch.delenv("X402_SIGN_MULTIPART_BOUNDARY", raising=False)
    else:
        monkeypatch.setenv("X402_SIGN_MULTIPART_BOUNDARY", switch)
    if multipart:
        monkeypatch.setattr(payment, "MULTIPART_THRESHOLD", 1)
    try:
        return payment.paid_request("POST", URL, body=BODY)
    except payment.PaymentError as exc:
        return exc


def _said(result) -> str:
    """What the helper told the caller: the error, or a returned answer's payment message."""
    if isinstance(result, payment.PaymentError):
        return str(result)
    return result.payment_state["message"]


def _record():
    found = list(payment.PENDING_DIR.glob("*.json")) + list(
        (payment.PENDING_DIR.parent / "closed").glob("*.json"))
    assert len(found) == 1
    return json.loads(found[0].read_text())


# (switch value, door) -> the forms of the paid sends, in order, and whether it was served.
# A 401 is answered once by a fresh handshake and the same form (1.1.5), so a
# refused form shows twice.
EXPECTED = {
    ("off", "media-type door"): ([MEDIA], True),
    ("off", "whole door"): ([MEDIA, MEDIA], False),
    ("off", "both-forms door"): ([MEDIA], True),
    ("on", "media-type door"): ([WHOLE, WHOLE], False),
    ("on", "whole door"): ([WHOLE], True),
    ("on", "both-forms door"): ([WHOLE], True),
    ("auto", "media-type door"): ([MEDIA], True),
    ("auto", "whole door"): ([MEDIA, MEDIA, WHOLE], True),
    ("auto", "both-forms door"): ([MEDIA], True),
}


@pytest.mark.parametrize("switch, kind", sorted(EXPECTED))
def test_each_state_against_each_door(door, monkeypatch, switch, kind):
    door.reads = DOORS[kind]
    result = _pay(monkeypatch, switch)
    forms, served = EXPECTED[(switch, kind)]
    assert [form for _, form, _ in door.sends] == forms
    assert len(door.actions) == 1                      # ONE createAction, always
    # The same payment and the same body bytes on every send.
    assert len({data for _, _, data in door.sends}) == 1
    assert len({ct for ct, _, _ in door.sends}) == 1
    record = _record()
    assert record["transport"] == "multipart"
    assert record["signing_form"] == forms[-1]
    assert record["signing_fallback_used"] is (switch == "auto" and len(set(forms)) == 2)
    if served:
        assert result.status_code == 200
        assert result.payment_state["signing_form"] == forms[-1]
    else:
        assert isinstance(result, payment.PaymentError)
        assert "X402_SIGN_MULTIPART_BOUNDARY" in str(result) and "retry-payment" in str(result)
        assert "--sign-multipart" in str(result)


def test_default_is_still_off(door, monkeypatch):
    door.reads = (WHOLE,)
    result = _pay(monkeypatch, None)
    assert isinstance(result, payment.PaymentError)
    assert [form for _, form, _ in door.sends] == [MEDIA, MEDIA]
    assert _record()["signing_fallback_used"] is False


def test_auto_fallback_fires_once_then_stops(door, monkeypatch):
    door.reads = ()                                    # reads neither form
    result = _pay(monkeypatch, "auto")
    assert isinstance(result, payment.PaymentError)
    assert [form for _, form, _ in door.sends] == [MEDIA, MEDIA, WHOLE, WHOLE]
    assert len(door.actions) == 1
    assert len({data for _, _, data in door.sends}) == 1
    assert "both forms" in str(result) and "retry-payment --sign-multipart" in str(result)
    record = _record()
    assert record["signing_fallback_used"] is True and record["state"] == "presenting"


def test_auto_signed_401_is_not_a_trigger(door, monkeypatch):
    door.reads, door.refuse = (WHOLE,), SIGNED_401
    result = _pay(monkeypatch, "auto")
    assert result.status_code == 401                   # a signed answer is returned, as in 1.1.5
    assert [form for _, form, _ in door.sends] == [MEDIA, MEDIA]
    assert len(door.actions) == 1
    assert _record()["signing_fallback_used"] is False
    # ANY 401 to a multipart send names the switch and retry-payment.
    said = _said(result)
    assert "X402_SIGN_MULTIPART_BOUNDARY" in said and "retry-payment --sign-multipart on" in said


@pytest.mark.parametrize("refuse", [UNSIGNED_401, SIGNED_401])
def test_auto_header_payment_401_is_not_a_trigger(door, monkeypatch, refuse):
    door.reads, door.refuse = (), refuse
    result = _pay(monkeypatch, "auto", multipart=False)
    assert len(door.sends) == 2 and len(door.actions) == 1
    assert all(ct == "application/json" for ct, _, _ in door.sends)
    record = _record()
    assert record["transport"] == "header" and record["signing_fallback_used"] is False
    assert "X402_SIGN_MULTIPART_BOUNDARY" not in _said(result)


@pytest.mark.parametrize("switch", ["off", "on"])
def test_no_fallback_in_off_or_on(door, monkeypatch, switch):
    door.reads = ()
    result = _pay(monkeypatch, switch)
    assert len(door.sends) == 2 and len({form for _, form, _ in door.sends}) == 1
    assert "retry-payment --sign-multipart" in str(result)


# --- The switch: three states named in one place; 1.1.5's values unchanged ---

@pytest.mark.parametrize("value, state", [
    (None, "off"), ("", "off"), ("0", "off"), ("off", "off"), ("no", "off"), ("junk", "off"),
    ("1", "on"), ("true", "on"), ("yes", "on"), ("on", "on"), ("ON", "on"),
    ("auto", "auto"), (" Auto ", "auto"),
])
def test_switch_states(monkeypatch, value, state):
    if value is None:
        monkeypatch.delenv("X402_SIGN_MULTIPART_BOUNDARY", raising=False)
    else:
        monkeypatch.setenv("X402_SIGN_MULTIPART_BOUNDARY", value)
    assert headers_mod.SIGNING_STATES == ("off", "on", "auto")
    assert headers_mod.multipart_signing_state() == state
    assert headers_mod.sign_whole_multipart_content_type() is (state == "on")


def test_readme_names_the_three_states():
    readme = (ROOT / "README.md").read_text()
    for state in headers_mod.SIGNING_STATES:
        assert f"`X402_SIGN_MULTIPART_BOUNDARY={state}`" in readme


# --- The record says how it paid ---

def test_header_record_members(door, monkeypatch):
    result = _pay(monkeypatch, None, multipart=False)
    record = _record()
    sent = door.calls[-1][0]
    assert record["transport"] == "header"
    assert record["payment_json_bytes"] == len(sent["x-bsv-payment"].encode())
    assert record["transaction_bytes"] == 3                  # the fixture's tx [1, 2, 3]
    assert record["request_body_bytes"] == len(door.sends[-1][2])
    assert record["signing_form"] is None and record["signing_fallback_used"] is False
    assert "transaction" not in json.dumps(record) or "payment" not in record   # closed: no BEEF
    for key in payment.TRANSPORT_KEYS:
        assert result.payment_state[key] == record[key]


def test_multipart_record_members_from_the_moment_of_choice(door, monkeypatch):
    seen = []
    real = payment.authenticated_request

    def spy(**kwargs):
        if kwargs.get("_paid"):
            [path] = payment.PENDING_DIR.glob("*.json")
            seen.append(json.loads(path.read_text()))
        return real(**kwargs)

    monkeypatch.setattr(payment, "authenticated_request", spy)
    door.reads = (WHOLE,)
    result = _pay(monkeypatch, "auto")
    pending = seen[0]                  # the open record, before the first paid send
    assert pending["transport"] == "multipart" and pending["signing_form"] == MEDIA
    assert pending["signing_fallback_used"] is False
    payment_json = json.dumps(pending["payment"], separators=(",", ":"))
    assert pending["payment_json_bytes"] == len(payment_json.encode())
    # The caller's body, not the envelope; the envelope has its own member.
    assert pending["request_body_bytes"] == len(json.dumps(json.loads(BODY), separators=(",", ":")))
    assert pending["multipart_body_bytes"] == len(base64.b64decode(pending["body"]))
    assert pending["transaction_bytes"] == 3
    closed = _record()
    assert "payment" not in closed and "body" not in closed and "headers" not in closed
    assert closed["signing_form"] == WHOLE and closed["signing_fallback_used"] is True
    assert closed["request_body_bytes"] == pending["request_body_bytes"]
    assert closed["multipart_body_bytes"] == pending["multipart_body_bytes"]
    for key in payment.TRANSPORT_KEYS:
        assert result.payment_state[key] == closed[key]
        assert isinstance(closed[key], (str, int, bool, type(None)))


def test_pay_json_carries_the_members(door, monkeypatch, capsys):
    import cli
    _pay(monkeypatch, None, multipart=False)
    response = type("R", (), {})()
    response.payment_state = payment._transport_facts(_record()) | {"txid": TXID}
    assert cli.print_payment_outcome(response) == 0
    printed = json.loads(capsys.readouterr().out)["payment"]
    for key in payment.TRANSPORT_KEYS:
        assert key in printed


# --- retry-payment with a named form ---

@pytest.mark.parametrize("form, expected", [("on", WHOLE), ("whole", WHOLE), ("off", MEDIA)])
def test_retry_payment_with_a_named_form(door, monkeypatch, form, expected):
    door.reads = ()
    _pay(monkeypatch, "on" if expected == MEDIA else "off")
    door.reads = (expected,)
    door.sends.clear()
    [path] = payment.PENDING_DIR.glob("*.json")
    monkeypatch.delenv("X402_SIGN_MULTIPART_BOUNDARY", raising=False)
    response = payment.retry_payment(path, signing=form)
    assert response.status_code == 200
    assert [f for _, f, _ in door.sends] == [expected] and len(door.actions) == 1


def test_retry_payment_auto_tries_the_other_form_once(door, monkeypatch):
    door.reads = ()
    _pay(monkeypatch, "off")
    door.reads = (WHOLE,)
    door.sends.clear()
    [path] = payment.PENDING_DIR.glob("*.json")
    assert payment.retry_payment(path, signing="auto").status_code == 200
    # The record's media-type form was refused: auto starts in the whole form.
    assert [f for _, f, _ in door.sends] == [WHOLE] and len(door.actions) == 1


def test_retry_payment_refuses_an_unknown_form(door, monkeypatch):
    door.reads = ()
    _pay(monkeypatch, "off")
    [path] = payment.PENDING_DIR.glob("*.json")
    with pytest.raises(payment.PaymentError, match="off, on or auto"):
        payment.retry_payment(path, signing="sideways")


@pytest.mark.parametrize("argv, expected", [
    (["x", "--sign-multipart", "auto"], {"signing": "auto"}),
    (["x", "--sign-multipart=on"], {"signing": "on"}),
    (["--sign-multipart", "off", "x"], {"signing": "off"}),
    (["x", "--sign-multipart-whole"], {"sign_whole": True}),
    (["x"], {"sign_whole": None}),
])
def test_retry_payment_form_flag(monkeypatch, argv, expected):
    mod = helper()
    seen = []

    def retry(path, **kwargs):
        seen.append((path, kwargs))
        raise SystemExit(0)

    monkeypatch.setattr(mod, "retry_payment", retry)
    monkeypatch.setattr(sys, "argv", ["helper", "retry-payment"] + argv)
    with pytest.raises(SystemExit):
        mod.main()
    assert seen == [("x", expected)]
    import cli
    args = cli.build_parser().parse_args(["retry-payment"] + argv)
    assert args.sign_multipart == expected.get("signing")


# --- The boundary, as the reference draws it ---

def test_boundary_length_and_alphabet():
    for _ in range(50):
        _, content_type = payment.build_multipart_body("{}", b"x", "text/plain")
        boundary = content_type.split("boundary=", 1)[1]
        assert re.fullmatch(r"----BsvPayment[0-9a-f]{32}", boundary)
        assert len(boundary) <= 70


def test_boundary_collision_draws_another(monkeypatch):
    first, second = b"\x01" * 16, b"\x02" * 16
    draws = [first, second]
    monkeypatch.setattr(payment.os, "urandom", lambda n: draws.pop(0))
    clash = f"--{payment.MULTIPART_BOUNDARY_PREFIX}{first.hex()}"
    body, content_type = payment.build_multipart_body('{"a":1}', f"x{clash}y".encode(), "text/plain")
    assert content_type.endswith(second.hex()) and not draws
    # The same for a collision inside the payment JSON.
    draws[:] = [first, second]
    _, content_type = payment.build_multipart_body(json.dumps({"t": clash}))
    assert content_type.endswith(second.hex())


def test_boundary_given_that_collides_is_refused():
    with pytest.raises(payment.PaymentError):
        payment.build_multipart_body("{}", b"--B--", "text/plain", boundary="B")


def test_boundary_draws_are_bounded(monkeypatch):
    monkeypatch.setattr(payment.os, "urandom", lambda n: b"\x00" * n)
    clash = f"--{payment.MULTIPART_BOUNDARY_PREFIX}{'00' * 16}"
    with pytest.raises(payment.PaymentError, match="boundary"):
        payment.build_multipart_body("{}", clash.encode(), "text/plain")


# --- The wire against the reference: ts-stack 57c5f130's buildMultipartPayment ---

VECTORS = json.loads((Path(__file__).parent / "multipart_vectors.json").read_text())["vectors"]


@pytest.mark.parametrize("vector", VECTORS, ids=lambda v: f"{v['boundary'][-4:]}-{v['contentType']}")
def test_multipart_body_equals_the_reference(vector):
    body = None if vector["body"] is None else base64.b64decode(vector["body"])
    built, content_type = payment.build_multipart_body(
        vector["payment"], body, vector["contentType"], boundary=vector["boundary"])
    assert content_type == vector["expected"]["contentType"]
    assert built == base64.b64decode(vector["expected"]["body"])


# --- Nothing else changes: a request's signed preimage, pinned against 1.1.5 ---

RID = bytes(range(32))
PINNED_115 = [
    ({"content-type": "application/json; charset=utf-8", "x-bsv-payment": '{"derivationPrefix":"p"}',
      "authorization": "Bearer t", "accept": "x"}, b'{"a":1}',
     "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f04504f5354052f70616964043f713d31"
     "030d617574686f72697a6174696f6e0842656172657220740c636f6e74656e742d74797065106170706c69636174696f"
     "6e2f6a736f6e0d782d6273762d7061796d656e74187b2264657269766174696f6e507265666978223a2270227d077b22"
     "61223a317d"),
    ({"content-type": "multipart/form-data; boundary=----BsvPayment00112233445566778899aabbccddeeff"}, b"--x",
     "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f04504f5354052f70616964043f713d31"
     "010c636f6e74656e742d74797065136d756c7469706172742f666f726d2d64617461032d2d78"),
]


@pytest.mark.parametrize("index", range(len(PINNED_115)))
def test_preimage_is_115s(index):
    sent, body, expected = PINNED_115[index]
    got = serialize_request(RID, "POST", "/paid", "?q=1", filter_signable_headers(sent), body)
    assert got.hex() == expected
    if "multipart" not in sent["content-type"]:
        # A non-multipart request is signed the same in every state.
        whole = serialize_request(RID, "POST", "/paid", "?q=1",
                                  filter_signable_headers(sent, whole_multipart=True), body)
        assert whole.hex() == expected


# --- The review's folds (1.1.6) ---

def _refused_record(door, monkeypatch, switch):
    """A multipart record the door refused (unsigned 401s) under ``switch``."""
    door.reads = ()
    _pay(monkeypatch, switch)
    door.sends.clear()
    [path] = payment.PENDING_DIR.glob("*.json")
    return path


@pytest.mark.parametrize("env, kwargs, expected", [
    # 1. An explicit argument wins over the environment, True and False alike.
    ("on", {"sign_whole": False}, MEDIA),
    ("auto", {"sign_whole": False}, MEDIA),
    ("off", {"sign_whole": True}, WHOLE),
    # signing= is named before sign_whole=.
    ("off", {"signing": "on", "sign_whole": False}, WHOLE),
    # 2. No argument: the environment.
    ("on", {}, WHOLE),
    ("on", {"sign_whole": None}, WHOLE),
    # 3. Neither: the default, off.
    (None, {}, MEDIA),
])
def test_retry_signing_source_order(door, monkeypatch, env, kwargs, expected):
    path = _refused_record(door, monkeypatch, "on" if expected == MEDIA else "off")
    door.reads = (MEDIA, WHOLE)
    if env is None:
        monkeypatch.delenv("X402_SIGN_MULTIPART_BOUNDARY", raising=False)
    else:
        monkeypatch.setenv("X402_SIGN_MULTIPART_BOUNDARY", env)
    assert payment.retry_payment(path, **kwargs).status_code == 200
    assert [f for _, f, _ in door.sends] == [expected] and len(door.actions) == 1


@pytest.mark.parametrize("tried, untried", [(MEDIA, WHOLE), (WHOLE, MEDIA)])
def test_retry_auto_starts_in_the_untried_form(door, monkeypatch, tried, untried):
    path = _refused_record(door, monkeypatch, "on" if tried == WHOLE else "off")
    door.reads = (untried,)
    response = payment.retry_payment(path, signing="auto")
    assert response.status_code == 200
    assert [f for _, f, _ in door.sends] == [untried] and len(door.actions) == 1
    assert _record()["signing_form"] == untried and _record()["signing_fallback_used"] is True


def test_retry_auto_does_not_repeat_a_refused_form(door, monkeypatch):
    path = _refused_record(door, monkeypatch, "off")
    # The door reads neither: the untried form is refused too, and the refused
    # media-type form is not presented again.
    with pytest.raises(payment.PaymentError, match="both forms"):
        payment.retry_payment(path, signing="auto")
    assert [f for _, f, _ in door.sends] == [WHOLE, WHOLE] and len(door.actions) == 1
    assert json.loads(path.read_text())["signing_fallback_used"] is True


def test_retry_auto_falls_back_to_a_form_not_refused(door, monkeypatch):
    path = _refused_record(door, monkeypatch, "off")
    record = json.loads(path.read_text())
    record["last_answer"] = {"status": 503, "signed": False}    # media-type form never refused
    path.write_text(json.dumps(record))
    door.reads = (MEDIA,)
    assert payment.retry_payment(path, signing="auto").status_code == 200
    assert [f for _, f, _ in door.sends] == [WHOLE, WHOLE, MEDIA] and len(door.actions) == 1


def test_retry_auto_after_both_forms_presents_nothing(door, monkeypatch):
    path = _refused_record(door, monkeypatch, "auto")
    assert json.loads(path.read_text())["signing_fallback_used"] is True
    door.reads = (MEDIA, WHOLE)
    with pytest.raises(payment.PaymentError, match="both multipart signing forms") as exc:
        payment.retry_payment(path, signing="auto")
    assert "this run presented nothing" in str(exc.value)
    assert "--sign-multipart off|on" in str(exc.value)
    assert door.sends == [] and len(door.actions) == 1
    # A named form still presents it.
    assert payment.retry_payment(path, signing="on").status_code == 200
    assert [f for _, f, _ in door.sends] == [WHOLE]


@pytest.mark.parametrize("body, caller_bytes", [(BODY, 17), ("", 0), (None, 0)])
def test_request_body_bytes_is_the_callers(door, monkeypatch, body, caller_bytes):
    monkeypatch.setattr(payment, "MULTIPART_THRESHOLD", 1)
    monkeypatch.delenv("X402_SIGN_MULTIPART_BOUNDARY", raising=False)
    response = payment.paid_request("POST", URL, body=body)
    record = _record()
    envelope = door.sends[-1][2]
    assert record["transport"] == "multipart"
    assert record["request_body_bytes"] == caller_bytes
    assert record["multipart_body_bytes"] == len(envelope) > caller_bytes
    assert response.payment_state["request_body_bytes"] == caller_bytes


def test_request_body_bytes_read_from_a_115_record(door, monkeypatch):
    """A record written by 1.1.5 holds only the envelope: the caller's body is read from it."""
    path = _refused_record(door, monkeypatch, "off")
    record = json.loads(path.read_text())
    for key in payment.TRANSPORT_KEYS + ("signing_form",):
        record.pop(key, None)
    facts = payment._transport_facts(record)
    assert facts["request_body_bytes"] == 17
    assert facts["multipart_body_bytes"] == len(base64.b64decode(record["body"]))
    assert facts["transport"] == "multipart"


def test_header_record_has_no_envelope(door, monkeypatch):
    _pay(monkeypatch, None, multipart=False)
    record = _record()
    assert record["transport"] == "header" and record["multipart_body_bytes"] is None
    assert record["request_body_bytes"] == 17
