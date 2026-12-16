"""The helper's two channels, and the one boundary for text from outside.

STDOUT IS DATA (``data``): the JSON result and the paid response body, as
received.  STDERR IS THE HELPER'S VOICE (``say``): one message is one line.
Nothing else in the helper writes to either (tests/test_two_channels.py walks
the source for it); ``install`` routes the ``logging`` records of both entry
points through ``say``.

A string read from a door, a wallet, the public source or the registry is an
``Outside``: formatted into anything it renders as the helper's quoted form
(in quote marks, one line, no control characters, cut), so it can never speak
in the helper's voice; used as data it is the raw string (``x.raw``,
``json.dumps``, comparison, hashing, ``int``, ``bytes.fromhex``).

This module imports nothing outside the standard library.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import unicodedata

# The longest a source's words are quoted in a sentence, in characters.
QUOTE_LIMIT = 200


def _quoted(text, limit: int = QUOTE_LIMIT) -> str:
    """A source's own words, quoted: on one line, no control characters, no
    double quote of its own (it cannot close the quote and speak on), cut at
    ``limit`` characters.  An ``Outside`` is quoted once, from its raw text."""
    raw = text.raw if isinstance(text, Outside) else str(text)
    clean = "".join(" " if unicodedata.category(c)[0] in "CZ" and c != " " else c
                    for c in raw)
    clean = " ".join(clean.split()).replace('"', "'")
    if len(clean) > limit:
        clean = clean[:limit] + "..."
    return f'"{clean}"'


def _piece(method):
    """A str method whose string results stay Outside."""
    base = getattr(str, method)

    def wrapped(self, *args, **kwargs):
        return outside(base(self, *args, **kwargs))
    wrapped.__name__ = method
    return wrapped


class Outside(str):
    """Text from outside the helper: quoted wherever it is formatted, raw as data."""

    __slots__ = ()

    @property
    def raw(self) -> str:
        return str.__str__(self)

    def __str__(self) -> str:
        return _quoted(self)

    __repr__ = __str__

    def __format__(self, spec: str) -> str:
        return format(_quoted(self), spec)

    def __add__(self, other):
        return _quoted(self) + (other if isinstance(other, str) and not isinstance(other, Outside)
                                else str(other))

    def __radd__(self, other):
        return str(other) + _quoted(self)

    def __getitem__(self, key):
        return outside(str.__getitem__(self, key))

    for _name in ("strip", "lstrip", "rstrip", "split", "rsplit", "splitlines", "lower",
                  "upper", "casefold", "title", "capitalize", "swapcase", "replace", "join",
                  "partition", "rpartition", "expandtabs", "center", "ljust", "rjust", "zfill",
                  "removeprefix", "removesuffix", "translate", "format", "format_map"):
        if hasattr(str, _name):
            locals()[_name] = _piece(_name)
    del _name


def outside(value):
    """``value`` with every string in it (keys too, at every depth) an ``Outside``."""
    if isinstance(value, Outside):
        return value
    if isinstance(value, str):
        return Outside(value)
    if isinstance(value, dict):
        return {outside(k): outside(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(outside(v) for v in value)
    return value


def raw(value):
    """An ``Outside`` as its raw text, for use as data (anything else as it is)."""
    return value.raw if isinstance(value, Outside) else value


_RESPONSE_CLASSES: dict = {}


def outside_response(response):
    """A response from a door, a wallet or a source, read only as ``Outside``:
    its body text, its JSON, its headers, its reason and its URL.  The same
    object comes back (attributes set on it later stay); its bytes stay bytes."""
    cls = type(response)
    if cls not in _RESPONSE_CLASSES.values():
        if cls not in _RESPONSE_CLASSES:
            def text(self):
                raw = self.__dict__["text"] if "text" in self.__dict__ else super(sub, self).text
                return outside(raw)

            def set_text(self, value):
                self.__dict__["text"] = value

            def json_(self, *args, **kwargs):
                return outside(super(sub, self).json(*args, **kwargs))
            sub = type("Outside" + cls.__name__, (cls,),
                       {"text": property(text, set_text), "json": json_})
            _RESPONSE_CLASSES[cls] = sub
        response.__class__ = _RESPONSE_CLASSES[cls]
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            for key in list(headers.keys()):
                headers[outside(key)] = outside(headers.pop(key))
        except (TypeError, AttributeError):
            response.headers = outside(dict(headers))
    for name in ("reason", "url"):
        if isinstance(getattr(response, name, None), str):
            setattr(response, name, outside(getattr(response, name)))
    return response


# --- the two channels ----------------------------------------------------------------------

# What a terminal must not be sent on stdout: ESC, and the C1 controls (CSI among them).
_NOT_ON_A_TERMINAL = re.compile("[\x1b\x80-\x9f]")
# What one message may not hold: every control character and line break (C0, DEL, C1,
# the line and paragraph separators) and the bidirectional controls.
_NOT_IN_A_LINE = re.compile("[\x00-\x1f\x7f-\x9f  ؜‎‏"
                            "‪-‮⁦-⁩]")


def one_line(text, limit: int | None = None) -> str:
    """``text`` on one line: each line break and control character a space; cut at ``limit``."""
    raw = text.raw if isinstance(text, Outside) else str(text)
    line = _NOT_IN_A_LINE.sub(" ", raw)
    return line[:limit] + "..." if limit is not None and len(line) > limit else line


def data(value) -> None:
    """THE one writer of stdout.  A dict or list is JSON as ``json.dumps`` writes it.
    Text is written as received when stdout is not a terminal, and on a terminal
    with only ESC and the C1 controls removed (tabs, carriage returns, line breaks
    and bidirectional marks kept)."""
    if isinstance(value, (dict, list)):
        text = json.dumps(value, indent=2)
    else:
        text = value.raw if isinstance(value, Outside) else str(value)
        isatty = getattr(sys.stdout, "isatty", None)
        if isatty and isatty():
            text = _NOT_ON_A_TERMINAL.sub("", text)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def say(message, lead: str = "") -> None:
    """THE one writer of stderr: one message, one line.  Every line break and control
    character inside ``message`` becomes a space before it is written, so nothing
    interpolated into it can begin a line or move the cursor.  ``lead`` is the
    helper's own constant prefix (a color and a label), never outside text."""
    sys.stderr.write(lead + one_line(message) + "\n")
    sys.stderr.flush()


class _Voice(logging.Handler):
    """One log record, one line, through ``say``."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            say(self.format(record))
        except Exception:
            self.handleError(record)


def install(level: int = logging.WARNING, fmt: str = "%(message)s") -> None:
    """Route the ``logging`` output of an entry point through ``say`` (once per process)."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler, _Voice):
            root.removeHandler(handler)
    voice = _Voice()
    voice.setFormatter(logging.Formatter(fmt))
    root.addHandler(voice)
    root.setLevel(level)
