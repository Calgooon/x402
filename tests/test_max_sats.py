"""1.1.15: a caller can cap what one call may cost.

`pay` and `upload` take ``--max-sats <N>``, a whole number of satoshis, 1 or more, anywhere
among their words; ``X402_MAX_SATS`` is the same cap for a run that gives no flag, and the
flag wins.  The cap is held against the quote this run reads, where it reads it
(``payment._quote_and_pay``): a quote above it stops the run before the wallet is asked to
pay, in one line that says the price and the cap, with both as numbers on stdout, and leaves
no record.  A quote at the cap or below it is paid, and the run prints what a run with no cap
prints.  A run that goes on from an earlier record makes no new payment request, so no cap
applies to it, and it says so.  `execute-action` takes no cap.

The same faked door and wallet as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import base64
import hashlib
import json

import pytest
import requests

from lib import payment
from lib import session as session_mod
from lib.headers import filter_signable_headers
from lib.serialize import serialize_response
from test_action_and_kept_copy import ACTION, SECOND, _files, asked  # noqa: F401  (the fixture)
from test_every_ending import _main
from test_found_by_its_request import REQUEST, _asks_about
from test_paid_upload_unfinished import ENTRIES, _closed_path, _paid, _run, storage  # noqa: F401
from test_payment_status import KEPT, SERVER, TXID, URL, Door, answer, door  # noqa: F401
from test_served_and_given import BODY, PAY, REPLAYED

HOST = "service.example.test"
PRICE = "x-bsv-payment-satoshis-required"


def line(quoted: int, cap: int) -> str:
    return (f"{HOST} quoted {quoted} sats for this call, above the cap of {cap} sats: this run "
            "did not ask your wallet to pay, paid nothing and made no payment request. To pay "
            f"this price, give --max-sats {quoted} or more; with no --max-sats and no "
            "X402_MAX_SATS there is no cap.")


UNUSED = ("The cap of {} sats is for a new payment request: this run goes on from an earlier "
          "record of this request and makes none.")


def _quotes(door, monkeypatch, *prices):  # noqa: F811
    """The door's 402 names these prices, a quote each; the last one from then on."""
    left, ask = list(prices), door._request

    def request(method, url, headers, data, timeout, **options):
        response = ask(method, url, headers, data, timeout, **options)
        if response.status_code == 402 and PRICE in response.headers:
            response.headers[PRICE] = str(left.pop(0) if len(left) > 1 else left[0])
            payload = serialize_response(
                base64.b64decode(headers["x-bsv-auth-request-id"]), 402,
                filter_signable_headers(response.headers), response.content or None)
            response.headers["x-bsv-auth-signature"] = hashlib.sha256(payload).hexdigest()
        return response
    monkeypatch.setattr(requests, "request", request)


def _spent(door, net) -> list:  # noqa: F811
    """Every wallet call that pays, or derives where a payment goes."""
    derived = [params for _, params in net.wallet_calls
               if (params or {}).get("protocolID") == payment.PAYMENT_PROTOCOL]
    return [*door.actions, *derived]


def _records() -> list:
    """Every file the helper keeps under its folder: records and locks."""
    root = payment.PENDING_DIR.parent
    return sorted(str(file.relative_to(root)) for folder in ("pending", "closed", "locks")
                  for file in (root / folder).rglob("*") if file.is_file())


def _channels(monkeypatch, capsys, entry, *argv):
    """(exit code, stdout, stderr), each whole."""
    capsys.readouterr()
    code = _main(monkeypatch, entry, *argv)
    seen = capsys.readouterr()
    return code, seen.out, seen.err


# --- a quote above the cap ------------------------------------------------------------------------

# Where the flag stands among `pay`'s words, in both of its spellings.
PLACES = {
    "last": [*PAY, "--max-sats", "100"],
    "before the method": ["pay", "--max-sats", "100", *REQUEST],
    "before the body": ["pay", "POST", URL, "--max-sats", "100", BODY],
    "with an equals sign": ["pay", "POST", "--max-sats=100", URL, BODY],
    "beside --pay-again": ["pay", "--pay-again", *REQUEST, "--max-sats", "100"],
}


