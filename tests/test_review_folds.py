"""The 1.1.5 review's folds, each with the test that fails without it.

M1 and M2 (the must-folds), S1 to S6, and the second reader's confirmed
claims 4, 6, 7 and 8. No real wallet or network is touched; the clock is the
fixture's, advanced inside sends where a case needs it.
"""
from __future__ import annotations
import base64
import json
import os
import stat
import sys

import pytest
import requests

from conftest import SERVER_KEY, FakeResponse, atomic_tx
from lib import payment
from test_helper_gaps import helper
from test_payment_retry import SENDS, TXID, URL, server  # noqa: F401  (fixture)

OK = (200, {"ok": True}, True)
OTHER_SCRIPT = "76a914" + "00" * 20 + "88ac"


def _after(seconds, answer):
    def outcome(now):
        now[0] += seconds
        return answer
    return outcome


def _record():
    [path] = list(payment.PENDING_DIR.glob("*.json"))
    return path, json.loads(path.read_text())


def _wallet(monkeypatch, server, create, listing):
    """Replace the wallet's createAction and listActions; everything else as the fixture."""
    _, actions, _, _, now, _ = server
    real_post = requests.post
    lists = []

    def post(url, **kwargs):
        if url.endswith("/createAction"):
            actions.append(kwargs["json"])
            return create(now, kwargs["json"])
        if url.endswith("/listActions"):
            lists.append(kwargs["json"])
            total, actions_at = listing(now, actions)
            params = kwargs["json"]
            if params.get("limit") == 1 and "offset" not in params:
                return FakeResponse(body={"totalActions": total, "actions": []})
            start = params["offset"]
            return FakeResponse(body={"totalActions": total,
                                      "actions": actions_at[start:start + params["limit"]]})
        return real_post(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)
    return lists


# --- M1: an unanswered wallet call is never reported as "no payment" ---

def test_m1_wallet_answering_after_the_helpers_timeout(server, monkeypatch):
    """createAction times out at 120 s; the wallet lists the action from 130 s."""
    _, actions, calls, _, now, _ = server

    def create(now, params):
        now[0] += 120
        raise requests.ReadTimeout("wallet still waiting for approval")

    def listing(now, actions):
        older = [{"txid": "cd" * 32, "status": "completed", "outputs": [{"lockingScript": OTHER_SCRIPT}]}] * 20
        if now[0] < 1130 or not actions:
            return 20, older
        ours = {"txid": "ab" * 32, "status": "completed",
                "outputs": [{"lockingScript": actions[0]["outputs"][0]["lockingScript"]}]}
        return 21, older + [ours]

    _wallet(monkeypatch, server, create, listing)
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    words = str(exc.value)
    # 1.1.8: the helper kept looking while the quote lived and found it at 130 s;
    # no source here gives its transaction, so it says so in one sentence.
    assert "made no payment" not in words
    assert words.startswith("Your wallet listed payment " + "ab" * 32)
    assert "did not present it" in words and "Do not pay again" in words
    path, record = _record()
    assert record["wallet_answer"] == "found" and record["state"] == "wallet-answer-lost"
    with pytest.raises(payment.PaymentError, match="Your wallet listed payment " + "ab" * 32):
        payment.retry_payment(path)
    assert json.loads(path.read_text())["wallet_answer"] == "found"
    assert len(actions) == 1 and len(calls) == 1


def test_m1_answered_refusal_alone_says_no_payment(server, monkeypatch):
    def create(now, params):
        return FakeResponse(400, {"error": "Insufficient funds"})

    _wallet(monkeypatch, server, create, lambda now, actions: (3, [{"status": "completed"}] * 3))
    with pytest.raises(payment.PaymentError, match="answered that it refused to make the payment"):
        payment.paid_request("POST", URL)


# --- M2: the window bounds when a send starts; a door's answer is never relabelled ---

def test_m2_send_timing_out_at_900s_is_presented_once_more(server):
    outcomes, actions, calls, sleeps, now, _ = server
    outcomes.extend([_after(900, requests.ReadTimeout("slow job")), OK])
    response = payment.paid_request("POST", URL)
    assert response.status_code == 200 and now[0] > 1300
    assert len(actions) == 1 and len(calls) == 3
    assert calls[1][0]["x-bsv-payment"] == calls[2][0]["x-bsv-payment"]


