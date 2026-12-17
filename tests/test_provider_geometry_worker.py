"""Keep app-owned source correspondence and failures across SDK typed codecs.

Parser fixtures test format semantics separately. These tests exercise the
contribution/result boundary, without recreating SDK framing or process state.
"""

from provider_core.container_guard import require_container

require_container()

import base64
import copy
import hashlib
import json
import struct
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from nmr_diagnostics import DiagnosticCodec, DiagnosticSnapshot, Sensitive, Sensitivity, render
from nmr_input.errors import InputReadError
from provider_core.payload import JsonDataclassCodec

from nmrnet_provider.geometry_protocol import admit_upload_inventory, encode_source_bytes, prepared_reply
from nmrnet_provider.input_geometry import InputRejected

from nmrnet_provider.source_contribution import (
    GeometryInput,
    MemberInput,
    SourceBytes,
    SmilesContribution,
    SmilesInput,
    _encoded_result,
    construct_geometry,
)

from nmrnet_provider.worker_protocol import MAX_PAYLOAD_BYTES, WorkerProtocolError
from tests.unit.normative.test_provider_geometry_archive import archive
from tests.unit.smiles_fakes import SETTINGS, collection
from tests.unit.archive_limits import UPLOAD_LIMITS


def decoded(value):
    value_type = type(value)

    return JsonDataclassCodec(
        format=f"python-json.v1:{value_type.__module__}.{value_type.__qualname__}",
        value_type=value_type,
    ).decode(_encoded_result(value))


