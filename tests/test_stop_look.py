"""The look a stop makes before it speaks, and the clock in its words.

- The look has one overall time budget (STOP_LOOK_BUDGET): a slow wallet read
  deep is "could not be asked", and pay still stops with its sentence.
- --pay-again does not look at the wallet for the records it passes over.
- A found payment whose source gave nothing a few seconds before the quote
  ended is not said to have outlived the quote while the quote is open.

No real wallet or network is touched; the clock is the fixture's.
"""
from __future__ import annotations
import json
import time

import pytest

from lib import beef, payment
from test_found_payment import _lost, _record, _wallet
from test_payment_retry import URL, server  # noqa: F401  (fixture)
from test_money_sequences import _listing

STOP_WORDS = "Do not pay again: give this record to service.example.test's operator"


def _undelivered_record(server, monkeypatch):
    """pay: the answer is lost, the wallet lists the payment `sending`, no source has
    it, the quote ends: an UNDELIVERED record."""
    outcomes, actions, calls, _, now, _ = server
    listing, _ = _listing(["sending"])
    _wallet(monkeypatch, server, _lost, listing)
    with pytest.raises(payment.PaymentError, match="did not present it"):
        payment.paid_request("POST", URL)
    return _record()


def test_a_deep_look_at_a_slow_wallet_stops_at_its_budget(server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    path, record = _undelivered_record(server, monkeypatch)
    record["wallet_total"] = 0                    # 10,000 actions since: a 200-page read
    path.write_text(json.dumps(record))
    clock, asked = [0.0], []

    def slow(now_, actions_):                     # each call takes 10 seconds
        asked.append(1)
        clock[0] += 10
        return 10_000, [{"status": "completed"}] * 10_000

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    _wallet(monkeypatch, server, _lost, slow)
    now[0] = record["expires_at"] + 60
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    assert "Your wallet could not be asked (at" in words and STOP_WORDS in words, words
    assert "the money is not lost" not in words
    assert len(asked) * 10 <= payment.STOP_LOOK_BUDGET + 10, len(asked)
    assert len(actions) == 1


def test_pay_again_does_not_look_at_the_records_it_passes_over(server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    path, record = _undelivered_record(server, monkeypatch)
    now[0] = record["expires_at"] + 60
    looked = []
    monkeypatch.setattr(payment, "_look", lambda r: looked.append(r.get("txid")) or
                        payment.LOOK_NOT)
    bought = object()                             # the new purchase is not this test's
    monkeypatch.setattr(payment, "_quote_and_pay", lambda *a, **k: bought)
    assert payment.paid_request("POST", URL, pay_again=True) is bought
    assert looked == []
    assert json.loads(path.read_text())["bought_again_at"]


def test_a_source_that_gave_nothing_inside_the_quote_is_not_said_to_have_run_out(
        server, net, monkeypatch):
    outcomes, actions, calls, _, now, _ = server
    listing, _ = _listing(["sending"])
    _wallet(monkeypatch, server, _lost, listing)
    monkeypatch.setattr(beef, "fetch_beef", lambda *a, **k: None)   # gave up just before the end
    with pytest.raises(payment.PaymentError) as stop:
        payment.paid_request("POST", URL)
    words = str(stop.value)
    assert payment._window_open(_record()[1])
    assert "quote ended" not in words and "`retry-payment` on this record presents" in words, words
