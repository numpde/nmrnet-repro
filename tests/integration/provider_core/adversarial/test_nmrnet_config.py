"""Configuration refusals happen before runtime effects."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.integration.nmrnet.config_ports import ConfigFiles

from nmrnet_provider.config import ConfigurationRejected, load_provider_config


class ProviderConfigurationBoundaryTests(unittest.TestCase):
    def test_shared_directory_limits_refuse_before_runtime_effects(self):
        for scenario in (
            "empty",
            "five-endpoints",
            "thirty-three-entries",
            "oversized-definition",
            "private-parser-text",
        ):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                files = ConfigFiles(directory)

                if scenario == "empty":
                    files.endpoint.unlink()
                elif scenario == "five-endpoints":
                    for index in range(4):
                        path = files.endpoint_directory / f"extra-{index}.toml"

                        path.write_bytes(files.endpoint.read_bytes())
                        path.chmod(0o600)
                elif scenario == "thirty-three-entries":
                    for index in range(31):
                        (files.endpoint_directory / f"unused-{index}").touch()
                elif scenario == "oversized-definition":
                    files.endpoint.write_bytes(files.endpoint.read_bytes() + b"#" + b"x" * 65536)
                else:
                    files.endpoint.write_bytes(b'PRIVATE_PARSER_TEXT = "unterminated')

                with self.assertRaises(ConfigurationRejected) as raised:
                    load_provider_config(files.path)

                self.assertNotIn("PRIVATE", str(raised.exception))
                self.assertNotIn(directory, str(raised.exception))
                self.assertFalse(files.state.exists())

    def test_endpoint_file_rejects_legacy_fields_and_unsafe_url(self):
        for replacement in ("request_bytes = 65536\n", 'url = "http://model.example/chat"\n'):
            with self.subTest(replacement=replacement), tempfile.TemporaryDirectory() as directory:
                files = ConfigFiles(directory)
                original = files.endpoint.read_text()

                if replacement.startswith("url"):
                    original = original.replace('url = "https://model.example/chat"\n', replacement)
                else:
                    original += replacement

                files.endpoint.write_text(original)

                with self.assertRaises(ConfigurationRejected):
                    load_provider_config(files.path)

    def test_missing_packaged_offering_refuses_startup_and_preserves_the_file_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            failure = FileNotFoundError("packaged offering is missing")

            with (
                patch.object(Path, "read_text", side_effect=failure),
                self.assertRaisesRegex(ConfigurationRejected, "packaged offering") as raised,
            ):
                load_provider_config(files.path)

            self.assertIs(raised.exception.cause, failure)
            self.assertFalse(files.state.exists())

    def test_live_limits_are_explicit_positive_integers_before_startup_effects(self):
        for (field, current) in (
            ("maximum_control_bytes", "262144"),
            ("maximum_pending_terminal_bytes", "4194304"),
        ):
            for value in (None, "0", "-1", "true", '"64"'):
                with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as directory:
                    files = ConfigFiles(directory)

                    # silent-defaults: allow-contract -- None removes the required setting; other cases write the declared invalid value, and each must fail before state creation.
                    replacement = b"" if value is None else f"{field} = {value}\n".encode()

                    files.write(files.raw.replace(f"{field} = {current}\n".encode(), replacement))

                    with self.assertRaises(ConfigurationRejected):
                        load_provider_config(files.path)

                    self.assertFalse(files.state.exists())

    def test_service_requires_explicit_presentation_and_policy_before_effects(self):
        replacements = (
            (b"[service]", b"[unknown_service]"),
            (
                b"[service]",
                b'[service]\n'
                b'analysis_kind_ref = "PRIVATE-UNSUPPORTED"'
            ),
            (b'display_name = "NMRNet local fixture"\n', b""),
            (b'display_name = "NMRNet local fixture"', b'display_name = ""'),
            (b'display_name = "NMRNet local fixture"', b'display_name = "' + b"PRIVATE" * 22 + b'"'),
            (b"feed_seconds = 0.2", b"feed_seconds = true"),
            (b"observation_seconds = 0.2\n", b""),
            (b"observation_seconds = 0.2", b"observation_seconds = 0"),
            (b"recovery_seconds = 30", b"recovery_seconds = inf"),
            (b"retry_max_seconds = 30", b"retry_max_seconds = true"),
            (
                b"[service.policy]\n",
                b"[service.policy]\n"
                b"unknown_policy = 30\n"
            ),
            (b"hello_seconds = 2", b"hello_seconds = nan"),
            (b"settle_seconds = 5", b"settle_seconds = 0"),
            (b"allocation_seconds = 30", b"allocation_seconds = 0"),
            (b"prediction_seconds = 90", b"prediction_seconds = inf"),
            (b"source_seconds = 10", b"source_seconds = 0"),
        )

        for (before, after) in replacements:
            with self.subTest(field=before.split(b"=")[0]), tempfile.TemporaryDirectory() as directory:
                files = ConfigFiles(directory)

                files.write(files.raw.replace(before, after))

                with (
                    patch("nmrnet_provider.process.ProviderLifetime") as lifetime,
                    self.assertRaises(ConfigurationRejected) as caught,
                ):
                    load_provider_config(files.path)

                lifetime.assert_not_called()
                self.assertFalse(files.state.exists())
                self.assertNotIn("PRIVATE", str(caught.exception))

    def test_api_topology_is_explicit_and_distinct_from_credential_profile(self):
        for declaration in (b"", b'topology = "run"\n', b'topology = "PRIVATE"\n'):
            with self.subTest(declaration_length=len(declaration)), tempfile.TemporaryDirectory() as directory:
                files = ConfigFiles(directory)

                files.write(files.raw.replace(b'topology = "dev-local"\n', declaration))

                with self.assertRaises(ConfigurationRejected) as caught:
                    load_provider_config(files.path)

                self.assertNotIn("PRIVATE", str(caught.exception))
                self.assertFalse(files.state.exists())

    def test_secret_owner_and_readonly_mode_are_admitted_from_the_open_descriptor(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)

            files.key.chmod(0o400)
            load_provider_config(files.path)
            real_stat = os.fstat
            key_identity = files.key.stat()

            def wrong_owner(descriptor):
                observed = real_stat(descriptor)

                if (observed.st_dev, observed.st_ino) != (key_identity.st_dev, key_identity.st_ino):
                    return observed

                values = list(observed)
                values[stat.ST_UID] = os.geteuid() + 1

                return os.stat_result(values)

            with (
                patch("provider_core.startup_file.os.fstat", side_effect=wrong_owner),
                self.assertRaises(ConfigurationRejected),
            ):
                load_provider_config(files.path)

    def test_nonregular_input_is_refused_without_blocking(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)

            files.key.unlink()
            os.mkfifo(files.key, 0o600)

            with self.assertRaises(ConfigurationRejected):
                load_provider_config(files.path)

    def test_short_reads_are_completed_but_growth_is_not_admitted(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            real_read = os.read

            def short_read(descriptor, count):
                return real_read(descriptor, min(count, 17))

            with patch("provider_core.startup_file.os.read", side_effect=short_read):
                load_provider_config(files.path)

            changed = False

            def grow_before_read(descriptor, count):
                nonlocal changed

                if not changed:
                    changed = True

                    with files.path.open("ab") as stream:
                        stream.write(b"\n")

                return real_read(descriptor, count)

            with (
                patch("provider_core.startup_file.os.read", side_effect=grow_before_read),
                self.assertRaises(ConfigurationRejected),
            ):
                load_provider_config(files.path)

    def test_close_failure_after_a_successful_read_refuses_startup(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            cleanup = OSError("PRIVATE close")
            real_close = os.close

            def close_then_fail(descriptor):
                real_close(descriptor)
                raise cleanup

            with (
                patch("provider_core.startup_file.os.close", side_effect=close_then_fail),
                self.assertRaises(ConfigurationRejected) as caught,
            ):
                load_provider_config(files.path)

            self.assertIsNone(caught.exception.cause.cause)
            self.assertEqual(caught.exception.cause.cleanup_failures, (cleanup,))
            self.assertNotIn("PRIVATE", str(caught.exception))

    def test_interruption_identity_and_secondary_close_failure_are_both_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            (primary, cleanup) = (KeyboardInterrupt(), OSError("PRIVATE close"))
            previous_cause = ValueError("PRIVATE prior interruption evidence")
            primary.__cause__ = previous_cause
            real_close = os.close

            def close_then_fail(descriptor):
                real_close(descriptor)
                raise cleanup

            with (
                patch("provider_core.startup_file.os.read", side_effect=primary),
                patch("provider_core.startup_file.os.close", side_effect=close_then_fail),
                self.assertRaises(KeyboardInterrupt) as caught,
            ):
                load_provider_config(files.path)

            self.assertIs(caught.exception, primary)
            self.assertEqual(caught.exception.__cause__.cleanup_failures, (cleanup,))
            self.assertIs(caught.exception.__cause__.cause, previous_cause)

    def test_malformed_closed_tables_and_owned_limits_refuse_without_private_echo(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)

            cases = (
                b"PRIVATE broken TOML",
                b"x" * 65537,
                b"PRIVATE = " + b"9" * 6000,
                files.raw.replace(b"interpretation_budget_seconds = 6", b"PRIVATE_UNKNOWN_KEY = 'PRIVATE_VALUE'"),
                files.raw.replace(b"interpretation_budget_seconds = 6", b"interpretation_budget_seconds = 0"),
                files.raw.replace(b"request_bytes = 65536", b"PRIVATE_UNKNOWN_KEY = 'PRIVATE_VALUE'"),
                files.raw.replace(b"request_bytes = 65536", b"request_bytes = nan"),
                files.raw.replace(b"max_worker_calls = 2", b"max_worker_calls = true"),
                files.raw.replace(b"recovery_attempts = 3", b"recovery_attempts = true"),
                files.raw.replace(b"recovery_attempts = 3", b"recovery_attempts = 0"),
                files.raw.replace(b"max_geometries = 16", b"max_geometries = 17"),
                files.raw.replace(b"max_atoms = 128", b"max_atoms = 129"),
                files.raw.replace(b"seconds_per_conformer = 1", b"seconds_per_conformer = true"),
                files.raw.replace(b"seconds_per_conformer = 1", b"seconds_per_conformer = 3"),
                files.raw.replace(b"worker_overhead_seconds = 5", b"worker_overhead_seconds = 0"),
                files.raw.replace(b"exchange_seconds = 2", b"exchange_seconds = nan"),
                files.raw.replace(b"exchange_seconds = 2", b"exchange_seconds = " + b"9" * 400),
                files.raw.replace(b'provider_ref = "provider:example"', b'provider_ref = "provider:other"'),
                files.raw.replace(b'profile = "dev-local"', b'profile = "run"'),
                files.raw.replace(b"[api]",
                    b'PRIVATE = "unrecognised"\n'
                    b'[api]'),
                files.raw.replace(
                    b'consumer_id = "lane:fixture"',
                    b'unknown_lifecycle_field = "PRIVATE"\n'
                    b'consumer_id = "lane:fixture"',
                ),
            )

            for candidate in cases:
                with self.subTest(length=len(candidate)):
                    files.write(candidate)

                    with self.assertRaises(ConfigurationRejected) as caught:
                        load_provider_config(files.path)

                    self.assertNotIn("PRIVATE", str(caught.exception))
                    self.assertNotIn(directory, str(caught.exception))
                    self.assertFalse(files.state.exists())

    def test_private_input_permissions_and_final_symlinks_are_enforced(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)

            files.key.chmod(0o644)

            with self.assertRaises(ConfigurationRejected):
                load_provider_config(files.path)

            files.key.chmod(0o600)
            replacement = files.root / "replacement.key"

            files.key.rename(replacement)
            files.key.symlink_to(replacement)

            with self.assertRaises(ConfigurationRejected):
                load_provider_config(files.path)

    def test_key_text_uses_sdk_line_endings_and_rejects_other_whitespace(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)

            for value in (
                b" PRIVATE_MODEL_KEY\n",
                b"PRIVATE_MODEL_KEY\t",
                b"\xff"
            ):
                with self.subTest(byte_length=len(value)):
                    files.key.write_bytes(value)

                    with self.assertRaises(ConfigurationRejected) as caught:
                        load_provider_config(files.path)

                    self.assertNotIn("PRIVATE_MODEL_KEY", str(caught.exception))

            for ending in (b"", b"\n", b"\r\n", b"\r\n\n"):
                with self.subTest(ending=ending):
                    files.key.write_bytes(b"PRIVATE_MODEL_KEY" + ending)
                    self.assertEqual(
                        "PRIVATE_MODEL_KEY",
                        load_provider_config(files.path).interpreter.endpoints[0].spec.api_key,
                    )

    def test_ambient_trust_overrides_cannot_change_configured_trust(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)

            with (
                patch.dict(os.environ, {"SSL_CERT_FILE": "/PRIVATE/not-configured.pem"}),
                self.assertRaises(ConfigurationRejected) as caught,
            ):
                load_provider_config(files.path)

            self.assertNotIn("PRIVATE", str(caught.exception))

    def test_ambient_tls_key_logging_cannot_acquire_a_path_or_log_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            keylog = files.root / "PRIVATE-keylog"

            with (
                patch.dict(os.environ, {"SSLKEYLOGFILE": str(keylog)}),
                self.assertRaises(ConfigurationRejected) as caught,
            ):
                load_provider_config(files.path)

            self.assertFalse(keylog.exists())
            self.assertNotIn("PRIVATE", str(caught.exception))

    def test_missing_key_and_empty_or_invalid_ca_refuse_with_owned_context(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)

            files.key.unlink()

            with self.assertRaises(ConfigurationRejected):
                load_provider_config(files.path)

            ca = files.root / "PRIVATE-ca.pem"
            files = ConfigFiles(directory, ca_file=ca)

            for content in (b"", b"PRIVATE not a certificate"):
                ca.write_bytes(content)

                with self.assertRaisesRegex(ConfigurationRejected, "API identity or trust") as caught:
                    load_provider_config(files.path)

                self.assertNotIn("PRIVATE", str(caught.exception))

    def test_read_and_close_failure_retain_both_private_causes(self):
        with tempfile.TemporaryDirectory() as directory:
            files = ConfigFiles(directory)
            (primary, cleanup) = (OSError("PRIVATE read"), OSError("PRIVATE close"))
            real_close = os.close

            def close_then_fail(descriptor):
                real_close(descriptor)
                raise cleanup

            with (
                patch("provider_core.startup_file.os.read", side_effect=primary),
                patch("provider_core.startup_file.os.close", side_effect=close_then_fail),
                self.assertRaises(ConfigurationRejected) as caught,
            ):
                load_provider_config(files.path)

            self.assertIs(caught.exception.cause.cause, primary)
            self.assertEqual(caught.exception.cause.cleanup_failures, (cleanup,))
            self.assertNotIn("PRIVATE", str(caught.exception))
