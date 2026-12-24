"""One run of an entry point as its own process, against the faked door and wallet of
tests/test_payment_status.py: ``one_real_run.py <script> <plan.json> <arguments>``.

The plan names the folder the records go to, what the door and the file storage answer,
and whether the wallet refuses refunds.  No socket is reached: every connect is refused
and counted, and the counts are left in ``<folder>/ran.json`` for the test.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import runpy
import socket
import sys
from pathlib import Path

import pytest

import conftest
import test_paid_upload_unfinished
import test_payment_status
from lib import registry
from lib import session as session_mod

socket.socket.connect = socket.socket.connect_ex = conftest._refuse

script, plan = Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text())
folder = Path(plan["folder"])
patch = pytest.MonkeyPatch()
net = conftest.FakeNet()
patch.setattr(conftest.requests, "post", net.post)
patch.setattr(conftest.requests, "get", net.get)
patch.setattr(session_mod, "SESSION_DIR", folder / "sessions")
if plan["upload"]:
    patch.setattr(test_payment_status, "URL", test_payment_status.SERVER + "/upload")
door = test_payment_status.Door(net, patch, folder)
door.paid, door.status = plan["paid"], plan["status"]
if plan["upload"]:
    test_paid_upload_unfinished.Storage(patch).outcomes = plan["storage"]
if plan["refuses"]:
    from test_payment_status_fold import _refusing_wallet
    _refusing_wallet(patch)
patch.setattr(registry, "list_agents", lambda: [{"name": "a", "tagline": "b", "url": "c"}])
# The same draws in every run, so two runs' records can be compared byte for byte.
draws = iter(range(10_000))
patch.setattr(os, "urandom", lambda n: hashlib.sha256(str(next(draws)).encode()).digest()[:n])
atexit.register(lambda: (folder / "ran.json").write_text(json.dumps(
    {"connects": len(conftest.CONNECTS), "actions": len(door.actions)})))

sys.argv = [str(script), *sys.argv[3:]]
runpy.run_path(str(script), run_name="__main__")
