#!/usr/bin/env python3
"""The x402 helper against the reference's own middleware, run locally.

Starts (on 127.0.0.1) the reference door (door.mjs: @bsv/auth-express-middleware
and @bsv/payment-express-middleware, unmodified), a stub client wallet
(wallet.mjs) and a proxy that can drop one paid answer (proxy.mjs), then drives
the helper from this checkout:

  1. sign-in        BRC-31 handshake with the door
  2. quote          an unpaid request: a signed 402 with the reference's headers
  3. paid           a paid request: a signed 200, one createAction
  4. repeat         a paid request whose first answer the proxy drops: the helper
                    re-presents the SAME payment; the door answers 409; one createAction
  5. multipart      a payment over 8,192 bytes, multipart body, read by the door's
                    own multipartPayment.ts, under each state of the signing switch:
                    off (refused), on (served), auto (refused unsigned in the media-type
                    form, then the SAME payment signed whole, served); one createAction each
  6. wire           the reference's own buildMultipartPayment (vector.mjs) and the
                    helper's build_multipart_body, byte for byte, for the same inputs

Usage: run.py <directory holding the .mjs files and node_modules>
Prints one JSON line per step and exits 1 if a step's result is not the expected one.
"""
from __future__ import annotations
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

WORK = Path(sys.argv[1]).resolve()
HELPER = Path(__file__).resolve().parents[2] / "skills" / "x402"
NODE = os.environ.get("NODE", "node")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


WALLET, DOOR, PROXY, CONTROL = (free_port() for _ in range(4))
home = tempfile.mkdtemp(prefix="x402-refcheck-")
os.environ["HOME"] = home
os.environ["X402_WALLET_URL"] = f"http://127.0.0.1:{WALLET}"
os.environ.pop("X402_SIGN_MULTIPART_BOUNDARY", None)

procs = []
for script, args in (("wallet.mjs", [WALLET]), ("door.mjs", [DOOR]),
                     ("proxy.mjs", [PROXY, f"http://127.0.0.1:{DOOR}", CONTROL])):
    procs.append(subprocess.Popen([NODE, str(WORK / script), *map(str, args)], cwd=WORK,
                                  stdout=subprocess.DEVNULL, stderr=sys.stderr))
for port in (WALLET, DOOR, PROXY, CONTROL):
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            break
        except OSError:
            time.sleep(0.1)

sys.path.insert(0, str(HELPER))
from lib import payment  # noqa: E402  (HOME is set first: the records go there)
from lib.auth_request import authenticated_request  # noqa: E402
from lib.handshake import do_handshake  # noqa: E402

payment.PENDING_DIR = Path(home) / ".x402" / "pending"
failures = []


def wallet(path, body=None):
    req = urllib.request.Request(f"http://127.0.0.1:{WALLET}/{path}",
                                 data=json.dumps(body).encode() if body is not None else b"", method="POST")
    return json.loads(urllib.request.urlopen(req).read() or b"{}")


def step(name, expected, got, **detail):
    ok = got == expected
    print(json.dumps({"step": name, "ok": ok, "expected": expected, "got": got, **detail}))
    if not ok:
        failures.append(name)


def paid(base, body, **kw):
    before = wallet("_count")["createAction"]
    try:
        r = payment.paid_request("POST", f"{base}/paid", body=body)
        out = {"status": r.status_code, "verdict": r.signature_verdict, "body": r.text[:160],
               "record": {k: (getattr(r, "payment_state", None) or {}).get(k)
                          for k in payment.TRANSPORT_KEYS}}
    except Exception as exc:  # noqa: BLE001
        out = {"error": f"{type(exc).__name__}: {str(exc)[:240]}"}
        kept = sorted(payment.PENDING_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime)
        if kept:
            record = json.loads(kept[-1].read_text())
            out["record"] = {k: record.get(k) for k in payment.TRANSPORT_KEYS}
    out["createAction"] = wallet("_count")["createAction"] - before
    return out


try:
    door = f"http://127.0.0.1:{DOOR}"
    session = do_handshake(door)
    step("sign-in", True, bool(session.server_identity_key), server=session.server_identity_key[:16])

    r = authenticated_request("POST", f"{door}/paid", body='{"q":1}')
    step("quote", [402, "signed", "header,multipart"],
         [r.status_code, r.signature_verdict, r.headers.get("x-bsv-payment-transports")],
         code=r.json().get("code"), sats=r.headers.get("x-bsv-payment-satoshis-required"))

    out = paid(door, '{"q":2}')
    step("paid", [200, 1], [out.get("status"), out["createAction"]], **out)

    proxy = f"http://127.0.0.1:{PROXY}"
    urllib.request.urlopen(f"http://127.0.0.1:{CONTROL}/_arm").read()
    out = paid(proxy, '{"q":3}')
    kept = sorted(p.name for p in payment.PENDING_DIR.glob("*.json"))
    states = [json.loads((payment.PENDING_DIR / k).read_text()).get("state") for k in kept]
    step("repeat", [1, ["replayed-unconfirmed"]], [out["createAction"], states],
         dropped=json.loads(urllib.request.urlopen(f"http://127.0.0.1:{CONTROL}/").read())["dropped"],
         answer=out.get("error", out.get("status")))

    wallet("_pad", {"bytes": 9000})
    # One request per form: a second pay of the SAME request would resume its record.
    for n, (form, switch, expected, fallback) in enumerate((
            ("media-type (switch off, the default)", None, "refused", False),
            ("whole (switch on, as 1.1.5's =1)", "1", 200, False),
            ("auto (media-type, then whole once)", "auto", 200, True))):
        if switch:
            os.environ["X402_SIGN_MULTIPART_BOUNDARY"] = switch
        else:
            os.environ.pop("X402_SIGN_MULTIPART_BOUNDARY", None)
        out = paid(door, '{"q":4,"form":%d}' % n)
        got = out.get("status") if out.get("status") == 200 else "refused"
        step(f"multipart {form}", [expected, 1, fallback],
             [got, out["createAction"], out.get("record", {}).get("signing_fallback_used")], **out)
    os.environ.pop("X402_SIGN_MULTIPART_BOUNDARY", None)

    cases = [{"payment": json.dumps({"derivationPrefix": "p", "transaction": "QUJD"}),
              "body": base64.b64encode(b'{"q":5}').decode(), "contentType": "application/json"},
             {"payment": "{}", "body": None, "contentType": None},
             {"payment": "{}", "body": "", "contentType": "application/octet-stream"},
             {"payment": '{"x":1}', "body": base64.b64encode(bytes(range(256))).decode(),
              "contentType": "image/png"}]
    for case in cases:
        case["boundary"] = payment.new_multipart_boundary()
    reference = json.loads(subprocess.run([NODE, str(WORK / "vector.mjs")], cwd=WORK, check=True,
                                          input=json.dumps(cases).encode(), capture_output=True).stdout)
    same = []
    for case, ref in zip(cases, reference):
        body, content_type = payment.build_multipart_body(
            case["payment"], None if case["body"] is None else base64.b64decode(case["body"]),
            case["contentType"], boundary=case["boundary"])
        same.append(content_type == ref["contentType"] and body == base64.b64decode(ref["body"]))
    step("wire", [True] * len(cases), same)
finally:
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait(5)

sys.exit(1 if failures else 0)
