"""A caller can cap what one call may cost.

`pay` and `upload` take ``--max-sats <N>``, a whole number of satoshis, 1 or more, anywhere
among their words; ``X402_MAX_SATS`` is a cap for every run of its environment.  Both are
read, and of two caps the lower holds.  The cap is held against the quote this run reads,
where it reads it (``payment._quote_and_pay``): a quote above it stops the run before the
wallet is asked to pay, in one line that says the price, the cap and which of the two it is,
with the price and the cap as numbers on stdout, and leaves no record.  A quote at the cap or
below it is paid, and the run prints what a run with no cap prints.  A run that goes on from
an earlier record makes no new payment request, so no cap applies to it, and it says so.
`execute-action` takes no cap.

A word that begins with a dash is a flag the command knows, or the run is refused before any
request: `pay`'s body that begins with one is the one word after ``--``, sent as it stands.
A word past the last place a command has is refused the same way, by name.

The same faked door and wallet as tests/test_payment_status.py.  No socket is reached.
"""
from __future__ import annotations

import base64
import hashlib
import json

import pytest
import requests

from conftest import KEY_A
from lib import payment
from lib import session as session_mod
from lib.channels import fmt, own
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


FLAG, ENVIRONMENT = "--max-sats", "X402_MAX_SATS"
STOPPED = ("{} quoted {} sats for this call, above the cap of {} sats ({}): this run did not ask "
           "your wallet to pay, paid nothing and made no payment request. ")


def line(quoted: int, cap: int) -> str:
    """The stop when the flag's cap held and the environment holds none below the price."""
    return (STOPPED.format(HOST, quoted, cap, FLAG) + "To pay "
            f"this price, give --max-sats {quoted} or more; with no --max-sats and no "
            "X402_MAX_SATS there is no cap.")


def line_of_the_environment(quoted: int, cap: int, held: str = ENVIRONMENT,
                            both: bool = False) -> str:
    """The stop when the environment's cap is below the price (``both``: the flag's too);
    ``held`` is the lower of the two, the one the line names."""
    who = "each of --max-sats and X402_MAX_SATS" if both else "X402_MAX_SATS"
    return (STOPPED.format(HOST, quoted, cap, held) + "X402_MAX_SATS is set in the "
            "environment, and a higher --max-sats does not raise it: of two caps the lower "
            f"holds. To pay this price, {who} must be {quoted} or more, or not set.")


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


@ENTRIES
def test_a_stop_by_the_cap_names_no_earlier_record_s_links(
        door, net, monkeypatch, capsys, entry):  # noqa: F811
    """`--pay-again` passes over a record that holds a door's refund links; the cap's stop
    is not that record's."""
    links = {"claim_id": "claim-of-the-earlier",
             "owed_url": "https://service.example.test/owed/earlier"}
    door.manifest = {}
    door.paid.append(REPLAYED)
    assert _run(monkeypatch, capsys, entry, *PAY)[0] == 1
    [path] = payment.PENDING_DIR.glob("*.json")
    path.write_text(json.dumps({**json.loads(path.read_text()), "door_routes": links}))
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 1 and out["refund_links"] == links       # the record's own stop names them
    door.quotes = 1
    code, out, said = _run(monkeypatch, capsys, entry, *PAY, "--pay-again", "--max-sats", "4")
    assert code == 1 and out["quoted_sats"] == 5 and line(5, 4) in said
    assert "refund_links" not in out and "owed/earlier" not in said
    assert "claim-of-the-earlier" not in said and len(door.actions) == 1


# --- the environment's default --------------------------------------------------------------------

@ENTRIES
def test_the_environment_s_cap_holds_for_a_run_with_no_flag(
        door, net, monkeypatch, capsys, entry):  # noqa: F811
    monkeypatch.setenv("X402_MAX_SATS", "4")
    code, out, said = _run(monkeypatch, capsys, entry, *PAY)
    assert code == 1 and (out["quoted_sats"], out["max_sats"]) == (5, 4)
    assert line_of_the_environment(5, 4) in said
    assert _spent(door, net) == [] and _records() == []


# --- of two caps, the lower holds -----------------------------------------------------------------

COMMANDS = pytest.mark.parametrize("command", ["pay", "upload"])


