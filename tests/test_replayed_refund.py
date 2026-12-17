"""A door replays a paid refund's whole receipt on later polls: `refund` with every field
of the receipt AND `already_refunded: true`.  The helper imports it once: unless it
already took in that refund's txid.  `already_refunded: true` without a complete
receipt (the txid only) is 1.1.8's shape, unchanged.

The suite's signed fake door, polled with `auth` through both entry points.  No
socket is reached.
"""
from __future__ import annotations

import json

import pytest

from lib import payment
from lib import refund as refund_mod
from test_review_folds import REFUND
from test_reviewed_sequences import URL, _main, door  # noqa: F401  (the fixture)
from test_payment_retry import server  # noqa: F401  (the fixture)

REPLAYED = dict(REFUND, already_refunded=True)
TODAY = {"already_refunded": True, "txid": REFUND["txid"]}


def _wallet(monkeypatch, answer=None):
    calls = []

    def internalize(**kwargs):
        calls.append(kwargs)
        return answer if answer is not None else {"accepted": True}

    monkeypatch.setattr(refund_mod, "internalize_action", internalize)
    return calls


def _poll(door, monkeypatch, capsys, entry, refund):
    door.outcomes.append((200, {"status": "failed", "refund": refund}, True))
    capsys.readouterr()
    code = _main(monkeypatch, entry, "auth", "GET", URL)
    return code, capsys.readouterr()


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_a_replayed_receipt_is_imported_once_across_three_polls(
        door, monkeypatch, capsys, entry):
    calls = _wallet(monkeypatch)
    first = _poll(door, monkeypatch, capsys, entry, REPLAYED)
    assert first[0] == 0 and len(calls) == 1
    assert "took in" in first[1].err or '"accepted": true' in first[1].out
    for _ in range(2):
        code, printed = _poll(door, monkeypatch, capsys, entry, REPLAYED)
        assert code == 0 and len(calls) == 1
        assert "Error" not in printed.err and '"processed"' not in printed.out


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_a_receipt_imported_first_is_not_imported_again_when_replayed(
        door, monkeypatch, capsys, entry):
    calls = _wallet(monkeypatch)
    assert _poll(door, monkeypatch, capsys, entry, REFUND)[0] == 0 and len(calls) == 1
    code, printed = _poll(door, monkeypatch, capsys, entry, REPLAYED)
    assert code == 0 and len(calls) == 1 and '"processed"' not in printed.out


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_today_s_shape_imports_nothing_and_prints_nothing_of_it(
        door, monkeypatch, capsys, entry):
    calls = _wallet(monkeypatch)
    code, printed = _poll(door, monkeypatch, capsys, entry, TODAY)
    assert code == 0 and calls == []
    assert '"processed"' not in printed.out and "refund" not in printed.err.lower().replace(
        "already_refunded", "")
    assert not (payment.PENDING_DIR.parent / "refunds").exists()


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_a_replayed_receipt_the_wallet_refuses_is_saved_as_any_refused_import(
        door, monkeypatch, capsys, entry):
    calls = _wallet(monkeypatch, {"accepted": False})
    code, printed = _poll(door, monkeypatch, capsys, entry, REPLAYED)
    assert code == 1 and len(calls) == 1 and "import-refund" in printed.err + printed.out
    assert (payment.PENDING_DIR / f"refund-{REFUND['txid']}.json").exists()
    # Not taken in: the next replay is offered to the wallet again.
    _wallet(monkeypatch)
    assert _poll(door, monkeypatch, capsys, entry, REPLAYED)[0] == 0


def test_a_wallet_that_already_holds_the_transaction_is_no_error(door, monkeypatch, capsys):
    calls = _wallet(monkeypatch, {"accepted": True, "isMerge": True})
    code, printed = _poll(door, monkeypatch, capsys, "helpers", REPLAYED)
    assert code == 0 and len(calls) == 1
    assert json.loads(printed.out)["refund"]["accepted"] is True
