"""Normal startup reads explicit files into the actual existing runtime policies."""

import hashlib
import json
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.fakes.tls_peer import TlsPeer
from tests.integration.nmrnet.config_ports import ConfigFiles

from nmrnet_provider import config as config_module
from nmrnet_provider.config import load_provider_config
from nmrnet_provider.result import MAX_RESULT_BYTES, RESULT_SCHEMA_ID
from nmrnet_provider.source_call import NativePolicy, execution_settings
from provider_core.job_service import JobServicePolicy
from provider_core.adapters.nmr.v1.attempt_request import complete_body
from provider_core.adapters.nmr.v1.hello import hello_body
from provider_core.chat import ChatEndpoint
from provider_core.configuration import ConfigurationSnapshot
from provider_core.ownership import LiveAttemptLimits
from provider_core.service_admission import ServiceAdmissionSettings
from provider_core.transport import HttpTransport
from provider_core.uploads import UploadLimits


class ProviderConfigurationTests(unittest.IsolatedAsyncioTestCase):
    def test_public_config_example_admits_sdk_policy_and_execution_values(self):
        example_path = Path("/workspace/config/provider.toml.example")
        configuration_snapshot = ConfigurationSnapshot.from_toml(example_path.read_bytes())
        document = config_module._configuration_document(configuration_snapshot)
        preparation = config_module._preparation(document["preparation"])
        service = config_module._service(document["service"], document["execution"], preparation.work_limits)
        execution = execution_settings(service.native, service.native.prediction_seconds)

        self.assertEqual(
            (90, 1, 50),
            (
                service.policy.start_window_seconds,
                service.policy.start_maximum_replays,
                service.policy.discovery_page_size,
            ),
        )

        self.assertEqual(2.0, execution.host["control_exchange_seconds"])

        self.assertEqual(4096, preparation.max_upload_members)
        self.assertEqual(16384, preparation.max_upload_listing_bytes)

    def test_each_deployment_can_deliver_the_largest_admitted_result(self):
        root = Path("/workspace")
        body = complete_body("execution_attempt:sha256:" + "a" * 64, RESULT_SCHEMA_ID, b"x" * MAX_RESULT_BYTES)
        for config in (root / "config/provider.toml.example", *root.glob("deployments/*/config/provider.toml")):
            with self.subTest(config=config):
                snapshot = ConfigurationSnapshot.from_toml(config.read_bytes())
                admission = ServiceAdmissionSettings.from_config(snapshot.document["service"])
                self.assertLessEqual(len(body), admission.maximum_terminal_bytes)

    def test_advertised_limits_and_worker_deadlines_follow_the_same_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            files.write(
                files.raw.replace(b"max_geometries = 16", b"max_geometries = 4")
                .replace(b"max_atoms = 128", b"max_atoms = 64")
                .replace(b"seconds_per_conformer = 1", b"seconds_per_conformer = 3")
                .replace(b"worker_overhead_seconds = 5", b"worker_overhead_seconds = 2")
            )
            configured = load_provider_config(files.path)
            limits = configured.preparation.work_limits
            description = configured.service.offering.description
            self.assertIn("1–4 conformers", description)
            self.assertIn("64 atoms", description)
            (settings, deadline) = limits.generation_budget(4)
            self.assertEqual((64, 12, 14), (settings.max_atoms, settings.timeout_seconds, deadline))
            with self.assertRaisesRegex(ValueError, "5 geometries.*4 per Job"):
                limits.generation_budget(5)

    def test_archive_budgets_come_from_the_captured_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)

            configured_toml = (
                files.raw
                .replace(b'max_upload_members = 4096', b'max_upload_members = 7')
                .replace(
                    b'max_upload_listing_bytes = 16384',
                    b'max_upload_listing_bytes = 2048',
                )
            )

            files.write(configured_toml)
            configured = load_provider_config(files.path)

            self.assertEqual(7, configured.preparation.max_upload_members)
            self.assertEqual(2048, configured.preparation.max_upload_listing_bytes)

            for invalid in (b'true', b'0', b'"PRIVATE_LIMIT"'):
                files.write(configured_toml.replace(b'max_upload_members = 7', b'max_upload_members = ' + invalid))

                with self.assertRaises(config_module.ConfigurationRejected) as refused:
                    load_provider_config(files.path)

                self.assertNotIn('PRIVATE_LIMIT', str(refused.exception))

    def test_shared_reader_preserves_order_single_reads_and_digest_framing(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            hidden = files.endpoint_directory / ".00-hidden.toml"

            hidden.write_bytes(files.endpoint.read_bytes().replace(b"fixture-model", b"hidden-model"))
            hidden.chmod(0o600)
            original_reader = config_module.read_startup_file

            with patch.object(config_module, "read_startup_file", wraps=original_reader) as reader:
                configured = load_provider_config(files.path)

            self.assertEqual(
                [
                    endpoint.spec.configuration_id
                    for endpoint in configured.interpreter.endpoints
                ],
                [".00-hidden", "00-primary"],
            )

            expected = hashlib.sha256(files.raw)

            for path in (hidden, files.endpoint):
                raw = path.read_bytes()
                name = path.name.encode("utf-8")

                expected.update(len(name).to_bytes(4, "big") + name + len(raw).to_bytes(8, "big") + raw)
                self.assertEqual(sum((Path(call.args[0]) == path) for call in reader.call_args_list), 1)

            self.assertEqual(configured.source_sha256, expected.hexdigest())
            self.assertFalse(files.state.exists())

    def test_shared_reader_bounds_each_definition_not_the_combined_size(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            definition = files.endpoint.read_bytes() + b"#" + b"x" * 40000 + b"\n"

            files.endpoint.write_bytes(definition)
            second = files.endpoint_directory / "10-second.toml"

            second.write_bytes(definition)
            second.chmod(0o600)
            self.assertEqual(len(load_provider_config(files.path).interpreter.endpoints), 2)

    def test_fixture_socket_group_is_explicit_under_rootless_peer_identity(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("tests.integration.nmrnet.config_ports.os.getegid", return_value=0),
        ):
            files = ConfigFiles(directory, socket_group_id=1000)

            self.assertEqual(1000, load_provider_config(files.path).delivery.endpoint.socket_group_id)

    def test_endpoint_files_set_order_and_source_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            before = load_provider_config(files.path)
            second = files.endpoint_directory / "10-second.toml"

            second.write_text(files.endpoint.read_text().replace('model = "fixture-model"', 'model = "second-model"'))
            second.chmod(0o600)
            after = load_provider_config(files.path)

            self.assertEqual(
                [
                    endpoint.spec.model
                    for endpoint in after.interpreter.endpoints
                ],
                ["fixture-model", "second-model"]
            )

            self.assertNotEqual(before.source_sha256, after.source_sha256)

    def test_live_configuration_reserves_capacity_before_runtime_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            config = load_provider_config(files.path)
            lifecycle = config.lifecycle

            self.assertEqual(lifecycle.lifetime_root, files.state)
            self.assertEqual(1, config.admission.limits.maximum_attempts)
            self.assertEqual(262144, config.admission.limits.maximum_control_bytes)
            self.assertEqual(4194304, config.admission.limits.maximum_pending_terminal_bytes)
            self.assertFalse(files.state.exists())

    def test_service_presentation_and_policies_are_admitted_by_the_existing_owners(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            config = load_provider_config(files.path)
            configured = config.service

            self.assertIs(type(configured.policy), JobServicePolicy)
            self.assertIs(type(configured.native), NativePolicy)

            self.assertEqual(
                (
                    configured.policy.feed_seconds,
                    configured.policy.hello_seconds,
                    configured.policy.observation_seconds,
                    configured.recovery_seconds,
                    configured.retry_max_seconds,
                    configured.policy.settle_seconds,
                ),
                (0.2, 2, 0.2, 30, 30, 5),
            )

            self.assertEqual(configured.policy.drain_retry_seconds, configured.retry_max_seconds)

            self.assertEqual(
                (
                    configured.policy.start_window_seconds,
                    configured.policy.start_maximum_replays,
                    configured.policy.discovery_page_size,
                    configured.native.control_exchange_seconds,
                ),
                (90, 1, 50, 2.0),
            )

            self.assertEqual(
                configured.native,
                NativePolicy(allocation_seconds=30, prediction_seconds=90, source_seconds=10)
            )

            body = json.loads(
                hello_body(
                    display_name=configured.display_name,
                    description=configured.description,
                    analysis_offerings=(configured.offering,),
                )
            )

            self.assertEqual("NMRNet local fixture", body["display_name"])

            self.assertEqual(
                body["analysis_offerings"],
                [
                    {
                        "analysis_kind_ref": "peaks_from_mol",
                        "description": (Path(config_module.__file__).with_name("about") / "hello.md").read_text(
                            encoding="utf-8"
                        ).format(max_geometries=16, max_atoms=128),
                    }
                ],
            )

            self.assertFalse(files.state.exists())

    async def test_files_admit_original_identity_policies_and_explicit_tls_without_work(self):
        async with TlsPeer("success") as peer:
            with tempfile.TemporaryDirectory() as directory:
                files = ConfigFiles(
                    directory,
                    api_origin=peer.origin,
                    model_origin=peer.origin,
                    store_origin=peer.origin,
                    ca_file=Path(peer.scratch.name) / "cert.pem",
                )

                config = load_provider_config(files.path)

                self.assertEqual(config.api.identity.origin, peer.origin)
                self.assertEqual("dev-local", config.api.expected_topology)
                self.assertEqual("credential:example", config.api.identity.credential_ref)
                self.assertEqual("provider:example", config.lifecycle.scope.provider_ref)
                self.assertEqual("generation:stable-fixture", config.lifecycle.scope.generation_id)
                self.assertIs(type(config.admission.limits), LiveAttemptLimits)
                self.assertEqual(config.admission.limits, LiveAttemptLimits(1, 262144, 4194304))
                self.assertIsInstance(config.uploads.limits, UploadLimits)
                self.assertEqual(17, config.preparation.work_limits.seed)
                digest = hashlib.sha256(files.raw)
                (name, endpoint_raw) = (files.endpoint.name.encode(), files.endpoint.read_bytes())

                digest.update(len(name).to_bytes(4, "big") + name + len(endpoint_raw).to_bytes(8, "big") + endpoint_raw)
                self.assertEqual(config.source_sha256, digest.hexdigest())
                self.assertFalse(files.state.exists())
                self.assertEqual([], peer.requests)
                endpoint = config.interpreter.endpoints[0]

                self.assertEqual("PRIVATE_MODEL_KEY", endpoint.spec.api_key)
                self.assertEqual(1, config.api.http.trust.cert_store_stats()["x509"])

                for trust in (config.api.http.trust, config.uploads.http.trust, endpoint.trust):
                    self.assertEqual(trust.verify_mode, ssl.CERT_REQUIRED)
                    self.assertTrue(trust.check_hostname)

                self.assertNotIn("PRIVATE_MODEL_KEY", repr(config))
                self.assertNotIn(directory, repr(config))

    async def test_publication_material_retains_the_same_startup_bytes(self):
        async with TlsPeer("success") as peer:
            with tempfile.TemporaryDirectory() as directory:
                peer_ca = Path(peer.scratch.name) / "cert.pem"
                ca = Path(directory) / "api-ca.pem"

                ca.write_bytes(peer_ca.read_bytes())

                files = ConfigFiles(
                    directory,
                    api_origin=peer.origin,
                    ca_file=ca,
                    model_ca_file=peer_ca,
                    store_ca_file=peer_ca
                )

                credential_bytes = files.credential.read_bytes()
                ca_bytes = ca.read_bytes()
                read_file = config_module.read_startup_file
                reads = []

                def observe_reads(path, **options):
                    content = read_file(path, **options)

                    if Path(path) in (files.credential, ca):
                        reads.append(Path(path))
                        Path(path).write_bytes(b"replacement after admission")

                    return content

                with patch("nmrnet_provider.config.read_startup_file", side_effect=observe_reads):
                    config = load_provider_config(files.path)

                self.assertEqual(reads, [files.credential, ca])
                self.assertEqual(config.publication.credential_bytes, credential_bytes)
                self.assertEqual(config.publication.ca_bytes, ca_bytes)
                self.assertEqual(config.publication.origin, config.api.identity.origin)
                self.assertEqual(config.publication.provider_ref, config.lifecycle.scope.provider_ref)
                self.assertEqual("credential:example", config.api.identity.credential_ref)
                self.assertEqual(1, config.api.http.trust.cert_store_stats()["x509"])
                self.assertNotIn(credential_bytes.decode(), repr(config))
                self.assertNotIn(credential_bytes.decode(), repr(config.publication))

    async def test_loaded_private_ca_is_the_exact_trust_used_by_the_actual_carrier(self):
        async with TlsPeer(
            "success",
            response_body=b'{"choices":[{"message":{"role":"assistant","content":"fixture"},"finish_reason":"stop"}]}',
        ) as peer:
            with tempfile.TemporaryDirectory() as directory:
                model_ca = Path(directory) / "model-ca.pem"

                model_ca.write_bytes((Path(peer.scratch.name) / "cert.pem").read_bytes())
                files = ConfigFiles(directory, model_origin=peer.origin)
                sibling_ca = files.endpoint_directory / model_ca.name

                sibling_ca.write_bytes(model_ca.read_bytes())
                model_ca = sibling_ca
                explicit_ca = "ca_file = " + json.dumps(model_ca.name) + "\n"

                files.endpoint.write_text(files.endpoint.read_text() + explicit_ca)
                read_file = config_module.read_startup_file

                def replace_path_after_read(path, **options):
                    content = read_file(path, **options)

                    if Path(path) == model_ca:
                        Path(path).write_bytes(b"PRIVATE replacement is not a certificate")

                    return content

                with patch("nmrnet_provider.config.read_startup_file", side_effect=replace_path_after_read):
                    config = load_provider_config(files.path)

                settings = config.interpreter.endpoints[0]
                transport = HttpTransport(trust=settings.trust, exchange_seconds=2, retirement_seconds=1)

                endpoint = ChatEndpoint(
                    settings.spec,
                    transport=transport,
                    request_bytes=settings.request_bytes,
                    response_bytes=settings.response_bytes,
                )

                self.addAsyncCleanup(endpoint.retire)
                reply = await endpoint.complete([{"role": "user", "content": "fixture"}], [])

                self.assertEqual("fixture", reply["content"])
                self.assertEqual(1, len(peer.requests))