def _priced(request, door, monkeypatch, command, price=100) -> list:  # noqa: F811
    """The command's words, at a door that quotes ``price`` for it and serves it once paid."""
    if command == "pay":
        argv = list(PAY)
        door.paid.append(answer(200, KEPT))
    else:
        argv = list(request.getfixturevalue("storage").argv)
        door.paid.append(_paid())
    _quotes(door, monkeypatch, price)
    return argv


# (the flag's cap, the environment's, the line a price of 100 stops with)
LOWER = {
    "the environment's, a flag at the price": (
        100, 50, line_of_the_environment(100, 50)),
    "the environment's, a flag far above it": (
        2_100_000_000_000_000, 99, line_of_the_environment(100, 99)),
    "the flag's, the environment at the price": (50, 100, line(100, 50)),
    "the flag's, the environment far above it": (99, 2_100_000_000_000_000, line(100, 99)),
    "the flag's, the environment below the price too": (
        40, 80, line_of_the_environment(100, 40, FLAG, both=True)),
    "the environment's, the flag below the price too": (
        80, 40, line_of_the_environment(100, 40, both=True)),
    "both the same": (50, 50, line_of_the_environment(100, 50, both=True)),
}


@ENTRIES
@COMMANDS
@pytest.mark.parametrize("case", LOWER)
def test_of_two_caps_the_lower_holds_and_the_stop_names_it(
        request, door, net, monkeypatch, capsys, entry, command, case):  # noqa: F811
    flag, environment, told = LOWER[case]
    argv = _priced(request, door, monkeypatch, command)
    monkeypatch.setenv("X402_MAX_SATS", str(environment))
    code, out, err = _channels(monkeypatch, capsys, entry, *argv, "--max-sats", str(flag))
    assert code == 1 and "Paying" not in err
    assert _spent(door, net) == [] and _records() == []         # createAction: 0 calls
    assert door.payments_presented() == [] and len(door.requests) == 1
    numbers = {"quoted_sats": 100, "max_sats": min(flag, environment)}
    told = ("" if command == "pay" else "/upload stopped: ") + told
    if entry == "helpers":
        assert json.loads(out) == {"message": told, **numbers, "error": (
            "PaymentError" if command == "pay" else "UploadError")}
        assert "cap of" not in err
    else:
        assert json.loads(out) == numbers
        assert [said for said in err.splitlines() if "cap of" in said] == [
            "Error: " + ("Payment error: " if command == "pay" else "") + told]


@ENTRIES
@COMMANDS
@pytest.mark.parametrize("flag,environment", [(100, 100), (100, 500), (500, 100)])
def test_two_caps_at_the_price_or_above_it_pay_once(
        request, door, monkeypatch, capsys, entry, command, flag, environment):  # noqa: F811
    argv = _priced(request, door, monkeypatch, command)
    monkeypatch.setenv("X402_MAX_SATS", str(environment))
    code, out, said = _run(monkeypatch, capsys, entry, *argv, "--max-sats", str(flag))
    assert code == 0 and len(door.actions) == 1 and len(door.payments_presented()) == 1
    assert door.actions[0]["outputs"][0]["satoshis"] == 100
    assert "quoted_sats" not in out and "max_sats" not in out and "cap of" not in said
    # The one line a run that pays says of what it pays, before the wallet is asked.
    assert said.count(f"Paying 100 sats to {HOST}: the record is ") == 1


@ENTRIES
@COMMANDS
@pytest.mark.parametrize("price", [1, 2, 100, 2_100_000_000_000_000])
def test_a_cap_of_1_stops_at_every_price_above_1_satoshi_and_says_the_price(
        request, door, net, monkeypatch, capsys, entry, command, price):  # noqa: F811
    argv = _priced(request, door, monkeypatch, command, price)
    code, out, said = _run(monkeypatch, capsys, entry, *argv, "--max-sats", "1")
    if price == 1:                                      # at the cap: paid
        assert code == 0 and door.actions[0]["outputs"][0]["satoshis"] == 1
    else:
        assert code == 1 and (out["quoted_sats"], out["max_sats"]) == (price, 1)
        assert f"{HOST} quoted {price} sats for this call" in said and "Paying" not in said
        assert _spent(door, net) == [] and _records() == []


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
@COMMANDS
@pytest.mark.parametrize("flag,environment,named", [
    ("5", "no number", ENVIRONMENT), ("500000", "0", ENVIRONMENT), ("5", "", ENVIRONMENT),
    ("no number", "5", FLAG), ("0", "500000", FLAG), ("1.5", "ten", FLAG)])