def test_m2_only_one_late_send_then_window_closed(server):
    outcomes, actions, calls, _, _, _ = server
    outcomes.extend([_after(900, requests.ReadTimeout("slow job"))] * 3)
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    assert len(calls) == 3 and len(actions) == 1
    _, record = _record()
    assert record["state"] == "window-closed"
    assert "presented it to service.example.test" in str(exc.value)
    assert "the sats are yours" not in str(exc.value)


def test_m2_signed_400_arriving_at_400s_reaches_the_caller(server):
    outcomes, actions, calls, _, _, _ = server
    outcomes.append(_after(400, (400, {"code": "ERR_PAYMENT_INVALID", "description": "bad script"}, True)))
    response = payment.paid_request("POST", URL)
    assert response.status_code == 400
    _, record = _record()
    assert record["state"] == "terminal-unresolved" and record["server_code"] == "ERR_PAYMENT_INVALID"
    message = response.payment_state["message"]
    assert "HTTP 400" in message and "ERR_PAYMENT_INVALID" in message and "bad script" in message
    assert "quote expired" not in message and "expired-unclaimed" not in json.dumps(record)
    assert len(actions) == 1 and len(calls) == 2


def test_m2_signed_409_arriving_after_the_window_keeps_the_doors_answer(server):
    outcomes, _, _, _, _, _ = server
    outcomes.append(_after(400, (409, {"code": "ERR_PAYMENT_REPLAYED"}, True)))
    with pytest.raises(payment.PaymentError, match="HTTP 409 ERR_PAYMENT_REPLAYED"):
        payment.paid_request("POST", URL)
    assert _record()[1]["state"] == "replayed-unconfirmed"


# --- S1: the lookup ---

def test_s1_lookup_reads_both_ends_and_compares_lowercased(server, monkeypatch):
    """A newest-first wallet with an upper-case script: found at offset 0."""
    _, actions, _, _, _, _ = server

    def create(now, params):
        raise requests.ConnectionError("dropped")

    def listing(now, actions):
        ours = {"txid": "ef" * 32, "status": "unproven",
                "outputs": [{"lockingScript": actions[0]["outputs"][0]["lockingScript"].upper()}]}
        return 200, [ours] + [{"txid": "cd" * 32, "outputs": [{"lockingScript": OTHER_SCRIPT}]}] * 199

    lists = _wallet(monkeypatch, server, create, listing)
    with pytest.raises(payment.PaymentError, match="Your wallet listed payment " + "ef" * 32):
        payment.paid_request("POST", URL)
    assert [(c.get("offset"), c.get("limit")) for c in lists] == [(None, 1), (150, 50), (0, 50)]


def test_s1_retry_pages_back_to_the_records_time_and_never_downgrades(server, monkeypatch):
    _, actions, _, _, _, _ = server
    state = {"total": 120, "ours_at": None}

    def create(now, params):
        raise requests.ReadTimeout("lost")

    def listing(now, actions):
        rows = [{"txid": "cd" * 32, "outputs": [{"lockingScript": OTHER_SCRIPT}]} for _ in range(state["total"])]
        if state["ours_at"] is not None:
            rows[state["ours_at"]] = {"txid": "ab" * 32, "status": "completed",
                                      "outputs": [{"lockingScript": actions[0]["outputs"][0]["lockingScript"]}]}
        return state["total"], rows

    _wallet(monkeypatch, server, create, listing)
    with pytest.raises(payment.PaymentError, match="lists no payment for this request \\(asked at"):
        payment.paid_request("POST", URL)
    path, record = _record()
    assert record["wallet_total"] == 120
    # The wallet approved it later, then 250 more actions arrived: the payment is
    # now the 251st newest, outside any fixed 50, inside the record's own time.
    state.update(total=400, ours_at=149)
    with pytest.raises(payment.PaymentError, match="Your wallet listed payment " + "ab" * 32):
        payment.retry_payment(path)
    # A later lookup that misses never overwrites "found".
    state.update(ours_at=None)
    with pytest.raises(payment.PaymentError, match="Your wallet listed payment " + "ab" * 32):
        payment.retry_payment(path)
    assert json.loads(path.read_text())["wallet_answer"] == "found"
    assert len(actions) == 1


