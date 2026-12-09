"""1.1.7: no library warning on the Mac's own Python.

On a Python whose ``ssl`` module is built on LibreSSL (the one macOS ships at
``/usr/bin/python3``), urllib3 2 warns ``NotOpenSSLWarning`` when it is first
imported, so every run of every command printed it. ``lib/preflight.py``, which
both entry points import before ``requests``, hides that one warning and no
other. On a Python built with OpenSSL the warning never fires, so these tests
check the filter itself: that importing the module installs it, that it is the
only filter the module adds, and that it matches that warning from urllib3 and
nothing else.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "x402"
ENTRY_POINTS = [SKILL / "scripts" / "brc31_helpers.py", SKILL / "cli.py"]

# urllib3's own words, from urllib3/__init__.py, with the ssl library named.
URLLIB3_MESSAGE = (
    "urllib3 v2 only supports OpenSSL 1.1.1+, currently the 'ssl' module is "
    "compiled with 'LibreSSL 2.8.3'. See: https://github.com/urllib3/urllib3/issues/3020"
)


def run(code, *args):
    return subprocess.run([sys.executable, "-c", code, str(SKILL), *map(str, args)],
                          cwd=ROOT, capture_output=True, text=True, timeout=60)


def test_importing_preflight_adds_one_narrow_ignore_filter():
    code = (
        "import sys, warnings, json\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "before = list(warnings.filters)\n"
        "import lib.preflight\n"
        "import lib.preflight as p\n"
        "p.quiet_not_openssl_warning()\n"
        "added = [f for f in warnings.filters if f not in before]\n"
        "print(json.dumps([[f[0], f[1] and f[1].pattern, f[2].__name__,\n"
        "                   f[3] and f[3].pattern, f[4]] for f in added]))\n"
    )
    r = run(code)
    assert r.returncode == 0, r.stderr
    added = json.loads(r.stdout)
    assert len(added) == 1, added  # once, even when installed twice
    action, message, category, module, lineno = added[0]
    assert action == "ignore"
    assert category == "Warning"
    assert lineno == 0
    # The message pattern is the warning's opening words, nothing broader.
    assert re.match(message, URLLIB3_MESSAGE, re.I)
    assert not re.match(message, "urllib3 v2 only supports", re.I)
    assert not re.match(message, "some other warning", re.I)
    assert message.startswith("urllib3\\ v2\\ only\\ supports\\ OpenSSL")
    # The module pattern is urllib3 itself: not a submodule, not another module.
    assert re.match(module, "urllib3")
    for other in ("urllib3.connection", "urllib3x", "requests", "__main__", "lib.preflight"):
        assert not re.match(module, other), other


def test_only_that_warning_is_hidden():
    code = (
        "import sys, warnings\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import lib.preflight\n"
        "msg = sys.argv[2]\n"
        "class NotOpenSSLWarning(Warning):\n"
        "    pass\n"
        "try:\n"
        "    from urllib3.exceptions import NotOpenSSLWarning\n"
        "except ImportError:\n"
        "    pass\n"
        "def warn(text, category, module):\n"
        "    warnings.warn_explicit(text, category, module + '.py', 1, module=module)\n"
        "warn(msg, NotOpenSSLWarning, 'urllib3')\n"
        "warn('SHOWN-1 another urllib3 warning', NotOpenSSLWarning, 'urllib3')\n"
        "warn('SHOWN-2 ' + msg, NotOpenSSLWarning, 'urllib3')\n"
        "warn(msg, NotOpenSSLWarning, 'elsewhere')\n"
        "warn('SHOWN-4 a deprecation', DeprecationWarning, '__main__')\n"
        "warnings.warn('SHOWN-5 a test warning', UserWarning)\n"
    )
    r = run(code, URLLIB3_MESSAGE)
    assert r.returncode == 0, r.stderr
    for n in (1, 2, 4, 5):
        assert "SHOWN-%d" % n in r.stderr, r.stderr
    # The same words from another module are still shown: one line names
    # elsewhere.py, and the one from urllib3 is the only one hidden.
    assert "elsewhere.py:1" in r.stderr, r.stderr
    assert "urllib3.py:1: NotOpenSSLWarning: urllib3 v2" not in r.stderr, r.stderr


def test_importing_requests_after_preflight_prints_no_warning():
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import lib.preflight\n"
        "lib.preflight.require_requests()\n"
        "import requests\n"
    )
    r = run(code)
    assert r.returncode == 0, r.stderr
    assert "NotOpenSSLWarning" not in r.stderr, r.stderr
    assert r.stderr == "", r.stderr


def test_the_entry_points_import_preflight_before_requests():
    for path in ENTRY_POINTS:
        lines = path.read_text().splitlines()
        first_preflight = next(i for i, l in enumerate(lines)
                               if l.startswith("from lib.preflight import"))
        imports = [i for i, l in enumerate(lines)
                   if re.match(r"\s*(import requests|from requests|import urllib3|from urllib3"
                               r"|from lib\.(?!preflight)|from lib import|import lib\.)", l)]
        assert imports and min(imports) > first_preflight, path


def test_the_filter_matches_the_installed_urllib3_words():
    """If the installed urllib3 still has the warning, its words are ours."""
    import urllib3

    source = Path(urllib3.__file__).read_text()
    if "NotOpenSSLWarning" not in source:
        return  # an urllib3 without the warning: nothing to match
    sys.path.insert(0, str(SKILL))
    try:
        from lib.preflight import NOT_OPENSSL_WARNING_PREFIX
    finally:
        sys.path.remove(str(SKILL))
    assert NOT_OPENSSL_WARNING_PREFIX.startswith("urllib3 v2 only supports OpenSSL 1.1.1+, currently ")
    assert '"urllib3 v2 only supports OpenSSL 1.1.1+, currently "' in source
    assert "\"the 'ssl' module is compiled with {ssl.OPENSSL_VERSION!r}. \"" in source
