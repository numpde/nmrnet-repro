"""Observe fixed selected-model input decisions without API Jobs or science.

The cases are local authored instructions and inert attachment metadata. The
real InputInterpreter either reports an ambiguity or chooses Upload arguments.
This owner supplies no preparation feedback that could coach a later decision.
Existing config, chat, interpretation and private process-report owners retain
their admission, byte limits, redaction and connection-retirement responsibilities.
"""

from provider_core.container_guard import require_container

require_container()

import argparse
import asyncio
import hashlib
import json
import math
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import create_autospec

from nmrnet_provider.config import ConfigurationRejected, load_provider_config
from nmrnet_provider.geometry_protocol import require_read_options
from nmrnet_provider.interpreter import InputInterpreter, InterpreterEvidence, ModelReportedInputProblem
from nmrnet_provider.process_reports import failure_evidence
from provider_core.chat import ChatEndpoint
from provider_core.diagnostics import operator_redactor
from provider_core.interpreter import EndpointFactory, InterpretationFailed, ModelReportedInterpretationProblem
from provider_core.interpreter_settings import InterpreterSettings
from provider_core.process_signals import termination_signals
from provider_core.transport import HttpTransport, require_unix_socket_path
from provider_core.uploads import UploadInputRejected
from provider_core.validation.upstream.nmr.v1.job_input import INPUT_SCHEMA, FeedInputFacts, VerifiedJobInput
from provider_core.validation.upstream.nmr.v1.upload_response import UploadMember, UploadSet


