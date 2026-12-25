#!/usr/bin/env python3
"""x402-client CLI: BRC-31 authentication + BRC-29 payment client."""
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

# Ensure lib/ imports work regardless of cwd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib.preflight import require_requests
require_requests()

import argparse
import json
import logging
import time

from lib.handshake import do_handshake, get_or_create_session, HandshakeError
from lib.auth_request import authenticated_request, AuthRequestError
from lib.session import load_session, clear_session, clear_all_sessions, Session
from lib.metanet import get_identity_key, MetaNetClientError
from lib import registry
from lib.channels import Unwritten, checked, data, ended, fmt, install, one_line, own, say

# The verbs this helper sends; any other method named on the command line is quoted.
HTTP_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")

# payment.py may not exist yet (built in parallel); import conditionally.
try:
    from lib.payment import paid_request, retry_payment, PaymentError, PaymentRequired
    HAS_PAYMENT = True
except ImportError:
    HAS_PAYMENT = False

# UHRP upload default retention (1 year, in minutes). Imported from the
# upload module so the helper and CLI share one source of truth.
try:
    from lib.upload import DEFAULT_RETENTION_MINUTES
except ImportError:
    DEFAULT_RETENTION_MINUTES = 525_600

log = logging.getLogger("x402-client")


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

# Stdout is data (lib.channels.data): the JSON result and the paid body.  Everything
# the helper says is on stderr (lib.channels.say), one message one line.

def print_err(template: str, *args):
    """An error, said on stderr (a literal template and its values, as ``say`` takes them)."""
    say(template, *args, lead="Error: ")


def print_header(label: str, value):
    """A labeled value, said on stderr: the label the helper's, the value as ``fmt`` renders it."""
    say("{}: {}", own(label), value, lead="  ")


def format_age(seconds: float) -> str:
    """Format an age in seconds as a human-readable string."""
    if seconds < 60:
        return own(f"{seconds:.0f}s")
    elif seconds < 3600:
        return own(f"{seconds / 60:.1f}m")
    else:
        return own(f"{seconds / 3600:.1f}h")


def print_session(session: Session):
    """Print session details in a readable format."""
    age = time.time() - session.timestamp
    print_header("Server URL", session.server_url)
    print_header("Server identity key", session.server_identity_key)
    print_header("Client identity key", session.client_identity_key)
    print_header("Server nonce", session.server_nonce_b64)
    print_header("Client nonce", session.client_nonce_b64)
    print_header("Age", format_age(age))
    print_header("Expired", own(str(session.is_expired())))


def print_response(resp, label: str = "Response"):
    """Print an HTTP response in a clean, readable format."""
    # Status line
    say("{}: {} {}{}", own(label), resp.status_code,
        own(getattr(resp, "signature_verdict", "UNSIGNED")),
        fmt(" {}", resp.reason) if resp.reason else own(""))

    # Auth headers (x-bsv-auth-*)
    auth_hdrs = {k: v for k, v in resp.headers.items() if k.lower().startswith("x-bsv-auth-")}
    if auth_hdrs:
        say("Auth headers")
        for k, v in sorted(auth_hdrs.items()):
            say("{}: {}", k, v, lead="  ")          # the door's names and values

    # Payment headers (x-bsv-payment-*)
    pay_hdrs = {k: v for k, v in resp.headers.items() if k.lower().startswith("x-bsv-payment")}
    if pay_hdrs:
        say("Payment headers")
        for k, v in sorted(pay_hdrs.items()):
            say("{}: {}", k, v, lead="  ")

    # Body: on stdout, the one thing a script reads (JSON pretty-printed, else as sent).
    body = resp.text
    if body:
        say("Body")
        try:
            data(json.dumps(json.loads(body), indent=2))   # as 1.1.7 printed it
        except (json.JSONDecodeError, ValueError):
            data(body)
    else:
        say("Body: (empty)")


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def cmd_identity(args):
    """Show wallet identity key."""
    try:
        key = get_identity_key()
    except MetaNetClientError as e:
        print_err("{}", e)
        print_err(
            "Make sure MetaNet Client is running "
            "(look for the app in /Applications)."
        )
        return 1

    data(key)
    return 0


