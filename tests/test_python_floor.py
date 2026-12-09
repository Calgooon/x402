"""1.1.7: the helper runs on Python 3.9, the Python a Mac ships with.

The floor cannot rot: every module compiles and imports in a fresh
interpreter (CI runs this on 3.9 and on later versions), every module but the
two entry points carries ``from __future__ import annotations`` (so no
annotation is evaluated when a function is defined), and no construct that
needs 3.10 or later at run time appears anywhere. The entry points check the
version first and say in one sentence what to do; so do they when
``requests`` is missing.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "x402"
ENTRY_POINTS = [SKILL / "scripts" / "brc31_helpers.py", SKILL / "cli.py"]
FLOOR = (3, 9)
FUTURE = "from __future__ import annotations"


def python_files():
    out = subprocess.check_output(["git", "ls-files", "*.py"], cwd=ROOT, text=True)
    return [ROOT / p for p in out.split()]


def library_modules():
    return sorted("lib." + p.stem for p in (SKILL / "lib").glob("*.py") if p.stem != "__init__")


def run(code, *args, env=None):
    return subprocess.run([sys.executable, "-c", code, *map(str, args)], cwd=ROOT,
                          capture_output=True, text=True, env=env, timeout=60)


def test_every_module_imports_in_a_fresh_interpreter():
    code = (
        "import importlib, json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "for name in json.loads(sys.argv[2]):\n"
        "    importlib.import_module(name)\n"
        "import runpy\n"
        "for path in sys.argv[3:]:\n"
        "    runpy.run_path(path, run_name='imported')\n"
    )
    r = run(code, SKILL, json.dumps(library_modules()), *ENTRY_POINTS)
    assert r.returncode == 0, r.stderr


def test_every_file_compiles():
    for path in python_files():
        compile(path.read_text(), str(path), "exec")


def test_every_module_but_the_entry_points_defers_annotations():
    missing = []
    for path in python_files():
        if path in ENTRY_POINTS:
            continue
        tree = ast.parse(path.read_text())
        body = tree.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            body = body[1:]
        first = body[0] if body else None
        if not (isinstance(first, ast.ImportFrom) and first.module == "__future__"
                and any(a.name == "annotations" for a in first.names)):
            missing.append(str(path.relative_to(ROOT)))
    assert missing == []


def _annotations(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            for arg in a.posonlyargs + a.args + a.kwonlyargs + [a.vararg, a.kwarg]:
                if arg is not None and arg.annotation is not None:
                    yield arg.annotation
            if node.returns is not None:
                yield node.returns
        elif isinstance(node, ast.AnnAssign):
            yield node.annotation


def test_the_entry_points_evaluate_no_new_annotation():
    # The entry points cannot carry the future import (a Python before 3.7
    # would refuse it before the version check runs), so their annotations
    # are evaluated: none may need 3.10.
    for path in ENTRY_POINTS:
        tree = ast.parse(path.read_text())
        for ann in _annotations(tree):
            for node in ast.walk(ann):
                assert not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr)), \
                    "%s:%d" % (path.name, node.lineno)
        assert FUTURE not in path.read_text()


def test_no_construct_needs_python_3_10_at_run_time():
    found = []
    for path in python_files():
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            kind = type(node).__name__
            if kind in ("Match", "TryStar", "TypeAlias"):
                found.append((path.name, node.lineno, kind))
            if isinstance(node, ast.Call):
                func = ast.unparse(node.func) if hasattr(ast, "unparse") else ""
                if func == "zip" and any(k.arg == "strict" for k in node.keywords):
                    found.append((path.name, node.lineno, "zip(strict=)"))
                if func.endswith((".bit_count", "aiter", "anext", "pairwise", ".add_note")):
                    found.append((path.name, node.lineno, func))
                if func.endswith("dataclass") and any(
                        k.arg in ("slots", "kw_only", "match_args") for k in node.keywords):
                    found.append((path.name, node.lineno, "dataclass(...)"))
                if func in ("isinstance", "issubclass") and len(node.args) == 2 and \
                        isinstance(node.args[1], ast.BinOp) and isinstance(node.args[1].op, ast.BitOr):
                    found.append((path.name, node.lineno, func + "(X | Y)"))
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [node.module] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
                for name in names:
                    if name in ("tomllib", "zoneinfo", "graphlib"):
                        found.append((path.name, node.lineno, "import " + name))
    assert found == []


def test_an_older_python_gets_one_sentence_and_exit_2():
    for path in ENTRY_POINTS:
        code = ("import sys, runpy\n"
                "sys.version_info = (3, 8, 20, 'final', 0)\n"
                "runpy.run_path(sys.argv[1], run_name='__main__')\n")
        r = run(code, path, "list")
        assert r.returncode == 2, (path.name, r.stderr)
        assert "Traceback" not in r.stderr and r.stdout == ""
        line = r.stderr.strip()
        assert "\n" not in line
        assert line.startswith("x402 needs Python 3.9 or later, but this is Python 3.8.20 (")
        assert "run the helper with a newer python3" in line


BLOCK_REQUESTS = (
    "import sys, runpy\n"
    "class Block:\n"
    "    def find_spec(self, name, path=None, target=None):\n"
    "        if name == 'requests' or name.startswith('requests.'):\n"
    "            raise ImportError('No module named requests')\n"
    "sys.meta_path.insert(0, Block())\n"
    "if sys.argv[2] == 'system':\n"
    "    sys.prefix = sys.base_prefix = '/usr'\n"
    "else:\n"
    "    sys.prefix, sys.base_prefix = '/home/u/env', '/usr'\n"
    "sys.argv = sys.argv[:2]\n"
    "runpy.run_path(sys.argv[1], run_name='__main__')\n"
)


@pytest.mark.parametrize("where", ["system", "venv"])
def test_missing_requests_gets_one_sentence_and_exit_2(where):
    for path in ENTRY_POINTS:
        r = run(BLOCK_REQUESTS, path, where)
        assert r.returncode == 2, (path.name, r.stderr)
        assert "Traceback" not in r.stderr and r.stdout == ""
        line = r.stderr.strip()
        assert "\n" not in line
        assert line.startswith("x402 needs the Python package requests")
        assert "break-system-packages" not in line and "--user" not in line
        if where == "system":
            assert " -m venv " in line and " -m pip install requests, then run the helper with " in line
        else:
            assert line.endswith(" -m pip install requests") and "venv " not in line


def test_the_floor_is_said_where_setup_is_described():
    line = "Python 3.9 or later: the one macOS ships works"
    assert line in (ROOT / "README.md").read_text()
    assert line in (SKILL / "SKILL.md").read_text()
    assert sys.version_info >= FLOOR
