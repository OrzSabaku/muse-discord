"""Wire encoding shared by claim admission and the Unix socket transport."""

import json

MAX_PACKET = 128 * 1024
MAX_REPLY_BYTES = 32 * 1024
MAX_TURNS = 4
DEADLINE_SECONDS = 510


def valid_reply_text(text):
    return text is None or (
        isinstance(text, str) and bool(text.strip()) and len(text.encode()) <= MAX_REPLY_BYTES
    )


def encode(obj):
    return json.dumps(obj, ensure_ascii=False).encode()


def assignment_response(assignment):
    return {"ok": True, "assignment": assignment}