class GeometryContributionTests(unittest.TestCase):
    def setUp(self):
        self.reader = construct_geometry(startup=UPLOAD_LIMITS)

    def test_invalid_prefixed_zip_is_correctable_before_inspection_or_geometry_parsing(self):
        # A prefix bypasses the ordinary ZIP magic. The directory size points
        # before the start of the file, so even the format probe can fail.
        source = bytearray(b"prefix" + archive((("private.xyz", b"C 0 0 0"),)))
        struct.pack_into("<I", source, source.rindex(b"PK\x05\x06") + 12, len(source) + 1)
        encoded = encode_source_bytes(bytes(source))

        for operation, request in (
            (self.reader.inspect_upload, SourceBytes(source_base64=encoded)),
            (self.reader.read_geometry, replace(self.input(), source_base64=encoded)),
        ):
            with self.subTest(operation=operation.__name__):
                failure = decoded(operation(scientific_input=request)).outcome
                self.assertIsInstance(failure, DiagnosticSnapshot)
                reason = render(failure, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT}))
                self.assertIn("ZIP", reason)
                self.assertNotIn("private.xyz", reason)

    def test_reader_startup_controls_archive_budgets_and_keeps_exact_reads_independent(self):
        source = Path('tests/fixtures/preparation/normative/mixed_records.xyz').read_bytes()

        zipped = archive((('first.xyz', source), ('second.xyz', source)))
        scientific_input = SourceBytes(source_base64=encode_source_bytes(zipped))

        for limits in (
            {'max_members': 1, 'max_listing_bytes': 4096},
            {'max_members': 2, 'max_listing_bytes': 1},
        ):
            reader = construct_geometry(startup=limits)
            inspection = decoded(reader.inspect_upload(scientific_input=scientific_input))

            self.assertIsInstance(inspection.outcome, DiagnosticSnapshot)
            evidence = render(inspection.outcome, allowed=frozenset({Sensitivity.INPUT}))
            expected_fact = 'max_members=1' if limits['max_members'] == 1 else 'max_listing_bytes=1'

            self.assertIn(expected_fact, evidence)

            selected = decoded(
                reader.read_upload_member(
                    scientific_input=MemberInput(
                        source_base64=scientific_input.source_base64,
                        source_format='xyz',
                        source_unit='angstrom',
                        selection=(1,),
                        alternate_location=None,
                        member='first.xyz',
                    )
                )
            )

            if limits['max_members'] == 1:
                self.assertIsInstance(selected.outcome, DiagnosticSnapshot)
            else:
                if isinstance(selected.outcome, DiagnosticSnapshot):
                    self.fail(render(selected.outcome, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT})))

                self.assertEqual(source, base64.b64decode(selected.outcome.source_base64))

    def test_receiver_uses_the_configured_full_wire_listing_budget(self):
        inventory = {'container': 'zip', 'members': [{'name': 'λ.xyz', 'byte_length': 1}]}
        size = len(json.dumps(inventory, ensure_ascii=True).encode('ascii'))

        self.assertIs(inventory, admit_upload_inventory(inventory, max_listing_bytes=size))

        with self.assertRaises(WorkerProtocolError):
            admit_upload_inventory(inventory, max_listing_bytes=size - 1)

    def test_typed_member_result_keeps_exact_bytes_selection_and_source_identity(self):
        source = (Path("tests/fixtures/preparation/normative/mixed_records.xyz")).read_bytes()
        zipped = archive((("other.xyz", b"other"), ("selected.xyz", source)))

        inventory = decoded(
            self.reader.inspect_upload(scientific_input=SourceBytes(source_base64=encode_source_bytes(zipped)))
        )

        self.assertEqual(
            ["other.xyz", "selected.xyz"],
            [
                item["name"]
                for item in inventory.outcome.inventory["members"]
            ]
        )

        result = decoded(
            self.reader.read_upload_member(
                scientific_input=MemberInput(
                    source_base64=encode_source_bytes(zipped),
                    member="selected.xyz",
                    source_format="xyz",
                    source_unit="angstrom",
                    selection=(2, 1),
                    alternate_location=None,
                )
            )
        )

        self.assertEqual(source, base64.b64decode(result.outcome.source_base64))

        geometries = prepared_reply(
            result.outcome.records,
            source,
            source_format="xyz",
            source_unit="angstrom",
            selection=(2, 1)
        )

        self.assertEqual([2, 1], [item.source_record_number for item in geometries])
        self.assertTrue(all((item.source_sha256 == hashlib.sha256(source).hexdigest()) for item in geometries))

    def test_json_result_cannot_change_original_conversion_atoms_or_units(self):
        source = b'{"coordinate_unit":"nm","atoms":["C"],"coordinates":[[0.100000001,0,0]]}'
        records = self.records(source, "json", None, None)

        self.assertEqual(
            1,
            len(prepared_reply(records, source, source_format="json", source_unit=None, selection=None))
        )

        for change in ({"coordinates": [[10.0000001, 0, 0]]}, {"atoms": ["H"]}, {"coordinate_unit": "nm"}):
            altered = copy.deepcopy(records)
            request = json.loads(base64.b64decode(altered[0]["request_base64"])) | change
            altered[0]["request_base64"] = encode_source_bytes(json.dumps(request).encode())

            with self.subTest(change=change), self.assertRaises(WorkerProtocolError):
                prepared_reply(altered, source, source_format="json", source_unit=None, selection=None)

    def test_mol2_result_cannot_forge_source_rows_or_selected_order(self):
        source = Path("tests/fixtures/preparation/normative/mixed_records.mol2").read_bytes()
        records = self.records(source, "mol2", "angstrom", (2, 1))
        geometries = prepared_reply(records, source, source_format="mol2", source_unit="angstrom", selection=(2, 1))

        self.assertEqual([2, 1], [geometry.source_record_number for geometry in geometries])

        for change in (
            {"source_positions": [1, 1, 3]},
            {"source_positions": [0, 2, 3]},
            {"source_positions": [True, 2, 3]},
            {"source_position_kind": "atom_serial"},
            {"source_record_number": 1},
        ):
            altered = copy.deepcopy(records)

            altered[0].update(change)

            with self.subTest(change=change), self.assertRaises(WorkerProtocolError):
                prepared_reply(altered, source, source_format="mol2", source_unit="angstrom", selection=(2, 1))

    def test_expected_reader_rejection_stays_typed_and_private(self):
        cause = InputRejected("Choose a valid source member.", diagnostic="PRIVATE_READER_DIAGNOSTIC")

        with patch("nmrnet_provider.source_contribution._records", side_effect=cause):
            result = decoded(self.reader.read_geometry(scientific_input=self.input()))

        self.assertIsInstance(result.outcome, DiagnosticSnapshot)

        source_view = render(
            result.outcome,
            allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT}),
            origins=frozenset({result.outcome.origin}),
        )

        self.assertIn("Choose a valid source member.", source_view)
        self.assertNotIn("PRIVATE_READER_DIAGNOSTIC", source_view)

        self.assertIn(
            "PRIVATE_READER_DIAGNOSTIC",
            render(
                result.outcome,
                allowed=frozenset(Sensitivity),
                origins=frozenset({result.outcome.origin}),
            ),
        )

    def test_operational_reader_failure_is_not_correctable_input(self):
        cause = RuntimeError("Original native failure")

        with (
            patch("nmrnet_provider.source_contribution._records", side_effect=cause),
            self.assertRaises(RuntimeError) as caught,
        ):
            self.reader.read_geometry(scientific_input=self.input())

        self.assertIs(cause, caught.exception)

    def test_typed_reader_facts_occurrence_cause_and_locations_survive_result_codec(self) -> None:
        """Transport retains classifications; each projection chooses what it can show."""

        selected_member = Sensitive("SOURCE_FACT_CURRENT_JOB", Sensitivity.INPUT)

        try:
            raise InputReadError(t"Cannot read the selected member: {selected_member=}") from ValueError(
                "EXTERNAL_NATIVE_REASON"
            )
        except InputReadError as cause:
            with patch("nmrnet_provider.source_contribution._records", side_effect=cause):
                produced = self.reader.read_geometry(scientific_input=self.input())

        restored = decoded(produced).outcome
        codec = DiagnosticCodec()

        self.assertEqual(codec.encode(produced.outcome), codec.encode(restored))
        self.assertEqual("InputReadError", restored.error_type)
        self.assertEqual("ValueError", restored.cause.error_type)

        permitted = render(
            restored,
            allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT}),
            origins=frozenset({restored.origin})
        )

        self.assertIn("SOURCE_FACT_CURRENT_JOB", permitted)
        self.assertNotIn("EXTERNAL_NATIVE_REASON", permitted)
        self.assertNotIn("SOURCE_FACT_CURRENT_JOB", render(restored))

        self.assertIn(
            "test_provider_geometry_worker.py",
            render(
                restored,
                allowed=frozenset(Sensitivity),
                origins=frozenset({restored.origin}),
            ),
        )

    def test_complete_typed_output_limit_returns_no_partial_records(self):
        for diagnostic in (None, "PRIVATE_READER_DIAGNOSTIC"):
            original = self.records(b"C 0 0 0", "table", "angstrom", None)[0]

            # Valid executable JSON whitespace fills an authored result fixture;
            # this does not claim a parser naturally emits padded JSON.
            request = base64.b64decode(original["request_base64"]) + b" " * 16384

            records = [
                (
                    original
                    | {
                        "source_record_number": index,
                        "diagnostic": diagnostic,
                        "request_base64": encode_source_bytes(request),
                    }
                )
                for index in range(1, 129)
            ]

            with patch("nmrnet_provider.source_contribution._records", return_value=records):
                result = decoded(self.reader.read_geometry(scientific_input=self.input()))

            self.assertIsInstance(result.outcome, DiagnosticSnapshot)

            projection = render(
                result.outcome,
                allowed=frozenset(Sensitivity),
                origins=frozenset({result.outcome.origin})
            )

            self.assertIn("complete output exceeds", projection)

            if diagnostic is not None:
                self.assertIn("capture bound", projection)

            self.assertLess(len(_encoded_result(result)), MAX_PAYLOAD_BYTES)

    def input(self):
        return GeometryInput(
            source_base64=encode_source_bytes(b"C 0 0 0"),
            source_format="table",
            source_unit="angstrom",
            selection=None,
            alternate_location=None,
        )

    def records(self, source, source_format, source_unit, selection):
        return decoded(
            self.reader.read_geometry(
                scientific_input=GeometryInput(
                    source_base64=encode_source_bytes(source),
                    source_format=source_format,
                    source_unit=source_unit,
                    selection=selection,
                    alternate_location=None,
                )
            )
        ).outcome.records


