"""Bounded private operator evidence without arbitrary payloads or exception text.

Graph traversal ports SECS 7356c354368f2355d3ab5cef00cf48c67cea9c2c,
src/secs_inference/provider/diagnostics.py::exception_evidence. NMRNet adds its
actual owner fields, separate cause/context edges and admitted worker diagnostics.
This is an operator projection, never an API failure or a molecular result.
"""

from tools.container_guard import require_container

require_container()

import asyncio
import hashlib
import json
import re

from nmr_diagnostics import DiagnosticSnapshot, Sensitive, Sensitivity

from nmrnet_inference.predict import MAX_ATOMS, MAX_GEOMETRIES
from nmrnet_provider.config import ConfigurationRejected
from nmrnet_provider.input_geometry import InputRejected
from nmrnet_provider.input_preparation import InputSelectionTimeLimit, InputWorkerCallLimit, PreparationRetirementFailed
from nmrnet_provider.interpreter import ModelReportedInputProblem
from nmrnet_provider.result import ResultRejected

from nmrnet_provider.session import (
    PreparationEvidenceFailed,
    ResultAssemblyFailed,
    SessionRetirementFailed,
)

from nmrnet_provider.smiles import ConformerShortfall
from nmrnet_provider.smiles_protocol import ConformerOutputLimit
from nmrnet_provider.worker_protocol import WorkerResultRejected
from nmrnet_provider.worker_protocol import WorkerProtocolError
from provider_core.attempt_record import ProtectedEvidence
from provider_core.diagnostics import DiagnosticOutputRefused
from provider_core.diagnostics import failure_evidence as core_failure_evidence
from provider_core.failure_projection import owned_details as core_owned_details
from provider_core.failure_projection import owned_relationships as core_owned_relationships

# Private result summaries project at most this many interpreter diagnostic entries.
# repo-check: allow-module-constant
_MAX_FAILURE_NODES = 64


def _owned_relationships(error):
    """Combine protected core edges with NMRNet's scientific/resource owners."""
    yield from core_owned_relationships(error)
    kind = type(error)

    if kind in (SessionRetirementFailed, PreparationRetirementFailed):
        for (operation, cause) in error.failures:
            yield (operation, cause)

    if kind in (ConfigurationRejected, PreparationRetirementFailed, InputSelectionTimeLimit):
        yield ("owned cause", error.cause)

    if kind is ConfigurationRejected:
        for cause in error.cleanup_failures:
            yield ("independent cleanup", cause)

    if kind in (PreparationRetirementFailed, SessionRetirementFailed):
        yield ("interruption cause", error.interruption_cause)

    if kind is PreparationEvidenceFailed:
        yield ("preparation failure", error.preparation_failure)

        for diagnostic in error.interpreter_diagnostics:
            yield ("interpreter diagnostic", diagnostic)


def _safe_owner_details(error):
    # Core supplies protected owner facts; this reporter still redacts every
    # string before bounds and adds only NMRNet's reviewed scientific summaries.
    core_details = core_owned_details(error)

    if core_details:
        return core_details

    if type(error) not in (
        DiagnosticOutputRefused,
        ConfigurationRejected,
        PreparationRetirementFailed,
        SessionRetirementFailed,
        PreparationEvidenceFailed,
        ResultAssemblyFailed,
        ResultRejected,
        ConformerShortfall,
        ConformerOutputLimit,
        ModelReportedInputProblem,
        WorkerResultRejected,
        WorkerProtocolError,
        InputRejected,
        InputWorkerCallLimit,
        InputSelectionTimeLimit,
    ):
        return {}

    details = {"message": str(error)}

    if type(error) is InputWorkerCallLimit:
        details.update(maximum_calls=error.maximum_calls, calls_started=error.calls_started)

    if type(error) is InputSelectionTimeLimit:
        details["seconds"] = error.seconds

    if type(error) is ModelReportedInputProblem:
        details.update(issue=error.issue, independently_verified=False)

    if type(error) is ConformerOutputLimit:
        details.update(requested_count=error.requested_count, actual_count=error.actual_count)

    return details


def _received_result_summary(error, text):
    summary = {"complete_payload_in_report": False, "prediction_values_in_report": False}
    result = error.worker_result
    summary["batch_is_tuple"] = (type(result) is tuple)

    if type(result) in (tuple, list):
        summary.update(received_geometry_count=len(result), omitted_geometry_count=max(0, len(result) - MAX_GEOMETRIES))
        geometries = []

        for (index, outcome) in enumerate(result[:MAX_GEOMETRIES]):
            item = {"geometry_index": index, "outcome_is_object": type(outcome) is dict}

            if type(outcome) is dict:
                digest = outcome.get("request_sha256")

                if (type(digest) is str) and re.fullmatch(r"[0-9a-f]{64}", digest):
                    item["request_sha256"] = text(digest, 64)

                prediction = outcome.get("prediction")
                item["prediction_is_object"] = (type(prediction) is dict)

                if type(prediction) is dict:
                    item["unit_is_ppm"] = (type(prediction.get("unit")) is str) and (prediction["unit"] == "ppm")
                    rows = prediction.get("predictions")
                    item["prediction_rows_are_list"] = (type(rows) is list)

                    if type(rows) is list:
                        item.update(
                            prediction_row_count=len(rows),
                            omitted_prediction_row_count=max(0, len(rows) - MAX_ATOMS)
                        )

                        item["inspected_prediction_row_count"] = min(len(rows), MAX_ATOMS)

                        item["malformed_inspected_prediction_row_shape_count"] = sum(
                            ((type(row) is not dict) or (set(row) != {"atom_index", "element", "shift_ppm"}))
                            for row in rows[:MAX_ATOMS]
                        )

            geometries.append(item)

        summary["geometries"] = geometries

    identity = error.prepared_identity

    if type(identity) is ProtectedEvidence:
        summary["prepared_identity"] = {
            "schema_id": text(identity.schema_id, 1024),
            "byte_length": len(identity.content),
            "sha256": text(hashlib.sha256(identity.content).hexdigest(), 64),
        }

    return summary


