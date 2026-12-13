"""Scripted model decisions for offline probe mechanics, never semantic evidence."""

from dataclasses import replace
from types import SimpleNamespace

from tests.fakes.conversation import call, endpoint
from tests.integration.nmrnet.config_ports import ConfigFiles

from nmrnet_provider.config import load_provider_config


def settings(root):
    files = selected_files(root)
    interpreter = load_provider_config(files.path).interpreter
    return replace(interpreter, endpoints=(replace(interpreter.endpoints[0], proxy_socket="/fixture/interpreter.sock"),))


# silent-defaults: allow-contract -- The baseline reports a problem without preparation; opted-in preparation uses SMILES unless the scenario selects another tool.
def scripted_carrier(case, *, issue=None, prepare=False, prepare_name="prepare_smiles", prepare_arguments=None, operational=None):
    issue = case["expected_issue"] if issue is None else issue
    replies = []
    if case["attachment"] and not prepare:
        replies.append(call("inspect", "inspect_uploads", {}))
        replies.append(call("source", "inspect_upload", {"upload_ref": "upload:sha256:" + "1" * 64}))
    if prepare:
        if prepare_arguments is None:
            prepare_arguments = {"smiles": "CCl", "requested_count": 1}
        replies.append(call("prepare", prepare_name, prepare_arguments))
    replies.append(
        call(
            "report",
            "report_interpretation_problem",
            {"issue": issue, "message": "Useful private explanation. Bearer DISTINCT_REPORT_CANARY"},
        )
    )
    carrier = endpoint("authored", *replies)
    carrier.spec = SimpleNamespace(api_key="PRIVATE_PROBE_KEY")
    if operational is not None:
        carrier.complete.side_effect = operational
    return carrier


def format_carrier(case, *, changes=None):
    """Fixed replies exercise argument capture, never real semantic judgment."""
    arguments = {
        "upload_ref": "upload:sha256:" + "1" * 64,
        "source_format": case["source_format"],
        "source_unit": case["source_unit"],
        "selection": case["selection"],
        "alternate_location": None,
    }
    if changes is not None:
        arguments.update(changes)
    carrier = endpoint(
        "authored",
        call("inspect", "inspect_uploads", {}),
        call("file", "inspect_upload", {"upload_ref": "upload:sha256:" + "1" * 64}),
        call("choose", "prepare_upload", arguments),
    )
    carrier.spec = SimpleNamespace(api_key="PRIVATE_PROBE_KEY")
    return carrier


def selected_files(root):
    """Use the same closed configuration and sibling keys as the provider."""
    files = ConfigFiles(root)
    files.key.write_bytes(b"PRIVATE_PROBE_KEY\n")
    files.write(files.raw.replace(b"interpretation_budget_seconds = 6", b"interpretation_budget_seconds = 45"))
    return files
