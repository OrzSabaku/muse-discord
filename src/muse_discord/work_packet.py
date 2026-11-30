"""Wire encoding shared by claim admission and the Unix socket transport."""

import json

MAX_PACKET = 128 * 1024


def encode(obj):
    return json.dumps(obj, ensure_ascii=False).encode()


def assignment_response(assignment):
    return {"ok": True, "assignment": assignment}