def cmd_handshake(args):
    """Perform BRC-31 handshake with a server."""
    server_url = args.server_url.rstrip("/")

    say("Performing BRC-31 handshake with {}...", server_url)
    try:
        session = do_handshake(server_url)
    except HandshakeError as e:
        print_err("{}", e)
        return 1
    except MetaNetClientError as e:
        print_err("{}", e)
        print_err(
            "Make sure MetaNet Client is running."
        )
        return 1

    say("Handshake successful.")
    say("Session")
    print_session(session)
    return 0


def cmd_session(args):
    """Show, clear, or clear-all stored sessions."""
    # --clear-all
    if args.clear_all:
        from lib.session import list_session_files
        files = list_session_files()
        say("Sessions to clear: {}", len(files))
        for path in files:
            say("{}", own(path.name))
        if args.dry_run:
            say("Dry run: no sessions deleted.")
            return 0
        count = clear_all_sessions()
        if count == 0:
            say("No stored sessions to clear.")
        else:
            say("Cleared {} stored session(s).", count)
        return 0

    if args.dry_run:
        print_err("--dry-run requires --clear-all.")
        return 1

    # --clear <server_url>
    if args.clear:
        if not args.server_url:
            print_err("--clear requires a server URL argument.")
            return 1
        server_url = args.server_url.rstrip("/")
        deleted = clear_session(server_url)
        if deleted:
            say("Cleared session for {}.", server_url)
        else:
            say("No stored session found for {}.", server_url)
        return 0

    # show session
    if not args.server_url:
        print_err("Provide a server URL, or use --clear-all.")
        return 1

    server_url = args.server_url.rstrip("/")
    session = load_session(server_url)
    if session is None:
        say("No stored session for {}.", server_url)
        say("Run: python3 cli.py handshake {}", server_url)
        return 1

    say("Stored session")
    print_session(session)

    # The session as JSON, for scripting: data, on stdout.
    data(session.to_dict())
    return 0


def cmd_list(args):
    """List agents from the x402agency.com registry."""
    try:
        agents = registry.list_agents()
    except Exception as e:
        print_err("Could not load agent registry: {}", e)
        return 1

    if not agents:
        say("No agents found in registry.")
        return 0

    # The table a person reads on stdout: each cell the registry's text, one line, cut.
    rows = [[one_line(a.get(key, default), 60) for key, default in
             (("name", "?"), ("tagline", ""), ("url", ""))] for a in agents]
    name_w = max([4] + [len(r[0]) for r in rows])
    tagline_w = max([7] + [len(r[1]) for r in rows])
    data(f"  {'Name':<{name_w}}  {'Tagline':<{tagline_w}}  URL")
    data(f"  {'-' * name_w}  {'-' * tagline_w}  {'-' * 40}")
    for name, tagline, url in rows:
        data(f"  {name:<{name_w}}  {tagline:<{tagline_w}}  {url}")

    return 0


def cmd_auth(args):
    """Make a BRC-31 authenticated request (no payment)."""
    method = args.method.upper()
    url = args.url
    body = args.body

    try:
        url = registry.resolve(url)
    except ValueError as e:
        print_err("{}", e)
        return 1

    say("BRC-31 auth request: {} {}", checked(method, HTTP_METHODS), url)

    try:
        resp = authenticated_request(
            method=method,
            url=url,
            body=body,
        )
    except AuthRequestError as e:
        print_err("{}", e)
        return 1
    except HandshakeError as e:
        print_err("Handshake failed: {}", e)
        return 1
    except MetaNetClientError as e:
        print_err("{}", e)
        print_err("Make sure MetaNet Client is running.")
        return 1

    print_response(resp)

    # A status poll can carry a deferred refund the door serves once (issue #8).
    from lib.refund import import_served_refund
    refund = import_served_refund(resp)
    if refund is not None:
        data({"refund": refund})
        if not refund.get("accepted"):
            print_err("{}", _import_saved(refund))
            return 1

    # Return non-zero for server errors (5xx), but 0 for client errors (4xx)
    # since those are valid protocol responses (e.g. 402 Payment Required).
    if resp.status_code >= 500 or getattr(resp, "signature_verdict", "UNSIGNED") != "signed":
        return 1
    return 0


