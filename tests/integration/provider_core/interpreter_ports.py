"""Script only model replies; use the actual installed HTTPS chat adapter."""

import hashlib
import json
import tomllib
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import create_autospec

from tests.fakes.attempt_store import admission, record
from tests.fakes.job_input import facts, response
from tests.fakes.uploads import UPLOAD_REF
from tests.integration.nmrnet.smiles_ports import SessionPorts

from nmrnet_provider.interpreter import InputInterpreter
from nmrnet_provider import upload_archive
from nmrnet_provider.xyz import prepare_xyz
from provider_core.attempt_record import acknowledge_start
from provider_core.chat import ChatEndpoint, ChatEndpointSpec
from provider_core.interpreter import EndpointFactory
from provider_core.interpreter_settings import InterpreterSettings
from provider_core.transport import HttpTransport
from provider_core.uploads import VerifiedUpload
from provider_core.validation.upstream.nmr.v1.job_input import verify_job_input

_preparation = tomllib.loads(Path('/workspace/config/provider.toml.example').read_text())['preparation']
_archive_limits = {
    'max_members': _preparation['max_upload_members'],
    'max_listing_bytes': _preparation['max_upload_listing_bytes'],
}
inspect_upload = partial(upload_archive.inspect_upload, **_archive_limits)
select_member = partial(upload_archive.select_member, max_members=_archive_limits['max_members'])


class UploadPorts(SessionPorts):
    """Unlike authored records make order, selected bytes and source identity observable."""

    def __init__(self):
        super().__init__()
        raw = b"Predict attached XYZ records 2 then 1, in angstrom; keep supplied atoms."
        self.instructions = verify_job_input(response(raw), feed=facts(raw))
        self.source = b"1\nAuthored oxygen\nO 0.1 0 0\n1\nAuthored hydrogen\nH 1.2 0 0\n"
        self.uploads.acquire.return_value = VerifiedUpload(
            "job:example",
            UPLOAD_REF,
            len(self.source),
            "sha256:" + hashlib.sha256(self.source).hexdigest(),
            self.source,
        )
        self.reader.read.side_effect = self.read
        self.pending = replace(record(), input=self.instructions.identity)
        self.acknowledged = acknowledge_start(self.pending, admission())

    async def read(self, source, **options):
        return prepare_xyz(source, source_unit=options["source_unit"], selection=options["selection"])


def tool_reply(identifier, name, arguments):
    message = {
        "role": "assistant",
        "reasoning_content": "fixture reasoning",
        "tool_calls": [
            {
                "id": identifier,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }
    return json.dumps({"choices": [{"message": message, "finish_reason": "tool_calls"}]}).encode()


# silent-defaults: allow-contract -- Ordinary HTTPS chat witnesses use one fixture identity, a 64 KiB request ceiling and a one-second exchange bound; endpoint-order, request-limit and slower-exchange cases override these inputs.
def chat_endpoint(peer, *, identifier="fixture", request_bytes=65536, exchange_seconds=1):
    return ChatEndpoint(
        ChatEndpointSpec(
            configuration_id=identifier,
            model="fixture-model",
            url=peer.origin + "/chat",
            api_key="PRIVATE_MODEL_KEY",
            reasoning_effort=None,
        ),
        transport=HttpTransport(trust=peer.trust, exchange_seconds=exchange_seconds, retirement_seconds=0.5),
        request_bytes=request_bytes,
        response_bytes=16384,
    )


def fixture_interpreter(endpoints, *, timeout_seconds, on_endpoint_failure=None):
    """Give each scripted visit its own preconstructed fixture carrier."""
    # repo-check: allow-tuple-generator -- The released Interpreter rejects factory collections that are not tuples; proof=provider_core/interpreter.py::Interpreter.__init__.
    factories = tuple(create_autospec(EndpointFactory, instance=True, return_value=endpoint) for endpoint in endpoints)
    settings = InterpreterSettings(
        factories,
        policy={
            "interpretation_budget_seconds": timeout_seconds,
            "reject_combined_messages_and_tools_over_bytes": 60000,
            "end_model_visit_after_turns": 12,
            "end_model_visit_after_rejections": 3,
            "total_http_attempts_per_turn": 2,
            "connection_timeout_seconds": 10,
            "retain_history_up_to_bytes": 1024 * 1024,
            "retain_history_up_to_records": 48,
        },
        secrets=tuple(endpoint.spec.api_key for endpoint in endpoints),
    )
    return InputInterpreter(
        settings.new_interpreter,
        secrets=settings.diagnostic_secrets,
        on_endpoint_failure=on_endpoint_failure,
    )
