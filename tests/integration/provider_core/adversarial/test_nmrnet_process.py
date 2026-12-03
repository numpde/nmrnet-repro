"""Foreground refusal leaves no native/API effects and no private payload echo."""

import asyncio
import json
import unittest

from tests.integration.nmrnet.process_ports import ProcessPeers

from nmrnet_provider.process_reports import failure_evidence


class ForegroundProcessRefusalTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_or_invalid_routes_refuse_before_lifetime_network_or_native_work(self):
        for route in ("missing", "relative", "oversize"):
            with self.subTest(route=route):
                async with ProcessPeers() as fixture:
                    if route == "missing":
                        fixture.proxy_arguments = []
                    elif route == "relative":
                        fixture.proxy_arguments[1] = "PRIVATE_RELATIVE"
                    else:
                        fixture.proxy_arguments[1] = "/" + "x" * 107

                    process = await fixture.start()
                    (stdout, stderr) = await asyncio.wait_for(asyncio.shield(fixture.output), 5)

                    self.assertEqual(process.returncode, 2 if route == "missing" else 1)
                    self.assertEqual([], fixture.peer.requests)
                    self.assertFalse(fixture.files.state.exists())
                    self.assertEqual(b"", (fixture.root / "events.jsonl").read_bytes())
                    self.assertNotIn(b"PRIVATE", stdout + stderr)

    async def test_bad_selected_model_identity_refuses_before_native_or_api_work(self):
        for change in ("empty", "unknown", "missing", "digest", "size", "path", "deep-json"):
            with self.subTest(change=change):
                async with ProcessPeers() as fixture:
                    models = json.loads(fixture.models.read_bytes())
                    member = models["elements"]["H"]["checkpoint"]

                    if change == "empty":
                        models.clear()
                    elif change == "unknown":
                        member["PRIVATE_FIELD"] = "PRIVATE_CANARY"
                    elif change == "missing":
                        del member["sha256"]
                    elif change == "digest":
                        member["sha256"] = "PRIVATE invalid digest"
                    elif change == "size":
                        member["size"] = True
                    elif change == "path":
                        member["member"] = "../PRIVATE_PATH"

                    fixture.models.write_text(
                        json.dumps(models) if change != "deep-json" else "[" * 2000 + "0" + "]" * 2000
                    )

                    process = await fixture.start()
                    (stdout, stderr) = await asyncio.wait_for(asyncio.shield(fixture.output), 5)

                    self.assertEqual(1, process.returncode)
                    self.assertEqual([], fixture.peer.requests)
                    self.assertFalse(fixture.files.state.exists())
                    self.assertEqual(b"", (fixture.root / "events.jsonl").read_bytes())
                    self.assertIn(b"ConfigurationRejected", stdout + stderr)
                    self.assertNotIn(b"PRIVATE", stdout + stderr)

    async def test_invalid_configuration_logs_only_the_owned_safe_reason(self):
        async with ProcessPeers() as fixture:
            fixture.files.write(fixture.files.raw + b'unknown = "PRIVATE_INVALID"\n')
            process = await fixture.start()
            (stdout, stderr) = await asyncio.wait_for(asyncio.shield(fixture.output), 5)

            self.assertEqual(1, process.returncode)
            self.assertEqual([], fixture.peer.requests)
            self.assertFalse(fixture.files.state.exists())
            self.assertIn(b"ConfigurationRejected", stdout + stderr)
            self.assertNotIn(b"PRIVATE", stdout + stderr)

    def test_shared_causes_cycles_and_wide_groups_share_one_bound_without_rendering_unknown_messages(self):
        class HostileError(Exception):
            def __str__(self):
                raise AssertionError("Unknown exception text must not be rendered")

        (first, second) = (HostileError(), RuntimeError("PRIVATE_RUNTIME"))
        (first.__cause__, first.__context__) = (second, second)
        second.__cause__ = first
        report = failure_evidence(BaseExceptionGroup("PRIVATE_GROUP", [first] * 100), secrets=())
        rendered = json.dumps(report)

        self.assertIn("exception_reference", rendered)
        self.assertIn("omitted", rendered)
        self.assertNotIn("PRIVATE", rendered)
        self.assertLess(len(rendered), 65536)
