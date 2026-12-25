"""The helper's two channels, and the one formatter of what it says.

STDOUT IS DATA (``data``): the JSON result and the paid response body, as
received.  STDERR IS THE HELPER'S VOICE (``say``): one message is one line.
Nothing else in the helper writes to either (tests/test_two_channels.py walks
the source for it); ``install`` routes the ``logging`` records of both entry
points through ``say``.

A message is a literal template and its arguments: ``say("Refund {} could not
be imported: {}", txid, exc)``.  ``fmt`` renders each argument: a number as it
is; a value the helper made itself and marked ``own(...)`` as it is; every
other string, wherever it came from, quoted (``_quoted``).  So nothing has to
remember where a string came from: a door's, a wallet's or the registry's words
can never appear unquoted, and a value the helper forgot to mark is only quoted
too.  Strings themselves are never changed: what the library reads and returns
is plain ``str``.

This module imports nothing outside the standard library.
"""
from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import re
import sys
import unicodedata
from decimal import Decimal

# The longest a source's words are quoted in a sentence, in characters.
QUOTE_LIMIT = 200


class own(str):
    """Text the helper made itself (a path, a time, a command, an amount, a
    sentence from ``fmt``): ``fmt`` writes it as it is.  Nothing else about it
    differs from ``str``."""

    __slots__ = ()

    def __new__(cls, value=""):
        return str.__new__(cls, value)


def _quoted(text, limit: int = QUOTE_LIMIT) -> own:
    """A source's own words, quoted: on one line, no control characters, no
    double quote of its own (it cannot close the quote and speak on), cut at
    ``limit`` characters.  Its result is the helper's (never quoted again)."""
    clean = "".join(" " if unicodedata.category(c)[0] in "CZ" and c != " " else c
                    for c in str(text))
    clean = " ".join(clean.split()).replace('"', "'")
    if len(clean) > limit:
        clean = clean[:limit] + "..."
    return own(f'"{clean}"')


def _rendered(value):
    """One argument of a message: a number or an ``own`` value as it is; an
    exception the helper raised with a ``fmt`` sentence as that sentence;
    anything else (an exception's text among it) quoted."""
    if isinstance(value, own):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, BaseException) and len(value.args) == 1 and isinstance(value.args[0], own):
        return value.args[0]
    return _quoted(value)


def fmt(template: str, *args) -> own:
    """THE one formatter of the helper's words: ``template`` is a literal whose
    ``{}`` take ``args`` in order, each rendered by ``_rendered``."""
    pieces = template.split("{}")
    if len(pieces) != len(args) + 1:
        raise ValueError(f"{len(pieces) - 1} places for {len(args)} values: {template!r}")
    out = [pieces[0]]
    for value, piece in zip(args, pieces[1:]):
        out.append(str(_rendered(value)))
        out.append(piece)
    return own("".join(out))


def checked(value, form):
    """``value`` read from a command line or a record file: the helper's (``own``) only
    when it has the helper's form (one of a tuple, or a pattern it matches whole), else
    as read, so ``fmt`` quotes it."""
    ok = value in form if isinstance(form, tuple) else (
        isinstance(value, str) and form.fullmatch(value) is not None)
    return own(value) if ok else value


def capital(text) -> own:
    """``text`` (the helper's) with its first letter a capital."""
    text = str(text)
    return own(text[:1].upper() + text[1:])


def joined(sep: str, items) -> own:
    """The helper's ``items``, each rendered as ``fmt`` renders it, joined by ``sep``."""
    return own(sep.join(str(_rendered(item)) for item in items))


# --- the two channels ----------------------------------------------------------------------

# What a terminal must not be sent on stdout: ESC, and the C1 controls (CSI among them).
_NOT_ON_A_TERMINAL = re.compile("[\x1b\x80-\x9f]")
# What one message may not hold: every control character and line break (C0, DEL, C1,
# the line and paragraph separators) and the bidirectional controls.
_NOT_IN_A_LINE = re.compile("[\x00-\x1f\x7f-\x9f  ؜‎‏"
                            "‪-‮⁦-⁩]")


def one_line(text, limit: int | None = None) -> str:
    """``text`` on one line: each line break and control character a space; cut at ``limit``."""
    line = _NOT_IN_A_LINE.sub(" ", str(text))
    return line[:limit] + "..." if limit is not None and len(line) > limit else line


def body_text(response, indent: int | None = None) -> str:
    """THE one form an answer's body is printed in, however it was got and however often it
    is given: JSON written anew, with no space between its parts (with ``indent``: spread
    over lines, in ASCII).  A body that is no JSON, or whose JSON would lose something (a
    digit, a member named twice), is its text as it came."""
    def number(text: str) -> float:
        value = float(text)
        if Decimal(text) != Decimal(repr(value)):
            raise ValueError(text)
        return value

    def members(pairs: list) -> dict:
        if len(dict(pairs)) != len(pairs):
            raise ValueError("a member named twice")
        return dict(pairs)

    def constant(name: str):
        raise ValueError(name)                          # NaN and Infinity are no JSON

    try:
        said = json.loads(response.content, parse_float=number, parse_constant=constant,
                          object_pairs_hook=members)
        return json.dumps(said, indent=indent, ensure_ascii=indent is not None,
                          separators=(",", ":") if indent is None else None)
    except (ValueError, ArithmeticError, RecursionError):
        return response.text


