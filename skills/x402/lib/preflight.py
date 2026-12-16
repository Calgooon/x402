"""A plain sentence instead of a traceback when the helper cannot start.

The entry points (``scripts/brc31_helpers.py`` and ``cli.py``) check the
Python version themselves, first, in syntax every Python 3 can parse (this
module is only reached on Python 3.9 or later). This module holds the second
check: that ``requests`` can be imported. Both exit with code 2.

Importing this module also hides one library warning, before ``requests``
(and so ``urllib3``) is first imported: on a Python whose ``ssl`` module is
built on LibreSSL, as the one macOS ships at ``/usr/bin/python3`` is, urllib3 2
warns ``NotOpenSSLWarning`` on every import, on every run of every command.
HTTPS works there and certificates are checked; nothing about TLS changes.
The category cannot be named without importing urllib3, which is what emits
the warning, so the filter matches that warning's exact opening words, raised
from the module ``urllib3`` itself, and nothing else. Every other warning is
shown as before.
"""
from __future__ import annotations

import os
import re
import shlex
import sys
import warnings

EXIT_CANNOT_START = 2
VENV = os.path.join("~", ".x402-venv")

# The opening words of urllib3's NotOpenSSLWarning (urllib3/__init__.py), up
# to the ssl library's name, which follows them.
NOT_OPENSSL_WARNING_PREFIX = (
    "urllib3 v2 only supports OpenSSL 1.1.1+, currently "
    "the 'ssl' module is compiled with "
)
NOT_OPENSSL_WARNING_MODULE = r"urllib3\Z"


def quiet_not_openssl_warning() -> None:
    """Hide urllib3's NotOpenSSLWarning, only that one, before urllib3 loads.

    Idempotent: the warnings module replaces an identical filter rather than
    adding a second one.
    """
    warnings.filterwarnings(
        "ignore",
        message=re.escape(NOT_OPENSSL_WARNING_PREFIX),
        category=Warning,
        module=NOT_OPENSSL_WARNING_MODULE,
    )


quiet_not_openssl_warning()


def _in_venv() -> bool:
    return sys.prefix != getattr(sys, "base_prefix", sys.prefix)


def _quote(path: str) -> str:
    if os.name == "nt":
        return '"%s"' % path if " " in path else path
    return shlex.quote(path)


def missing_requests_message() -> str:
    """One sentence naming the exact command that installs requests here.

    Inside a virtual environment: pip into that environment. Outside one:
    make a virtual environment first, never ``--break-system-packages`` or
    ``--user`` (a system or Homebrew Python refuses both as externally managed).
    """
    python = _quote(sys.executable or "python3")
    if _in_venv():
        return (
            "x402 needs the Python package requests, which this virtual "
            "environment does not have; install it with: %s -m pip install requests\n"
            % python
        )
    if os.name == "nt":
        venv = "%USERPROFILE%\\.x402-venv"
        venv_python = venv + "\\Scripts\\python"
    else:
        venv = VENV
        venv_python = venv + "/bin/python"
    return (
        "x402 needs the Python package requests, which this Python does not "
        "have; install it in a virtual environment with: %s -m venv %s && "
        "%s -m pip install requests, then run the helper with %s\n"
        % (python, venv, venv_python, venv_python)
    )


def require_requests() -> None:
    """Exit 2 with one sentence if ``requests`` cannot be imported."""
    try:
        import requests  # noqa: F401
    except ImportError:
        from lib.channels import own, say
        say("{}", own(missing_requests_message()))
        sys.exit(EXIT_CANNOT_START)