def _import_saved(refund: dict) -> str:
    from lib.payment import HELPER, NEXT, words
    if not refund.get("command"):           # it was not saved: say so, never "with None"
        return fmt("{}.", words(HELPER, "refund_not_saved", own(refund.get("error"))))
    return fmt("{}.", words(NEXT, "import_saved_cmd", own(refund.get("command"))))


def print_payment_outcome(resp) -> int:
    """Print the payment's state and any refund; 1 if a refund was not imported."""
    outcome = {}
    if getattr(resp, "payment_state", None):
        outcome["payment"] = resp.payment_state
    if getattr(resp, "refund_result", None):
        outcome["refund"] = resp.refund_result
    if getattr(resp, "refund_links", None):
        outcome["refund_links"] = resp.refund_links
    if outcome:
        data(outcome)
    refund = outcome.get("refund")
    if refund and refund.get("accepted") is False:
        print_err("{}", _import_saved(refund))
        # Beside an answer returned the exit is 0: a retry would buy it again.
        from lib.payment import answer_held
        return 0 if answer_held(resp) else 1
    return 0


def print_stop(exc, payment: bool = False) -> None:
    """A stop: its message on stderr; a refund link its record keeps, and a paid upload's
    record and next command, on stdout too."""
    if payment:
        print_err("Payment error: {}", exc)
    else:
        print_err("{}", exc)
    from lib.upload import stop_fields
    if stop_fields(exc):
        try:
            data(stop_fields(exc))
        except Unwritten as cut:
            cut.lines = []          # no answer was in hand, and the message is said above
            raise


def print_open_records(method=None, url=None, body=None) -> None:
    """Other requests' records a crash or a lost answer left open, each with its command."""
    from lib.payment import open_records_notice
    try:
        notice = open_records_notice(method, url, body)
    except Exception:
        return
    for line in notice.splitlines():        # each a sentence from the registry (words)
        print_err("{}", own(line))


def cmd_pay(args):
    """Make a BRC-31 auth + BRC-29 payment request."""
    if not HAS_PAYMENT:
        print_err(
            "Payment module not available. "
            "lib/payment.py has not been built yet."
        )
        print_err(
            "Use 'auth' command for authenticated requests without payment, "
            "or wait for payment.py to be completed."
        )
        return 1

    method = args.method.upper()
    url = args.url
    body = args.body

    try:
        url = registry.resolve(url)
    except ValueError as e:
        print_err("{}", e)
        return 1

    say("BRC-31 auth + BRC-29 payment request: {} {}", checked(method, HTTP_METHODS), url)

    print_open_records(method, url, body)
    try:
        resp = paid_request(
            method=method,
            url=url,
            body=body,
            pay_again=args.pay_again,
            max_sats=args.max_sats,
        )
    except PaymentError as e:
        print_stop(e, payment=True)
        return 1
    except AuthRequestError as e:
        print_err("{}", e)
        return 1
    except HandshakeError as e:
        print_err("Handshake failed: {}", e)
        return 1
    except MetaNetClientError as e:
        print_err("{}", e)
        print_err("Make sure MetaNet Client is running.")
        return 1

    print_response(resp)
    failed = print_payment_outcome(resp)

    if failed or resp.status_code >= 500 or getattr(resp, "signature_verdict", "UNSIGNED") != "signed":
        return 1
    return 0


def cmd_retry_payment(args):
    """Present a saved payment again without creating a new transaction."""
    from lib.payment import record_for
    try:
        path = record_for(args.record)
        if args.sign_multipart is not None:
            response = retry_payment(path, signing=args.sign_multipart)
        else:
            response = retry_payment(path, sign_whole=True if args.sign_multipart_whole else None)
    except (PaymentError, OSError, ValueError) as exc:
        print_stop(exc)
        return 1
    print_response(response)
    failed = print_payment_outcome(response)
    return int(failed or response.status_code >= 400 or response.signature_verdict != "signed")


