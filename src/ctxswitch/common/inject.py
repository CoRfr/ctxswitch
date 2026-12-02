"""The heads a ctx-delivered message carries, shared by everyone who writes or recognises one.

Stdlib only and imported by ``ctx-hook`` (which runs on every hooked event), so nothing here may be slow or heavy.
``collector/deliver.py`` writes these, ``hook.py`` and ``hub/misplace.py`` recognise them so an injected prompt is
never read as the operator typing into the wrong window, and ``hub/api.py`` checks an ``origin`` against ORIGIN.
"""
from __future__ import annotations

import re
from typing import Any

# A bridged operator message names who sent it: ``name@app``, or ``name@app/device`` (a phone app relaying the
# operator's own message through another service). At most this many characters, so a header can't crowd out a body.
ORIGIN_MAX = 96
ORIGIN = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)?$")
ORIGIN_ERR = "origin must be name@app or name@app/device (letters, digits, . _ -), at most 96"

# The head of an operator's message, theirs or bridged. The peer one stays a plain prefix: agent_header says more
# after this line, and only its first line is a marker.
OPERATOR_HEAD = re.compile(r"^Message from (the operator|[A-Za-z0-9._-]+@[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)?) \(sent with ctxswitch\)")
AGENT_HEAD = "Message from another agent session"


def origin_header(origin: str) -> str:
    """What heads a message the operator sent through ``origin`` rather than typing on the board."""
    return f"Message from {origin} (sent with ctxswitch):\n\n"


def origin_error(origin: Any) -> str | None:
    """Why the hub must refuse this ``origin``, or None when it is one it can put in a header."""
    if not isinstance(origin, str) or len(origin) > ORIGIN_MAX or not ORIGIN.match(origin):
        return ORIGIN_ERR
    return None
