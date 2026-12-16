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
# Terminal colors (best-effort, no hard dependency)
# ---------------------------------------------------------------------------

class _Colors:
    """ANSI colors, disabled if not a TTY or NO_COLOR is set."""

    def __init__(self):
        use_color = (
            hasattr(sys.stdout, "isatty")
            and sys.stdout.isatty()
            and os.environ.get("NO_COLOR") is None
            and os.environ.get("TERM") != "dumb"
        )
        if use_color:
            self.BOLD = "\033[1m"
            self.DIM = "\033[2m"
            self.GREEN = "\033[32m"
            self.YELLOW = "\033[33m"
            self.RED = "\033[31m"
            self.CYAN = "\033[36m"
            self.RESET = "\033[0m"
        else:
            self.BOLD = ""
            self.DIM = ""
            self.GREEN = ""
            self.YELLOW = ""
            self.RED = ""
            self.CYAN = ""
            self.RESET = ""


C = _Colors()


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def _clean(text) -> str:
    """Text from anywhere, as it may reach the terminal (lib.payment.terminal_text)."""
    from lib.payment import terminal_text
    return terminal_text(text)


def print_err(msg: str):
    """Print an error message to stderr with color."""
    print(f"{C.RED}Error:{C.RESET} {_clean(msg)}", file=sys.stderr)


def print_header(label: str, value: str):
    """Print a labeled value."""
    print(f"  {C.DIM}{_clean(label)}:{C.RESET} {_clean(value)}")


def print_section(title: str):
    """Print a section header."""
    print(f"\n{C.BOLD}{title}{C.RESET}")


