"""Read actual sources across a process boundary without model or native imports."""

from tools.container_guard import require_container

require_container()

import asyncio
import base64
import hashlib
import io
import json
import multiprocessing
import socket
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZIP_DEFLATED, ZipFile

from tests.unit.recording_connection import RecordingConnection

from nmrnet_provider.geometry_client import GeometryClient
from nmrnet_provider.geometry_protocol import prepared_reply, read_member_source, read_source, source_request
from nmrnet_provider.geometry_worker import serve_geometry_connection
from nmrnet_provider.input_geometry import InputRejected, prepare_table
from nmrnet_provider.worker_client import WorkerReportedFailure
from nmrnet_provider.worker_protocol import MAX_FRAME_BYTES, WorkerProtocolError, document, frame
from nmrnet_provider.xyz import prepare_xyz

FIXTURES = Path(__file__).parent / "fixtures/preparation"
ALLOCATION = "geometry-test"


class PDBContainerExpectationTests(unittest.TestCase):
    def test_pdb_reply_preserves_independent_b_coordinates_and_serials(self):
        source = (FIXTURES / "normative/alternate_locations.pdb").read_bytes()
        options = {"source_format": "pdb", "source_unit": "angstrom", "selection": (1,)}
        records = read_source(source_request(source, **options, alternate_location="B"))
        geometries = prepared_reply(
            {"kind": "geometries", "allocation": ALLOCATION, "records": json.loads(json.dumps(records))}, source, **options
        )
        expected = json.loads((FIXTURES / "expected.json").read_bytes())["native_files"]["normative/alternate_locations.pdb"][
            "selection_B"
        ]
        (geometry,) = geometries
        request = json.loads(geometry.request_bytes)
        self.assertEqual(request["atoms"], expected["atoms"])
        self.assertEqual(request["coordinates"], expected["coordinates_angstrom"])
        self.assertEqual(list(geometry.source_positions), expected["source_atom_ids"])


class MOL2ContainerExpectationTests(unittest.TestCase):
    def test_mol2_reply_keeps_selected_order_and_refuses_cross_record_atoms(self):
        source = (FIXTURES / "normative/mixed_records.mol2").read_bytes()
        options = {"source_format": "mol2", "source_unit": "angstrom", "selection": (2, 1)}
        records = read_source(source_request(source, **options))
        geometries = prepared_reply(
            {"kind": "geometries", "allocation": ALLOCATION, "records": json.loads(json.dumps(records))}, source, **options
        )
        expected = json.loads((FIXTURES / "expected.json").read_bytes())["geometries"]
        self.assertEqual([2, 1], [geometry.source_record_number for geometry in geometries])
        for geometry, name in zip(geometries, ("water", "chloromethane"), strict=True):
            request = json.loads(geometry.request_bytes)
            self.assertEqual(request["atoms"], expected[name]["atoms"])
            self.assertEqual(request["coordinates"], expected[name]["coordinates_angstrom"])
        records[0]["request_base64"] = records[1]["request_base64"]
        with self.assertRaisesRegex(WorkerProtocolError, "source position"):
            prepared_reply({"kind": "geometries", "allocation": ALLOCATION, "records": records}, source, **options)