def test_each_cap_is_read_and_one_wrongly_written_is_refused_whatever_the_other_holds(
        door, net, storage, monkeypatch, capsys, entry, command, flag, environment,  # noqa: F811
        named):
    argv = ["pay", "POST", "some-agent/paid", BODY] if command == "pay" else list(storage.argv)
    monkeypatch.setenv("X402_MAX_SATS", environment)
    code, out, err = _channels(monkeypatch, capsys, entry, *argv, "--max-sats", flag)
    _refused(code, json.loads(out) if out else {}, err, entry, named,
             flag if named == FLAG else environment)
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


# --- a word that begins with a dash ---------------------------------------------------------------

# Words beside the flag's own spelling, each with a number.
NEAR = ["--max-sat {}", "--max {}", "--max_sats {}", "--maxsats {}", "--MAX-SATS {}",
        "-max-sats {}", "--max-sats:{}", "--max-sats{}", "--max-satoshis {}", "--max-sat={}",
        "\u2013max-sats {}", "\u2014max-sats {}", "\u2212\u2212max-sats={}", "\u2014max-sats={}"]
TAKES = {"pay": "pay takes --pay-again and --max-sats N (or --max-sats=N). A body that begins "
                "with a dash goes after --: pay POST <url> -- '-5'",
         "upload": "upload takes --pay-again, --max-sats N (or --max-sats=N) and "
                   "--public-base URL"}
MARK = ("pay takes -- after the method and the address, and one word after it, the body "
        "(pay POST <url> -- '-5'): this run made no request.")


def _told(code, out, err, entry, told):
    if entry == "helpers":
        assert code == 1 and json.loads(out) == {"error": "UsageError", "message": told}
    else:
        assert code == 2 and out == "" and err.splitlines() == ["Error: " + told]


def _unknown(code, out, err, entry, command, word):
    _told(code, out, err, entry, fmt("{} knows no flag {}: this run made no request. {}.",
                                     own(command), word, own(TAKES[command])))


@ENTRIES
@pytest.mark.parametrize("near", NEAR)
@pytest.mark.parametrize("place", ["after the body", "in the body's place", "before the body",
                                   "before the address", "before the method"])
def test_pay_refuses_a_flag_it_does_not_know_before_any_request(
        door, net, monkeypatch, capsys, entry, near, place):  # noqa: F811
    _quotes(door, monkeypatch, 500)
    door.paid.append(answer(200, KEPT))
    words = near.format(100).split()
    at = {"after the body": 4, "in the body's place": 3, "before the body": 3,
          "before the address": 2, "before the method": 1}[place]
    left = PAY[:3] if place == "in the body's place" else PAY
    _unknown(*_channels(monkeypatch, capsys, entry, *left[:at], *words, *left[at:]),
             entry, "pay", words[0])
    assert door.requests == [] and net.wallet_calls == [] and net.gets == []
    assert door.actions == [] and _records() == []


@ENTRIES
@pytest.mark.parametrize("near", NEAR)
@pytest.mark.parametrize("at", [4, 3, 2, 1])
def test_upload_refuses_a_flag_it_does_not_know_before_any_request(
        door, net, storage, monkeypatch, capsys, entry, near, at):  # noqa: F811
    door.paid.append(_paid())
    words = near.format(4).split()
    argv = [*storage.argv[:at], *words, *(storage.argv[at:] if at < 3 else [])]
    _unknown(*_channels(monkeypatch, capsys, entry, *argv), entry, "upload", words[0])
    assert door.requests == [] and net.wallet_calls == [] and storage.puts == []
    assert door.actions == [] and _records() == []


@ENTRIES
@pytest.mark.parametrize("command", ["pay", "upload"])
@pytest.mark.parametrize("word", ["--pay", "--pay-agian", "--cap=4", "--", "-x", "- max-sats 4",
                                  "--max-sats 4"])