def format_age(seconds: float) -> str:
    """Format an age in seconds as a human-readable string."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    elif seconds < 3600:
        return f"{seconds / 60:.1f}m"
    else:
        return f"{seconds / 3600:.1f}h"


def print_session(session: Session):
    """Print session details in a readable format."""
    age = time.time() - session.timestamp
    print_header("Server URL", session.server_url)
    print_header("Server identity key", session.server_identity_key)
    print_header("Client identity key", session.client_identity_key)
    print_header("Server nonce", session.server_nonce_b64)
    print_header("Client nonce", session.client_nonce_b64)
    print_header("Age", format_age(age))
    print_header("Expired", str(session.is_expired()))


def print_response(resp, label: str = "Response"):
    """Print an HTTP response in a clean, readable format."""
    # Status line
    status_color = C.GREEN if resp.status_code < 400 else C.YELLOW if resp.status_code < 500 else C.RED
    print(f"\n{C.BOLD}{label}:{C.RESET} {status_color}{resp.status_code} {getattr(resp, 'signature_verdict', 'UNSIGNED')} {_clean(resp.reason)}{C.RESET}")

    # Auth headers (x-bsv-auth-*)
    auth_hdrs = {k: v for k, v in resp.headers.items() if k.lower().startswith("x-bsv-auth-")}
    if auth_hdrs:
        print_section("Auth headers")
        for k, v in sorted(auth_hdrs.items()):
            print_header(k, v)

    # Payment headers (x-bsv-payment-*)
    pay_hdrs = {k: v for k, v in resp.headers.items() if k.lower().startswith("x-bsv-payment")}
    if pay_hdrs:
        print_section("Payment headers")
        for k, v in sorted(pay_hdrs.items()):
            print_header(k, v)

    # Body
    body = resp.text
    if body:
        print_section("Body")
        # Try to pretty-print JSON
        try:
            parsed = json.loads(body)
            print(json.dumps(parsed, indent=2))
        except (json.JSONDecodeError, ValueError):
            print(_clean(body))
    else:
        print_section("Body")
        print("  (empty)")


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def cmd_identity(args):
    """Show wallet identity key."""
    try:
        key = get_identity_key()
    except MetaNetClientError as e:
        print_err(str(e))
        print_err(
            "Make sure MetaNet Client is running "
            "(look for the app in /Applications)."
        )
        return 1

    print(key)
    return 0


def cmd_handshake(args):
    """Perform BRC-31 handshake with a server."""
    server_url = args.server_url.rstrip("/")

    print(f"Performing BRC-31 handshake with {C.CYAN}{server_url}{C.RESET}...")
    try:
        session = do_handshake(server_url)
    except HandshakeError as e:
        print_err(str(e))
        return 1
    except MetaNetClientError as e:
        print_err(str(e))
        print_err(
            "Make sure MetaNet Client is running."
        )
        return 1

    print(f"{C.GREEN}Handshake successful.{C.RESET}")
    print_section("Session")
    print_session(session)
    return 0


def cmd_session(args):
    """Show, clear, or clear-all stored sessions."""
    # --clear-all
    if args.clear_all:
        from lib.session import list_session_files
        files = list_session_files()
        print(f"Sessions to clear: {len(files)}")
        for path in files:
            print(path.name)
        if args.dry_run:
            print("Dry run: no sessions deleted.")
            return 0
        count = clear_all_sessions()
        if count == 0:
            print("No stored sessions to clear.")
        else:
            print(f"Cleared {count} stored session(s).")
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
            print(f"Cleared session for {server_url}.")
        else:
            print(f"No stored session found for {server_url}.")
        return 0

    # show session
    if not args.server_url:
        print_err("Provide a server URL, or use --clear-all.")
        return 1

    server_url = args.server_url.rstrip("/")
    session = load_session(server_url)
    if session is None:
        print(f"No stored session for {server_url}.")
        print(f"Run: python3 cli.py handshake {server_url}")
        return 1

    print_section("Stored session")
    print_session(session)

    # Also print as JSON for scripting
    print_section("JSON")
    print(json.dumps(session.to_dict(), indent=2))
    return 0


def cmd_list(args):
    """List agents from the x402agency.com registry."""
    try:
        agents = registry.list_agents()
    except Exception as e:
        print_err(f"Could not load agent registry: {e}")
        return 1

    if not agents:
        print("No agents found in registry.")
        return 0

    # Calculate column widths
    name_w = max(len(a.get("name", "")) for a in agents)
    name_w = max(name_w, 4)  # minimum "Name" header width
    tagline_w = max(len(a.get("tagline", "")) for a in agents)
    tagline_w = max(tagline_w, 7)  # minimum "Tagline" header width

    # Print table
    print(f"  {C.BOLD}{'Name':<{name_w}}  {'Tagline':<{tagline_w}}  {'URL'}{C.RESET}")
    print(f"  {'-' * name_w}  {'-' * tagline_w}  {'-' * 40}")
    for a in agents:
        name = a.get("name", "?")
        tagline = a.get("tagline", "")
        url = a.get("url", "")
        print(f"  {C.CYAN}{name:<{name_w}}{C.RESET}  {tagline:<{tagline_w}}  {C.DIM}{url}{C.RESET}")

    return 0


def cmd_auth(args):
    """Make a BRC-31 authenticated request (no payment)."""
    method = args.method.upper()
    url = args.url
    body = args.body

    try:
        url = registry.resolve(url)
    except ValueError as e:
        print_err(str(e))
        return 1

    print(
        f"{C.DIM}BRC-31 auth request:{C.RESET} "
        f"{C.BOLD}{method}{C.RESET} {C.CYAN}{url}{C.RESET}"
    )

    try:
        resp = authenticated_request(
            method=method,
            url=url,
            body=body,
        )
    except AuthRequestError as e:
        print_err(str(e))
        return 1
    except HandshakeError as e:
        print_err(f"Handshake failed: {e}")
        return 1
    except MetaNetClientError as e:
        print_err(str(e))
        print_err("Make sure MetaNet Client is running.")
        return 1

    print_response(resp)

    # A status poll can carry a deferred refund the door serves once (issue #8).
    from lib.refund import import_served_refund
    refund = import_served_refund(resp)
    if refund is not None:
        print(json.dumps({"refund": refund}, indent=2))
        if not refund.get("accepted"):
            print_err(_import_saved(refund))
            return 1

    # Return non-zero for server errors (5xx), but 0 for client errors (4xx)
    # since those are valid protocol responses (e.g. 402 Payment Required).
    if resp.status_code >= 500 or getattr(resp, "signature_verdict", "UNSIGNED") != "signed":
        return 1
    return 0


def _import_saved(refund: dict) -> str:
    from lib.payment import HELPER, NEXT, words
    if not refund.get("command"):           # it was not saved: say so, never "with None"
        return words(HELPER, "refund_not_saved", refund.get("error")) + "."
    return words(NEXT, "import_saved_cmd", refund.get("command")) + "."


def print_payment_outcome(resp) -> int:
    """Print the payment's state and any refund; 1 if a refund was not imported."""
    outcome = {}
    if getattr(resp, "payment_state", None):
        outcome["payment"] = resp.payment_state
    if getattr(resp, "refund_result", None):
        outcome["refund"] = resp.refund_result
    if outcome:
        print(json.dumps(outcome, indent=2))
    refund = outcome.get("refund")
    if refund and not refund.get("accepted"):
        print_err(_import_saved(refund))
        return 1
    return 0