class NativeGeometryProtocolTests(unittest.TestCase):
    """Check dispatch and receiver admission with injected reader outputs, without RDKit."""

    def geometry(self):
        return replace(
            prepare_table(b"C 0 0 0\nH 0.109 0 0\n", source_unit="nm"),
            source_position_kind="atom_id",
            diagnostic="PRIVATE_NATIVE_WARNING",
        )

    def test_invalid_member_read_contract_never_opens_an_archive_decoder(self):
        valid = source_request(b"archive", source_format="xyz", source_unit="angstrom", selection="all")
        valid.update(operation="read_upload_member", member="one.xyz")
        for changed in ({"extra": True}, {"selection": None}, {"source_unit": "unknown"}):
            with (
                self.subTest(changed=changed),
                patch("nmrnet_provider.geometry_protocol.select_member", side_effect=AssertionError("Decoder opened.")),
                self.assertRaises((WorkerProtocolError, InputRejected)),
            ):
                read_member_source(valid | changed)

    def test_mol_dispatch_keeps_atom_rows_units_and_original_source_identity(self):
        source = (FIXTURES / "normative/atom_order_v2000.mol").read_bytes()
        request = source_request(source, source_format="mol", source_unit="nm", selection=None)
        with patch("nmrnet_provider.geometry_protocol.prepare_mol", return_value=self.geometry()) as reader:
            records = read_source(request)
        reader.assert_called_once_with(source, source_unit="nm")
        (actual,) = prepared_reply(
            {"kind": "geometries", "allocation": ALLOCATION, "records": json.loads(json.dumps(records))},
            source,
            source_format="mol",
            source_unit="nm",
            selection=None,
        )
        self.assertEqual(self.geometry().request_bytes, actual.request_bytes)
        self.assertEqual((1, 2), actual.source_positions)
        self.assertEqual("atom_id", actual.source_position_kind)
        self.assertEqual(hashlib.sha256(source).hexdigest(), actual.source_sha256)
        self.assertEqual(10.0, actual.scale_to_angstrom)
        self.assertEqual(1, actual.source_record_number)
        self.assertEqual("PRIVATE_NATIVE_WARNING", actual.diagnostic)
        self.assertNotIn("PRIVATE_NATIVE_WARNING", repr(actual))

    def test_sdf_dispatch_preserves_selected_order_and_whole_source_identity(self):
        source = (FIXTURES / "normative/mixed_records.sdf").read_bytes()
        geometry = self.geometry()
        for selection, numbers in (("all", (1, 2, 3)), ((3, 1), (3, 1))):
            with self.subTest(selection=selection):
                request = source_request(source, source_format="sdf", source_unit="nm", selection=selection)
                # repo-check: allow-tuple-generator -- The reader double preserves prepare_sdf's tuple of prepared geometries; proof=nmrnet_provider/sdf.py::prepare_sdf.
                geometries = tuple(replace(geometry, source_record_number=number) for number in numbers)
                with patch("nmrnet_provider.geometry_protocol.prepare_sdf", return_value=geometries) as reader:
                    records = read_source(request)
                reader.assert_called_once_with(source, source_unit="nm", selection=selection)
                actual = prepared_reply(
                    {"kind": "geometries", "allocation": ALLOCATION, "records": json.loads(json.dumps(records))},
                    source,
                    source_format="sdf",
                    source_unit="nm",
                    selection=selection,
                )
                self.assertEqual(list(numbers), [item.source_record_number for item in actual])
                self.assertTrue(all(item.source_sha256 == hashlib.sha256(source).hexdigest() for item in actual))
                self.assertTrue(all(item.source_positions == (1, 2) for item in actual))

    def test_single_mol_and_selected_sdf_require_explicit_selection_shape(self):
        cases = (("mol", "all"), ("mol", (1,)), ("sdf", None), ("sdf", (True,)), ("sdf", (1, 1)), ("sdf", (129,)))
        for source_format, selection in cases:
            with self.subTest(source_format=source_format, selection=selection), self.assertRaises(InputRejected):
                source_request(b"source", source_format=source_format, source_unit="angstrom", selection=selection)

    def test_native_atom_ids_must_match_original_one_based_rows(self):
        geometry = self.geometry()
        record = {
            "request_base64": base64.b64encode(geometry.request_bytes).decode("ascii"),
            "source_positions": [1, 2],
            "source_position_kind": "atom_id",
            "source_record_number": 1,
            "diagnostic": None,
        }
        for source_format in ("mol", "sdf"):
            # silent-defaults: allow-contract -- MOL has no record selection; this SDF case selects its sole record.
            selection = None if source_format == "mol" else (1,)
            valid_reply = {"kind": "geometries", "allocation": ALLOCATION, "records": [record]}
            prepared_reply(valid_reply, b"source", source_format=source_format, source_unit="angstrom", selection=selection)
            for changed in (
                {"source_positions": [0, 1]},
                {"source_positions": [2, 1]},
                {"source_positions": [1, 3]},
                {"source_positions": [1, 1]},
                {"source_positions": [True, 2]},
                {"source_position_kind": "line_number"},
                {"source_record_number": 2},
            ):
                with self.subTest(source_format=source_format, changed=changed), self.assertRaises(WorkerProtocolError):
                    prepared_reply(
                        valid_reply | {"records": [record | changed]},
                        b"source",
                        source_format=source_format,
                        source_unit="angstrom",
                        selection=selection,
                    )


def run_reader(connection, parent, fault):
    parent.close()
    with connection:
        if fault:
            with patch("nmrnet_provider.geometry_worker.read_source", side_effect=OSError("PRIVATE_PARSER_CAUSE")):
                serve_geometry_connection(connection, allocation=ALLOCATION, io_seconds=1)
        else:
            serve_geometry_connection(connection, allocation=ALLOCATION, io_seconds=1)


class GeometryProcessTests(unittest.IsolatedAsyncioTestCase):
    async def client(self, *, fault):
        parent, child = socket.socketpair()
        worker = multiprocessing.get_context("fork").Process(target=run_reader, args=(child, parent, fault))
        worker.start()
        child.close()

        def finish():
            worker.join(1)
            if worker.is_alive():
                worker.kill()
                worker.join(1)
            worker.close()

        self.addCleanup(finish)
        reader, writer = await asyncio.open_unix_connection(sock=parent)
        client = GeometryClient(reader, writer, allocation=ALLOCATION, operation_seconds=1)
        self.addAsyncCleanup(client.wait_closed)
        self.addCleanup(client.close)
        return client