# --- S2: retry-payment re-presents any record with a transaction inside the window ---

@pytest.mark.parametrize("stop", [(409, {"code": "ERR_PAYMENT_REPLAYED"}, True),
                                  (500, {"code": "ERR_SERVER_MISCONFIGURED"}, True)])
def test_s2_retry_payment_presents_a_stopped_record_inside_the_window(server, stop):
    outcomes, actions, calls, _, now, _ = server
    outcomes.append(stop)
    try:
        payment.paid_request("POST", URL)
    except payment.PaymentError:
        pass
    path = payment.PENDING_DIR / f"{TXID}.json"
    outcomes.append(OK)
    assert payment.retry_payment(path).status_code == 200
    assert len(actions) == 1 and calls[-1][0]["x-bsv-payment"] == calls[1][0]["x-bsv-payment"]
    assert not path.exists()


# --- S3: the signing switch is read at retry time; the 401 stop names it ---

def test_s3_retry_payment_signs_with_the_switch_at_retry_time(server, monkeypatch):
    outcomes, actions, _, _, _, _ = server
    monkeypatch.delenv("X402_SIGN_MULTIPART_BOUNDARY", raising=False)
    monkeypatch.setattr(payment, "MULTIPART_THRESHOLD", 1)
    forms = []
    real = payment.authenticated_request

    def spy(**kwargs):
        forms.append(kwargs.get("sign_whole_multipart_content_type"))
        return real(**kwargs)

    monkeypatch.setattr(payment, "authenticated_request", spy)
    outcomes.extend([(401, {"code": "ERR_AUTH"}, False)] * 2)
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL, body="{}")
    assert "X402_SIGN_MULTIPART_BOUNDARY" in str(exc.value) and "multipart" in str(exc.value)
    path = payment.PENDING_DIR / f"{TXID}.json"
    monkeypatch.setenv("X402_SIGN_MULTIPART_BOUNDARY", "1")
    outcomes.append(OK)
    assert payment.retry_payment(path).status_code == 200
    assert forms[1] is False and forms[-1] is True and len(actions) == 1


@pytest.mark.parametrize("argv, expected", [(["x", "--sign-multipart-whole"], True), (["x"], None)])
def test_s3_retry_payment_flag(monkeypatch, argv, expected):
    mod = helper()
    seen = []

    def retry(path, sign_whole=None):
        seen.append((path, sign_whole))
        raise SystemExit(0)

    monkeypatch.setattr(mod, "retry_payment", retry)
    monkeypatch.setattr(sys, "argv", ["helper", "retry-payment"] + argv)
    with pytest.raises(SystemExit):
        mod.main()
    assert seen == [("x", expected)]
    import cli
    args = cli.build_parser().parse_args(["retry-payment"] + argv)
    assert args.sign_multipart_whole is bool(expected)


# --- S4: what a closed record keeps ---

def test_s4_closed_record_keeps_identifiers_and_the_request_s_digest_only(server):
    outcomes, _, _, _, _, _ = server
    outcomes.append(OK)
    payment.paid_request("POST", URL, headers={"Authorization": "Bearer secret"},
                         body='{"prompt": "a private prompt"}')
    closed = payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"
    text = closed.read_text()
    record = json.loads(text)
    for key in ("txid", "derivationPrefix", "derivationSuffix", "satoshis", "url", "state",
                "created_at", "closed_at"):
        assert key in record
    for key in ("body", "headers", "payment", "locking_script"):
        assert key not in record
    # Who paid for which request, so that the request finds it (1.1.13): the body by a digest.
    assert record["request_sha256"] == payment.request_digest('{"prompt": "a private prompt"}')
    assert record["server_identity_key"] == SERVER_KEY      # the door's own, which it publishes
    assert "secret" not in text and "private prompt" not in text and "AQID" not in text
    assert stat.S_IMODE(closed.stat().st_mode) == 0o600