def _source_diagnostic(window):
    """Classify the existing redacted native window without replacing its bytes."""
    head = Sensitive(Sensitive((window["head"][:2048], window["head"][2048:]), Sensitivity.INPUT), Sensitivity.EXTERNAL)
    tail = Sensitive(Sensitive((window["tail"][:2048], window["tail"][2048:]), Sensitivity.INPUT), Sensitivity.EXTERNAL)
    omitted_characters = Sensitive(window["omitted_characters"], Sensitivity.OPERATOR)

    return DiagnosticSnapshot.from_message(t"Native source window: {head=}; {tail=}; {omitted_characters=}")


def _preparation_summary(document, text, diagnostic_window):
    summary = {"complete_payload_in_report": False, "document_is_object": type(document) is dict}
    source_diagnostics = {}

    if type(document) is not dict:
        return (summary, source_diagnostics)

    fingerprint = document.get("input_fingerprint")

    if (type(fingerprint) is str) and re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", fingerprint):
        summary["input_fingerprint"] = text(fingerprint, 71)

    reservation = document.get("scientific_evidence_reservation")
    source = reservation if type(reservation) is dict else document

    if type(source.get("geometries")) is list:
        summary["geometry_count"] = len(source["geometries"])

    for (field, container, key) in (
        ("diagnostic", document, "diagnostic"),
        ("generation_diagnostic", document.get("generation_failure"), "diagnostic"),
        ("model_report_explanation", document.get("model_report"), "explanation"),
    ):
        if (type(container) is dict) and (type(container.get(key)) is str):
            diagnostic = _source_diagnostic(diagnostic_window(container[key]))
            summary[field] = {"diagnostic_ref": diagnostic.occurrence}
            source_diagnostics[field] = diagnostic

            if field == "model_report_explanation":
                summary["independently_verified"] = False

    for field in ("preparation_diagnostics", "interpreter_diagnostics"):
        entries = source.get(field)

        if type(entries) is not list:
            continue

        maximum = MAX_GEOMETRIES if field == "preparation_diagnostics" else _MAX_FAILURE_NODES
        summary[field + "_count"] = len(entries)
        summary[field + "_omitted_count"] = max(0, len(entries) - maximum)
        projected = []

        for (index, entry) in enumerate(entries[:maximum]):
            item = {"entry_is_object": type(entry) is dict}

            if type(entry) is dict:
                if field == "preparation_diagnostics":
                    diagnostic = entry.get("diagnostic")
                else:
                    # Matching typed snapshots are separate causal edges.
                    # Rendering private codec bytes would erase their labels.
                    diagnostic = None

                    for name in ("endpoint_index", "turn_index"):
                        if (type(entry.get(name)) is int) and (0 <= entry[name] <= (2**53 - 1)):
                            item[name] = entry[name]

                if type(diagnostic) is str:
                    captured = _source_diagnostic(diagnostic_window(diagnostic))
                    item["diagnostic_ref"] = captured.occurrence
                    source_diagnostics[f"preparation_diagnostic_{index}"] = captured

            projected.append(item)

        summary[field] = projected

    return (summary, source_diagnostics)


def _describe_scientific_owner(current, text, diagnostic_window):
    evidence = _safe_owner_details(current)

    if type(current) is asyncio.IncompleteReadError:
        evidence["incomplete_read"] = {"received_bytes": len(current.partial), "expected_bytes": current.expected}

    if type(current) is WorkerResultRejected:
        encoded = current.diagnostic.encode("utf-8")

        evidence["worker_reply"] = {
            "diagnostic_sha256": hashlib.sha256(encoded).hexdigest(),
            "diagnostic_utf8_bytes": len(encoded),
        }

    if (type(current) is InputRejected) and (current.diagnostic is not None):
        evidence["input_rejection_diagnostic"] = _source_diagnostic(diagnostic_window(current.diagnostic))

    if type(current) is ConformerShortfall:
        evidence["conformer_generation_diagnostic"] = _source_diagnostic(diagnostic_window(current.partial.diagnostic))

    if type(current) is ConformerOutputLimit:
        # This field contains the serialized native reply. Project only
        # diagnostic text, keeping coordinates and provenance with their
        # existing scientific evidence owner.
        evidence["conformer_generation_diagnostic"] = _source_diagnostic(
            diagnostic_window(json.loads(current.diagnostic)["diagnostic"])
        )

    if type(current) is ModelReportedInputProblem:
        evidence["model_reported_explanation"] = _source_diagnostic(diagnostic_window(current.explanation))

    if type(current) is ResultAssemblyFailed:
        evidence["received_scientific_evidence"] = _received_result_summary(current, text)

    if type(current) is PreparationEvidenceFailed:
        (summary, source_diagnostics) = _preparation_summary(current.document, text, diagnostic_window)
        evidence["unretained_preparation_evidence"] = summary

        evidence.update(source_diagnostics)

    return evidence


def failure_evidence(error, *, secrets, reporting=None):
    """Render the shared protected graph with NMRNet's scientific projections."""

    return core_failure_evidence(
        error,
        secrets=secrets,
        reporting=reporting,
        describe_owner=_describe_scientific_owner,
        owner_relationships=_owned_relationships,
    )
