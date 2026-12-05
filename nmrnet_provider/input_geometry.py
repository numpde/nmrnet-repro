"""Prepare immutable coordinate requests without loading model resources."""

from provider_core.container_guard import require_container

require_container()

import hashlib
import json
from dataclasses import dataclass, field

from nmrnet_inference.predict import MAX_ATOMS, MAX_INPUT_BYTES, parse_coordinate_source, parse_request


class InputRejected(ValueError):
    """Safe input rejection with an optional cause for protected diagnostics only."""

    def __init__(self, message, *, diagnostic=None):
        super().__init__(message)
        self.diagnostic = diagnostic


@dataclass(frozen=True, slots=True)
class PreparedGeometry:
    """Keep exact executable bytes and their source mapping without mutable aliases.

    These are structurally admitted requests, not dictionary/model qualification.
    Payload bytes are excluded from repr because scientific input is private.
    """

    request_bytes: bytes = field(repr=False)
    source_sha256: str
    source_positions: tuple[int, ...]
    source_position_kind: str
    source_unit: str
    scale_to_angstrom: float
    conversion_reference: str
    source_record_number: int
    diagnostic: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class UploadSource:
    """Verified acquisition facts retained after source bytes leave preparation."""

    job_ref: str
    upload_ref: str
    byte_length: int
    sha256: str


@dataclass(frozen=True, slots=True)
class PreparedUploadMember:
    """One reader outcome binds its geometry batch to the exact consumed bytes."""

    geometries: tuple[PreparedGeometry, ...] = field(repr=False)
    source_bytes: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class UploadMemberSource:
    """A consumed molecular member and its separately verified outer Upload."""

    upload: UploadSource
    member_name: str = field(repr=False)
    byte_length: int
    sha256: str


def _admit_request(raw):
    """Translate only the existing pure parser's expected rejection, not model errors."""

    try:
        request = parse_request(raw)
    except ValueError as error:
        raise InputRejected(str(error)) from None

    if request["coordinate_unit"] != "angstrom":
        raise InputRejected("Cannot admit executable coordinates: coordinate_unit must be exactly angstrom.")

    return request


def prepare_json(source, *, source_unit=None):
    """Preserve JSON's declared unit and original identity, converting once if needed.

    A tool unit is only a consistency assertion; it cannot override the file.
    Angstrom sources retain their exact executable bytes, including whitespace.
    """

    try:
        request = parse_coordinate_source(source)
    except ValueError as error:
        raise InputRejected(str(error)) from None

    declared_unit = request["coordinate_unit"]
    (factor, reference) = coordinate_conversion(declared_unit)

    if source_unit is not None:
        coordinate_conversion(source_unit)

        if source_unit != declared_unit:
            raise InputRejected("Cannot read coordinate JSON: supplied source_unit conflicts with the file's coordinate_unit.")

    if declared_unit == "angstrom":
        _admit_request(source)
        raw = source
    else:
        raw = coordinate_request(
            request["atoms"],
            [
                [
                    (value * factor)
                    for value in row
                ]
                for row in request["coordinates"]
            ]
        )

    return PreparedGeometry(
        request_bytes=raw,
        source_sha256=hashlib.sha256(source).hexdigest(),
        source_positions=tuple(range(len(request["atoms"]))),
        source_position_kind="atom_index",
        source_unit=declared_unit,
        scale_to_angstrom=factor,
        conversion_reference=reference,
        source_record_number=1,
    )


def decode_source(source):
    """Decode a bounded immutable coordinate source without echoing private bytes."""

    if type(source) is not bytes:
        raise TypeError("Coordinate source must be immutable bytes.")

    if len(source) > MAX_INPUT_BYTES:
        raise InputRejected("Cannot prepare coordinates: source exceeds the 1 MiB byte limit.")

    try:
        return source.decode("utf-8")
    except UnicodeDecodeError as error:
        raise InputRejected(f"Cannot prepare coordinates: invalid UTF-8 at byte {error.start}.") from None


def parse_atom_row(line, line_number):
    """Parse the declared element/X/Y/Z columns and retain their source location."""
    parts = line.split()

    if len(parts) != 4:
        raise InputRejected(f"Cannot prepare coordinates at line {line_number}: expected element x y z.")

    try:
        coordinates = (float(parts[1]), float(parts[2]), float(parts[3]))
    except ValueError:
        raise InputRejected(f"Cannot prepare coordinates at line {line_number}: x, y and z must be numbers.") from None

    return (line_number, parts[0], coordinates)