# --- S6: a crash during the wallet call leaves a record the next pay resumes ---

def test_s6_next_pay_resumes_an_open_record(server, monkeypatch, capsys):
    outcomes, _, calls, _, _, _ = server

    def interrupted(**kwargs):
        raise KeyboardInterrupt

    real = payment.create_action
    monkeypatch.setattr(payment, "create_action", interrupted)
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    path, record = _record()
    assert record["state"] == "creating"
    monkeypatch.setattr(payment, "create_action", real)
    calls.clear()
    outcomes.append(OK)
    monkeypatch.setattr(sys, "argv", ["helper", "pay", "POST", URL])
    with pytest.raises(payment.PaymentError):
        helper().main()       # the fake wallet cannot list: whether it paid is unknown
    err = capsys.readouterr().err
    # 1.1.8: the next pay of the same request resumes that record; no quote, no payment.
    assert f"Resuming payment {path}" in err and calls == []


# --- S5: the 409 after a lost answer says the plain thing (also test_payment_retry) ---

def test_s5_first_send_409_without_a_lost_answer_is_not_called_paid(server):
    outcomes, _, _, _, _, _ = server
    outcomes.append((409, {"code": "ERR_PAYMENT_REPLAYED"}, True))
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    assert "You have paid" not in str(exc.value)


# --- Claim 4: refunds, the 413 after a payment, the CLI's output ---

REFUND = {"transaction": atomic_tx(b"seven")[0], "derivationPrefix": "rp", "derivationSuffix": "rs",
          "senderIdentityKey": SERVER_KEY, "satoshis": 7, "txid": atomic_tx(b"seven")[1]}


@pytest.mark.parametrize("failure", ["rejected", "exception"])
def test_claim4_served_refund_not_accepted_is_saved_with_a_command(server, monkeypatch, capsys, failure):
    from lib import refund as refund_mod
    from lib import auth_request

    def fail(info):
        if failure == "exception":
            raise RuntimeError("wallet busy")
        return {"accepted": False}

    monkeypatch.setattr(refund_mod, "process_refund", fail)
    response = requests.Response()
    response.status_code, response._content = 200, json.dumps({"status": "failed", "refund": REFUND}).encode()
    response.signature_verdict = "signed"
    monkeypatch.setattr(auth_request, "authenticated_request", lambda *a, **k: response)
    mod = helper()
    monkeypatch.setattr(mod, "authenticated_request", lambda *a, **k: response)
    monkeypatch.setattr(sys, "argv", ["helper", "auth", "GET", URL + "/status/1"])
    with pytest.raises(SystemExit) as exit_:
        mod.main()
    assert exit_.value.code == 1
    printed = json.loads(capsys.readouterr().out)["refund"]
    assert printed["accepted"] is False and "import-refund" in printed["command"]
    path = payment.PENDING_DIR / f"refund-{REFUND['txid']}.json"
    assert path.exists() and stat.S_IMODE(path.stat().st_mode) == 0o600
    imported = []
    monkeypatch.setattr(refund_mod, "process_refund", lambda info, **_: imported.append(info) or {"accepted": True})
    assert payment.import_refund(path)["accepted"] is True
    assert imported[0].transaction == REFUND["transaction"]


def test_claim4_cli_auth_exits_nonzero_on_an_unimported_refund(net, monkeypatch, tmp_path):
    import cli
    from lib import refund as refund_mod
    monkeypatch.setattr(payment, "PENDING_DIR", tmp_path / "pending")
    monkeypatch.setattr(refund_mod, "process_refund", lambda info: {"accepted": False})
    response = requests.Response()
    response.status_code, response._content = 200, json.dumps({"refund": REFUND}).encode()
    response.signature_verdict = "signed"
    monkeypatch.setattr(cli, "authenticated_request", lambda **k: response)
    monkeypatch.setattr(cli, "print_response", lambda resp: None)
    args = cli.build_parser().parse_args(["auth", "GET", URL])
    assert cli.cmd_auth(args) == 1