@ENTRIES
@pytest.mark.parametrize("place", PLACES)
def test_a_quote_above_the_cap_stops_before_the_wallet_is_asked_to_pay(
        door, net, monkeypatch, capsys, entry, place):  # noqa: F811
    _quotes(door, monkeypatch, 500)
    code, out, err = _channels(monkeypatch, capsys, entry, *PLACES[place])
    assert code == 1
    assert _spent(door, net) == []                      # createAction: 0 calls
    assert door.payments_presented() == [] and len(door.requests) == 1
    # One line, and the two numbers as numbers.
    if entry == "helpers":
        assert json.loads(out) == {"error": "PaymentError", "message": line(500, 100),
                                   "quoted_sats": 500, "max_sats": 100}
        assert "cap of" not in err
    else:
        assert json.loads(out) == {"quoted_sats": 500, "max_sats": 100}
        assert [said for said in err.splitlines() if "cap of" in said] == [
            "Error: Payment error: " + line(500, 100)]
    # No record, and no lock left: of this run the disk holds its sign-in with the door.
    assert _records() == []
    assert len(list(session_mod.SESSION_DIR.glob("*.json"))) == 1


@ENTRIES
@pytest.mark.parametrize("cap", [5, 6, 2_100_000_000_000_000])
def test_a_quote_at_the_cap_or_below_it_is_paid(door, monkeypatch, capsys, entry, cap):  # noqa: F811
    door.paid.append(answer(200, KEPT))
    code, out, said = _run(monkeypatch, capsys, entry, *PAY, "--max-sats", str(cap))
    assert code == 0 and out["payment"]["txid"] == TXID and len(door.actions) == 1
    assert door.actions[0]["outputs"][0]["satoshis"] == 5
    assert "quoted_sats" not in out and "max_sats" not in out and "cap of" not in said


def _alone(net, monkeypatch, capsys, base, entry, *argv):
    """A run at a door of its own, under ``base``, its random draws the same each time:
    (exit code, stdout, stderr), ``base`` taken out."""
    base.mkdir()
    each = Door(net, monkeypatch, base)
    each.paid.append(answer(200, KEPT))
    monkeypatch.setattr(session_mod, "SESSION_DIR", base / "sessions")
    drawn = iter(range(10_000))
    monkeypatch.setattr(payment.os, "urandom", lambda n: hashlib.sha256(
        str(next(drawn)).encode()).digest()[:n].ljust(n, b"0"))
    code, out, err = _channels(monkeypatch, capsys, entry, *argv)
    return code, out.replace(str(base), "X"), err.replace(str(base), "X")


@ENTRIES
@pytest.mark.parametrize("given", ["the flag", "the environment"])
def test_a_cap_the_quote_does_not_pass_changes_nothing_a_run_prints(
        net, monkeypatch, capsys, tmp_path, entry, given):
    plain = _alone(net, monkeypatch, capsys, tmp_path / "a", entry, *PAY)
    if given == "the environment":
        monkeypatch.setenv("X402_MAX_SATS", "5")
    capped = _alone(net, monkeypatch, capsys, tmp_path / "b", entry, *PAY,
                    *(["--max-sats", "5"] if given == "the flag" else []))
    assert plain[0] == 0 and capped == plain


@ENTRIES
@pytest.mark.parametrize("read,own,stops", [(5, 500, True), (500, 5, False)])
def test_the_cap_is_held_against_the_quote_this_run_reads(
        door, net, monkeypatch, capsys, entry, read, own, stops):  # noqa: F811
    """A read made before the run was quoted one price; the run's own 402 names another."""
    _quotes(door, monkeypatch, read, own)
    code, _, said = _run(monkeypatch, capsys, entry, "auth", *REQUEST)
    assert code == 0 and f'"{read}"' in said and f'"{own}"' not in said
    door.quotes = 1
    door.paid.append(answer(200, KEPT))
    code, out, said = _run(monkeypatch, capsys, entry, *PAY, "--max-sats", "100")
    if stops:
        assert code == 1 and (out["quoted_sats"], out["max_sats"]) == (500, 100)
        assert line(500, 100) in said and _spent(door, net) == []
    else:
        assert code == 0 and door.actions[0]["outputs"][0]["satoshis"] == 5


# --- a run that goes on from an earlier record ----------------------------------------------------

def _left_open(door, monkeypatch, capsys, how):  # noqa: F811
    """A payment of 5 sats made, its answer not got: the record is open."""
    door.now[0] = 1060
    door.manifest = {}
    door.paid.extend([requests.ConnectionError("lost")] * 10 if how == "presented again"
                     else [REPLAYED])
    assert _run(monkeypatch, capsys, "helpers", *PAY)[0] == 1
    if how == "presented again":
        door.paid[:] = [answer(200, KEPT)]
    else:
        door.manifest = {"capabilities": {"paymentStatus": "/payments/{txid}"}}
        _asks_about(door, monkeypatch, TXID, KEPT)


