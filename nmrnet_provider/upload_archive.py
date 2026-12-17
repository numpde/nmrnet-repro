"""Adapt shared snapshot reads to NMRNet's bounded interpreter handoff.

nmr-input owns ZIP admission, exact member selection and bounded decoding.
NMRNet owns direct-versus-archive classification and the smaller model-facing
metadata budget. Decoder diagnostics stay in the protected correction field.
"""

from provider_core.container_guard import require_container

require_container()

import json
from io import BytesIO
from zipfile import BadZipFile, is_zipfile

from nmrnet_inference.predict import MAX_INPUT_BYTES
from nmrnet_provider.input_geometry import InputRejected


def is_archive(source: bytes) -> bool:
    """Recognize truncated ordinary ZIP headers too, without format fallback."""

    if source.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"PK\x06\x06")):
        return True

    try:
        return is_zipfile(BytesIO(source))
    except (BadZipFile, ValueError) as cause:
        message = "Cannot read the ZIP directory. Recreate the archive or upload the structure file directly."

        raise InputRejected(message) from cause


def inspect_upload(source: bytes, *, max_members: int, max_listing_bytes: int) -> dict[str, object]:
    """List declared sizes without decoding members or spending a read budget."""

    if not is_archive(source):
        return {"container": "direct", "members": []}

    # Protocol schemas are also imported by the API; only the reader decodes archives.
    from nmr_input.access import SnapshotAccess

    entries = SnapshotAccess(
        {"input": source},
        max_member_bytes=MAX_INPUT_BYTES,
        max_members=max_members,
        max_listing_bytes=max_listing_bytes,
    ).members("input")

    inventory = {
        "container": "zip",
        "members": [
            {"name": entry.source.member, "byte_length": entry.byte_length}
            for entry in entries
        ],
    }

    listing_bytes = len(json.dumps(inventory, ensure_ascii=True).encode("ascii"))

    if listing_bytes > max_listing_bytes:
        raise InputRejected(
            f"Cannot inspect this ZIP: {listing_bytes=} exceeds {max_listing_bytes=}. "
            f"Select an exact known member name or attach a smaller archive."
        )

    return inventory


def select_member(source: bytes, member: str, *, max_members: int) -> bytes:
    """Return one exact member; shared admission owns integrity and read limits."""

    if (type(member) is not str) or (not member):
        raise InputRejected("Cannot select ZIP content: inspect_upload first, then supply an exact nonempty member name.")

    from nmr_input.access import SnapshotAccess
    from nmr_input.refs import SourceRef

    return (
        SnapshotAccess({"input": source}, max_member_bytes=MAX_INPUT_BYTES, max_members=max_members)
        .read(SourceRef("input", member))
        .contents
    )
