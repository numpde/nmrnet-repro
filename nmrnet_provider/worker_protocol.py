"""Strict scientific JSON and bounded-result evidence, without transport I/O."""

from provider_core.container_guard import require_container

require_container()

import json
import math

# Scientific results share the SDK host's 2 MiB payload allowance.
# repo-check: allow-module-constant
MAX_PAYLOAD_BYTES = 2 * 1024 * 1024


class WorkerProtocolError(ValueError):
    """The scientific exchange cannot continue; worker retirement remains separate."""


def require_seconds(seconds):
    if not ((type(seconds) in (int, float)) and math.isfinite(seconds) and (seconds > 0)):
        raise ValueError("Worker operation duration must be finite and positive")


def _unique(pairs):
    result = {}

    for (key, value) in pairs:
        if key in result:
            raise WorkerProtocolError("Scientific JSON contains a repeated field")

        result[key] = value

    return result


def _constant(_value):
    raise WorkerProtocolError("Scientific JSON contains a nonfinite constant")


def _finite_float(value):
    number = float(value)

    if not math.isfinite(number):
        raise WorkerProtocolError("Scientific JSON contains an out-of-range number")

    return number


def document(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_unique, parse_constant=_constant, parse_float=_finite_float)
    except (ValueError, UnicodeError, RecursionError) as cause:
        raise WorkerProtocolError("Cannot decode scientific data as strict JSON") from cause

    if type(value) is not dict:
        raise WorkerProtocolError("Scientific JSON must contain one object")

    return value


class WorkerResultRejected(WorkerProtocolError):
    """Preserve an unadmitted scientific result for bounded private reporting."""

    def __init__(self, reply):
        super().__init__(
            "Scientific worker returned an incomplete or malformed batch; preserve its private reply and confirm retirement."
        )

        self.diagnostic = json.dumps(reply, ensure_ascii=True, allow_nan=False, sort_keys=True)
