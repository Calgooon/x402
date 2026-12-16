#!/usr/bin/env python3
"""BRC-31/BRC-29 CLI helpers for use in Claude /x402 skill.

Usage:
  brc31_helpers.py list                            List agents from x402agency.com registry
  brc31_helpers.py identity                        Get wallet identity key
  brc31_helpers.py discover <name_or_url>          Fetch /.well-known/x402-info manifest
  brc31_helpers.py handshake <server_url>          BRC-31 handshake
  brc31_helpers.py session <server_url>            Show stored session JSON
  brc31_helpers.py session --clear-all --dry-run    List session files without deletion
  brc31_helpers.py session --clear-all              List and clear all stored sessions
  brc31_helpers.py auth <METHOD> <url> [body]      Authenticated request
  brc31_helpers.py pay <METHOD> <url> [body] [--pay-again]
                                                   Auth + payment request; resumes an open
                                                   record of the same request instead of paying
  brc31_helpers.py retry-payment <saved-file> [--sign-multipart off|on|auto | --sign-multipart-whole]
                                                   Present the identical saved payment again
  brc31_helpers.py import-refund <saved-file>      Import a saved refund without resending
  brc31_helpers.py upload <file> [server] [retention_min] [--public-base URL] [--pay-again]
                                                   UHRP file upload (pay /upload + PUT + public URL)
  brc31_helpers.py execute-action <json>           Execute a pending action template (broadcasts tx)
"""
import sys

# Before anything else, in syntax older Pythons parse (no annotations, no
# f-strings; this whole file parses on 3.7 and later): the helper needs
# Python 3.9 or later (the one macOS ships at /usr/bin/python3 is 3.9).
if sys.version_info < (3, 9):
    sys.stderr.write(
        "x402 needs Python 3.9 or later, but this is Python %d.%d.%d (%s); "
        "run the helper with a newer python3%s.\n" % (
            sys.version_info[0], sys.version_info[1], sys.version_info[2],
            sys.executable,
            ", for example /usr/bin/python3, the one macOS ships"
            if sys.platform == "darwin" else ""))
    sys.exit(2)

import os
import json

# Add project root to path so lib/ imports work
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.preflight import require_requests
require_requests()

import requests as _requests
from lib.handshake import do_handshake, get_or_create_session
from lib.auth_request import authenticated_request
from lib.payment import paid_request, retry_payment, import_refund
from lib.metanet import get_identity_key
from lib.upload import do_upload, DEFAULT_RETENTION_MINUTES, DEFAULT_STORAGE_SERVER
from lib import registry


def discover(manifest_url):
    """Fetch an x402-info manifest from a URL. Returns parsed JSON or error."""
    try:
        resp = _requests.get(manifest_url, timeout=10)
        if resp.status_code == 200:
            info = resp.json()
            # Annotate with refund summary for display
            caps = info.get("capabilities", {})
            if caps.get("refunds"):
                info["_refund_summary"] = {
                    "supported": True,
                    "protocol": caps.get("refundProtocol", "unknown"),
                    "endpoints_with_refunds": [
                        ep["path"] for ep in info.get("endpoints", [])
                        if isinstance(ep.get("refund"), dict) and ep["refund"].get("supported")
                    ],
                }
            return info
        else:
            return {"error": f"HTTP {resp.status_code}", "body": resp.text}
    except Exception as e:
        return {"error": str(e)}


def _pay_args():
    """(method, url, body, pay_again) from pay's arguments."""
    rest = sys.argv[2:]
    pay_again = "--pay-again" in rest
    rest = [a for a in rest if a != "--pay-again"]
    method = rest[0].upper()
    url = registry.resolve(rest[1])
    body = rest[2] if len(rest) > 2 else None
    return method, url, body, pay_again


