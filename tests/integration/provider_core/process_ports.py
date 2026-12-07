"""Run the real foreground entrypoint through one disposable signed TLS route.

Only the numerical model constructor is substituted. The SDK runner, prediction
call, JobService, proxy route, provider lifetime and SIGTERM teardown are real.
This fixture offers no Jobs; the separate resident-service test owns Job science.
"""

import asyncio
import json
import os
import signal
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.serialization import load_pem_private_key
from tests.fakes.api_tls import api_tls_peer, verify_signed_request
from tests.fakes.hello import receipt
from tests.integration.nmrnet.config_ports import ConfigFiles

from nmrnet_provider.config import load_provider_config
from provider_core.lifetime import ProviderLifetime
from provider_core.provider_proxy import ServicePolicy, ServiceProxyServer


class JoinedServiceProxy(ServiceProxyServer):
    """Join every connection worker before releasing the fixture's TLS peer."""

    daemon_threads = False


def model_document():
    member = {"member": "fixture/member", "size": 1, "sha256": "c" * 64}

    return {
        "dictionary": {"archive_sha256": "d" * 64, **member},
        "checkpoint_archive": {"archive_sha256": "e" * 64},
        "elements": {
            element: {"checkpoint": member.copy(), "scaler": member.copy()}
            for element in ("H", "C")
        },
    }


class ProcessPeers:
    async def __aenter__(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.root = Path(self.scratch.name)
        self.process = self.peer = self.proxy = self.proxy_thread = None
        self.events = []
        self.hello_documents = []
        self.discovered = asyncio.Event()

        try:
            self.peer = await api_tls_peer("success", response_factory=self.reply).__aenter__()

            self.files = ConfigFiles(
                self.root,
                api_origin=self.peer.origin,
                ca_file=Path(self.peer.scratch.name) / "cert.pem"
            )

            self.config = load_provider_config(self.files.path)

            key = json.loads(self.config.publication.credential_bytes)["private_key_pkcs8_pem"]
            self.key = load_pem_private_key(key.encode(), password=None)

            port = urlsplit(self.peer.origin).port
            policy = ServicePolicy.admit("local", [f"127.0.0.1:{port}"], ["127.0.0.1=127.0.0.1"])
            self.proxy = JoinedServiceProxy(self.root / "proxy.sock", "lo", policy, status_directory=self.root)
            self.proxy_thread = threading.Thread(target=self.proxy.serve_forever, kwargs={"poll_interval": 0.01})

            self.proxy_thread.start()
            self.models = self.root / "models.json"

            self.models.write_text(json.dumps(model_document()))
            self.models.chmod(0o600)
            (self.root / "events.jsonl").touch()

            self.proxy_arguments = ["--proxy-socket", self.proxy.server_address]

            return self
        except BaseException:
            await self.__aexit__(*sys.exc_info())
            raise

    async def __aexit__(self, *_failure):
        if (self.process is not None) and (self.process.returncode is None):
            self.process.send_signal(signal.SIGTERM)

            try:
                await asyncio.wait_for(asyncio.shield(self.output), 10)
            except TimeoutError:
                self.process.kill()
                await asyncio.wait_for(asyncio.shield(self.output), 10)

        if (self.process is not None) and (self.process.returncode is None):
            raise AssertionError("Foreground process retirement is unconfirmed; preserve fixture paths")

        try:
            if (self.proxy_thread is not None) and self.proxy_thread.is_alive():
                await asyncio.to_thread(self.proxy.shutdown)
                await asyncio.to_thread(self.proxy_thread.join, 2)

                if self.proxy_thread.is_alive():
                    raise AssertionError("Fixture proxy listener did not stop")
        finally:
            try:
                if self.peer is not None:
                    await self.peer.__aexit__(None, None, None)
            finally:
                if self.proxy is not None:
                    if isinstance(self.proxy._threads, list):
                        for worker in tuple(self.proxy._threads):
                            await asyncio.to_thread(worker.join, 2)

                            if worker.is_alive():
                                raise AssertionError("Fixture CONNECT worker did not stop")

                    self.proxy.server_close()

                self.scratch.cleanup()

    async def start(self):
        self.process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            str(Path(__file__).with_name("startup_process.py")),
            str(self.root),
            "--config",
            str(self.files.path),
            "--models",
            str(self.models),
            *self.proxy_arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={
                "PATH": os.environ["PATH"],
                "PYTHONPATH": str(Path.cwd()),
                "NMRNET_IN_CONTAINER": "1",
                "NMR_PROVIDER_TOOLS_IN_CONTAINER": "1",
                "PROVIDER_CORE_IN_CONTAINER": "1",
                "PYTHONSAFEPATH": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )

        self.output = asyncio.create_task(self.process.communicate())

        return self.process

    def assert_lifetime_released(self):
        lifetime = ProviderLifetime(self.files.state)

        lifetime.open()
        lifetime.close()

    async def reply(self, request, body):
        verify_signed_request(request, body, origin=self.peer.origin, key=self.key)
        path = urlsplit(request.split(b"\r\n", 1)[0].decode().split(" ")[1]).path

        if path.endswith("/hello"):
            self.events.append("hello")
            document = json.loads(body)

            self.hello_documents.append(document)

            if any((item["analysis_kind_ref"] != "peaks_from_mol") for item in document["analysis_offerings"]):
                raise AssertionError("Foreground Hello lost the code-owned scientific offering")

            return receipt()

        if path.endswith("/jobs"):
            self.events.append("jobs")
            self.discovered.set()

            return (
                json
                .dumps(
                    {
                        "schema_id": "nmr.provider.jobs.list.response.v1",
                        "analysis_kind_ref": "peaks_from_mol",
                        "has_provider_execution_attempt": False,
                        "jobs": [],
                        "next_cursor": None,
                    }
                )
                .encode()
            )

        raise AssertionError("Unexpected foreground request: " + path)
