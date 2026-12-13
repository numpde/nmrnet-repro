"""Bind exact source bytes and options to the existing scientific reply checks."""

from provider_core.container_guard import require_container

require_container()

from nmrnet_provider.geometry_protocol import (
    admit_upload_inventory,
    decode_source_bytes,
    encode_source_bytes,
    prepared_reply,
    require_read_options,
)

from nmrnet_provider.input_geometry import InputRejected, PreparedUploadMember
from nmrnet_provider.source_call import SourceCall

from nmrnet_provider.source_contribution import (
    GeometryContribution,
    GeometryInput,
    MemberInput,
    SourceBytes,
    construct_geometry,
)


class GeometryClient(SourceCall):
    def __init__(self, *, policy, max_members, max_listing_bytes, require_execution, reporting=None):
        super().__init__(
            policy=policy,
            role="reader",
            contribution_type=GeometryContribution,
            constructor=construct_geometry,
            startup={'max_members': max_members, 'max_listing_bytes': max_listing_bytes},
            seconds=policy.source_seconds,
            require_execution=require_execution,
            reporting=reporting,
        )

    async def read(self, source, *, source_format, source_unit, selection, alternate_location=None):
        value = _geometry_input(source, source_format, source_unit, selection, alternate_location)
        result = await self.invoke(GeometryContribution.read_geometry, value)

        return prepared_reply(
            result.records,
            source,
            source_format=source_format,
            source_unit=source_unit,
            selection=selection
        )

    async def inspect_upload(self, source):
        result = await self.invoke(
            GeometryContribution.inspect_upload,
            SourceBytes(source_base64=encode_source_bytes(source))
        )

        return admit_upload_inventory(result.inventory, max_listing_bytes=self.startup['max_listing_bytes'])

    async def read_member(self, source, *, member, source_format, source_unit, selection, alternate_location=None):
        if (type(member) is not str) or (not member):
            raise InputRejected("Cannot select ZIP content: supply an exact nonempty member name.")

        value = _geometry_input(source, source_format, source_unit, selection, alternate_location)

        result = await self.invoke(
            GeometryContribution.read_upload_member,
            MemberInput(
                source_base64=value.source_base64,
                source_format=value.source_format,
                source_unit=value.source_unit,
                selection=value.selection,
                alternate_location=value.alternate_location,
                member=member,
            ),
        )

        selected = decode_source_bytes(result.source_base64)

        geometries = prepared_reply(
            result.records,
            selected,
            source_format=source_format,
            source_unit=source_unit,
            selection=selection
        )

        return PreparedUploadMember(geometries, selected)


def _geometry_input(source, source_format, source_unit, selection, alternate_location):
    require_read_options(source_format, source_unit, selection, alternate_location)

    return GeometryInput(
        source_base64=encode_source_bytes(source),
        source_format=source_format,
        source_unit=source_unit,
        selection=selection,
        alternate_location=alternate_location,
    )
