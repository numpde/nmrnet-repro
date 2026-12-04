"""Two signed Jobs borrow one SDK model process and replay only durable delivery.

The numerical model is deterministic fixture code. SDK native execution, TLS
signatures, acknowledged Job ownership and the SQLite handoff are real.
"""

import asyncio
import json
import tempfile
import unittest
from base64 import b64decode
from dataclasses import asdict, replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, unquote, urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.fakes.api_tls import api_tls_peer, verify_signed_request
from tests.fakes.attempts import complete_response, fail_response, observation, progress_response, start_response
from tests.fakes.credential import document, encoded
from tests.fakes.hello import receipt
from tests.fakes.job_input import facts, response
from tests.integration.nmrnet.prediction_process_worker import open_fixture_prediction, selected_artifacts
from tests.integration.nmrnet.session_ports import CoordinateJsonPreparation

from nmrnet_provider.session import NMRNetSession
from nmrnet_provider.input_preparation import PreparationRetirementFailed
from nmrnet_provider.interpreter import InterpreterEvidence
from nmrnet_provider.process import hello_retry_policy
from provider_core.api import ProviderAPI
from provider_core.api_config import api_settings_with_material
from provider_core.delivery_client import DeliveryEndpoint
from provider_core.delivery_store import DeliveryQueue, QueueLimits
from provider_core.execution import ConditionRecovery, ObservationRecovery
from provider_core.job_service import HostFailurePolicy, JobOffering, JobService, JobServicePolicy
from provider_core.ownership import LiveAttemptLimits
from provider_core.interpreter import InterpretationInputRejected
from provider_core.shared_delivery_client import SharedDeliveryClient
from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
from provider_core.transport import HttpTransport
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering


class JobWire:
    """Only the external API is scripted; every request signature is verified."""

    def __init__(self):
        self.key = Ed25519PrivateKey.generate()

        self.jobs = {
            "job:first": b'{"atoms":["H"],"coordinate_unit":"angstrom","coordinates":[[1,0,0]]}',
            "job:second": b'{"atoms":["C"],"coordinate_unit":"angstrom","coordinates":[[2,0,0]]}',
        }

        self.attempts = {}
        self.started = []
        self.requests = []
        self.events = []

    async def reply(self, request, body):
        verify_signed_request(request, body, origin=self.origin, key=self.key)
        (method, target, _) = request.split(b"\r\n", 1)[0].decode().split(" ")
        url = urlsplit(target)
        path = unquote(url.path)

        self.requests.append((method, path))

        if path.endswith("/hello"):
            return receipt()

        if path.endswith("/jobs"):
            assert parse_qs(url.query)["analysis_kind_ref"] == ["peaks_from_mol"]

            jobs = [
                {
                    **asdict(replace(facts(raw), job_ref=job)),
                    "analysis_kind_ref": "peaks_from_mol",
                    "created_at": "2026-10-18T00:00:00Z",
                }
                for (job, raw) in self.jobs.items()
                if job not in self.started
            ]

            return encoded(
                {
                    "schema_id": "nmr.provider.jobs.list.response.v1",
                    "analysis_kind_ref": "peaks_from_mol",
                    "has_provider_execution_attempt": False,
                    "jobs": jobs,
                    "next_cursor": None,
                }
            )

        if path.endswith("/start"):
            job = json.loads(body)["job_ref"]

            assert job not in self.started
            attempt = "execution_attempt:sha256:" + sha256(job.encode()).hexdigest()
            self.attempts[attempt] = job

            self.started.append(job)
            self.events.append(("start", job))

            return start_response(job_ref=job, execution_attempt_ref=attempt, analysis_kind_ref="peaks_from_mol")

        if path.endswith("/input"):
            job = path.split("/")[-2]

            assert job in self.started
            self.events.append(("input", job))

            return response(self.jobs[job], job_ref=job)

        if path.endswith("/progress"):
            progress = json.loads(body)

            return progress_response(
                execution_attempt_ref=path.split("/")[-2],
                phase=progress["phase"],
                condition_code=progress["condition_code"],
            )

        if path.endswith("/fail"):
            failed = json.loads(body)

            assert (method == "POST") and (failed["execution_attempt_ref"] in self.attempts)

            return fail_response(
                execution_attempt_ref=failed["execution_attempt_ref"],
                failure_code=failed["failure_code"],
                failure_message=failed["failure_message"],
                failure_diagnostic=failed.get("failure_diagnostic"),
            )

        if path.endswith("/complete"):
            completed = json.loads(body)

            assert (method == "POST") and (completed["execution_attempt_ref"] in self.attempts)
            result = b64decode(completed["canonical_result_base64"], validate=True)

            return complete_response(
                execution_attempt_ref=completed["execution_attempt_ref"],
                result_schema_id=completed["result_schema_id"],
                result_fingerprint="sha256:" + sha256(result).hexdigest(),
                result_byte_length=len(result),
            )

        attempt = path.split("/")[-1]

        assert (method == "GET") and (attempt in self.attempts), (method, path)

        return observation(execution_attempt_ref=attempt, job_ref=self.attempts[attempt])


class ResidentJobServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_jobs_keep_one_model_and_lost_ack_replays_only_exact_durable_body(self):
        await self.run_two_jobs(first_refusal=None)

    async def test_declared_interpreter_refusal_keeps_model_for_the_following_job(self):
        await self.run_two_jobs(first_refusal=InterpretationInputRejected("PRIVATE_REFUSAL_CREDENTIAL"))

    async def test_known_refusal_after_failed_cleanup_is_durable_before_the_following_job(self) -> None:
        await self.run_two_jobs(
            first_refusal=PreparationRetirementFailed(
                (("interpreter_retirement", OSError("Unconfirmed input cleanup")),),
                operation_failure=InterpretationInputRejected("PRIVATE_REFUSAL_CREDENTIAL"),
            )
        )

    async def run_two_jobs(self, *, first_refusal):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            events = root / "events.jsonl"

            events.touch()
            (prediction, runner) = open_fixture_prediction(root)

            self.addCleanup(runner.close)
            self.addAsyncCleanup(prediction.close)
            await prediction.start()
            wire = JobWire()

            async with api_tls_peer("success", response_factory=wire.reply) as peer:
                wire.origin = peer.origin
                credential = encoded(document(key=wire.key))
                ca = (Path(peer.scratch.name) / "cert.pem").read_bytes()

                (api_settings, _, publication) = api_settings_with_material(
                    {
                        "origin": peer.origin,
                        "profile": "dev-local",
                        "topology": "dev-local",
                        "provider_ref": "provider:example",
                        "credential_file": "/credential",
                        "ca_file": "/ca",
                        "exchange_seconds": 2,
                        "retirement_seconds": 1,
                    },
                    lambda path, **_options: {"/credential": credential, "/ca": ca}[path],
                )

                def new_api():
                    return ProviderAPI(
                        api_settings.identity,
                        HttpTransport(trust=peer.trust, exchange_seconds=2, retirement_seconds=1),
                        expected_topology="dev-local",
                    )

                storage = root / "queue"

                storage.mkdir(mode=0o700)
                limits = QueueLimits(2, 4194304, 2, 4194304)
                queue = DeliveryQueue(storage, limits=limits)
                endpoint = DeliveryEndpoint(peer.origin, "provider:example", root / "delivery.sock")
                accepted = []

                inbox = SharedDeliveryInbox(
                    queue,
                    SharedDeliverySocket(endpoint.socket_path, None),
                    request_seconds=2,
                    on_accepted=accepted.append,
                    on_failure=lambda failure, _facts: self.fail(str(type(failure))),
                )

                await inbox.start()
                stop = asyncio.Event()
                acknowledgements = []
                respond = inbox._respond

                async def lose_first_ack(connection, writer, status, ack):
                    acknowledgements.append(ack)

                    if len(acknowledgements) == 1:
                        writer.close()

                        return

                    await respond(connection, writer, status, ack)

                    if len(acknowledgements) == 3:
                        stop.set()

                preparations = []
                sessions = []
                refused_preparations = []

                def new_preparation(acknowledged):
                    job_ref = acknowledged.start.input.job_ref

                    self.assertIn(job_ref, wire.started)
                    wire.events.append(("prepare", job_ref))
                    preparations.append(job_ref)

                    if (first_refusal is not None) and (job_ref == "job:first"):
                        refused = AsyncMock(spec=CoordinateJsonPreparation)
                        refused.input_diagnostics = ()

                        refused.interpreter_diagnostics = InterpreterEvidence(
                            b'{"event":"interpreter_input_refused"}',
                            (),
                        )

                        refused.prepare.side_effect = first_refusal

                        refused_preparations.append(refused)

                        return refused

                    return CoordinateJsonPreparation()

                def new_session():
                    session = NMRNetSession(
                        prediction=prediction,
                        execution_identity={"image_id": "fixture"},
                        selected_artifacts=selected_artifacts(),
                        new_input_preparation=new_preparation,
                        diagnostic_secrets=("PRIVATE_REFUSAL_CREDENTIAL",),
                    )

                    sessions.append(session)

                    return session

                service = JobService(
                    provider_ref="provider:example",
                    offerings=(
                        JobOffering(
                            AnalysisOffering("peaks_from_mol", "Model-free resident-host proof"),
                            prediction.host,
                            "nmrnet",
                            "fixture",
                            new_session,
                        ),
                    ),
                    host_failure_policy=HostFailurePolicy.STOP,
                    limits=LiveAttemptLimits(1, 262144, 4194304),
                    display_name="NMRNet fixture",
                    description="Two distinct signed Jobs",
                    policy=JobServicePolicy(
                        feed_seconds=0.01,
                        hello_seconds=3600,
                        observation_seconds=0.1,
                        drain_retry_seconds=5,
                        settle_seconds=2,
                    ),
                    new_api=new_api,
                    new_delivery=lambda: SharedDeliveryClient(
                        endpoint,
                        publication,
                        exchange_seconds=1,
                        retirement_seconds=1
                    ),
                    stopping=stop,
                    execution_stopping=stop,
                    allowed_job_states=frozenset({"open"}),
                    delivery_retry_initial_seconds=0.01,
                    delivery_retry_max_seconds=5,
                    observation_recovery=ObservationRecovery(5, 5, JobService.retry_notice, JobService.recovery_notice),
                    condition_recovery=ConditionRecovery(5, 5, JobService.retry_notice, JobService.recovery_notice),
                    new_hello_retry_policy=partial(hello_retry_policy, retry_seconds=0.01),
                    on_hello_accepted=None,
                    pre_start_delay_seconds=None,
                )

                try:
                    with patch.object(inbox, "_respond", side_effect=lose_first_ack):
                        async with asyncio.timeout(20):
                            await service.serve()

                    self.assertTrue(service.shutdown_ready)
                    self.assertFalse(service.claims.live_owners())
                    self.assertEqual(["job:first", "job:second"], wire.started)
                    self.assertEqual(preparations, wire.started)

                    for job in wire.jobs:
                        self.assertLess(wire.events.index(("start", job)), wire.events.index(("input", job)))
                        self.assertLess(wire.events.index(("input", job)), wire.events.index(("prepare", job)))

                    self.assertEqual(2, len(sessions))
                    self.assertFalse(prediction.closed)
                    self.assertEqual(3, len(acknowledgements))
                    self.assertEqual(acknowledgements[0], acknowledgements[1])
                    self.assertEqual(3, len(accepted))
                    self.assertEqual(accepted[0].body, accepted[1].body)
                    self.assertEqual(accepted[0].body_sha256, acknowledgements[1]["body_sha256"])

                    for outcome in (accepted[0], accepted[2]):
                        if (first_refusal is not None) and (outcome.job_ref == "job:first"):
                            failure = json.loads(outcome.body)

                            self.assertEqual("interpretation_failed", failure["failure_code"])
                            self.assertNotIn("PRIVATE_REFUSAL_CREDENTIAL", outcome.body.decode())
                            continue

                        report = json.loads(b64decode(json.loads(outcome.body)["canonical_result_base64"]))

                        self.assertEqual(
                            report["geometries"][0]["prepared_request"],
                            json.loads(wire.jobs[outcome.job_ref])
                        )

                    first = queue.next_pending(peer.origin, "provider:example")

                    self.assertEqual(first.body, accepted[0].body)
                finally:
                    stop.set()
                    await inbox.close()
                    queue.close()

                reopened = DeliveryQueue(storage, limits=limits)

                try:
                    persisted = reopened.next_pending(peer.origin, "provider:example")

                    self.assertEqual(persisted.body, first.body)
                    self.assertEqual(persisted.body_sha256, acknowledgements[1]["body_sha256"])
                finally:
                    reopened.close()

                if first_refusal is not None:
                    client = new_api()

                    try:
                        for outcome in (accepted[0], accepted[2]):
                            if outcome.job_ref == "job:first":
                                received = await client.fail_attempt(
                                    outcome.body,
                                    execution_attempt_ref=outcome.execution_attempt_ref
                                )
                            else:
                                received = await client.complete_attempt(
                                    outcome.body,
                                    execution_attempt_ref=outcome.execution_attempt_ref
                                )

                            self.assertEqual(outcome.execution_attempt_ref, received.execution_attempt_ref)
                            self.assertEqual(outcome.body, peer.request_bodies[-1])
                    finally:
                        await client.retire()

                    self.assertEqual(1, len(refused_preparations))
                    refused_preparations[0].retire.assert_awaited_once_with()

            recorded = [json.loads(line) for line in events.read_text().splitlines()]
            starts = [item for item in recorded if item["event"] == "start"]

            self.assertEqual(1, len(starts))
            self.assertEqual({item["pid"] for item in recorded}, {starts[0]["pid"]})

            expected_jobs = list(wire.jobs) if first_refusal is None else ["job:second"]

            self.assertEqual(
                [
                    item["requests"]
                    for item in recorded
                    if item["event"] == "prepare"
                ],
                [
                    [wire.jobs[job].hex()]
                    for job in expected_jobs
                ],
            )

            self.assertEqual(
                [
                    item["generation"]
                    for item in recorded
                    if item["event"] == "execute"
                ],
                [1] * len(expected_jobs)
            )

            await prediction.close()
            self.assertTrue(prediction.host.retired)
            self.assertFalse(Path(f"/proc/{starts[0]['pid']}").exists())
            self.assertEqual([], list(runner.scratch.iterdir()))