def test_claim4_upload_413_after_payment_names_the_record(monkeypatch, tmp_path):
    from lib import upload
    small = tmp_path / "f.txt"
    small.write_text("x")
    response = requests.Response()
    response.status_code, response._content = 413, b'{"code":"ERR_MALFORMED_PAYMENT"}'
    record = str(tmp_path / f"{TXID}.json")
    response.payment_state = {"txid": TXID, "record": record, "state": "terminal-unresolved"}
    monkeypatch.setattr(upload, "paid_request", lambda *a, **k: response)
    monkeypatch.setattr(upload.registry, "resolve", lambda s: "https://storage.example.test")
    with pytest.raises(upload.UploadError) as exc:
        upload.do_upload(str(small), "https://storage.example.test")
    words = str(exc.value)
    assert record in words and "answered /upload with HTTP 413 (at " in words
    assert "lighter UTXOs" not in words and "another wallet" not in words


def test_claim4_cli_pay_prints_payment_state_and_refund(server, monkeypatch, capsys):
    import cli
    outcomes, _, _, _, _, _ = server
    outcomes.append(OK)
    monkeypatch.setattr(cli, "print_response", lambda resp: None)
    args = cli.build_parser().parse_args(["pay", "POST", URL])
    assert cli.cmd_pay(args) == 0
    out = capsys.readouterr().out
    out = json.loads(out[out.index("{"):])
    assert out["payment"]["txid"] == TXID and out["payment"]["state"] == "delivered"


# --- Claim 6: no multipart body on a paid GET or HEAD ---

def test_claim6_paid_get_puts_a_large_payment_in_the_header(server, monkeypatch):
    outcomes, actions, calls, _, _, _ = server
    monkeypatch.setattr(payment, "MULTIPART_THRESHOLD", 1)
    outcomes.append(OK)
    assert payment.paid_request("GET", URL).status_code == 200
    assert "x-bsv-payment" in calls[1][0] and not calls[1][1]
    assert "multipart" not in calls[1][0].get("content-type", "")


def test_claim6_paid_get_to_a_multipart_only_door_refused_before_the_wallet(server):
    _, actions, calls, _, _, quote_headers = server
    quote_headers["x-bsv-payment-transports"] = "multipart"
    with pytest.raises(payment.PaymentError, match="made no payment request"):
        payment.paid_request("GET", URL)
    assert actions == [] and len(calls) == 1


# --- Claim 7: retries, Retry-After as a date, a 202 bounded by the window, redirects ---

def test_claim7_http_date_retry_after_is_read(server):
    from email.utils import formatdate
    outcomes, _, _, sleeps, _, _ = server
    outcomes.extend([(503, {"code": "ERR_PAYMENT_UNAVAILABLE"}, True,
                      {"Retry-After": formatdate(1007, usegmt=True)}), OK])
    assert payment.paid_request("POST", URL).status_code == 200
    assert sleeps == [7]


def test_claim7_signed_202_is_bounded_by_the_window_not_three_tries(server):
    outcomes, actions, calls, _, _, _ = server
    outcomes.extend([(202, {"status": "pending"}, True, {"Retry-After": "0"})] * 10 + [OK])
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(calls) == 12 and len(actions) == 1


@pytest.mark.parametrize("answer", [(429, None, False), (408, None, False),
                                    (429, {"code": "ERR_RATE_LIMITED"}, True)])
def test_claim7_408_and_429_present_the_same_payment(server, answer):
    outcomes, actions, calls, _, _, _ = server
    outcomes.extend([answer, OK])
    assert payment.paid_request("POST", URL).status_code == 200
    assert len(actions) == 1 and calls[1][0]["x-bsv-payment"] == calls[2][0]["x-bsv-payment"]


def test_claim7_a_paid_send_never_follows_a_redirect(server):
    outcomes, actions, calls, _, _, _ = server
    outcomes.append((308, None, False, {"Location": "https://elsewhere.example.test/x"}))
    with pytest.raises(payment.PaymentError, match='redirect to "https://elsewhere.example.test/x"'):
        payment.paid_request("POST", URL)
    assert SENDS[1] == {"allow_redirects": False} and len(calls) == 2
    assert _record()[1]["state"] == "presenting"


