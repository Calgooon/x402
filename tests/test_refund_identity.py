"""What the helper keeps of a refund it took in is kept per wallet identity.

Two wallets on one machine share the helper's folder (a wallet url per command).  The
note that a refund was taken in, and the saved-refund record beside it, belong to the
identity that took it in: another identity's replay of the same receipt is still
offered to its own wallet, once.  When the identity cannot be read, no refund is
skipped.  And the note is written only after the wallet accepted, under a name that is
a txid (64 hex characters) or not at all.

The suite's signed fake door, polled with `auth`.  No socket is reached.
"""
from __future__ import annotations

import json

import pytest

from lib import metanet, payment
from lib import refund as refund_mod
from test_replayed_refund import REPLAYED, _poll, _wallet
from test_review_folds import REFUND
from test_reviewed_sequences import URL, _main, door  # noqa: F401  (the fixture)
from test_payment_retry import server  # noqa: F401  (the fixture)

WALLET_B = "http://localhost:3322"


def _taken_files():
    root = payment.PENDING_DIR.parent / "refunds"
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.is_dir() else []


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_another_wallet_s_replay_of_a_refund_one_wallet_took_in_is_imported_once(
        door, monkeypatch, capsys, use_wallet, entry):
    calls = _wallet(monkeypatch)
    assert _poll(door, monkeypatch, capsys, entry, REPLAYED)[0] == 0 and len(calls) == 1
    use_wallet(WALLET_B)
    code, printed = _poll(door, monkeypatch, capsys, entry, REPLAYED)
    assert code == 0 and len(calls) == 2, "wallet B's replay was skipped on A's note"
    assert '"accepted": true' in printed.out
    assert _poll(door, monkeypatch, capsys, entry, REPLAYED)[0] == 0 and len(calls) == 2


def _save_imported(identity):
    """A saved refund record of ``identity``, imported by hand, holding REFUND itself."""
    import base64
    payment._ensure_dirs()
    body = json.dumps({"status": "failed", "refund": REFUND}).encode()
    (payment.PENDING_DIR / f"refund-{REFUND['txid']}.json").write_text(json.dumps({
        "state": "refund-not-imported", "refund_txid": REFUND["txid"],
        "identity_key": identity, "refund_imported": True,
        "response": {"status": 200, "body": base64.b64encode(body).decode()}}))


def test_a_saved_refund_another_identity_imported_does_not_skip_this_one_s(
        door, monkeypatch, capsys, use_wallet):
    calls = _wallet(monkeypatch)
    _save_imported("02" + "aa" * 32)
    use_wallet(WALLET_B)
    assert not refund_mod.refund_taken(REFUND["txid"])
    assert _poll(door, monkeypatch, capsys, "helpers", REPLAYED)[0] == 0 and len(calls) == 1


def test_a_saved_refund_this_identity_imported_skips_this_one_s(
        door, monkeypatch, capsys, use_wallet):
    calls = _wallet(monkeypatch)
    use_wallet(WALLET_B)
    _save_imported(metanet.get_identity_key())
    assert _taken_files() == []                     # only the saved record can skip it
    assert refund_mod.refund_taken(REFUND["txid"])
    assert _poll(door, monkeypatch, capsys, "helpers", REPLAYED)[0] == 0 and calls == []


def test_when_the_identity_cannot_be_read_no_refund_is_skipped(door, monkeypatch, capsys):
    calls = _wallet(monkeypatch)
    assert _poll(door, monkeypatch, capsys, "helpers", REPLAYED)[0] == 0 and len(calls) == 1
    assert refund_mod.refund_taken(REFUND["txid"])

    def unreadable():
        raise metanet.MetaNetClientError("the wallet did not answer")

    monkeypatch.setattr(metanet, "get_identity_key", unreadable)
    assert not refund_mod.refund_taken(REFUND["txid"])
    before = _taken_files()
    refund_mod._mark_taken("ab" * 32)               # no identity: no note, of any name
    assert _taken_files() == before


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_the_note_is_written_only_after_the_wallet_accepted(door, monkeypatch, capsys, entry):
    calls = _wallet(monkeypatch, {"accepted": False})
    assert _poll(door, monkeypatch, capsys, entry, REPLAYED)[0] == 1 and len(calls) == 1
    assert _taken_files() == []
    seen = []

    def internalize(**kwargs):
        seen.append(_taken_files())                 # nothing noted before the wallet answers
        calls.append(kwargs)
        return {"accepted": True}

    monkeypatch.setattr(refund_mod, "internalize_action", internalize)
    assert _poll(door, monkeypatch, capsys, entry, REPLAYED)[0] == 0 and len(calls) == 2
    assert seen == [[]] and len(_taken_files()) == 1


@pytest.mark.parametrize("txid", ["x" * 10, "../" + "a" * 61, "A" * 63, "a" * 65, "g" * 64])
def test_a_txid_that_is_not_64_hex_characters_never_names_a_file(
        door, monkeypatch, capsys, txid):
    _wallet(monkeypatch)
    _poll(door, monkeypatch, capsys, "helpers", dict(REFUND, txid=txid))
    assert _taken_files() == []
    home = payment.PENDING_DIR.parent.parent
    assert not [p for p in home.rglob("*") if txid.strip("./") in p.name]


@pytest.mark.parametrize("entry", ["cli", "helpers"])
def test_a_free_read_through_pay_with_a_refused_refund_exits_as_1_1_8_does(
        door, monkeypatch, capsys, entry):
    """No payment was made (no 402): only a PAID answer changes the exit.  1.1.8:
    brc31_helpers.py imports the refund and exits 1 when the wallet refuses it; cli.py's
    `pay` imports nothing of a free read and exits 0."""
    _wallet(monkeypatch, {"accepted": False})
    door.outcomes.append((200, {"status": "failed", "refund": REFUND}, True))
    capsys.readouterr()
    code = _main(monkeypatch, entry, "pay", "GET", URL)
    printed = capsys.readouterr()
    assert code == (1 if entry == "helpers" else 0), printed


@pytest.mark.parametrize("name", ["x" * 10, "../" + "a" * 61, "A" * 63, "a" * 65, "g" * 64])
def test_the_note_writer_names_no_file_by_a_name_that_is_not_64_hex_characters(door, name):
    refund_mod._mark_taken(name)
    assert _taken_files() == []
    home = payment.PENDING_DIR.parent.parent
    assert not [p for p in home.rglob("*") if name.strip("./") in p.name]
    refund_mod._mark_taken("ab" * 32)               # the same writer, a txid: one note
    assert [p.name for p in _taken_files()] == ["ab" * 32]