@ENTRIES
@pytest.mark.parametrize("how", ["presented again", "the door asked"])
@pytest.mark.parametrize("given", ["the flag", "the environment", "none"])
def test_a_run_that_goes_on_from_an_earlier_record_is_not_capped_and_pays_nothing_new(
        door, monkeypatch, capsys, entry, how, given):  # noqa: F811
    _left_open(door, monkeypatch, capsys, how)
    if given == "the environment":
        monkeypatch.setenv("X402_MAX_SATS", "1")
    code, out, err = _channels(monkeypatch, capsys, entry, *PAY,
                               *(["--max-sats", "1"] if given == "the flag" else []))
    assert code == 0 and TXID in out and len(door.actions) == 1
    assert "quoted_sats" not in out
    said = [each for each in err.splitlines() if "cap of" in each]
    assert said == ([] if given == "none" else [UNUSED.format(1)])


@ENTRIES
def test_pay_again_with_a_cap_below_the_price_stops_and_leaves_the_earlier_record_as_it_was(
        door, net, monkeypatch, capsys, entry):  # noqa: F811
    door.manifest = {}
    door.paid.append(REPLAYED)
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 1
    [path] = payment.PENDING_DIR.glob("*.json")
    before = json.loads(path.read_text())
    door.quotes = 1
    code, out, said = _run(monkeypatch, capsys, entry, *PAY, "--pay-again", "--max-sats", "4")
    assert code == 1 and (out["quoted_sats"], out["max_sats"]) == (5, 4) and line(5, 4) in said
    assert len(door.actions) == 1 and len(door.payments_presented()) == 1
    assert json.loads(path.read_text()) == before and _records() == [f"pending/{TXID}.json"]
    # With a cap the price does not pass, the new payment is made.
    door.quotes, door.txids = 1, [SECOND]
    door.paid.append(answer(200, KEPT))
    code, out, _ = _run(monkeypatch, capsys, entry, *PAY, "--pay-again", "--max-sats", "5")
    assert code == 0 and out["payment"]["txid"] == SECOND and len(door.actions) == 2
    assert "bought_again_at" in json.loads(path.read_text())


# --- the environment's default --------------------------------------------------------------------

@ENTRIES
def test_the_environment_s_cap_holds_for_a_run_with_no_flag(
        door, net, monkeypatch, capsys, entry):  # noqa: F811
    monkeypatch.setenv("X402_MAX_SATS", "4")
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 1 and (out["quoted_sats"], out["max_sats"]) == (5, 4)
    assert line(5, 4) in said and _spent(door, net) == [] and _records() == []


@ENTRIES
@pytest.mark.parametrize("flag,environment,paid", [("5", "1", True), ("4", "500000", False),
                                                   ("5", "no number", True)])
def test_the_flag_wins_over_the_environment(
        door, net, monkeypatch, capsys, entry, flag, environment, paid):  # noqa: F811
    monkeypatch.setenv("X402_MAX_SATS", environment)
    door.paid.append(answer(200, KEPT))
    code, out, _ = _run(monkeypatch, capsys, entry, *PAY, "--max-sats", flag)
    if paid:
        assert code == 0 and len(door.actions) == 1
    else:
        assert code == 1 and out["max_sats"] == 4 and _spent(door, net) == []


# --- a cap that is no whole number of 1 or more ---------------------------------------------------

NO_CAPS = ["0", "-5", "1.5", "ten", "", "1e3", " 5", "5 ", "+5", "0x10", "1_000", "\u0665"]


def _refused(code, out, err, entry, name, value):
    told = out["message"] if entry == "helpers" else err
    assert f"{name} must be a whole number of satoshis, 1 or more, and is " in told
    assert "this run made no request" in told
    if value.strip() and value.isascii():
        assert f'"{value.strip()}"' in told or f'"{value}"' in told
    if entry == "helpers":
        assert code == 1 and out["error"] == "UsageError" and list(out) == ["error", "message"]
    else:
        assert code == 2 and out == {} and len(err.splitlines()) == 1


@ENTRIES
@pytest.mark.parametrize("value", NO_CAPS)
@pytest.mark.parametrize("named", ["--max-sats", "X402_MAX_SATS"])
@pytest.mark.parametrize("command", ["pay", "upload"])
def test_a_cap_that_is_no_whole_number_of_1_or_more_is_refused_before_any_request(
        door, net, storage, monkeypatch, capsys, entry, value, named, command):  # noqa: F811
    # By a name, which a run that goes on looks up in the registry first.
    argv = ["pay", "POST", "some-agent/paid", BODY] if command == "pay" else list(storage.argv)
    if named == "X402_MAX_SATS":
        monkeypatch.setenv(named, value)
    else:
        argv += ["--max-sats=" + value]
    code, out, err = _channels(monkeypatch, capsys, entry, *argv)
    _refused(code, json.loads(out) if out else {}, err, entry, named, value)
    assert door.requests == [] and net.wallet_calls == [] and net.gets == []
    assert _spent(door, net) == [] and _records() == [] and storage.puts == []


