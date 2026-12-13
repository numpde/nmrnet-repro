"""Expose the existing source readers and conformer generator to SDK calls.

Scientific refusals are values so the interpreter can correct an input. Native
exceptions remain SDK failures; this module owns neither transport nor replay.
The outer dataclasses describe SDK ports and scientific outcome alternatives.
Nested scientific records retain their existing closed admission in
prepared_reply, admit_upload_inventory and prepared_conformers; the exported
schema alone is not scientific admission.
"""

from __future__ import annotations

from provider_core.container_guard import require_container

require_container()

import base64
from dataclasses import asdict, dataclass

from nmr_diagnostics import DiagnosticError, DiagnosticSnapshot, Sensitive, Sensitivity, snapshot

from provider_core.payload import JsonDataclassCodec
from provider_core.scientific import Contribution, operation

from nmrnet_provider.geometry_protocol import (
    read_records,
    decode_source_bytes,
    require_read_options,
)

from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.smiles import ConformerShortfall, GenerationSettings, generate_conformers
from nmrnet_provider.smiles_protocol import conformer_reply
from nmrnet_provider.upload_archive import inspect_upload, select_member
from nmrnet_provider.worker_protocol import MAX_PAYLOAD_BYTES


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceBytes:
    source_base64: str


@dataclass(frozen=True, slots=True, kw_only=True)
class GeometryInput(SourceBytes):
    source_format: str
    source_unit: str | None
    selection: tuple[int, ...] | str | None
    alternate_location: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class MemberInput(GeometryInput):
    member: str


@dataclass(frozen=True, slots=True, kw_only=True)
class SmilesInput:
    smiles_utf8: str
    requested_count: int


@dataclass(frozen=True, slots=True, kw_only=True)
class GeometryRecords:
    records: list[dict[str, object]]


@dataclass(frozen=True, slots=True, kw_only=True)
class MemberRecords(GeometryRecords):
    source_base64: str


@dataclass(frozen=True, slots=True, kw_only=True)
class UploadInventory:
    inventory: dict[str, object]


@dataclass(frozen=True, slots=True, kw_only=True)
class ConformerCollection:
    document: dict[str, object]


@dataclass(frozen=True, slots=True, kw_only=True)
class GeometryResult:
    outcome: GeometryRecords | DiagnosticSnapshot


@dataclass(frozen=True, slots=True, kw_only=True)
class MemberResult:
    outcome: MemberRecords | DiagnosticSnapshot


@dataclass(frozen=True, slots=True, kw_only=True)
class InventoryResult:
    outcome: UploadInventory | DiagnosticSnapshot


@dataclass(frozen=True, slots=True, kw_only=True)
class ConformerResult:
    outcome: ConformerCollection | DiagnosticSnapshot


def _encoded_result(value):
    """Use the SDK's actual encoder, including the typed outcome envelope."""
    value_type = type(value)

    return JsonDataclassCodec(
        format=f"python-json.v1:{value_type.__module__}.{value_type.__qualname__}",
        value_type=value_type,
    ).encode(value)


def _rejection(cause: InputRejected | DiagnosticError) -> DiagnosticSnapshot:
    """Keep reader-owned classifications; label only this adapter's reviewed reason."""

    if isinstance(cause, DiagnosticError):
        return snapshot(cause)

    reason = Sensitive(str(cause), Sensitivity.INPUT)
    native_diagnostic = Sensitive(Sensitive(cause.diagnostic, Sensitivity.INPUT), Sensitivity.EXTERNAL)
    refusal = DiagnosticError(t"Cannot prepare molecular input: {reason=}; {native_diagnostic=}")
    refusal.__cause__ = cause

    return snapshot(refusal)


def _records(source, options):
    require_read_options(options.source_format, options.source_unit, options.selection, options.alternate_location)

    return read_records(
        source,
        options.source_format,
        options.source_unit,
        options.selection,
        options.alternate_location
    )


def _bounded_geometry(result):
    if len(_encoded_result(result)) > MAX_PAYLOAD_BYTES:
        records = result.outcome.records

        sections = [
            f"Record {record['source_record_number']}:\n"
            f"{record['diagnostic']}"
            for record in records
            if record["diagnostic"]
        ]

        diagnostic = "\n".join(sections)

        if len(diagnostic) > 8192:
            diagnostic = diagnostic[:8192] + ("\n"
                "[Batch reader diagnostics truncated]")

        raise InputRejected(
            "Cannot return selected structures: their complete output exceeds 2 MiB; select fewer records or a smaller member.",
            diagnostic=diagnostic or None,
        )

    return result


class GeometryContribution(Contribution):
    def __init__(self, *, max_members, max_listing_bytes):
        super().__init__()
        self.max_members = max_members
        self.max_listing_bytes = max_listing_bytes

    @operation()
    def inspect_upload(self, *, scientific_input: SourceBytes) -> InventoryResult:
        from nmr_input.errors import InputReadError

        try:
            inventory = inspect_upload(
                decode_source_bytes(scientific_input.source_base64),
                max_members=self.max_members,
                max_listing_bytes=self.max_listing_bytes,
            )
        except (InputRejected, InputReadError) as cause:
            return InventoryResult(outcome=_rejection(cause))

        return InventoryResult(outcome=UploadInventory(inventory=inventory))

    @operation()
    def read_geometry(self, *, scientific_input: GeometryInput) -> GeometryResult:
        from nmr_input.errors import InputReadError

        try:
            records = _records(decode_source_bytes(scientific_input.source_base64), scientific_input)

            return _bounded_geometry(GeometryResult(outcome=GeometryRecords(records=records)))
        except (InputRejected, InputReadError) as cause:
            return GeometryResult(outcome=_rejection(cause))

    @operation()
    def read_upload_member(self, *, scientific_input: MemberInput) -> MemberResult:
        from nmr_input.errors import InputReadError

        try:
            source = select_member(
                decode_source_bytes(scientific_input.source_base64),
                scientific_input.member,
                max_members=self.max_members,
            )

            records = _records(source, scientific_input)

            return _bounded_geometry(
                MemberResult(
                    outcome=MemberRecords(
                        records=records,
                        source_base64=base64.b64encode(source).decode("ascii"),
                    )
                )
            )
        except (InputRejected, InputReadError) as cause:
            return MemberResult(outcome=_rejection(cause))


class SmilesContribution(Contribution):
    def __init__(self, *, startup):
        super().__init__()
        self.settings = GenerationSettings(**startup)

    @operation()
    def generate(self, *, scientific_input: SmilesInput) -> ConformerResult:
        try:
            try:
                batch = generate_conformers(
                    scientific_input.smiles_utf8.encode("utf-8"),
                    scientific_input.requested_count,
                    **asdict(self.settings),
                )
            except ConformerShortfall as shortfall:
                batch = shortfall.partial

            document = conformer_reply(
                batch,
                encoded_size=lambda reply: len(
                    _encoded_result(
                        ConformerResult(outcome=ConformerCollection(document=reply)),
                    )
                ),
            )

            return ConformerResult(outcome=ConformerCollection(document=document))
        except InputRejected as cause:
            return ConformerResult(outcome=_rejection(cause))


def construct_geometry(*, startup):
    return GeometryContribution(**startup)


def construct_smiles(*, startup):
    return SmilesContribution(startup=startup)
