"""Normal startup reads explicit files into the actual existing runtime policies."""

import hashlib
import json
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.fakes.tls_peer import TlsPeer
from tests.integration.nmrnet.config_ports import ConfigFiles, execution_source_files

from nmrnet_provider import config as config_module
from nmrnet_provider.config import load_provider_config
from nmrnet_provider.launch_capture import capture_execution
from nmrnet_provider.native_factory import NativePolicy
from nmrnet_provider.service import Announcement, ServicePolicy
from nmrnet_provider.startup_capture import startup_authorities
from provider_core.adapters.nmr.v1.hello import hello_body
from provider_core.chat import ChatEndpoint
from provider_core.ownership import LiveAttemptLimits
from provider_core.transport import HttpTransport
from provider_core.uploads import UploadLimits


class ProviderConfigurationTests(unittest.IsolatedAsyncioTestCase):
    def test_fixture_socket_group_is_explicit_under_rootless_peer_identity(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("tests.integration.nmrnet.config_ports.os.getegid", return_value=0),
        ):
            files = ConfigFiles(directory, socket_group_id=1000)
            self.assertEqual(1000, load_provider_config(files.path).delivery.endpoint.socket_group_id)

    def test_endpoint_files_set_order_and_startup_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            before = load_provider_config(files.path)
            second = files.endpoint_directory / "10-second.toml"
            second.write_text(files.endpoint.read_text().replace('model = "fixture-model"', 'model = "second-model"'))
            after = load_provider_config(files.path)
            self.assertEqual([endpoint.spec.model for endpoint in after.interpreter.endpoints], ["fixture-model", "second-model"])
            self.assertNotEqual(before.source_sha256, after.source_sha256)

    def test_scientific_retry_selection_is_retained(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            files.write(files.raw.replace(b"max_retries = 0", b"max_retries = 1"))
            self.assertEqual(1, load_provider_config(files.path).scientific_max_retries)

    def test_scientific_retry_rejects_values_outside_the_contract(self):
        for value in (b"true", b"-1", b"2"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                files = ConfigFiles(directory)
                files.write(files.raw.replace(b"max_retries = 0", b"max_retries = " + value))
                with self.assertRaises(config_module.ConfigurationRejected):
                    load_provider_config(files.path)

    def test_live_configuration_reserves_capacity_before_runtime_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            lifecycle = load_provider_config(files.path).lifecycle

            self.assertEqual(lifecycle.lifetime_root, files.state)
            self.assertEqual(2, lifecycle.live_limits.maximum_attempts)
            self.assertEqual(262144, lifecycle.live_limits.maximum_control_bytes)
            self.assertEqual(4194304, lifecycle.live_limits.maximum_pending_terminal_bytes)
            self.assertEqual((lifecycle.start_replays, lifecycle.start_seconds), (1, 90))
            self.assertFalse(files.state.exists())

    def test_execution_declaration_hashes_actual_sources_and_keeps_caller_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            source_root, names = execution_source_files(directory)
            (source_root / "tools/worker.py").write_bytes(b"large source\n" * 100000)
            identities = {
                "image_id": "sha256:" + "b" * 64,
                "geometry_image_id": "sha256:" + "c" * 64,
                "controller_image_id": "sha256:" + "d" * 64,
                "repository_revision": "a" * 40,
                "upstream_revision": "e" * 40,
            }
            for case in ("original", "changed_source", "different_declared_revision"):
                with self.subTest(case=case):
                    destination = Path(directory) / case
                    destination.mkdir(mode=0o700)
                    if case == "changed_source":
                        (source_root / "tools/worker.py").write_bytes(b"changed source\n")
                    if case == "different_declared_revision":
                        identities["repository_revision"] = "f" * 40
                    capture_execution(source_root, destination, names, **identities)
                    declaration = json.loads((destination / "execution.json").read_bytes())
                    self.assertEqual({name: declaration[name] for name in identities}, identities)
                    self.assertEqual("caller", declaration["runtime_identity_source"])
                    self.assertEqual(
                        declaration["tool_sources"],
                        {
                            name: {
                                "size": len((source_root / name).read_bytes()),
                                "sha256": hashlib.sha256((source_root / name).read_bytes()).hexdigest(),
                            }
                            for name in names
                        },
                    )
                    self.assertEqual(110000, declaration["tool_sources"]["requirements/inference.lock"]["size"])
                    if case == "original":
                        self.assertEqual(1300000, declaration["tool_sources"]["tools/worker.py"]["size"])
                    self.assertEqual((destination / "execution.json").stat().st_mode & 0o777, 0o600)
                    self.assertEqual({path.name for path in destination.iterdir()}, {"execution.json"})
            self.assertEqual(
                {path.relative_to(source_root).as_posix() for path in source_root.rglob("*") if path.is_file()}, set(names)
            )

    def test_capture_preserves_omitted_default_and_custom_destination_ports(self):
        for port, expected, roles in (
            ("", 443, ("api", "model", "store")),
            (":443", 443, ("api",)),
            (":8443", 8443, ("api", "model", "store")),
        ):
            with self.subTest(port=port), tempfile.TemporaryDirectory() as directory:
                files = ConfigFiles(Path(directory))
                raw = files.raw
                for role in roles:
                    if role == "model":
                        files.endpoint.write_text(
                            files.endpoint.read_text().replace("https://model.example", f"https://model.example{port}")
                        )
                    else:
                        raw = raw.replace(f"https://{role}.example".encode(), f"https://{role}.example{port}".encode())
                files.write(raw)
                authorities = startup_authorities(load_provider_config(files.path))
                self.assertEqual(
                    authorities,
                    {
                        "api": [f"api.example:{expected}"],
                        "interpreter": [f"model.example:{expected}"],
                        "store": [f"store.example:{expected}"],
                    },
                )

    def test_service_presentation_and_policies_are_admitted_by_the_existing_owners(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            config = load_provider_config(files.path)
            configured = config.service
            self.assertIs(type(configured.announcement), Announcement)
            self.assertIs(type(configured.policy), ServicePolicy)
            self.assertIs(type(configured.native), NativePolicy)
            self.assertEqual((configured.policy.admission.page_size, configured.policy.admission.maximum_pages), (1, 2))
            self.assertEqual(
                (
                    configured.policy.idle_seconds,
                    configured.policy.hello_seconds,
                    configured.policy.drain_seconds,
                    configured.policy.settle_seconds,
                    configured.policy.api_backoff_max_seconds,
                ),
                (0.2, 2, 1, 5, 30),
            )
            self.assertEqual(configured.native, NativePolicy(allocation_seconds=30, prediction_seconds=90, source_seconds=10))
            self.assertEqual(30, config.lifecycle.observation_gap_seconds)
            snapshot = configured.announcement
            body = json.loads(
                hello_body(
                    display_name=snapshot.display_name,
                    description=snapshot.description,
                    analysis_offerings=snapshot.analysis_offerings,
                )
            )
            self.assertEqual("NMRNet local fixture", body["display_name"])
            self.assertEqual(
                body["analysis_offerings"],
                [
                    {
                        "analysis_kind_ref": "peaks_from_mol",
                        "description": (Path(config_module.__file__).with_name("about") / "hello.md").read_text(encoding="utf-8"),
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
                self.assertIs(type(config.lifecycle.live_limits), LiveAttemptLimits)
                self.assertEqual(config.lifecycle.live_limits, LiveAttemptLimits(2, 262144, 4194304))
                self.assertIsInstance(config.uploads.limits, UploadLimits)
                self.assertEqual(17, config.preparation.generation_settings.seed)
                digest = hashlib.sha256(files.raw)
                name, endpoint_raw = files.endpoint.name.encode(), files.endpoint.read_bytes()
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
                files = ConfigFiles(directory, api_origin=peer.origin, ca_file=ca, model_ca_file=peer_ca, store_ca_file=peer_ca)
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
            "success", response_body=b'{"choices":[{"message":{"role":"assistant","content":"fixture"},"finish_reason":"stop"}]}'
        ) as peer:
            with tempfile.TemporaryDirectory() as directory:
                model_ca = Path(directory) / "model-ca.pem"
                model_ca.write_bytes((Path(peer.scratch.name) / "cert.pem").read_bytes())
                files = ConfigFiles(directory, model_origin=peer.origin)
                explicit_ca = "ca_file = " + json.dumps(str(model_ca)) + "\n"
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