def _table_rows(source):
    """Parse one contiguous element/X/Y/Z table, retaining original line numbers."""
    text = decode_source(source)
    rows = []
    ended = False

    for (line_number, line) in enumerate(text.splitlines(), start=1):
        if not line.strip():
            if rows:
                ended = True

            continue

        if ended:
            raise InputRejected("Cannot read coordinate table: provide one geometry as contiguous atom rows, without blank lines between atoms.")

        if len(rows) >= MAX_ATOMS:
            raise InputRejected(f"Cannot read coordinate table: source exceeds the {MAX_ATOMS}-atom limit.")

        rows.append(parse_atom_row(line, line_number))

    return rows


def prepare_table(source, *, source_unit):
    """Convert declared units once, then validate the coordinate request structure.

    The caller supplies bounded immutable source bytes; line numbers refer to them.
    This initial reader accepts only contiguous element/X/Y/Z rows. Units are
    never guessed from magnitudes or bond lengths.
    Dictionary membership and model-input checks happen later in PredictionSession.
    """

    return prepare_rows(
        _table_rows(source),
        source=source,
        source_unit=source_unit,
        source_record_number=1,
        source_position_kind="line_number",
    )


def coordinate_conversion(source_unit):
    """Return the declared conversion factor and its scientific reference."""

    # NIST SP 811 Appendix B.8 lists angstrom -> nm = 0.1. Its inverse
    # nm -> angstrom is exactly ten, not a fit to plausible bond lengths.
    # https://www.nist.gov/pml/owm/metric-si-prefixes (consulted 2026-10-18)
    # https://www.nist.gov/pml/special-publication-811/nist-guide-si-appendix-b-conversion-factors/nist-guide-si-appendix-b8
    # CODATA 2022, table XXXIII, p. 033105-45: a0 = 5.29177210544(82) x 10^-11 m.
    # The bohr factor is the recommended central value, not an exact definition;
    # standard uncertainty is 8.2e-11 angstrom per bohr. Preserve the reference.
    # https://physics.nist.gov/cuu/pdf/JPCRD2022CODATA.pdf#page=45
    conversions = {
        "angstrom": (1.0, "identity (angstrom)"),
        "nm": (10.0, "NIST SP 811 Appendix B.8"),
        "bohr": (0.529177210544, "CODATA 2022"),
    }

    if (type(source_unit) is not str) or (source_unit not in conversions):
        raise InputRejected("Cannot prepare coordinates: specify source unit angstrom, nm or bohr.")

    return conversions[source_unit]


def coordinate_request(atoms, coordinates):
    """Freeze owned angstrom coordinates through the existing request admission.

    Source readers and native generation attach their different provenance later;
    they share exactly this executable request schema and numeric admission.
    """
    request = {"coordinate_unit": "angstrom", "atoms": atoms, "coordinates": coordinates}
    raw = json.dumps(request, separators=(",", ":")).encode("utf-8")

    _admit_request(raw)

    return raw


def prepare_rows(rows, *, source, source_unit, source_record_number, source_position_kind, diagnostic=None):
    """Convert parsed source rows once and freeze a structurally admitted request.

    Reader-owned rows and source positions are serialized immediately; this is an
    internal builder, not a second untrusted wire-format validator.
    """
    (factor, reference) = coordinate_conversion(source_unit)

    # Nonfinite values are rejected by the same parser as direct JSON; no second
    # floating-point admission policy or model resource load belongs here.
    raw = coordinate_request(
        [
            element
            for (_, element, _) in rows
        ],
        [
            [
                (value * factor)
                for value in coordinates
            ]
            for (_, _, coordinates) in rows
        ],
    )

    return PreparedGeometry(
        request_bytes=raw,
        source_sha256=hashlib.sha256(source).hexdigest(),
        # repo-check: allow-tuple-generator -- PreparedGeometry exposes this ordered source mapping without mutable aliases; proof=tests/test_provider_input.py::test_plaintext_conversion_preserves_order_and_line_mapping
        source_positions=tuple(
            position
            for (position, _, _) in rows
        ),
        source_position_kind=source_position_kind,
        source_unit=source_unit,
        scale_to_angstrom=factor,
        conversion_reference=reference,
        source_record_number=source_record_number,
        diagnostic=diagnostic,
    )
