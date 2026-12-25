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
  brc31_helpers.py pay <METHOD> <url> [body] [--pay-again] [--max-sats N]
                                                   Auth + payment request; resumes an open
                                                   record of the same request instead of paying;
                                                   --max-sats N stops before paying when the
                                                   price quoted is above N satoshis; a body that
                                                   begins with a dash goes last, after --
  brc31_helpers.py retry-payment <METHOD> <url> [body] | <json> | <saved-file>
                                 [--sign-multipart off|on|auto | --sign-multipart-whole]
                                                   Find the record of that request, or action, and
                                                   present the identical saved payment again; on a
                                                   record already served, get the door's kept answer;
                                                   on an action's, say what is known. Never pays
  brc31_helpers.py import-refund <saved-file>      Import a saved refund without resending
  brc31_helpers.py upload <file> [server] [retention_min] [--public-base URL] [--pay-again]
                                 [--max-sats N]    UHRP file upload (pay /upload + PUT + public URL)
  brc31_helpers.py retry-upload <saved-file>       Send a paid upload's file again to the place its
                                                   payment bought, or give its result; never pays
  brc31_helpers.py execute-action <json> [--again]
                                                   Execute a pending action template once (broadcasts
                                                   tx); --again asks the wallet for it anew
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
from lib.payment import (BODY_MARK, NOT_AGAIN, cap_words, handing_over, import_refund,
                         known_words, marked_body, paid_request, placed, record_for,
                         request_args, retry_payment, spending_cap)
from lib.metanet import get_identity_key
from lib.upload import do_upload, given, retry_upload, stop_fields, DEFAULT_RETENTION_MINUTES, DEFAULT_STORAGE_SERVER
from lib import registry
from lib.channels import Unwritten, data, ended, fmt, install, own, say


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
    """(method, url, body, pay_again, the cap on its price) from pay's arguments."""
    rest, after = marked_body(sys.argv[2:])     # flags stand before --, the body after it
    if "--again" in rest:                       # execute-action's: no word of a request
        _stopped({"error": "UsageError", "message": own(NOT_AGAIN)})
    rest, cap = _capped(rest)
    pay_again = "--pay-again" in rest
    rest = [a for a in rest if a != "--pay-again"]
    known_words("pay", rest, after=after)
    return (*request_args(rest + (after or [])), pay_again, cap)


def _capped(rest):
    """(``rest`` without --max-sats and its number, the cap: the lower of the flag's and
    the environment's, None with neither).  One that cannot be read stops here, before any
    request."""
    rest, given = cap_words(rest)
    return rest, spending_cap(given)


def _pay_from_args():
    method, url, body, pay_again, cap = _pay_args()
    return paid_request(method, url, body=body, pay_again=pay_again, max_sats=cap)


def _usage():
    for line in __doc__.splitlines():
        say("{}", own(line))