def test_every_other_word_that_begins_with_a_dash_is_refused_after_the_command_s_words(
        door, net, storage, monkeypatch, capsys, entry, command, word):  # noqa: F811
    if word == "--" and (command == "pay" or entry == "cli"):
        pytest.skip("pay's mark for its body, held below; and argparse's own")
    argv = PAY if command == "pay" else storage.argv
    _unknown(*_channels(monkeypatch, capsys, entry, *argv, word), entry, command, word)
    assert door.requests == [] and net.wallet_calls == [] and _records() == []


@ENTRIES
@pytest.mark.parametrize("words", [["--cap", "100"], ["-", "max-sats", "100"], ["--pay-agian", BODY]])
def test_a_word_in_the_body_s_place_with_another_after_it_is_no_body(
        door, net, monkeypatch, capsys, entry, words):  # noqa: F811
    _unknown(*_channels(monkeypatch, capsys, entry, *PAY[:3], *words), entry, "pay", words[0])
    assert door.requests == [] and net.wallet_calls == [] and _records() == []


@ENTRIES
def test_a_flag_in_the_place_of_the_public_base_is_refused(
        door, net, storage, monkeypatch, capsys, entry):  # noqa: F811
    argv = [*storage.argv, "--public-base", "--max-sat=4"]
    _unknown(*_channels(monkeypatch, capsys, entry, *argv), entry, "upload", "--max-sat=4")
    assert door.requests == [] and net.wallet_calls == [] and _records() == []


# --- a word past a command's last place ---------------------------------------------------------

# What a command line leaves past the last place: a flag written with no dashes, a body the
# shell split in two, a second body.
STRAY = [["max-sats", "100"], ["max-sats=100"], ["100"], ["pay-again"], ['"more": 1}'],
         ['{"a": 1}', '{"b": 2}']]
ITS_WORDS = {"pay": "pay takes a method, an address and one body, quoted as one word",
             "upload": "upload takes a file, a server and a number of minutes",
             "execute-action": "execute-action takes an action's JSON, quoted as one word"}
DASHES = {"pay": "--max-sats N", "upload": "--max-sats N", "execute-action": "--again"}


def _no_place(code, out, err, entry, command, word):
    _told(code, out, err, entry, fmt(
        "{} has no place for the word {}: this run made no request. {}; a flag begins with "
        "two dashes, as {}.", own(command), word, own(ITS_WORDS[command]), own(DASHES[command])))


@ENTRIES
@pytest.mark.parametrize("stray", STRAY, ids=" ".join)
@pytest.mark.parametrize("flags", [[], ["--max-sats", "100"], ["--pay-again"]], ids=" ".join)
def test_pay_refuses_a_word_past_its_body_before_any_request(
        door, net, monkeypatch, capsys, entry, stray, flags):  # noqa: F811
    _quotes(door, monkeypatch, 500)
    door.paid.append(answer(200, KEPT))
    for argv in ([*PAY, *flags, *stray], [*PAY, *stray, *flags], ["pay", *flags, *REQUEST, *stray]):
        _no_place(*_channels(monkeypatch, capsys, entry, *argv), entry, "pay", stray[0])
        assert door.requests == [] and net.wallet_calls == [] and net.gets == []
        assert door.actions == [] and _records() == []


@ENTRIES
@pytest.mark.parametrize("stray", STRAY, ids=" ".join)
def test_upload_refuses_a_word_past_its_minutes_before_any_request(
        door, net, storage, monkeypatch, capsys, entry, stray):  # noqa: F811
    door.paid.append(_paid())
    for argv in ([*storage.argv, *stray], [*storage.argv, "--max-sats", "5", *stray],
                 [*storage.argv, *stray, "--public-base", "https://files.example.test"]):
        _no_place(*_channels(monkeypatch, capsys, entry, *argv), entry, "upload", stray[0])
        assert door.requests == [] and net.wallet_calls == [] and storage.puts == []
        assert door.actions == [] and _records() == []


@pytest.mark.parametrize("stray", [["again"], ["max-sats", "5"], [json.dumps(ACTION)],
                                   ["--agian"]], ids=" ".join)
