"""Exercise real MOL/SDF reading over the private socket in the admitted image.

The controller process never imports RDKit. These process tests do not replace
the separate host-owned exact-container retirement qualification.
"""

from provider_core.container_guard import require_container

require_container()

import hashlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZipFile

from tests.integration.rdkit_runtime.source_runner import native_call

from nmrnet_provider.geometry_client import GeometryClient
from nmrnet_provider.source_call import NativePolicy
from provider_core.attempt_record import RecoveryScope, StartPending, acknowledge_start
from provider_core.conversation_errors import ToolRejected
from provider_core.diagnostic_reporting import AttemptDiagnostic, ReportingSettings
from provider_core.process_wire import decoded_error_evidence
from provider_core.validation.upstream.nmr.v1.attempt_response import read_start
from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts


class NativeGeometryWorkerTests(unittest.IsolatedAsyncioTestCase):
    # silent-defaults: allow-contract -- Ordinary fixtures use angstroms; the nanometre case exercises conversion.
    async def read(self, source, *, source_format, source_unit="angstrom", selection=None, member=None):
        permission = Mock()
        client = GeometryClient(
            policy=NativePolicy(5, 5, 5), require_execution=permission,
            max_members=4096, max_listing_bytes=16384,
        )

        async with native_call(
            client,
            role="reader",
            bootstrap="from provider_core.process_worker import main; main()"
        ):
            if member is None:
                prepared = await client.read(
                    source,
                    source_format=source_format,
                    source_unit=source_unit,
                    selection=selection
                )
            else:
                selected = await client.read_member(
                    source,
                    member=member,
                    source_format=source_format,
                    source_unit=source_unit,
                    selection=selection
                )

                prepared = selected.geometries

            permission.assert_called()

            return prepared

    def setUp(self):
        self.fixtures = Path(__file__).parent / "fixtures"
        self.expected = json.loads((self.fixtures / "expected.json").read_bytes())

    def check_geometry(self, geometry, source, name):
        expected = self.expected["geometries"][name]
        request = json.loads(geometry.request_bytes)

        self.assertEqual(expected["atoms"], request["atoms"])
        self.assertEqual(expected["coordinates_angstrom"], request["coordinates"])
        self.assertEqual(tuple(range(1, len(expected["atoms"]) + 1)), geometry.source_positions)
        self.assertEqual("atom_id", geometry.source_position_kind)
        self.assertEqual(hashlib.sha256(source).hexdigest(), geometry.source_sha256)

    async def assert_input_rejection(self, read_request, private_source):
        with self.assertRaises(ToolRejected) as failure:
            await read_request

        diagnostic = failure.exception.retained_diagnostic()

        self.assertEqual("DiagnosticError", diagnostic.error_type)
        self.assertIsNotNone(diagnostic.cause)
        self.assertEqual("InputRejected", diagnostic.cause.error_type)
        self.assertNotIn(private_source.decode("utf-8"), str(failure.exception))

        job_ref = "job:geometry"

        acknowledged = acknowledge_start(
            StartPending(
                RecoveryScope("https://api.example", "provider:example", "geometry-worker", "test"),
                "nmr_predict",
                FeedInputFacts(
                    job_ref,
                    "nmr.job.specification.text.v1",
                    "sha256:" + hashlib.sha256(private_source).hexdigest(),
                    len(private_source),
                ),
                json
                .dumps(
                    {
                        "schema_id": "nmr.provider.execution_attempt_start_request.v1",
                        "provider_attempt_key": "geometry:test",
                        "job_ref": job_ref,
                    }
                )
                .encode(),
            ),
            read_start(
                json
                .dumps(
                    {
                        "schema_id": "nmr.provider.execution_attempt_start_response.v1",
                        "execution_attempt_ref": "execution_attempt:sha256:" + "a" * 64,
                        "job_ref": job_ref,
                        "analysis_kind_ref": "nmr_predict",
                        "provider_ref": "provider:example",
                        "state": "in_progress",
                        "started_at": "2026-12-04T00:00:00Z",
                        "replayed": False,
                    }
                )
                .encode(),
                job_ref=job_ref,
                analysis_kind_ref="nmr_predict",
                provider_ref="provider:example",
            ),
        )

        reporting = ReportingSettings.from_config(
            {
                "logging": {"level": "WARNING"},
                "diagnostics": {
                    "operator": ["public", "input", "operator"],
                    "job": ["public", "input"],
                },
            }
        )

        job_text = AttemptDiagnostic(acknowledged, diagnostic, reporting=reporting).job_text(
            acknowledged,
            outcome_summary="InputRejected",
        )

        self.assertNotIn(private_source.decode("utf-8"), job_text)

        return job_text

    async def test_mol_keeps_supplied_atom_order_and_coordinates(self):
        source = (self.fixtures / "normative/atom_order_v2000.mol").read_bytes()
        (geometry,) = await self.read(source, source_format="mol")

        self.check_geometry(geometry, source, "chloromethane")
        self.assertEqual(1, geometry.source_record_number)

    async def test_zip_preserves_both_carbon_only_sdf_geometries(self):
        source = (self.fixtures / "normative/butane_conformers.sdf").read_bytes()

        self.assertEqual(
            "c8007f5a1a80ad080bb972caf005bbb4fedcd5a9bd15b892e1b640d2f01e4374",
            hashlib.sha256(source).hexdigest()
        )

        stream = io.BytesIO()

        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("butane_conformers.sdf", source)

        zipped = stream.getvalue()
        geometries = await self.read(zipped, member="butane_conformers.sdf", source_format="sdf", selection="all")

        self.assertEqual([1, 2], [geometry.source_record_number for geometry in geometries])

        # Retained raw-SDF production requests, note003 R46 / revision7cc0617:
        # provider-service-nmrnet-native-service-UXc3mVpW/formats/sdf-carbon-only/
        # qualification.json. Matching these bytes reuses its native C-prediction
        # evidence without rerunning shift inference just to test ZIP packaging.
        self.assertEqual(
            [
                "d56479cd4fb876dc9c783acffd52dbbe2a01d419aa34b378e1d565fd8ff6ec06",
                "a752e8d06b653fcfd14b1e247a10d95a2d939de7365f9c90a67ad7e2d1425ccf",
            ],
            [
                hashlib.sha256(geometry.request_bytes).hexdigest()
                for geometry in geometries
            ],
        )

        for (geometry, name) in zip(geometries, ("butane_supplied_a", "butane_supplied_b"), strict=True):
            self.check_geometry(geometry, source, name)
            self.assertEqual(["C"] * 4, json.loads(geometry.request_bytes)["atoms"])
            self.assertNotEqual(hashlib.sha256(zipped).hexdigest(), geometry.source_sha256)

    async def test_mol_unit_conversion_crosses_the_wire_once(self):
        source = (self.fixtures / "normative/atom_order_v2000.mol").read_bytes()
        (geometry,) = await self.read(source, source_format="mol", source_unit="nm")

        self.assertEqual("nm", geometry.source_unit)
        self.assertEqual(10.0, geometry.scale_to_angstrom)
        self.assertEqual([0.0, 0.0, 17.8], json.loads(geometry.request_bytes)["coordinates"][1])

    async def test_sdf_all_and_selected_records_keep_original_identity_and_requested_order(self):
        source = (self.fixtures / "normative/mixed_records.sdf").read_bytes()

        for (selection, numbers, names) in (
            ("all", (1, 2, 3), ("chloromethane", "water", "chloromethane")),
            ((3, 1), (3, 1), ("chloromethane", "chloromethane")),
        ):
            with self.subTest(selection=selection):
                geometries = await self.read(source, source_format="sdf", selection=selection)

                self.assertEqual(list(numbers), [geometry.source_record_number for geometry in geometries])

                for (geometry, name) in zip(geometries, names, strict=True):
                    self.check_geometry(geometry, source, name)

    async def test_failed_selected_sdf_suffix_rejects_without_returning_a_prefix(self):
        source = (self.fixtures / "adversarial/invalid_last.sdf").read_bytes()
        job_text = await self.assert_input_rejection(self.read(source, source_format="sdf", selection="all"), source)

        self.assertIn("SDF record 4", job_text)

    async def test_unselected_invalid_sdf_record_does_not_block_selected_records(self):
        source = (self.fixtures / "adversarial/invalid_last.sdf").read_bytes()
        geometries = await self.read(source, source_format="sdf", selection=(3, 1))

        self.assertEqual([3, 1], [geometry.source_record_number for geometry in geometries])

        for geometry in geometries:
            self.check_geometry(geometry, source, "chloromethane")

    async def test_v3000_remains_a_source_rejection_through_the_wire(self):
        source = (self.fixtures / "normative/atom_order_v3000.mol").read_bytes()
        job_text = await self.assert_input_rejection(self.read(source, source_format="mol"), source)

        self.assertIn("V3000", job_text)

    async def test_real_native_parse_failure_reaches_the_protected_receiver(self):
        mol = (self.fixtures / "normative/atom_order_v2000.mol").read_bytes()
        malformed = mol.replace(b"    1.0270", b"PRIVATEBAD", 1)

        for (source_format, source, selection) in (
            ("mol", malformed, None),
            ("sdf", mol + b"$$$$\n" + malformed + b"$$$$\n", "all"),
        ):
            with self.subTest(source_format=source_format), self.assertRaises(RuntimeError) as failure:
                await self.read(source, source_format=source_format, selection=selection)

            evidence = decoded_error_evidence(failure.exception)

            self.assertEqual("builtins.RuntimeError", evidence.original_type)
            diagnostic = "\n".join(evidence.notes)

            self.assertIn("RDKit messages captured before the failure", diagnostic)
            self.assertIn("coordinates on line 5", diagnostic)
            self.assertNotIn("PRIVATEBAD", str(failure.exception))
            self.assertNotIn("PRIVATEBAD", repr(failure.exception))

            if source_format == "sdf":
                self.assertIn("SDF record 2", diagnostic)