def _pay_from_args():
    method, url, body, pay_again = _pay_args()
    return paid_request(method, url, body=body, pay_again=pay_again)


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    cmd = sys.argv[1]

    if cmd == "list":
        agents = registry.list_agents()
        print(json.dumps(agents, indent=2))

    elif cmd == "identity":
        print(get_identity_key())

    elif cmd == "discover":
        identifier = sys.argv[2]
        x402_url = registry.resolve_x402_info(identifier)
        result = discover(x402_url)
        print(json.dumps(result, indent=2))

    elif cmd == "handshake":
        url = sys.argv[2]
        session = do_handshake(url)
        print(json.dumps(session.to_dict(), indent=2))

    elif cmd == "session":
        from cli import build_parser, cmd_session
        args = build_parser().parse_args(sys.argv[1:])
        sys.exit(cmd_session(args))

    elif cmd == "auth":
        method = sys.argv[2].upper()
        url = registry.resolve(sys.argv[3])
        body = sys.argv[4] if len(sys.argv) > 4 else None
        resp = authenticated_request(method, url, body=body)
        result = {
            "status": resp.status_code,
            "verdict": resp.signature_verdict,
            "headers": dict(resp.headers),
            "body": resp.text,
        }
        # A status poll can carry a deferred refund the door serves once (issue #8).
        from lib.refund import import_served_refund
        refund = import_served_refund(resp)
        if refund is not None:
            result["refund"] = refund
        print(json.dumps(result, indent=2))
        if resp.signature_verdict != "signed" or (refund is not None and not refund.get("accepted")):
            sys.exit(1)

    elif cmd == "import-refund":
        print(json.dumps(import_refund(sys.argv[2]), indent=2))

    elif cmd in ("pay", "retry-payment"):
        if cmd == "retry-payment":
            # The multipart signing form is read at retry time: the
            # X402_SIGN_MULTIPART_BOUNDARY switch, --sign-multipart off|on|auto,
            # or --sign-multipart-whole (the same as --sign-multipart on).
            rest = sys.argv[2:]
            form = None
            for i, a in enumerate(rest):
                if a.startswith("--sign-multipart="):
                    form = a.split("=", 1)[1]
                    rest = rest[:i] + rest[i + 1:]
                    break
                if a == "--sign-multipart":
                    if i + 1 >= len(rest):
                        print("--sign-multipart needs a form: off, on or auto", file=sys.stderr)
                        sys.exit(2)
                    form = rest[i + 1]
                    rest = rest[:i] + rest[i + 2:]
                    break
            args = [a for a in rest if a != "--sign-multipart-whole"]
            whole = True if len(args) < len(rest) else None
            if form is not None:
                resp = retry_payment(args[0], signing=form)
            else:
                resp = retry_payment(args[0], sign_whole=whole)
        else:
            from lib.payment import open_records_notice
            method, url, body, _ = _pay_args()
            notice = open_records_notice(method, url, body)
            if notice:
                print(notice, file=sys.stderr)
            resp = _pay_from_args()
        result = {
            "status": resp.status_code,
            "verdict": resp.signature_verdict,
            "headers": dict(resp.headers),
            "body": resp.text,
        }
        if hasattr(resp, "refund_result"):
            result["refund"] = resp.refund_result
        if hasattr(resp, "payment_state"):
            result["payment"] = resp.payment_state
        if resp.signature_verdict != "signed":
            print(json.dumps(result, indent=2))
            sys.exit(1)
        # Parse response body once for auto-detection
        body_parsed = None
        try:
            body_parsed = resp.json()
        except Exception:
            pass
        # A no-payment status poll can also carry a deferred refund.
        if not hasattr(resp, "refund_result") and not hasattr(resp, "payment_state"):
            from lib.refund import import_served_refund
            refund = import_served_refund(resp)
            if refund is not None:
                result["refund"] = refund
        # Detect action template — return for user confirmation, DON'T auto-execute
        try:
            if isinstance(body_parsed, dict):
                action_data = body_parsed.get("action")
                costs_data = body_parsed.get("costs")
                if action_data and isinstance(action_data, dict) and action_data.get("outputs"):
                    result["pending_action"] = {
                        "description": action_data.get("description"),
                        "action": action_data,
                    }
                    if costs_data:
                        result["pending_action"]["costs"] = costs_data
        except Exception:
            pass
        print(json.dumps(result, indent=2))
        if "refund" in result and not result["refund"].get("accepted"):
            # A refund the wallet did not take is saved; its import-refund command is printed.
            sys.exit(1)

    elif cmd == "upload":
        # upload <file> [server] [retention_min] [--public-base URL]
        rest = sys.argv[2:]
        pay_again = "--pay-again" in rest
        rest = [a for a in rest if a != "--pay-again"]
        public_base = None
        if "--public-base" in rest:
            i = rest.index("--public-base")
            public_base = rest[i + 1]
            del rest[i : i + 2]
        if len(rest) < 1:
            print(json.dumps({"error": "UsageError",
                              "message": "upload <file> [server] [retention_min] [--public-base URL]"}))
            sys.exit(1)
        file_path = rest[0]
        server = rest[1] if len(rest) > 1 else DEFAULT_STORAGE_SERVER
        retention = int(rest[2]) if len(rest) > 2 else DEFAULT_RETENTION_MINUTES
        result = do_upload(file_path, server, retention_minutes=retention, public_base=public_base,
                           pay_again=pay_again)
        print(json.dumps(result, indent=2))

    elif cmd == "execute-action":
        action_json = sys.argv[2]
        action_data = json.loads(action_json)
        from lib.metanet import _call as wallet_call
        action_result = wallet_call("createAction", {
            "description": action_data.get("description", "Agent action"),
            "outputs": action_data["outputs"],
            "options": action_data.get("options", {}),
            "labels": action_data.get("labels", ["app:x402"]),
        })
        txid = action_result.get("txid")
        print(json.dumps({
            "txid": txid,
            "inscription_id": f"{txid}_0" if txid else None,
            "description": action_data.get("description"),
        }, indent=2))

    else:
        print(f"Unknown command: {cmd}")
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        # Emit a clean JSON error instead of a raw traceback so callers
        # (the /x402 skill) can always parse stdout. Common cases: wallet
        # not running, wallet approval timeout, network errors.
        print(json.dumps({"error": type(e).__name__, "message": str(e)}, indent=2))
        sys.exit(1)