def main():
    install()                   # its log records: one line each, through the helper's voice
    if len(sys.argv) < 2:
        _usage()
        sys.exit(1)

    cmd = sys.argv[1]

    if cmd == "list":
        agents = registry.list_agents()
        data(agents)

    elif cmd == "identity":
        data(get_identity_key())

    elif cmd == "discover":
        identifier = sys.argv[2]
        x402_url = registry.resolve_x402_info(identifier)
        result = discover(x402_url)
        data(result)

    elif cmd == "handshake":
        url = sys.argv[2]
        session = do_handshake(url)
        data(session.to_dict())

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
        data(result)
        if resp.signature_verdict != "signed" or (refund is not None and not refund.get("accepted")):
            sys.exit(1)

    elif cmd == "import-refund":
        data(import_refund(sys.argv[2]))

    elif cmd in ("pay", "retry-payment"):
        if cmd == "retry-payment":
            # The multipart signing form is read at retry time: the
            # X402_SIGN_MULTIPART_BOUNDARY switch, --sign-multipart off|on|auto,
            # or --sign-multipart-whole (the same as --sign-multipart on).
            rest, after = marked_body(sys.argv[2:])
            form = None
            for i, a in enumerate(rest):
                if a.startswith("--sign-multipart="):
                    form = a.split("=", 1)[1]
                    rest = rest[:i] + rest[i + 1:]
                    break
                if a == "--sign-multipart":
                    if i + 1 >= len(rest):
                        say("--sign-multipart needs a form: off, on or auto")
                        sys.exit(2)
                    form = rest[i + 1]
                    rest = rest[:i] + rest[i + 2:]
                    break
            args = [a for a in rest if a != "--sign-multipart-whole"]
            whole = True if len(args) < len(rest) else None
            path = record_for(args if after is None else [*args, BODY_MARK, *after])
            if form is not None:
                resp = retry_payment(path, signing=form)
            else:
                resp = retry_payment(path, sign_whole=whole)
        else:
            from lib.payment import open_records_notice
            method, url, body, _, _ = _pay_args()
            notice = open_records_notice(method, url, body)
            for line in notice.splitlines():
                say("{}", own(line))        # a sentence from the registry (words)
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
        if getattr(resp, "refund_links", None):
            result["refund_links"] = resp.refund_links
        if resp.signature_verdict != "signed":
            data(result)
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
        data(result)
        from lib.payment import answer_held
        if result.get("refund", {}).get("accepted") is False and not answer_held(resp):
            # A refund the wallet did not take is saved; its import-refund command is
            # printed.  Beside an answer returned the exit is 0: a retry would buy it again.
            sys.exit(1)

    elif cmd == "upload":
        # upload <file> [server] [retention_min] [--public-base URL]
        rest, cap = _capped(sys.argv[2:])
        pay_again = "--pay-again" in rest
        rest = [a for a in rest if a != "--pay-again"]
        public_base = None
        if "--public-base" in rest:
            i = rest.index("--public-base")
            public_base = rest[i + 1]
            del rest[i : i + 2]
        known_words("upload", rest, public_base)
        if len(rest) < 1:
            _stopped({"error": "UsageError", "message":
                      own("upload <file> [server] [retention_min] [--public-base URL]")})
        file_path = rest[0]
        server = rest[1] if len(rest) > 1 else DEFAULT_STORAGE_SERVER
        retention = int(rest[2]) if len(rest) > 2 else DEFAULT_RETENTION_MINUTES
        result = do_upload(file_path, server, retention_minutes=retention, public_base=public_base,
                           pay_again=pay_again, max_sats=cap)
        data(result)
        given(result)

    elif cmd == "retry-upload":
        result = retry_upload(sys.argv[2])
        data(result)
        given(result)

    elif cmd == "execute-action":
        from lib.action import execute
        from lib.payment import HELPER, NEXT, _txid, valid_txid, words
        rest, capped = cap_words(sys.argv[2:])
        if capped is not None:                  # an action's cost is the wallet's to show
            _stopped({"error": "UsageError",
                      "message": words(HELPER, "cap_on_action", cap=False)})
        again = "--again" in rest
        rest = [a for a in rest if a != "--again"]
        placed("execute-action", rest)          # one word, the action: no other is passed over
        action_data = json.loads(rest[0])
        result = execute(action_data, again=again)
        try:
            data({**result, "description": action_data.get("description")})
        except Unwritten as cut:
            txid = result["txid"]
            named = _txid(txid) if valid_txid(txid) else None
            if (action_data.get("options") or {}).get("noSend"):
                cut.lines.append(fmt("{}.", words(HELPER, "action_unsent", named)))
            else:
                cut.lines.append(fmt("{}. {}.", words(HELPER, "action_sent", named),
                                     words(NEXT, "not_again")))
            raise

    else:
        say("Unknown command: {}", cmd)
        _usage()
        sys.exit(1)


def _stopped(error, message=None):
    """A command that ends with no answer: its error object on stdout, exit 1.  When stdout
    does not take it, ``ended`` says the message itself (``message``: as ``fmt`` renders it)."""
    try:
        data(error)
    except Unwritten as cut:
        cut.lines = [fmt("The message below could not be written to stdout: {}.", cut),
                     fmt("{}", error["message"] if message is None else message)]
        raise
    sys.exit(1)


def run():
    code = ended(_run)
    if code:
        sys.exit(code)


def _run():
    try:
        with handing_over():        # a paid answer counts as given once it is written
            main()
    except (SystemExit, Unwritten):         # Unwritten: said by ``ended``
        raise
    except Exception as e:
        # Emit a clean JSON error instead of a raw traceback so callers
        # (the /x402 skill) can always parse stdout. Common cases: wallet
        # not running, wallet approval timeout, network errors.
        _stopped({"error": type(e).__name__, "message": str(e), **stop_fields(e)}, e)


if __name__ == "__main__":
    run()