@pytest.mark.parametrize("flags", [[], ["--again"]], ids=" ".join)
def test_execute_action_refuses_a_word_past_its_action_before_the_wallet_is_asked(
        asked, net, monkeypatch, capsys, stray, flags):  # noqa: F811
    argv = ["execute-action", json.dumps(ACTION), *flags, *stray]
    _no_place(*_channels(monkeypatch, capsys, "helpers", *argv), "helpers", "execute-action",
              stray[0])
    assert asked.waits == [] and net.wallet_calls == []
    assert _files("pending") == _files("closed") == []


@pytest.mark.parametrize("argv", [["pay", "POST", "name/paid", "--pay"],
                                  ["pay", "POST", "name/paid", "--max-sat", "4"],
                                  ["upload", "file", "--max-sat", "4"],
                                  ["upload", "file", "--public-b", "https://files.example.test"]])
def test_the_parser_reads_a_flag_by_its_whole_name(argv, capsys):
    import cli
    with pytest.raises(SystemExit) as refused:
        cli.build_parser().parse_args(argv)
    assert refused.value.code == 2


# --- pay's body: a word that begins with a dash is one only after `--` ----------------------------

# Alone where a body would stand: a flag written wrongly, a word pasted with a long dash, a
# flag and its number quoted as one word, and text that begins with a dash.
DASHED = ["--mx-sats=100", "--cap=100", "--budget=100", "--dry-run", "--help", "--pay-agian",
          "--pay", "\u2014cap=100", "\u2014pay-again", "\u2013\u2013max-sats=100", "-m100",
          "--cap 100", "-5", "-hello", "-", "---", "- one item\n- two items",
          "\u2014 said the cat", "\u2014Maxine said so", "--- a/file\n+++ b/file",
          "-----BEGIN PUBLIC KEY-----\nMFkw\n-----END PUBLIC KEY-----", " -5", "\t- an item"]


def _bodies(monkeypatch) -> list:
    """Every body a door is sent, as it came."""
    seen, ask = [], requests.request

    def request(method, url, headers, data, timeout, **options):
        seen.append(data)
        return ask(method, url, headers, data, timeout, **options)
    monkeypatch.setattr(requests, "request", request)
    return seen


@ENTRIES
@pytest.mark.parametrize("word", DASHED)
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_a_word_that_begins_with_a_dash_is_never_the_body_where_it_stands(
        door, net, monkeypatch, capsys, entry, word, method):  # noqa: F811
    _quotes(door, monkeypatch, 500)
    door.paid.append(answer(200, KEPT))
    if entry == "cli" and word == "--help":             # the parser's own flag: its usage
        with pytest.raises(SystemExit) as helped:
            _channels(monkeypatch, capsys, entry, "pay", method, URL, word)
        assert helped.value.code == 0 and "usage:" in capsys.readouterr().out
    else:
        _unknown(*_channels(monkeypatch, capsys, entry, "pay", method, URL, word),
                 entry, "pay", word)
    assert door.requests == [] and net.wallet_calls == [] and net.gets == []
    assert door.actions == [] and _records() == []


@ENTRIES
@pytest.mark.parametrize("word", [*DASHED, "--max-sats=1", "--max-sats", "--pay-again",
                                  "--again", "--", "-h"])
def test_the_word_after_two_dashes_is_the_body_as_it_stands(
        door, monkeypatch, capsys, entry, word):  # noqa: F811
    sent = _bodies(monkeypatch)
    door.paid.append(answer(200, KEPT))
    code, out, said = _run(monkeypatch, capsys, entry, "pay", "POST", URL, "--", word)
    assert code == 0 and out["payment"]["txid"] == TXID and len(door.actions) == 1
    assert sent == [b"-5" if word == " -5" else word.encode()] * 2    # JSON goes compact
    assert "cap of" not in said
    [path] = (payment.PENDING_DIR.parent / "closed").glob("*.json")
    key = payment.request_key("POST", URL, payment.request_digest(word))
    assert payment._is_of(json.loads(path.read_text()), key, KEY_A)