def data(value) -> None:
    """THE one writer of stdout.  A dict or list is JSON as ``json.dumps`` writes it.
    Text is written as received when stdout is not a terminal, and on a terminal
    with only ESC and the C1 controls removed (tabs, carriage returns, line breaks
    and bidirectional marks kept).  ``Unwritten`` when stdout did not take it."""
    if isinstance(value, (dict, list)):
        text = json.dumps(value, indent=2)
    else:
        text = str(value)
        isatty = getattr(sys.stdout, "isatty", None)
        if isatty and isatty():
            text = _NOT_ON_A_TERMINAL.sub("", text)
    try:
        _write(sys.stdout, text + "\n")
    except Exception as exc:
        raise Unwritten(exc) from exc


class Unwritten(Exception):
    """Stdout did not take the command's answer (its reader has left, a full disk).
    ``lines``: what ``ended`` says of it; ``payment.handing_over`` adds the second,
    and ``brc31_helpers.py`` puts a stop's own message in their place."""

    def __init__(self, exc):
        super().__init__(exc)
        self.lines = [fmt("The answer could not be written out: {}.", exc)]


def ended(command) -> int:
    """THE one end of both entry points: ``command``'s exit code, or 1 when stdout did not
    take its answer (said on stderr) or stderr is gone (nothing is said)."""
    try:
        return command()
    except Unwritten as cut:
        _let_go(sys.stdout)
        with contextlib.suppress(Exception):            # stderr's reader has left too
            for line in cut.lines:
                say("{}", line)
        return 1
    except OSError:                     # a command that could not even say its error
        return 1
    finally:
        try:
            sys.stderr.flush()
        except Exception:
            _let_go(sys.stderr)


def _let_go(stream) -> None:
    """What a stream that failed still holds goes nowhere: Python flushes it once more at
    exit, and a second failure there would print its own words and change the exit code."""
    try:
        nowhere = os.open(os.devnull, os.O_WRONLY)
        os.dup2(nowhere, stream.fileno())
        os.close(nowhere)
    except (AttributeError, OSError, ValueError):       # not a file of the process
        pass


def _write(stream, text: str) -> None:
    """Write and flush; a character the stream cannot encode goes in its backslash form."""
    try:
        stream.write(text)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        stream.write(text.encode(encoding, "backslashreplace").decode(encoding))
    stream.flush()


def say(template: str, *args, lead: str = "") -> None:
    """THE one writer of stderr: one message, one line.  The message is
    ``fmt(template, *args)``; every line break and control character in it then
    becomes a space, so nothing in it can begin a line or move the cursor.
    ``lead`` is the helper's own constant prefix (a color and a label)."""
    _write(sys.stderr, lead + one_line(fmt(template, *args)) + "\n")


class _Voice(logging.Handler):
    """One log record, one line, through ``say``: its message is a literal
    %-template, and each argument is rendered as ``fmt`` renders it."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            record = copy.copy(record)     # another handler sees the record as it came
            if record.args:
                args = record.args if isinstance(record.args, tuple) else (record.args,)
                try:
                    record.msg = str(record.msg) % tuple(_rendered(a) for a in args)
                except (TypeError, ValueError, KeyError):   # a mapping, or a bad format
                    record.msg = fmt("{} {}", record.msg, args)
                record.args = ()
            trace = (self.formatter or logging.Formatter()).formatException(record.exc_info) \
                if record.exc_info else None
            record.exc_info = record.exc_text = None
            if trace:                      # a traceback carries others' words: quoted, long
                say("{} {}", own(self.format(record)), _quoted(trace, 4000))
            else:
                say("{}", own(self.format(record)))
        except Exception:
            self.handleError(record)


def install(level: int = logging.WARNING, layout: str = "%(message)s") -> None:
    """Route the ``logging`` output of an entry point through ``say`` (once per process)."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler, _Voice):
            root.removeHandler(handler)
    voice = _Voice()
    voice.setFormatter(logging.Formatter(layout))
    root.addHandler(voice)
    root.setLevel(level)
    # The HTTP library's debug line holds the whole address, a signed one too: never said.
    logging.getLogger("urllib3").setLevel(max(level, logging.INFO))


@contextlib.contextmanager
def library_unsaid():
    """While a request to a signed address runs, the HTTP library logs nothing at any
    level: its warnings can hold the whole address too."""
    library = logging.getLogger("urllib3")
    level = library.level
    library.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        library.setLevel(level)
