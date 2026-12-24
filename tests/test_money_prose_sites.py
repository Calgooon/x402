"""No sentence about the buyer's money is written outside the one registry.

Every string literal and f-string part in the helper's code (lib/payment.py,
lib/upload.py, lib/refund.py, lib/action.py, cli.py and scripts/) that holds a money word
must be (a) inside payment.MONEY_CLAUSES, or (b) an exact string in
tests/money_prose_allowed.json, each with a one-word reason (a record key, a
header, a flag, a command, a log line, help text, the README's table, a label,
an error about the protocol or the wallet identity).
Docstrings are not printed and are not read.
"""
from __future__ import annotations
import ast
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "x402"
FILES = [SKILL / "lib" / "payment.py", SKILL / "lib" / "payment_status.py",
         SKILL / "lib" / "upload.py", SKILL / "lib" / "refund.py", SKILL / "lib" / "action.py",
         SKILL / "cli.py", *sorted((SKILL / "scripts").glob("*.py"))]
MONEY = re.compile(r"(?i)\b(pay|paid|paying|pays|payments?|coins?|sats|refunds?|refunded|money|"
                   r"operators?|operator's|sent|deliver\w*|held|lost|funds?|balances?|charged|credited|"
                   r"reimburs\w*)\b")
ALLOWED_FILE = Path(__file__).with_name("money_prose_allowed.json")
REASONS = {"key", "header", "flag", "log", "help", "table", "label", "command", "error"}


def money_prose(source: str) -> list[tuple[int, str]]:
    """(line, string) of every literal in ``source`` holding a money word, outside
    the registry's assignment and docstrings."""
    tree = ast.parse(source)
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                skip.add(id(body[0].value))
        if isinstance(node, ast.Assign) and any(getattr(target, "id", None) == "MONEY_CLAUSES"
                                                for target in node.targets):
            skip |= {id(sub) for sub in ast.walk(node)}
    return [(node.lineno, node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in skip and MONEY.search(node.value)]


def _allowed() -> dict:
    entries = json.loads(ALLOWED_FILE.read_text())
    for reason, text in entries:
        assert reason in REASONS, (reason, text)
    return {text: reason for reason, text in entries}


def _outside(path: Path, source: str | None = None) -> list[str]:
    allowed = _allowed()
    return [f"{path.name}:{line}: {text!r}"
            for line, text in money_prose(source if source is not None else path.read_text())
            if text not in allowed]


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_money_prose_outside_the_registry(path):
    assert _outside(path) == []


def test_the_allow_list_holds_only_strings_still_in_the_code():
    found = {text for path in FILES for _, text in money_prose(path.read_text())}
    stale = [text for text in _allowed() if text not in found]
    assert stale == []


def test_the_scan_fails_on_a_new_flat_sentence_at_a_call_site():
    """The sentence the sixth read added beside a money sentence, and passed both
    old scans with, now fails."""
    path = SKILL / "lib" / "payment.py"
    source = path.read_text()
    site = 'message = fmt("{}{}"'
    assert site in source
    scratch = source.replace(site, site[:-1] + ' You have paid; the money is not lost and your '
                             'coins are safe."', 1)
    assert scratch != source
    outside = _outside(path, scratch)
    assert any("the money is not lost" in line for line in outside), outside


@pytest.mark.parametrize("sentence", ["Your funds came back.", "Your balance is whole.",
                                      "You were not charged.", "The door credited you.",
                                      "The door will reimburse you."])
def test_the_scan_knows_the_words_a_money_sentence_can_hide_behind(sentence):
    """The seventh read's sentence ("your funds came back") passed the scan; now it
    and its kin fail it."""
    path = SKILL / "lib" / "upload.py"
    source = path.read_text()
    site = 'error = UploadError(fmt("{}. {} Record: {}."'
    assert site in source
    scratch = source.replace(site, site[:-1] + f' {sentence}"', 1)
    assert any(sentence in line for line in _outside(path, scratch))