@ENTRIES
def test_a_cap_before_two_dashes_is_in_force_and_one_after_them_is_the_body(
        door, net, monkeypatch, capsys, entry):  # noqa: F811
    code, out, said = _run(monkeypatch, capsys, entry, "pay", "POST", "--max-sats", "4", URL,
                           "--", "--max-sats=100")
    assert code == 1 and (out["quoted_sats"], out["max_sats"]) == (5, 4) and line(5, 4) in said
    assert _spent(door, net) == [] and _records() == []
    door.quotes = 1
    door.paid.append(answer(200, KEPT))
    code, out, _ = _run(monkeypatch, capsys, entry, "pay", "--pay-again", "POST", URL,
                        "--max-sats=5", "--", "--max-sats=4")
    assert code == 0 and out["payment"]["txid"] == TXID and len(door.actions) == 1


@ENTRIES
@pytest.mark.parametrize("words", [
    ["POST", URL, "--"], ["POST", URL, "--", "-5", "-6"], ["POST", URL, "--", "--cap", "100"],
    ["POST", URL, BODY, "--", "-5"], ["POST", "--", URL], ["POST", "--", URL, "-5"],
    ["--", "POST", URL, "-5"], ["--max-sats", "100", "POST", URL, "--", "-5", "--pay-again"]],
    ids=lambda words: " ".join("URL" if word == URL else "BODY" if word == BODY else word
                               for word in words))
def test_two_dashes_take_one_word_after_them_and_the_method_and_address_before(
        door, net, monkeypatch, capsys, entry, words):  # noqa: F811
    _quotes(door, monkeypatch, 500)
    door.paid.append(answer(200, KEPT))
    _told(*_channels(monkeypatch, capsys, entry, "pay", *words), entry, MARK)
    assert door.requests == [] and net.wallet_calls == [] and net.gets == []
    assert door.actions == [] and _records() == []


@ENTRIES
@pytest.mark.parametrize("body", [BODY, "[-5]", '"-5"', "5", " hello", ' {"input": -5}', "",
                                  "hello - there", "a-b", "+5", "max-sats 100"])
def test_a_body_that_begins_with_no_dash_stands_where_it_always_has(
        door, monkeypatch, capsys, entry, body):  # noqa: F811
    door.paid.append(answer(200, KEPT))
    code, out, _ = _run(monkeypatch, capsys, entry, "pay", "POST", URL, body)
    assert code == 0 and out["payment"]["txid"] == TXID and len(door.actions) == 1
    [path] = (payment.PENDING_DIR.parent / "closed").glob("*.json")
    key = payment.request_key("POST", URL, payment.request_digest(body))
    assert payment._is_of(json.loads(path.read_text()), key, KEY_A)


@ENTRIES
@pytest.mark.parametrize("body", ["-5", "--pay-again", "--max-sats=1"])
def test_retry_payment_finds_the_record_by_the_words_pay_was_given(
        door, monkeypatch, capsys, entry, body):  # noqa: F811
    door.now[0] = 1060
    door.manifest = {}
    door.paid.extend([requests.ConnectionError("lost")] * 10)
    assert _run(monkeypatch, capsys, entry, "pay", "POST", URL, "--", body)[0] == 1
    door.paid[:] = [answer(200, KEPT)]
    code, out, _ = _run(monkeypatch, capsys, entry, "retry-payment", "POST", URL, "--", body)
    assert code == 0 and out["payment"]["txid"] == TXID and len(door.actions) == 1


@ENTRIES
def test_a_file_whose_name_begins_with_a_dash_is_a_file(
        door, storage, monkeypatch, capsys, entry, tmp_path):  # noqa: F811
    monkeypatch.chdir(tmp_path)
    (tmp_path / "\u2014notes.txt").write_bytes(b"hello")
    door.paid.append(_paid())
    code, out, _ = _run(monkeypatch, capsys, entry, "upload", "\u2014notes.txt",
                        *storage.argv[2:], "--max-sats", "5")
    assert code == 0 and out["amountSats"] == 5 and len(storage.puts) == 1


@ENTRIES
@pytest.mark.parametrize("minutes", ["-5", " -5 "])
def test_an_upload_s_minutes_are_a_whole_number_with_a_dash_or_none(
        door, storage, monkeypatch, capsys, entry, minutes):  # noqa: F811
    door.paid.append(_paid())
    code, out, _ = _run(monkeypatch, capsys, entry, *storage.argv[:3], minutes)
    assert code == 0 and out["amountSats"] == 5 and len(storage.puts) == 1
    assert out["retentionMinutes"] == -5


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