class SmilesContributionTests(unittest.TestCase):
    def test_generation_keeps_typed_collection_and_original_error_classification(self):
        generator = SmilesContribution(startup=SETTINGS)
        value = SmilesInput(smiles_utf8="C", requested_count=2)

        with patch("nmrnet_provider.source_contribution.generate_conformers", return_value=collection()) as generate:
            result = decoded(generator.generate(scientific_input=value))

        generate.assert_called_once_with(b"C", 2, **SETTINGS)
        self.assertEqual([2, 0], [item["conformer_id"] for item in result.outcome.document["conformers"]])
        cause = InputRejected("Correct the SMILES.", diagnostic="PRIVATE_GENERATION_DIAGNOSTIC")

        with patch("nmrnet_provider.source_contribution.generate_conformers", side_effect=cause):
            result = decoded(generator.generate(scientific_input=value))

        self.assertIsInstance(result.outcome, DiagnosticSnapshot)
        self.assertNotIn(cause.diagnostic, render(result.outcome))

        self.assertIn(
            cause.diagnostic,
            render(
                result.outcome,
                allowed=frozenset(Sensitivity),
                origins=frozenset({result.outcome.origin}),
            ),
        )

        cause = RuntimeError("Original RDKit failure")

        with (
            patch("nmrnet_provider.source_contribution.generate_conformers", side_effect=cause),
            self.assertRaises(RuntimeError) as caught,
        ):
            generator.generate(scientific_input=value)

        self.assertIs(cause, caught.exception)