def cmd_upload(args):
    """End-to-end UHRP file upload: pay /upload, PUT bytes, print public URL."""
    from lib.upload import do_upload, UploadError

    try:
        result = do_upload(
            args.file,
            args.server,
            retention_minutes=args.retention,
            public_base=args.public_base,
            pay_again=args.pay_again,
            max_sats=args.max_sats,
        )
    except UploadError as e:
        print_stop(e)
        return 1
    return _uploaded(result)


def cmd_retry_upload(args):
    """Send a paid upload's file again to the place its payment bought; never pays."""
    from lib.upload import retry_upload, UploadError

    try:
        return _uploaded(retry_upload(args.record))
    except UploadError as e:
        print_stop(e)
        return 1


def _uploaded(result: dict) -> int:
    from lib.upload import given, unsaid
    data(result)
    given(result)
    if result.get("publicURL"):
        say("Public URL: {}", result["publicURL"])
    if result.get("message"):
        say("{}", own(unsaid(result["message"])))
    refund = result.get("refund")
    if refund and refund.get("accepted") is False:
        print_err("{}", _import_saved(refund))   # beside the upload's answer, the exit is 0
    return 0


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

CAP_HELP = ("A cap on this call's price: when the door quotes more than N satoshis, stop "
            "before the wallet is asked. X402_MAX_SATS is a cap too: of the two the lower "
            "holds; with neither, no cap.")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser with subcommands."""
    parser = argparse.ArgumentParser(
        prog="x402-client",
        description="BRC-31 authentication + BRC-29 payment client CLI.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  python3 cli.py list
  python3 cli.py identity
  python3 cli.py handshake http://localhost:8787
  python3 cli.py session http://localhost:8787
  python3 cli.py session --clear http://localhost:8787
  python3 cli.py session --clear-all
  python3 cli.py auth GET http://localhost:8787/
  python3 cli.py auth POST http://localhost:8787/free
  python3 cli.py auth POST banana/generate          (name-based)
  python3 cli.py pay POST http://localhost:8787/paid
  python3 cli.py pay POST banana/generate '{"prompt":"a cat"}' (name-based)
""",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable verbose (DEBUG) logging.",
    )

    subparsers = parser.add_subparsers(
        dest="command",
        title="commands",
        metavar="<command>",
    )

    # --- list ---
    subparsers.add_parser(
        "list",
        help="List agents from the x402agency.com registry.",
    )

    # --- identity ---
    subparsers.add_parser(
        "identity",
        help="Show wallet identity key.",
    )

    # --- handshake ---
    p_hs = subparsers.add_parser(
        "handshake",
        help="Perform BRC-31 handshake with a server.",
    )
    p_hs.add_argument(
        "server_url",
        help="Server base URL (e.g. http://localhost:8787).",
    )

    # --- session ---
    p_sess = subparsers.add_parser(
        "session",
        help="Show or manage stored BRC-31 sessions.",
    )
    p_sess.add_argument(
        "server_url",
        nargs="?",
        default=None,
        help="Server URL to look up.",
    )
    p_sess.add_argument(
        "--clear",
        action="store_true",
        help="Clear stored session for the given server URL.",
    )
    p_sess.add_argument(
        "--clear-all",
        action="store_true",
        help="Clear all stored sessions.",
    )

    p_sess.add_argument("--dry-run", action="store_true",
                        help="List sessions for --clear-all without deleting them.")

    # --- auth ---
    p_auth = subparsers.add_parser(
        "auth",
        help="BRC-31 authenticated request (no payment).",
    )
    p_auth.add_argument(
        "method",
        help="HTTP method (GET, POST, PUT, DELETE, etc.).",
    )
    p_auth.add_argument(
        "url",
        help="Full URL to request.",
    )
    p_auth.add_argument(
        "body",
        nargs="?",
        default=None,
        help="Request body (JSON string). Optional.",
    )

    # --- pay ---
    p_pay = subparsers.add_parser(
        "pay",
        allow_abbrev=False,         # a flag is its whole name, as the script reads it
        help="BRC-31 auth + BRC-29 payment request (handles 402).",
    )
    p_pay.add_argument(
        "method",
        help="HTTP method (GET, POST, PUT, DELETE, etc.).",
    )
    p_pay.add_argument(
        "url",
        help="Full URL to request.",
    )
    p_pay.add_argument(
        "body",
        nargs="?",
        default=None,
        help="Request body (JSON string). Optional. One that begins with a dash goes last, "
             "after --.",
    )
    p_pay.add_argument(
        "--pay-again", action="store_true",
        help="Buy this request again on purpose, past an earlier record of it that this "
             "command will not settle.")
    p_pay.add_argument("--max-sats", default=None, metavar="N", help=CAP_HELP)
    p_pay.add_argument("--again", action="store_true", help=argparse.SUPPRESS)  # refused: _main

    p_retry = subparsers.add_parser("retry-payment", help="Go on with a saved payment; never a new one.")
    p_retry.add_argument(
        "record", nargs="+", metavar="RECORD | METHOD URL [BODY] | ACTION",
        help="A record's path, or in its place the arguments `pay` was given, or the action's "
             "JSON `execute-action` was given: their record is found.")
    p_retry.add_argument(
        "--pay-again", "--again", action="store_true",
        help="Taken with a copied command; changes nothing here.")
    p_retry.add_argument("--max-sats", default=None, metavar="N",
                         help="Taken with a copied command; changes nothing here.")
    p_retry.add_argument(
        "--sign-multipart-whole", action="store_true",
        help="Sign a multipart content type whole, boundary included (the reference's form); "
             "the same as --sign-multipart on.")
    p_retry.add_argument(
        "--sign-multipart", choices=("off", "on", "auto"), default=None, metavar="FORM",
        help="The multipart signing form for this retry: off (the media type only), on (whole, "
             "boundary included) or auto (off, then once on after an unsigned 401); "
             "default: the X402_SIGN_MULTIPART_BOUNDARY switch at retry time.")

    # --- upload ---
    p_up = subparsers.add_parser(
        "upload",
        allow_abbrev=False,
        help="UHRP file upload (pay /upload + PUT bytes + derive public URL).",
    )
    p_up.add_argument("file", help="Path to the file to upload.")
    p_up.add_argument("server", nargs="?", default="bsv-storage",
                      help="UHRP server registry name or full URL (default bsv-storage).")
    p_up.add_argument(
        "retention",
        nargs="?",
        type=int,
        default=DEFAULT_RETENTION_MINUTES,
        help="Hosting duration in minutes (default 525600 = 1 year).",
    )
    p_up.add_argument(
        "--public-base",
        default=None,
        help="Public URL base for the served file (needed for R2-backed "
             "servers whose S3 endpoint differs from their public domain).",
    )
    p_up.add_argument(
        "--pay-again", action="store_true",
        help="Buy this upload again on purpose, past an earlier record of it that this "
             "command will not settle.")
    p_up.add_argument("--max-sats", default=None, metavar="N", help=CAP_HELP)

    p_again = subparsers.add_parser(
        "retry-upload", help="Send the file of a saved upload again to the same place.")
    p_again.add_argument("record", help="The record the upload's stop named.")

    return parser


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    """CLI entry point. Returns exit code."""
    return ended(_main)


