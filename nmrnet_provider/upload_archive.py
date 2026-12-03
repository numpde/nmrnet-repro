"""Adapt shared snapshot reads to NMRNet's bounded interpreter handoff.

nmr-input owns ZIP admission, exact member selection and bounded decoding.
NMRNet owns direct-versus-archive classification and the smaller model-facing
metadata budget. Decoder diagnostics stay in the protected correction field.
"""

from tools.container_guard import require_container

require_container()

import json
from io import BytesIO
from zipfile import is_zipfile

from nmr_diagnostics import Sensitivity, render

from nmrnet_inference.predict import MAX_INPUT_BYTES
from nmrnet_provider.input_geometry import InputRejected

# Received worker metadata is independently admitted at the provider boundary.
# repo-check: allow-module-constant
MAX_MEMBERS = 4096

# Leave room for Job input, tool declarations and prior correction turns.
# repo-check: allow-module-constant
MAX_LISTING_BYTES = 16384


def is_archive(source):
    """Recognize truncated ordinary ZIP headers too, without format fallback."""

    return (
        source.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"PK\x06\x06")) or
        is_zipfile(
            BytesIO(source)
        )
    )


def inspect_upload(source):
    """List declared sizes without decoding members or spending a read budget."""

    if not is_archive(source):
        return {"container": "direct", "members": []}

    # Protocol schemas are also imported by the API; only the reader decodes archives.
    from nmr_input.access import SnapshotAccess
    from nmr_input.errors import InputReadError

    try:
        entries = SnapshotAccess({"input": source}, max_member_bytes=MAX_INPUT_BYTES).members("input")
    except InputReadError as error:
        raise _input_rejection(error) from error

    inventory = {
        "container": "zip",
        "members": [
            {"name": entry.source.member, "byte_length": entry.byte_length}
            for entry in entries
        ],
    }

    if len(json.dumps(inventory, ensure_ascii=True).encode("ascii")) > MAX_LISTING_BYTES:
        raise InputRejected(
            "Cannot inspect this ZIP: its member listing exceeds 16384 bytes; "
            "select an exact known member name or attach a smaller archive."
        )

    return inventory


def select_member(source, member):
    """Return one exact member; shared admission owns integrity and read limits."""

    if (type(member) is not str) or (not member):
        raise InputRejected("Cannot select ZIP content: inspect_upload first, then supply an exact nonempty member name.")

    from nmr_input.access import SnapshotAccess
    from nmr_input.errors import InputReadError
    from nmr_input.refs import SourceRef

    try:
        return (
            SnapshotAccess({"input": source}, max_member_bytes=MAX_INPUT_BYTES)
            .read(SourceRef("input", member))
            .contents
        )
    except InputReadError as error:
        raise _input_rejection(error) from error


def _input_rejection(error):
    """Keep shared reader evidence private across the existing worker protocol."""
    diagnostic = render(error, allowed=frozenset({Sensitivity.INPUT}))

    if len(diagnostic) > 8192:
        diagnostic = diagnostic[:8192] + ("\n"
            "[ZIP decoder diagnostic truncated]")

    return InputRejected(str(error), diagnostic=diagnostic)