class GeometryWorkerNormativeTests(GeometryProcessTests):
    async def test_archive_inspection_and_selected_member_cross_real_reader_processes(self):
        source = b"1\nfirst\nC 0 0 0\n1\nsecond\nC 1.5 0 0\n"
        stream = io.BytesIO()
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("structures/two.xyz", source)
        zipped = stream.getvalue()
        inspector = await self.client(fault=False)
        self.assertEqual(
            {"container": "zip", "members": [{"name": "structures/two.xyz", "byte_length": len(source)}]},
            await inspector.inspect_upload(zipped),
        )
        with self.assertRaisesRegex(ValueError, "one source"):
            await inspector.inspect_upload(zipped)
        client = await self.client(fault=False)
        prepared = await client.read_member(
            zipped, member="structures/two.xyz", source_format="xyz", source_unit="angstrom", selection=(2, 1)
        )
        self.assertEqual(source, prepared.source_bytes)
        expected = prepare_xyz(source, source_unit="angstrom", selection=(2, 1))
        self.assertEqual(expected, prepared.geometries)
        self.assertTrue(all(item.source_sha256 != hashlib.sha256(zipped).hexdigest() for item in prepared.geometries))
        self.assertNotIn("first", repr(prepared))

    async def test_zip_without_explicit_member_returns_actionable_input_feedback(self):
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("one.xyz", b"1\nfirst\nC 0 0 0\n")
        client = await self.client(fault=False)
        with self.assertRaisesRegex(InputRejected, "inspect_upload"):
            await client.read(stream.getvalue(), source_format="xyz", source_unit="angstrom", selection="all")

    async def test_crc_refusal_preserves_received_decoder_evidence(self):
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("PRIVATE_MEMBER.xyz", b"CRC_PAYLOAD")
        source = bytearray(stream.getvalue())
        source[source.index(b"CRC_PAYLOAD")] ^= 1
        client = await self.client(fault=False)
        with self.assertRaisesRegex(InputRejected, "integrity") as caught:
            await client.read_member(
                bytes(source), member="PRIVATE_MEMBER.xyz", source_format="xyz", source_unit="angstrom", selection="all"
            )
        self.assertIn("BadZipFile", caught.exception.diagnostic)
        self.assertIn("CRC", caught.exception.diagnostic)
        self.assertNotIn("PRIVATE_MEMBER", str(caught.exception))

    async def test_mol2_selected_molecules_keep_original_order_and_source_digest(self):
        source = (FIXTURES / "normative/mixed_records.mol2").read_bytes()
        expected = json.loads((FIXTURES / "expected.json").read_bytes())["geometries"]
        for selection, numbers in (("all", (1, 2, 3)), ((2, 1), (2, 1))):
            with self.subTest(selection=selection):
                client = await self.client(fault=False)
                geometries = await client.read(source, source_format="mol2", source_unit="angstrom", selection=selection)
                self.assertEqual(list(numbers), [g.source_record_number for g in geometries])
                for geometry in geometries:
                    # silent-defaults: allow-contract -- The authored mixed-record corpus maps record 2 to water and records 1 and 3 to the independent chloromethane expectation.
                    name = "water" if geometry.source_record_number == 2 else "chloromethane"
                    request = json.loads(geometry.request_bytes)
                    self.assertEqual(expected[name]["atoms"], request["atoms"])
                    self.assertEqual(expected[name]["coordinates_angstrom"], request["coordinates"])
                    self.assertEqual(tuple(range(1, len(request["atoms"]) + 1)), geometry.source_positions)
                    self.assertEqual(hashlib.sha256(source).hexdigest(), geometry.source_sha256)

    async def test_mol2_nonconsecutive_ids_and_explicit_conversion_cross_the_wire(self):
        source = (
            b"@<TRIPOS>MOLECULE\nsynthetic\n2 0 0 0 0\nSMALL\nNO_CHARGES\n@<TRIPOS>ATOM\n"
            b"9007199254740991 H1 .125 0 0 H\n7 C1 0 0 0 C.3\n"
        )
        client = await self.client(fault=False)
        (geometry,) = await client.read(source, source_format="mol2", source_unit="nm", selection=(1,))
        self.assertEqual((9007199254740991, 7), geometry.source_positions)
        self.assertEqual("atom_id", geometry.source_position_kind)
        self.assertEqual([[1.25, 0, 0], [0, 0, 0]], json.loads(geometry.request_bytes)["coordinates"])
        self.assertEqual(("nm", 10), (geometry.source_unit, geometry.scale_to_angstrom))

    async def test_mol2_invalid_selected_type_returns_record_and_row_correction(self):
        source = (FIXTURES / "normative/atom_order.mol2").read_bytes() + (
            FIXTURES / "adversarial/unsupported_atom_type.mol2"
        ).read_bytes()
        client = await self.client(fault=False)
        with self.assertRaisesRegex(InputRejected, "record 2") as caught:
            await client.read(source, source_format="mol2", source_unit="angstrom", selection="all")
        self.assertIn("ATOM row 3", str(caught.exception))
        self.assertNotIn("UNRECOGNIZED_TYPE", str(caught.exception))

    async def test_pdb_alternate_choice_crosses_process_boundary_with_original_serials(self):
        source = (FIXTURES / "normative/alternate_locations.pdb").read_bytes()
        client = await self.client(fault=False)
        (geometry,) = await client.read(
            source, source_format="pdb", source_unit="angstrom", selection=(1,), alternate_location="B"
        )
        self.assertEqual((40, 7, 23, 5, 91), geometry.source_positions)
        self.assertEqual("atom_serial", geometry.source_position_kind)
        self.assertEqual(hashlib.sha256(source).hexdigest(), geometry.source_sha256)
        self.assertEqual([0.125, 0, 0], json.loads(geometry.request_bytes)["coordinates"][2])

    async def test_pdb_model_ids_above_record_limit_keep_source_and_requested_order(self):
        anchor = (FIXTURES / "normative/atom_order.pdb").read_bytes()
        atoms = b"\n".join(row for row in anchor.splitlines() if row.startswith(b"HETATM")) + b"\n"
        source = (
            b"MODEL      900\n"
            + atoms
            + b"ENDMDL\nMODEL     7000\n"
            + atoms.replace(b"   1.027", b"   2.027", 1)
            + b"ENDMDL\nEND\n"
        )
        for selection, expected in (("all", (900, 7000)), ((7000, 900), (7000, 900))):
            with self.subTest(selection=selection):
                client = await self.client(fault=False)
                geometries = await client.read(source, source_format="pdb", source_unit="angstrom", selection=selection)
                self.assertEqual(list(expected), [g.source_record_number for g in geometries])
                for geometry in geometries:
                    # silent-defaults: allow-contract -- The source above places model 7000 at x=2.027 and model 900 at x=1.027.
                    expected_x = 2.027 if geometry.source_record_number == 7000 else 1.027
                    self.assertEqual(expected_x, json.loads(geometry.request_bytes)["coordinates"][0][0])

    async def test_pdb_missing_alternate_returns_correction_without_a_prefix(self):
        source = (FIXTURES / "normative/alternate_locations.pdb").read_bytes()
        client = await self.client(fault=False)
        with self.assertRaisesRegex(InputRejected, "alternate"):
            await client.read(source, source_format="pdb", source_unit="angstrom", selection="all")

    async def test_private_diagnostic_round_trips_without_entering_geometry_repr(self):
        source = b"C 0 0 0\n"
        geometry = prepare_table(source, source_unit="angstrom")
        for diagnostic in (None, "", "PRIVATE_READER_WARNING \u96ea\n[RDKit diagnostic truncated]\n"):
            with (
                self.subTest(diagnostic_kind=type(diagnostic).__name__),
                patch("nmrnet_provider.geometry_protocol.prepare_table", return_value=replace(geometry, diagnostic=diagnostic)),
            ):
                client = await self.client(fault=False)
                (actual,) = await client.read(source, source_format="table", source_unit="angstrom", selection=None)
                self.assertEqual(diagnostic, actual.diagnostic)
                self.assertNotIn("PRIVATE_READER_WARNING", repr(actual))

    async def test_json_keeps_exact_bytes_and_original_atom_indices(self):
        source = b' {"atoms":["H","C"],"coordinates":[[1.09,0,0],[0,0,0]],"coordinate_unit":"angstrom"}\n'
        client = await self.client(fault=False)
        (geometry,) = await client.read(source, source_format="json", source_unit="angstrom", selection=None)
        self.assertEqual(source, geometry.request_bytes)
        self.assertEqual(hashlib.sha256(source).hexdigest(), geometry.source_sha256)
        self.assertEqual((0, 1), geometry.source_positions)
        self.assertEqual("atom_index", geometry.source_position_kind)
        self.assertEqual(1, geometry.source_record_number)

    async def test_json_units_and_source_identity_cross_direct_and_zip_reader_processes(self):
        for unit, value, expected in (("nm", 0.100000001, 1.00000001), ("bohr", 2, 1.058354421088)):
            source = json.dumps(
                {"coordinate_unit": unit, "atoms": ["H", "C"], "coordinates": [[value, 0, 0], [0, 0, 0]]}
            ).encode()
            for archived in (False, True):
                for option in (None, unit):
                    with self.subTest(unit=unit, archived=archived, option=option):
                        client = await self.client(fault=False)
                        options = {"source_format": "json", "source_unit": option, "selection": None}
                        if archived:
                            stream = io.BytesIO()
                            with ZipFile(stream, "w") as archive:
                                archive.writestr("structure.json", source)
                            member = await client.read_member(stream.getvalue(), member="structure.json", **options)
                            self.assertEqual(member.source_bytes, source)
                            geometries = member.geometries
                        else:
                            geometries = await client.read(source, **options)
                        (geometry,) = geometries
                        self.assertEqual(json.loads(geometry.request_bytes)["coordinates"], [[expected, 0, 0], [0, 0, 0]])
                        self.assertEqual(geometry.source_sha256, hashlib.sha256(source).hexdigest())
                        self.assertEqual((geometry.source_positions, geometry.source_position_kind), ((0, 1), "atom_index"))
                        self.assertEqual(geometry.source_unit, unit)

    async def test_json_missing_unknown_or_conflicting_units_are_input_refusals(self):
        for declared, option in ((None, "angstrom"), ("unknown", None), ("nm", "angstrom")):
            source = {"atoms": ["C"], "coordinates": [[0, 0, 0]]}
            if declared is not None:
                source["coordinate_unit"] = declared
            with self.subTest(declared=declared, option=option):
                client = await self.client(fault=False)
                with self.assertRaises(InputRejected):
                    await client.read(json.dumps(source).encode(), source_format="json", source_unit=option, selection=None)

    async def test_table_converts_once_and_retains_original_lines(self):
        source = b"\nH 0.109 0 0\nC 0 0 0\n"
        client = await self.client(fault=False)
        (geometry,) = await client.read(source, source_format="table", source_unit="nm", selection=None)
        self.assertEqual((2, 3), geometry.source_positions)
        self.assertEqual("nm", geometry.source_unit)
        self.assertEqual(10.0, geometry.scale_to_angstrom)
        self.assertEqual("NIST SP 811 Appendix B.8", geometry.conversion_reference)
        self.assertAlmostEqual(1.09, json.loads(geometry.request_bytes)["coordinates"][0][0], places=12)

    async def test_selected_xyz_records_keep_order_and_source_correspondence(self):
        source = (FIXTURES / "normative/mixed_records.xyz").read_bytes()
        expected = json.loads((FIXTURES / "expected.json").read_bytes())["geometries"]["chloromethane"]
        client = await self.client(fault=False)
        result = await client.read(source, source_format="xyz", source_unit="angstrom", selection=(3, 1))
        self.assertEqual([3, 1], [geometry.source_record_number for geometry in result])
        for geometry, positions in zip(result, ((15, 16, 17, 18, 19), (3, 4, 5, 6, 7)), strict=True):
            self.assertEqual(positions, geometry.source_positions)
            self.assertEqual(expected["atoms"], json.loads(geometry.request_bytes)["atoms"])
            self.assertEqual(expected["coordinates_angstrom"], json.loads(geometry.request_bytes)["coordinates"])

    async def test_all_xyz_records_preserve_different_molecules(self):
        source = (FIXTURES / "normative/mixed_records.xyz").read_bytes()
        expected = json.loads((FIXTURES / "expected.json").read_bytes())["geometries"]
        client = await self.client(fault=False)
        result = await client.read(source, source_format="xyz", source_unit="angstrom", selection="all")
        self.assertEqual([1, 2, 3], [geometry.source_record_number for geometry in result])
        for geometry, name in zip(result, ("chloromethane", "water", "chloromethane"), strict=True):
            self.assertEqual(expected[name]["atoms"], json.loads(geometry.request_bytes)["atoms"])