def _marked(argv: list) -> tuple:
    """(``argv`` up to the first ``--`` of a `pay` or a `retry-payment`, the words after it
    or None, the command): the body's mark, read as the script reads it
    (``payment.marked_body``).  Any other command's ``argv`` whole: its ``--`` is the
    parser's."""
    at = next((i for i, word in enumerate(argv) if not word.startswith("-")), None)
    if at is None or argv[at] not in ("pay", "retry-payment"):
        return argv, None, None
    from lib.payment import marked_body
    words, after = marked_body(argv[at + 1:])
    return [*argv[:at + 1], *words], after, argv[at]


def _flags_first(argv: list) -> list:
    """``argv`` with a purchase's flags before the command's words, wherever among them
    they stood: argparse takes no words after a flag in their middle, as the script does."""
    at = next((i for i, word in enumerate(argv)
               if word in ("pay", "retry-payment", "upload")), None)
    if at is None:
        return argv
    from lib.payment import MAX_SATS_FLAG, cap_words
    words, given = cap_words(argv[at + 1:])
    flags = () if argv[at] == "upload" else ("--pay-again", "--again")   # an upload's: the cap
    return [*argv[:at + 1], *(word for word in words if word in flags),
            *([] if given is None else [MAX_SATS_FLAG + "=" + given]),
            *(word for word in words if word not in flags)]