# --- Claim 8: folders, session files, txids, write errors ---

def test_claim8_folders_0700_and_session_files_0600(server, tmp_path):
    from lib import session as session_mod
    outcomes, _, _, _, _, _ = server
    outcomes.append(OK)
    payment.paid_request("POST", URL)
    for folder in (payment.PENDING_DIR.parent, payment.PENDING_DIR, payment.PENDING_DIR.parent / "closed"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, folder
    assert stat.S_IMODE(session_mod.SESSION_DIR.stat().st_mode) == 0o700
    for entry in session_mod.SESSION_DIR.glob("*.json"):
        assert stat.S_IMODE(entry.stat().st_mode) == 0o600


def test_claim8_a_txid_that_is_not_64_hex_never_names_a_file(server, monkeypatch):
    outcomes, actions, _, _, _, _ = server

    def create(now, params):
        return FakeResponse(body={"txid": "../../escape", "tx": [1, 2, 3]})

    _wallet(monkeypatch, server, create, lambda now, actions: (0, []))
    presented = []
    monkeypatch.setattr(payment, "_send_pending", lambda record, path, budget: presented.append(path))
    payment.paid_request("POST", URL)
    [path] = presented
    assert path.parent == payment.PENDING_DIR and "escape" not in path.name
    assert path.name == json.loads(path.read_text())["request_id"] + ".json"
    assert not (payment.PENDING_DIR.parent.parent / "escape.json").exists()


def test_claim8_closing_a_record_already_in_closed_keeps_it(server):
    outcomes, _, _, _, _, _ = server
    outcomes.append(OK)
    payment.paid_request("POST", URL)
    closed = payment.PENDING_DIR.parent / "closed" / f"{TXID}.json"
    record = json.loads(closed.read_text())
    assert payment._close_record(record, closed, "delivered", 200) == closed
    assert closed.exists()
    with pytest.raises(payment.PaymentError, match="is closed"):
        payment.retry_payment(closed)


def test_claim8_wallet_lost_write_error_names_path_not_record(server, monkeypatch, capsys):
    def create(now, params):
        raise requests.ReadTimeout("lost")

    _wallet(monkeypatch, server, create, lambda now, actions: (0, []))
    save = payment._save_pending
    writes = []

    def fail_second(record, path=None):
        writes.append(path)
        if len(writes) > 1:
            raise OSError("disk full")
        return save(record, path)

    monkeypatch.setattr(payment, "_save_pending", fail_second)
    with pytest.raises(payment.PaymentError, match="could not be written"):
        payment.paid_request("POST", URL, body='{"prompt": "private"}')
    err = capsys.readouterr().err
    assert str(writes[0]) in err and "private" not in err and "locking_script" not in err


# --- Second look at 99edfc8: M3, S8 to S11 ---

def _paid_sends(calls):
    return len(calls) - 1                           # calls[0] is the quote


def test_m3_quote_expired_after_a_lost_answer_may_have_been_taken(server):
    """T7: read timeout at 900 s, then a signed 400 ERR_QUOTE_EXPIRED to the late send."""
    outcomes, actions, calls, _, _, _ = server
    outcomes.extend([_after(900, requests.ReadTimeout("slow job")),
                     (400, {"code": "ERR_QUOTE_EXPIRED", "description": "quote gone"}, True)])
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    words = str(exc.value)
    assert "did not take" not in words and "come back only by the door's refund" not in words
    assert "presented it to service.example.test twice" in words and "have paid" not in words
    assert "Do not pay again" in words and "operator" in words and "Keep this file" in words
    assert "retry-payment" not in words
    _, record = _record()
    assert record["state"] == "expired-after-send" and record["sends"] == 2
    assert len(actions) == 1 and _paid_sends(calls) == 2


def test_m3_quote_expired_names_the_route_an_earlier_answer_gave(server):
    """A 202 that named a poll and owed route, then ERR_QUOTE_EXPIRED: say where to look."""
    outcomes, actions, _, _, _, _ = server
    outcomes.extend([(202, {"status": "processing", "job_id": "job-7", "poll_url": "/status/job-7",
                            "owed_url": "/owed/n-7"}, True, {"Retry-After": "1"}),
                     (400, {"code": "ERR_QUOTE_EXPIRED"}, True)])
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    words = str(exc.value)
    assert "answered that the quote had expired" in words and "did not take" not in words
    assert "https://service.example.test/status/job-7" in words
    assert "https://service.example.test/owed/n-7" in words and 'job_id "job-7"' in words
    assert len(actions) == 1


def test_m3_first_send_quote_expired_still_says_not_taken(server):
    outcomes, _, _, _, _, _ = server
    outcomes.append((400, {"code": "ERR_QUOTE_EXPIRED"}, True))
    with pytest.raises(payment.PaymentError, match="answered that the quote had expired"):
        payment.paid_request("POST", URL)
    assert _record()[1]["state"] == "expired-unclaimed"


def test_m3_a_401_send_before_the_window_closed_counts_as_sent(server, monkeypatch):
    """The 401's own send reached the door, though the fresh handshake's send never started."""
    from lib import auth_request

    outcomes, actions, calls, _, now, _ = server
    real = auth_request.get_or_create_session

    def late_handshake(*args, **kwargs):
        if len(calls) > 1:
            now[0] += 400                           # the fresh handshake ends after the window
        return real(*args, **kwargs)

    monkeypatch.setattr(auth_request, "get_or_create_session", late_handshake)
    outcomes.append((401, {"code": "ERR_AUTH"}, False))
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    _, record = _record()
    assert record["state"] == "window-closed" and record["sends"] == 1
    assert "presented it to service.example.test once" in str(exc.value)
    assert "has not presented" not in str(exc.value)
    assert len(actions) == 1


def test_s8_journal_202_on_the_late_send_is_kept_and_told(server):
    """T8: timeout at 900 s, then nano-banana's journal 202; the window has closed."""
    outcomes, actions, calls, _, _, _ = server
    journal = {"status": "processing", "prediction_id": "pred-42", "poll_url": "/status/pred-42",
               "retryable": True, "owed_url": "/owed/abc"}
    outcomes.extend([_after(900, requests.ReadTimeout("slow job")),
                     (202, journal, True, {"Retry-After": "5"})])
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    words = str(exc.value)
    _, record = _record()
    assert record["state"] == "window-closed"
    assert record["door_routes"] == {
        "prediction_id": "pred-42", "poll_url": "https://service.example.test/status/pred-42",
        "owed_url": "https://service.example.test/owed/abc"}
    assert 'prediction_id "pred-42"' in words
    assert "https://service.example.test/status/pred-42" in words
    assert "https://service.example.test/owed/abc" in words
    assert len(actions) == 1 and _paid_sends(calls) == 2


def _pending(name, record):
    payment.PENDING_DIR.mkdir(parents=True, exist_ok=True)
    path = payment.PENDING_DIR / name
    path.write_text(json.dumps(record))
    return path


def test_s9_notice_lists_only_actionable_records(server):
    _, _, _, _, now, _ = server
    url = "https://door.example.test/generate"
    base = {"url": url, "expires_at": now[0] + 100, "payment": {"transaction": "AQID"},
            "txid": "ab" * 32}
    open_now = _pending("a.json", dict(base, state="presenting", satoshis=9,
                                       server="https://door.example.test"))
    stale = _pending("b.json", dict(base, state="presenting", expires_at=now[0] - 86400))
    old_114 = _pending("c.json", dict(base, expires_at=now[0] - 86400))     # 1.1.4: no state
    live_114 = _pending("d.json", base)                                      # 1.1.4, in window
    lost = _pending("e.json", {"state": "wallet-answer-lost", "satoshis": 3, "url": url,
                               "server": "https://door.example.test", "expires_at": now[0] - 86400})
    creating = _pending("f.json", {"state": "creating", "url": url, "expires_at": now[0] - 86400})
    closed_out = _pending("g.json", dict(base, state="window-closed"))
    replayed = _pending("h.json", dict(base, state="replayed-unconfirmed"))
    notice = payment.open_records_notice()
    for listed in (open_now, live_114, lost, creating):
        assert str(listed) in notice
    for hidden in (stale, old_114, closed_out, replayed):
        assert str(hidden) not in notice
    assert "None" not in notice
    assert "9 sats to https://door.example.test" in notice
    assert "an amount not recorded to https://door.example.test" in notice


def test_s10_window_closed_before_any_send_says_never_presented(server, monkeypatch):
    """T6: the wallet answers at 301 s; no paid send starts."""
    _, actions, calls, _, now, _ = server
    real = payment.create_payment

    def slow_wallet(*args, **kwargs):
        now[0] += 301
        return real(*args, **kwargs)

    monkeypatch.setattr(payment, "create_payment", slow_wallet)
    with pytest.raises(payment.PaymentError) as exc:
        payment.paid_request("POST", URL)
    words = str(exc.value)
    assert "has not presented it to service.example.test" in words
    assert "presented it to service.example.test once" not in words
    _, record = _record()
    assert record["state"] == "window-closed" and record.get("sends", 0) == 0
    assert len(actions) == 1 and _paid_sends(calls) == 0


def test_s11_cli_pay_resumes_an_open_record(server, monkeypatch, capsys):
    """cli.py pay itself prints the notice before it pays (S6 had brc31_helpers only)."""
    import cli
    outcomes, _, calls, _, _, _ = server

    def interrupted(**kwargs):
        raise KeyboardInterrupt

    real = payment.create_action
    monkeypatch.setattr(payment, "create_action", interrupted)
    with pytest.raises(KeyboardInterrupt):
        payment.paid_request("POST", URL)
    path, record = _record()
    assert record["state"] == "creating"
    monkeypatch.setattr(payment, "create_action", real)
    calls.clear()
    outcomes.append(OK)
    monkeypatch.setattr(cli, "print_response", lambda resp: None)
    assert cli.cmd_pay(cli.build_parser().parse_args(["pay", "POST", URL])) == 1
    err = capsys.readouterr().err
    # 1.1.8: the same request resumes its record (no quote, no payment); the
    # list of open records names only other requests.
    assert f"Resuming payment {path}" in err and calls == [] and "still open" not in err


@pytest.mark.parametrize("state,closed,says,never", [
    ("refunded", True, "`pay` will make a new payment", "retry-payment"),
    ("terminal-unresolved", False, "Do not pay again", "`pay` will make a new payment"),
], ids=["door-refunded", "door-unresolved"])
def test_upload_advice_after_a_non_200_follows_the_records_state(monkeypatch, tmp_path, state,
                                                                  closed, says, never):
    """/upload's advice after a non-200 is payment._money's for the record as it
    stands: a signed answer that carried a refund the wallet took in says pay
    will buy again, never retry-payment; a stop says stop."""
    from lib import upload
    small = tmp_path / "f.txt"
    small.write_text("x")
    record = {"request_id": "r", "server": "https://storage.example.test", "satoshis": 5,
              "expires_at": 1.0, "created_at": 0.5, "txid": TXID, "sends": 1, "state": state,
              "transport": "header", "terminal_at": 0.9, "server_status": 500}
    if closed:
        record["closed_at"] = 0.9
    else:
        record["payment"] = {"transaction": "AA=="}
    path = tmp_path / f"{TXID}.json"
    path.write_text(json.dumps(record))
    response = requests.Response()
    response.status_code, response._content = 500, b'{"code":"ERR_X","refund":{}}\nline two'
    response.payment_state = {"txid": TXID, "record": str(path), "state": state}
    monkeypatch.setattr(upload, "paid_request", lambda *a, **k: response)
    monkeypatch.setattr(upload.registry, "resolve", lambda s: "https://storage.example.test")
    with pytest.raises(upload.UploadError) as exc:
        upload.do_upload(str(small), "https://storage.example.test")
    words = str(exc.value)
    assert 'answered /upload with HTTP 500 (at ' in words and "\n" not in words
    assert says in words and never not in words, words
    assert str(path) in words