def print_open_records(method=None, url=None, body=None) -> None:
    """Other requests' records a crash or a lost answer left open, each with its command."""
    from lib.payment import open_records_notice
    try:
        notice = open_records_notice(method, url, body)
    except Exception:
        return
    if notice:
        print_err(notice)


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
        print_err(str(e))
        return 1

    print(
        f"{C.DIM}BRC-31 auth + BRC-29 payment request:{C.RESET} "
        f"{C.BOLD}{method}{C.RESET} {C.CYAN}{url}{C.RESET}"
    )

    print_open_records(method, url, body)
    try:
        resp = paid_request(
            method=method,
            url=url,
            body=body,
            pay_again=args.pay_again,
        )
    except PaymentError as e:
        print_err(f"Payment error: {e}")
        return 1
    except AuthRequestError as e:
        print_err(str(e))
        return 1
    except HandshakeError as e:
        print_err(f"Handshake failed: {e}")
        return 1
    except MetaNetClientError as e:
        print_err(str(e))
        print_err("Make sure MetaNet Client is running.")
        return 1

    print_response(resp)
    failed = print_payment_outcome(resp)

    if failed or resp.status_code >= 500 or getattr(resp, "signature_verdict", "UNSIGNED") != "signed":
        return 1
    return 0


def cmd_retry_payment(args):
    """Present a saved payment again without creating a new transaction."""
    try:
        if args.sign_multipart is not None:
            response = retry_payment(args.file, signing=args.sign_multipart)
        else:
            response = retry_payment(args.file, sign_whole=True if args.sign_multipart_whole else None)
    except (PaymentError, OSError, ValueError) as exc:
        print_err(str(exc))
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
        )
    except UploadError as e:
        print_err(str(e))
        return 1

    print(json.dumps(result, indent=2))
    if result.get("publicURL"):
        print(f"\n{C.BOLD}Public URL:{C.RESET} {C.CYAN}{result['publicURL']}{C.RESET}")
    return 0


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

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
        help="Request body (JSON string). Optional.",
    )
    p_pay.add_argument(
        "--pay-again", action="store_true",
        help="Buy this request again on purpose, past an earlier record of it that this "
             "command will not settle.")

    p_retry = subparsers.add_parser("retry-payment", help="Replay a saved payment.")
    p_retry.add_argument("file", help="Saved payment JSON file.")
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

    return parser


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _clean_log(record: logging.LogRecord) -> bool:
    record.msg, record.args = _clean(record.getMessage()), None
    return True


def main() -> int:
    """CLI entry point. Returns exit code."""
    parser = build_parser()
    args = parser.parse_args()

    # --- Logging setup ---
    if args.verbose:
        logging.basicConfig(
            level=logging.DEBUG,
            format="%(name)s %(levelname)s: %(message)s",
        )
    else:
        logging.basicConfig(
            level=logging.WARNING,
            format="%(message)s",
        )

    # Log lines reach the terminal too: through the same rule as every other line.
    for handler in logging.getLogger().handlers:
        handler.addFilter(_clean_log)

    # --- Dispatch ---
    if args.command is None:
        parser.print_help()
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
    }

    handler = dispatch.get(args.command)
    if handler is None:
        parser.print_help()
        return 1

    try:
        return handler(args)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception as e:
        # Catch-all for unexpected errors
        log.debug("Unexpected error", exc_info=True)
        print_err(f"Unexpected error: {e}")
        if args.verbose:
            import traceback
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