def _known_words(argv: list, after=None) -> None:
    """Refuse a word of a `pay` or an `upload` that begins with a dash and is no flag it
    knows, or stands past its last place, as the script does (``payment.known_words``;
    ``after``: the words after `pay`'s ``--``).  The parser's own marks are no such word:
    ``-h``, ``--help``, and an `upload`'s first ``--``, after which it reads no flags."""
    at = next((i for i, word in enumerate(argv) if not word.startswith("-")), None)
    if at is None or argv[at] not in ("pay", "upload"):
        return
    from lib.payment import cap_words, known_words
    command, rest, base = argv[at], cap_words(argv[at + 1:])[0], None
    if "--" in rest:
        rest.remove("--")
    if command == "upload" and "--public-base" in rest:
        i = rest.index("--public-base")
        base = rest[i + 1] if i + 1 < len(rest) else None       # none: the parser says so
        del rest[i:i + 2]
    flags = ("--pay-again", "-h", "--help", *(("--again",) if command == "pay" else ()))
    known_words(command, [word for word in rest if word not in flags and not (
        command == "upload" and word.startswith("--public-base="))], base, after)


def _main() -> int:
    from lib.payment import BODY_MARK, UsageError
    argv, after, marked = _marked(sys.argv[1:])
    try:
        _known_words(argv, after)
    except UsageError as refused:
        print_err("{}", refused)
        return 2                    # as argparse refuses a flag
    parser = build_parser()
    if marked == "pay" and after is not None:
        args = parser.parse_args(_flags_first(argv))
        args.body = after[0]        # the one word after --, as it stands
    else:                           # a `retry-payment`'s words after -- are its record's
        args = parser.parse_args([*_flags_first(argv), *([BODY_MARK, *after] if after else [])])
        if after:                   # the mark stays, for ``record_for``
            args.record = [*args.record[:-len(after)], BODY_MARK, *after]
    if args.command == "pay" and args.again:
        from lib.payment import NOT_AGAIN
        print_err("{}", own(NOT_AGAIN))
        return 2                    # as argparse refuses a flag
    if args.command in ("pay", "upload"):
        from lib.payment import spending_cap
        try:                        # the lower of the flag's cap and the environment's
            args.max_sats = spending_cap(args.max_sats)
        except UsageError as refused:
            print_err("{}", refused)
            return 2

    # --- Logging: one record, one line, through the helper's voice ---
    if args.verbose:
        install(logging.DEBUG, "%(name)s %(levelname)s: %(message)s")
    else:
        install(logging.WARNING)

    # --- Dispatch ---
    if args.command is None:
        for line in parser.format_help().splitlines():
            say("{}", own(line))
        return 0

    dispatch = {
        "list": cmd_list,
        "identity": cmd_identity,
        "handshake": cmd_handshake,
        "session": cmd_session,
        "auth": cmd_auth,
        "pay": cmd_pay,
        "retry-payment": cmd_retry_payment,
        "upload": cmd_upload,
        "retry-upload": cmd_retry_upload,
    }

    handler = dispatch.get(args.command)
    if handler is None:
        for line in parser.format_help().splitlines():
            say("{}", own(line))
        return 1

    from lib.payment import handing_over
    try:
        with handing_over():        # a paid answer counts as given once it is written
            return handler(args)
    except KeyboardInterrupt:
        say("Interrupted.")
        return 130
    except Unwritten:
        raise                       # said by ``ended``
    except Exception as e:
        # Catch-all for unexpected errors (its traceback is logged under --verbose)
        log.debug("Unexpected error", exc_info=True)
        print_err("Unexpected error: {}", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