@ENTRIES
@pytest.mark.parametrize("command", ["pay", "upload"])
def test_the_flag_with_no_number_after_it_is_refused(
        door, net, storage, monkeypatch, capsys, entry, command):  # noqa: F811
    argv = [*(PAY if command == "pay" else storage.argv), "--max-sats"]
    code, out, err = _channels(monkeypatch, capsys, entry, *argv)
    assert code != 0 and door.requests == [] and net.wallet_calls == []
    assert "--max-sats" in out + err and _records() == []


# --- upload ---------------------------------------------------------------------------------------

@ENTRIES
def test_an_upload_s_cap_is_held_against_the_upload_s_own_payment(
        door, net, storage, monkeypatch, capsys, entry):  # noqa: F811
    code, out, err = _channels(monkeypatch, capsys, entry, *storage.argv, "--max-sats", "4")
    assert code == 1 and _spent(door, net) == [] and storage.puts == [] and _records() == []
    if entry == "helpers":
        assert json.loads(out) == {"error": "UploadError", "quoted_sats": 5, "max_sats": 4,
                                   "message": "/upload stopped: " + line(5, 4)}
    else:
        assert json.loads(out) == {"quoted_sats": 5, "max_sats": 4}
        assert err.splitlines() == ["Error: /upload stopped: " + line(5, 4)]
    # At the cap it is paid for, and the file is sent.
    door.quotes = 1
    door.paid.append(_paid())
    code, out, said = _run(monkeypatch, capsys, entry, *storage.argv, "--max-sats", "5")
    assert code == 0 and out["amountSats"] == 5 and len(door.actions) == 1
    assert len(storage.puts) == 1 and "cap of" not in said


@ENTRIES
def test_an_upload_that_goes_on_from_its_paid_place_is_not_capped(
        door, storage, monkeypatch, capsys, entry):  # noqa: F811
    door.paid.append(_paid())
    storage.outcomes.append(500)
    assert _run(monkeypatch, capsys, entry, *storage.argv)[0] == 1
    code, out, err = _channels(monkeypatch, capsys, entry, "upload", "--max-sats", "1",
                               *storage.argv[1:])
    assert code == 0 and json.loads(out)["status"] == "success" and len(door.actions) == 1
    assert [each for each in err.splitlines() if "cap of" in each] == [UNUSED.format(1)]


# --- the commands that make no payment request ----------------------------------------------------

@pytest.mark.parametrize("flag", [["--max-sats", "5"], ["--max-sats=5"]])
@pytest.mark.parametrize("first", [True, False], ids=["before the action", "after it"])
def test_execute_action_takes_no_cap(asked, net, monkeypatch, capsys, flag, first):  # noqa: F811
    words = [*flag, json.dumps(ACTION)] if first else [json.dumps(ACTION), *flag]
    code, out, err = _channels(monkeypatch, capsys, "helpers", "execute-action", *words)
    assert code == 1 and json.loads(out) == {"error": "UsageError", "message": (
        "execute-action takes no --max-sats: what an action costs is for your wallet to show, "
        "and this run did not ask it")}
    assert asked.waits == [] and net.wallet_calls == []
    assert _files("pending") == _files("closed") == []


@ENTRIES
@pytest.mark.parametrize("flag", [["--max-sats", "1"], ["--max-sats=1"]])
def test_retry_payment_takes_the_flag_with_a_copied_command_and_changes_nothing(
        door, monkeypatch, capsys, entry, flag):  # noqa: F811
    _left_open(door, monkeypatch, capsys, "presented again")
    code, out, said = _run(monkeypatch, capsys, entry, "retry-payment", "POST", URL, *flag, BODY)
    assert code == 0 and out["payment"]["txid"] == TXID and len(door.actions) == 1
    assert "cap of" not in said


def test_a_caller_of_the_library_gives_the_cap_to_paid_request(door, monkeypatch):  # noqa: F811
    """The environment's default is the commands': the library reads the cap it is given."""
    monkeypatch.setenv("X402_MAX_SATS", "1")
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL, body=BODY, max_sats=4)
    assert (stop.value.quoted_sats, stop.value.max_sats) == (5, 4) and door.actions == []
    assert str(stop.value) == line(5, 4)