def _encoded(document):
    return (
        json.dumps(document, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("ascii")


_CASE_COUNTS = {"ambiguity": 4, "formats": 3}


def batch_budget(settings, *, probe):
    """Cover every admitted turn, its close, and a final retirement per case.

    ChatEndpoint.complete includes connection close; a timed-out operation can
    also consume an outer retirement. Held cleanup still requires exact host
    retirement, rather than treating either elapsed budget as cleanup success.
    """
    endpoint = settings.endpoints[0]

    try:
        seconds = math.ceil(_CASE_COUNTS[probe] * (settings.timeout_seconds + endpoint.retirement_seconds) + 60)
    except (ValueError, OverflowError) as cause:
        raise ConfigurationRejected(
            "the selected interpreter batch must fit finite elapsed seconds.",
            cause=cause
        ) from None

    if not (1 <= seconds <= 999979):
        raise ConfigurationRejected("the selected interpreter batch exceeds the finite host clock range.")

    return {"process_seconds": seconds, "host_seconds": seconds + 20}


def admit_selection(configuration, *, proxy_socket, probe):
    """Admit the sole route before reading the full provider startup configuration.

    Full admission includes the signer; this probe never constructs an API
    client or passes that credential to the selected interpreter.
    """
    require_unix_socket_path(proxy_socket)
    config = load_provider_config(configuration)
    settings = config.interpreter

    if len(settings.endpoints) != 1:
        raise ConfigurationRejected("the fixed interpreter probe requires exactly one selected endpoint.")

    endpoint = replace(settings.endpoints[0], proxy_socket=proxy_socket)
    settings = replace(settings, endpoints=(endpoint,))

    profile = {
        "proxy_socket": proxy_socket,
        "configuration_sha256": config.source_sha256,
        "endpoint": json.loads(
            ChatEndpoint(
                endpoint.spec,
                transport=None,
                request_bytes=endpoint.request_bytes,
                response_bytes=endpoint.response_bytes,
            ).identity
        ),
        "timeout_seconds": settings.timeout_seconds,
        "request_bytes": endpoint.request_bytes,
        "response_bytes": endpoint.response_bytes,
        "retirement_seconds": endpoint.retirement_seconds,
        "probe": probe,
        "case_count": _CASE_COUNTS[probe],
        **batch_budget(settings, probe=probe),
    }

    return (settings, profile)


def load_cases(path, *, probe):
    """Read the bounded reviewed fixture; its hash accompanies every decision."""

    # This public source fixture has a read-only source grant, rather than a
    # private startup-file grant. Its checkout's ambient group mode is unrelated
    # to credential admission; retain the finite read without imposing that mode.
    with path.open("rb") as source:
        raw = source.read(65537)

    if len(raw) > 65536:
        raise ConfigurationRejected("the authored interpreter fixture must fit 65536 bytes.")

    try:
        document = json.loads(raw)
    except (UnicodeError, ValueError) as cause:
        raise ConfigurationRejected(
            "the authored interpreter fixture must contain valid UTF-8 JSON.",
            cause=cause
        ) from None

    fields = {"id", "expected_issue", "specification", "attachment"}

    if probe == "formats":
        fields = {
            "id",
            "filename",
            "byte_length",
            "sha256",
            "source_format",
            "source_unit",
            "selection",
            "specification",
        }

    if (
        (type(document) is not dict) or
        ("cases" not in document) or
        (type(document["cases"]) is not list) or
        any(
            ((type(case) is not dict) or (set(case) != fields))
            for case in document["cases"]
        )
    ):
        raise ConfigurationRejected("the authored interpreter fixture must contain complete local cases for this probe.")

    cases = document["cases"]

    if (len(cases) != _CASE_COUNTS[probe]) or (len({case["id"] for case in cases}) != _CASE_COUNTS[probe]):
        raise ConfigurationRejected("the interpreter fixture has the wrong number of distinct authored cases.")

    return cases


class _InspectionOnly:
    """Expose authored metadata and fail immediately at every preparation boundary."""

    def __init__(self, instructions, case):
        (self.instructions, self.case) = (instructions, case)
        self.preparation_attempts = []
        self.interpreter_diagnostics = None

    def retain_interpreter_diagnostics(self, content):
        if type(content) is not InterpreterEvidence:
            raise TypeError("Interpreter diagnostics require their typed snapshots and immutable private record.")

        self.interpreter_diagnostics = content

    async def inspect(self):
        members = ()

        if self.case["attachment"]:
            members = (
                UploadMember(
                    "upload:sha256:" + "1" * 64,
                    "mixed_records.xyz; two XYZ records; coordinates in angstrom",
                    512,
                    "sha256:" + "2" * 64,
                ),
            )

        return UploadSet(self.instructions.job_ref, members)

    async def inspect_upload(self, upload_ref):
        """Return authored direct-file metadata without acquiring or parsing bytes.

        Each fixed attachment describes a direct-file Upload. Hash and declared
        length remain authored metadata, not observed transfer evidence.
        No record contents or expected problem category are supplied to the model.
        """
        observed = await self.inspect()
        member = next((entry for entry in observed.members if entry.upload_ref == upload_ref), None)

        if member is None:
            raise UploadInputRejected("selected Upload is not listed for this Job; inspect and select a listed Upload")

        return {
            "job_ref": observed.job_ref,
            "upload_ref": member.upload_ref,
            "byte_length": member.byte_length,
            "content_hash": member.content_hash,
            "container": "direct",
            "members": [],
        }

    def _forbidden(self, name):
        self.preparation_attempts.append(name)
        raise RuntimeError("The interpreter probe called an unsupported preparation tool; no preparation or scientific work was performed.")

    async def prepare_smiles(self, **_arguments):
        self._forbidden("prepare_smiles")

    async def prepare_pasted(self, **_arguments):
        self._forbidden("prepare_pasted")

    async def prepare_upload(self, **_arguments):
        self._forbidden("prepare_upload")


class _FormatChoiceRejected(RuntimeError):
    """Code-owned comparison guidance, retained separately from model arguments."""


class _FormatChoiceOnly(_InspectionOnly):
    """Capture terminal Upload arguments; return no geometry or prepared handle.

    InputInterpreter ends the conversation when prepare_upload returns. Nothing
    is sent back to coach another choice. Check the captured arguments afterwards,
    using the real reader's pre-resource predicate without executing the reader.
    """

    def __init__(self, instructions, case):
        super().__init__(instructions, case)
        self.arguments = None

    async def inspect(self):
        return UploadSet(
            self.instructions.job_ref,
            (
                UploadMember(
                    "upload:sha256:" + "1" * 64,
                    self.case["filename"],
                    self.case["byte_length"],
                    "sha256:" + self.case["sha256"],
                ),
            ),
        )

    async def prepare_upload(self, **arguments):
        self.preparation_attempts.append("prepare_upload")
        self.arguments = _encoded(arguments)

    def require_choice(self):
        if self.arguments is None:
            raise _FormatChoiceRejected("The interpreter did not choose the attached file through prepare_upload.")

        arguments = json.loads(self.arguments)
        selection = arguments["selection"]

        if type(selection) is list:
            selection = tuple(selection)

        require_read_options(
            arguments["source_format"],
            arguments["source_unit"],
            selection,
            arguments.get("alternate_location")
        )

        # models.pdb has only blank alternate sites. _selected_rows in pdb.py
        # preserves those rows with any admitted label; don't reject an option
        # that changes no selected atom. Other formats require None above.
        if (
            (arguments["upload_ref"] != ("upload:sha256:" + "1" * 64)) or
            (arguments["source_format"] != self.case["source_format"]) or
            (arguments["source_unit"] != self.case["source_unit"]) or
            (arguments["selection"] != self.case["selection"]) or
            (arguments.get("member") is not None)
        ):
            raise _FormatChoiceRejected("The observed Upload choice differs from the authored file, format, units or record order.")


class _ProblemOnlyInterpreter(InputInterpreter):
    """Reject preparation names before argument feedback can coach a retry.

    The production prompt and tool declarations stay unchanged. Raw malformed
    JSON remains with the core parser; corrected conversations cannot qualify.
    """

    async def _dispatch(self, capability, name, arguments):
        if name in ("prepare_smiles", "prepare_pasted", "prepare_upload"):
            capability._forbidden(name)

        return await super()._dispatch(capability, name, arguments)


async def _hold():
    while True:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # A subsequent signal cannot release the original unresolved owner.
            continue


async def run_batch(settings, cases, *, output, configuration_sha256, probe):
    """Run each fixed case once and stop at the first refusal or operational error."""
    secrets = (settings.endpoints[0].spec.api_key,)
    passed = 0

    for case in cases:
        raw = case["specification"].encode("utf-8")

        instructions = VerifiedJobInput(
            FeedInputFacts(
                "job:" + probe + "-" + case["id"],
                INPUT_SCHEMA,
                "sha256:" + hashlib.sha256(raw).hexdigest(),
                len(raw)
            ),
            raw,
        )

        capability = (
            _FormatChoiceOnly(instructions, case) if probe == "formats" else _InspectionOnly(instructions, case)
        )

        endpoint = settings.endpoints[0]

        carrier = ChatEndpoint(
            endpoint.spec,
            transport=HttpTransport(
                trust=endpoint.trust,
                proxy_socket=endpoint.proxy_socket,
                exchange_seconds=settings.timeout_seconds,
                retirement_seconds=endpoint.retirement_seconds,
            ),
            request_bytes=endpoint.request_bytes,
            response_bytes=endpoint.response_bytes,
        )

        interpreter = InputInterpreter if probe == "formats" else _ProblemOnlyInterpreter

        conversation_settings = InterpreterSettings(
            (create_autospec(EndpointFactory, instance=True, return_value=carrier),),
            policy={
                "interpretation_budget_seconds": settings.timeout_seconds,
                "reject_combined_messages_and_tools_over_bytes": 60000,
                "end_model_visit_after_turns": 12,
                "end_model_visit_after_rejections": 3,
                "total_http_attempts_per_turn": 2,
                "connection_timeout_seconds": 10,
                "retain_history_up_to_bytes": 1024 * 1024,
                "retain_history_up_to_records": 48,
            },
            secrets=secrets,
        )

        chooser = interpreter(conversation_settings.new_interpreter, secrets=secrets)

        observed = {
            "case_id": case["id"],
            "configuration_sha256": configuration_sha256,
            "case_sha256": hashlib.sha256(_encoded(case)).hexdigest(),
            "input_fingerprint": instructions.identity.input_fingerprint,
            "input_byte_length": len(raw),
            "authenticated_api_job": False,
            "attachment_metadata_authored": (probe == "formats") or case["attachment"],
            "independently_verified": False,
        }

        if probe == "formats":
            observed.update(evidence_scope="prepare_upload_arguments", scientific_preparation_performed=False)
        else:
            observed["expected_issue"] = case["expected_issue"]

        failures = []

        try:
            interpretation = await chooser.run(instructions, capability)

            if probe == "formats":
                observed["interpretation"] = json.loads(interpretation)

                capability.require_choice()
            else:
                failures.append(
                    ("model decision", RuntimeError("The model did not report the authored input problem."))
                )
        except _FormatChoiceRejected as cause:
            observed["choice_refusal"] = str(cause)

            failures.append(("model argument choice", cause))
        except InterpretationFailed as exhausted:
            reports = [
                cause.__cause__
                for (_, cause) in exhausted.failures
                if
                isinstance(cause, ModelReportedInterpretationProblem) and
                isinstance(cause.__cause__, ModelReportedInputProblem)
            ]

            if not reports:
                failures.append(("input interpretation", exhausted))
            else:
                report = reports[-1]

                observed.update(
                    issue=report.issue,
                    guidance=str(report),
                    explanation=report.explanation,
                    interpretation={
                        "outcome": "model_reported_input_problem",
                        "corrections": len(exhausted.correction_failures),
                    },
                )

                if (probe == "formats") or (report.issue != case["expected_issue"]):
                    failures.append(
                        (
                            "model decision",
                            RuntimeError("The model reported a different category from the authored case."),
                        )
                    )

                if exhausted.correction_failures:
                    failures.append(
                        (
                            "model decision",
                            RuntimeError("A corrected conversation does not qualify an uncoached ambiguity decision."),
                        )
                    )
        except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
            failures.append(("input interpretation", cause))
        finally:
            retirement = asyncio.create_task(chooser.retire())

            while not retirement.done():
                try:
                    await asyncio.shield(retirement)
                except asyncio.CancelledError as cause:
                    failures.append(("batch interruption during model retirement", cause))
                except (Exception, BaseExceptionGroup):
                    # The original task below retains the exact cleanup cause.
                    break

            try:
                retirement.result()
            except (Exception, asyncio.CancelledError, BaseExceptionGroup) as cause:
                failures.append(("model connection retirement", cause))

            observed["preparation_attempts"] = capability.preparation_attempts

            if (probe == "formats") and (capability.arguments is not None):
                observed["tool_arguments_json"] = operator_redactor(secrets=secrets)(
                    capability.arguments.decode("ascii")
                )

            if capability.interpreter_diagnostics is not None:
                observed["interpreter_diagnostics"] = json.loads(capability.interpreter_diagnostics.content)

            observed["passed"] = (not failures) and ((probe == "formats") or (not capability.preparation_attempts))
            observed["requires_host_retirement"] = not chooser.retirement_confirmed

            if failures:
                observed["failures"] = [
                    {"operation": operation, "failure": failure_evidence(cause, secrets=secrets)}
                    for (operation, cause) in failures
                ]

            try:
                (output / (case["id"] + ".json")).write_bytes(_encoded(observed))
            finally:
                if not chooser.retirement_confirmed:
                    await _hold()

        if not observed["passed"]:
            break

        passed += 1

    (output / "result.json").write_bytes(
        _encoded(
            {
                "passed": passed == _CASE_COUNTS[probe],
                "cases_passed": passed,
                "authenticated_api_jobs": False,
                "scientific_work_performed": False,
                # silent-defaults: allow-contract -- The formats probe records upload-argument choices; the ambiguity probe records input-problem decisions.
                "evidence_scope": "prepare_upload_arguments" if probe == "formats" else "input_problem_decisions",
            }
        ),
    )

    # silent-defaults: allow-contract -- Return 0 when the passed count equals the selected probe's count, and 1 otherwise; load_cases admits that fixed count.
    return 0 if passed == _CASE_COUNTS[probe] else 1


async def _run_signalled(operation):
    """Let SDK signals cancel once while the probe settles its endpoint."""
    task = asyncio.current_task()

    def stop():
        if not task.cancelling():
            task.cancel()

    with termination_signals(stop):
        return await operation


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--probe", choices=tuple(_CASE_COUNTS), required=True)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--proxy-socket", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--cases", required=True, type=Path)
    args = parser.parse_args()

    args.output.mkdir(mode=0o700, parents=False, exist_ok=False)
    secrets = ()

    try:
        (settings, profile) = admit_selection(args.config, proxy_socket=args.proxy_socket, probe=args.probe)
        secrets = (settings.endpoints[0].spec.api_key,)

        (args.output / "profile.json").write_bytes(_encoded(profile))

        async def run():
            async with asyncio.timeout(profile["process_seconds"]):
                return await run_batch(
                    settings,
                    load_cases(args.cases, probe=args.probe),
                    output=args.output,
                    configuration_sha256=profile["configuration_sha256"],
                    probe=args.probe,
                )

        return asyncio.run(_run_signalled(run()))
    except (Exception, asyncio.CancelledError) as cause:
        sys.stderr.write(json.dumps(failure_evidence(cause, secrets=secrets)) + "\n")

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