class GeometryWorkerAdversarialTests(GeometryProcessTests):
    async def test_expected_rejection_retains_its_private_reason_separately(self):
        for diagnostic in (None, "", "PRIVATE_REJECTION_REASON \u96ea\n[RDKit diagnostic truncated]\n"):
            cause = InputRejected("The selected source needs correction.", diagnostic=diagnostic)
            with (
                self.subTest(diagnostic_kind=type(diagnostic).__name__),
                patch("nmrnet_provider.geometry_worker.read_source", side_effect=cause),
            ):
                client = await self.client(fault=False)
                with self.assertRaises(InputRejected) as failure:
                    await client.read(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
                self.assertEqual(diagnostic, failure.exception.diagnostic)
                self.assertNotIn("PRIVATE_REJECTION_REASON", str(failure.exception))
                self.assertNotIn("PRIVATE_REJECTION_REASON", repr(failure.exception))

    async def test_inconclusive_native_failure_retains_its_private_note(self):
        cause = RuntimeError("RDKit returned no geometry; the cause is inconclusive.")
        cause.add_note("PRIVATE_NATIVE_NOTE")
        with patch("nmrnet_provider.geometry_worker.read_source", side_effect=cause):
            client = await self.client(fault=False)
            with self.assertRaises(WorkerReportedFailure) as failure:
                await client.read(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
        self.assertIn("RuntimeError", failure.exception.diagnostic)
        self.assertIn("PRIVATE_NATIVE_NOTE", failure.exception.diagnostic)
        self.assertNotIn("PRIVATE_NATIVE_NOTE", str(failure.exception))

    async def test_table_atom_limit_precedes_parsing_an_excess_row(self):
        client = await self.client(fault=False)
        source = b"C 0 0 0\n" * 128 + b"C PRIVATE_EXCESS_ROW 0 0\n"
        with self.assertRaisesRegex(InputRejected, "128-atom limit") as failure:
            await client.read(source, source_format="table", source_unit="angstrom", selection=None)
        self.assertNotIn("PRIVATE_EXCESS_ROW", str(failure.exception))

    async def test_oversized_complete_output_is_a_rejection_without_partial_records(self):
        request = source_request(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
        records = read_source(request)
        records[0]["request_base64"] = "x" * MAX_FRAME_BYTES
        with patch("nmrnet_provider.geometry_worker.read_source", return_value=records):
            client = await self.client(fault=False)
            with self.assertRaisesRegex(InputRejected, "complete output exceeds 2 MiB"):
                await client.read(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)

    async def test_malformed_worker_output_is_operational_failure_not_input_feedback(self):
        with patch("nmrnet_provider.geometry_worker.read_source", return_value=[{"invalid": float("nan")}]):
            client = await self.client(fault=False)
            with self.assertRaises(WorkerReportedFailure) as failure:
                await client.read(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
            self.assertIn("ValueError", failure.exception.diagnostic)

    async def test_selected_bad_later_record_rejects_without_partial_result(self):
        client = await self.client(fault=False)
        source = (FIXTURES / "adversarial/invalid_last.xyz").read_bytes()
        with self.assertRaisesRegex(InputRejected, "record 4") as failure:
            await client.read(source, source_format="xyz", source_unit="angstrom", selection="all")
        self.assertNotIn("PRIVATE_COORDINATE_CANARY", str(failure.exception))

    async def test_parser_crash_keeps_private_cause_separate_from_public_text(self):
        client = await self.client(fault=True)
        with self.assertRaises(WorkerReportedFailure) as failure:
            await client.read(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
        self.assertNotIn("PRIVATE_PARSER_CAUSE", str(failure.exception))
        self.assertIn("PRIVATE_PARSER_CAUSE", failure.exception.diagnostic)

    async def test_malformed_json_does_not_fall_back_to_another_reader(self):
        client = await self.client(fault=False)
        with self.assertRaises(InputRejected):
            await client.read(b"C 0 0 0", source_format="json", source_unit="angstrom", selection=None)


class GeometryReplyAdversarialTests(unittest.IsolatedAsyncioTestCase):
    async def test_json_reply_is_bound_to_original_conversion_and_strict_angstrom_execution(self):
        source = b'{"coordinate_unit":"nm","atoms":["C"],"coordinates":[[0.100000001,0,0]]}'
        original = read_source(source_request(source, source_format="json", source_unit=None, selection=None))[0]
        baseline = json.loads(json.dumps(original))
        self.assertEqual(
            1,
            len(
                prepared_reply(
                    {"kind": "geometries", "allocation": ALLOCATION, "records": [baseline]},
                    source,
                    source_format="json",
                    source_unit=None,
                    selection=None,
                )
            ),
        )
        for changed in ({"coordinates": [[10.0000001, 0, 0]]}, {"atoms": ["H"]}, {"coordinate_unit": "nm"}):
            raw = json.loads(base64.b64decode(original["request_base64"])) | changed
            record = baseline | {"request_base64": base64.b64encode(json.dumps(raw, separators=(",", ":")).encode()).decode()}
            with self.subTest(changed=changed):
                client, writer = self.client({"kind": "geometries", "allocation": ALLOCATION, "records": [record]})
                with self.assertRaises(WorkerProtocolError):
                    await client.read(source, source_format="json", source_unit=None, selection=None)
                writer.close.assert_called()
                await client.wait_closed()

    async def test_mol2_reply_rejects_false_atom_ids_and_changed_selected_order(self):
        source = (FIXTURES / "normative/mixed_records.mol2").read_bytes()
        options = {"source_format": "mol2", "source_unit": "angstrom", "selection": (2, 1)}
        records = json.loads(json.dumps(read_source(source_request(source, **options))))
        for change in (
            {"source_positions": [1, 1, 3]},
            {"source_positions": [0, 2, 3]},
            {"source_positions": [2**53, 2, 3]},
            {"source_positions": [True, 2, 3]},
            {"source_position_kind": "atom_serial"},
            {"source_record_number": 1},
        ):
            with self.subTest(change=change):
                client, writer = self.client(
                    {"kind": "geometries", "allocation": ALLOCATION, "records": [records[0] | change, records[1]]}
                )
                with self.assertRaises(WorkerProtocolError):
                    await client.read(source, **options)
                writer.close.assert_called()
                await client.wait_closed()

    async def test_pdb_response_requires_unique_source_models_and_atom_serials(self):
        source = (FIXTURES / "normative/atom_order.pdb").read_bytes()
        records = json.loads(
            json.dumps(read_source(source_request(source, source_format="pdb", source_unit="angstrom", selection="all")))
        )
        changes = (
            {"source_record_number": True},
            {"source_record_number": 0},
            {"source_record_number": 10000},
            {"source_record_number": []},
            {"source_positions": [40, 7, 22, 5, 40]},
            {"source_positions": [40, 7, 22, 5, 100000]},
            {"source_positions": [True, 7, 22, 5, 91]},
            {"source_position_kind": "line_number"},
        )
        for change in changes:
            with self.subTest(fields=change):
                client, _ = self.client({"kind": "geometries", "allocation": ALLOCATION, "records": [records[0] | change]})
                with self.assertRaises(WorkerProtocolError):
                    await client.read(source, source_format="pdb", source_unit="angstrom", selection="all")
        client, _ = self.client({"kind": "geometries", "allocation": ALLOCATION, "records": records * 2})
        with self.assertRaises(WorkerProtocolError):
            await client.read(source, source_format="pdb", source_unit="angstrom", selection="all")

    def test_pdb_options_are_explicit_bounded_and_inapplicable_to_other_formats(self):
        for selection in (None, (), (1, 1), (True,), (0,), (10000,), tuple(range(1, 130))):
            with self.subTest(selection=selection), self.assertRaises(InputRejected):
                source_request(b"source", source_format="pdb", source_unit="angstrom", selection=selection)
        for alternate in ("", "AB", " ", [], True, "\x7f"):
            with self.subTest(alternate=alternate), self.assertRaises(InputRejected):
                source_request(
                    b"source", source_format="pdb", source_unit="angstrom", selection="all", alternate_location=alternate
                )
        with self.assertRaises(InputRejected):
            source_request(b"source", source_format="xyz", source_unit="angstrom", selection="all", alternate_location="B")
        request = source_request(b"source", source_format="pdb", source_unit="angstrom", selection="all")
        del request["alternate_location"]
        with self.assertRaises(WorkerProtocolError):
            read_source(request)
        request = source_request(b"source", source_format="xyz", source_unit="angstrom", selection="all")
        with self.assertRaises(WorkerProtocolError):
            read_source(request | {"alternate_location": None})

    def client(self, reply):
        reader = asyncio.StreamReader()
        reader.feed_data(frame(reply))
        reader.feed_eof()
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        return GeometryClient(reader, writer, allocation=ALLOCATION, operation_seconds=0.02), writer

    async def test_nontext_private_diagnostic_is_a_protocol_failure(self):
        source = b'{"atoms":["C"],"coordinates":[[0,0,0]],"coordinate_unit":"angstrom"}'
        record = {
            "request_base64": base64.b64encode(source).decode(),
            "source_positions": [0],
            "source_position_kind": "atom_index",
            "source_record_number": 1,
            "diagnostic": ["PRIVATE_MALFORMED_DIAGNOSTIC"],
        }
        replies = (
            {"kind": "geometries", "allocation": ALLOCATION, "records": [record]},
            {"kind": "rejected", "allocation": ALLOCATION, "message": "Correct the source.", "diagnostic": {}},
        )
        for reply in replies:
            with self.subTest(kind=reply["kind"]):
                client, writer = self.client(reply)
                with self.assertRaises(WorkerProtocolError) as failure:
                    await client.read(source, source_format="json", source_unit="angstrom", selection=None)
                self.assertNotIn("PRIVATE_MALFORMED_DIAGNOSTIC", str(failure.exception))
                writer.close.assert_called()
                await client.wait_closed()

    async def test_wrong_allocation_cannot_deliver_private_rejection_evidence(self):
        client, writer = self.client(
            {
                "kind": "rejected",
                "allocation": "another-worker",
                "message": "Correct the source.",
                "diagnostic": "PRIVATE_OTHER_WORKER",
            }
        )
        with self.assertRaises(WorkerProtocolError) as failure:
            await client.read(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
        self.assertNotIn("PRIVATE_OTHER_WORKER", str(failure.exception))
        writer.close.assert_called()
        await client.wait_closed()

    async def test_changed_direct_json_or_false_source_mapping_is_not_accepted(self):
        source = b'{"atoms":["C"],"coordinates":[[0,0,0]],"coordinate_unit":"angstrom"}'
        record = {
            "request_base64": base64.b64encode(source).decode(),
            "source_positions": [0],
            "source_position_kind": "atom_index",
            "source_record_number": 1,
            "diagnostic": None,
        }
        for changed in (
            {"request_base64": base64.b64encode(source + b" ").decode()},
            {"source_positions": [1]},
            {"source_record_number": True},
            {"source_position_kind": "unknown"},
        ):
            with self.subTest(changed=changed):
                client, writer = self.client({"kind": "geometries", "allocation": ALLOCATION, "records": [record | changed]})
                with self.assertRaises(WorkerProtocolError):
                    await client.read(source, source_format="json", source_unit="angstrom", selection=None)
                writer.close.assert_called()
                await client.wait_closed()

    async def test_oversized_source_and_second_read_do_not_dispatch(self):
        client, writer = self.client({"kind": "unused", "allocation": ALLOCATION})
        with self.assertRaisesRegex(InputRejected, "1 MiB"):
            await client.read(b"x" * (1024 * 1024 + 1), source_format="xyz", source_unit="angstrom", selection="all")
        with self.assertRaisesRegex(ValueError, "one source"):
            await client.read(b"1\n\nC 0 0 0\n", source_format="xyz", source_unit="angstrom", selection="all")
        writer.write.assert_not_called()
        await client.wait_closed()

    async def test_timeout_closes_channel_without_claiming_worker_retirement(self):
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        client = GeometryClient(reader, writer, allocation=ALLOCATION, operation_seconds=0.01)
        with self.assertRaises(TimeoutError):
            await client.read(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
        writer.close.assert_called()
        await client.wait_closed()


class GeometryFailureFramingTests(unittest.TestCase):
    def test_success_transport_failure_retains_reader_reason_without_retry(self):
        request = source_request(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
        records = read_source(request)
        records[0]["diagnostic"] = "PRIVATE_READER_REASON"
        connection = RecordingConnection(frame(request | {"allocation": ALLOCATION}))
        cause = BrokenPipeError("Worker reply channel closed.")
        with (
            patch("nmrnet_provider.geometry_worker.read_source", return_value=records),
            patch.object(connection, "sendall", side_effect=cause) as sender,
            self.assertRaises(BrokenPipeError) as failure,
        ):
            serve_geometry_connection(connection, allocation=ALLOCATION, io_seconds=1)
        self.assertTrue(failure.exception is cause, msg="Transport failure was replaced.")
        self.assertTrue(any("PRIVATE_READER_REASON" in note for note in getattr(cause, "__notes__", ())))
        self.assertNotIn("PRIVATE", str(cause))
        sender.assert_called_once()

    def test_diagnostics_count_toward_the_complete_batch_frame_limit(self):
        source = b"1\nfirst\nC 0 0 0\n1\nsecond\nH 1 0 0\n"
        request = source_request(source, source_format="xyz", source_unit="angstrom", selection="all")
        records = read_source(request)
        records[0]["diagnostic"] = ""
        reply = {"kind": "geometries", "allocation": ALLOCATION, "records": records}
        available = MAX_FRAME_BYTES - (len(frame(reply)) - 4)
        records[0]["diagnostic"] = "x" * available
        for excess in (0, 1):
            with self.subTest(excess=excess):
                connection = RecordingConnection(frame(request | {"allocation": ALLOCATION}))
                with patch("nmrnet_provider.geometry_worker.read_source", return_value=records):
                    serve_geometry_connection(connection, allocation=ALLOCATION, io_seconds=1)
                self.assertEqual(1, len(connection.sent))
                actual = document(connection.sent[0][4:])
                if excess == 0:
                    self.assertEqual(MAX_FRAME_BYTES + 4, len(connection.sent[0]))
                    self.assertEqual("geometries", actual["kind"])
                    self.assertEqual(2, len(actual["records"]))
                    records[0]["diagnostic"] += "x"
                else:
                    self.assertEqual("rejected", actual["kind"])
                    self.assertNotIn("records", actual)
                    self.assertIn("complete output", actual["message"])
                    self.assertIn("Record 1:", actual["diagnostic"])
                    self.assertIn("[Batch reader diagnostics truncated]", actual["diagnostic"])
                    self.assertLess(len(actual["diagnostic"]), 8300)

    def test_output_size_rejection_without_reader_sections_keeps_null_diagnostic(self):
        request = source_request(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
        records = [
            {"source_record_number": 3, "diagnostic": None, "request_base64": "x" * MAX_FRAME_BYTES},
            {"source_record_number": 1, "diagnostic": ""},
        ]
        connection = RecordingConnection(frame(request | {"allocation": ALLOCATION}))
        with patch("nmrnet_provider.geometry_worker.read_source", return_value=records):
            serve_geometry_connection(connection, allocation=ALLOCATION, io_seconds=1)
        self.assertEqual(1, len(connection.sent))
        reply = document(connection.sent[0][4:])
        self.assertEqual("rejected", reply["kind"])
        self.assertIsNone(reply["diagnostic"])
        self.assertNotIn("records", reply)
        self.assertIn("complete output", reply["message"])

    def test_output_size_rejection_keeps_ordered_private_reader_reasons(self):
        request = source_request(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
        records = [
            {"source_record_number": 3, "diagnostic": "PRIVATE_FIRST", "request_base64": "x" * MAX_FRAME_BYTES},
            {"source_record_number": 1, "diagnostic": "PRIVATE_SECOND"},
        ]
        connection = RecordingConnection(frame(request | {"allocation": ALLOCATION}))
        with patch("nmrnet_provider.geometry_worker.read_source", return_value=records):
            serve_geometry_connection(connection, allocation=ALLOCATION, io_seconds=1)
        reply = document(connection.sent[0][4:])
        self.assertEqual("rejected", reply["kind"])
        self.assertEqual("Record 3:\nPRIVATE_FIRST\nRecord 1:\nPRIVATE_SECOND", reply["diagnostic"])
        self.assertNotIn("PRIVATE", reply["message"])

    def test_unsendable_rejection_keeps_its_safe_reason_and_private_diagnostic(self):
        request = source_request(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
        connection = RecordingConnection(frame(request | {"allocation": ALLOCATION}))
        cause = InputRejected("Correct the selected source.", diagnostic="PRIVATE_REJECTION " + "x" * MAX_FRAME_BYTES)
        with (
            patch("nmrnet_provider.geometry_worker.read_source", side_effect=cause),
            self.assertRaises(WorkerProtocolError) as failure,
        ):
            serve_geometry_connection(connection, allocation=ALLOCATION, io_seconds=1)
        self.assertTrue(failure.exception.__context__ is cause, msg="Original rejection context was lost.")
        self.assertIn("PRIVATE_REJECTION", cause.__notes__[0][:100])
        self.assertNotIn("PRIVATE_REJECTION", str(cause))
        self.assertEqual([], connection.sent)

    def test_oversized_failure_retains_original_exception_context(self):
        request = source_request(b"C 0 0 0", source_format="table", source_unit="angstrom", selection=None)
        connection = RecordingConnection(frame(request | {"allocation": ALLOCATION}))
        cause = RuntimeError("PRIVATE_NATIVE_FAILURE")
        cause.add_note("x" * (2 * 1024 * 1024))
        with (
            patch("nmrnet_provider.geometry_worker.read_source", side_effect=cause),
            self.assertRaises(WorkerProtocolError) as failure,
        ):
            serve_geometry_connection(connection, allocation=ALLOCATION, io_seconds=1)
        self.assertTrue(failure.exception.__context__ is cause, msg="Original failure context was lost.")
        self.assertEqual([], connection.sent)


if __name__ == "__main__":
    unittest.main()
