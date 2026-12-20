"""Explicit disposable startup files; their credentials have no deployed authority."""

import json
import os
from pathlib import Path

from tests.fakes.credential import document, encoded


def ca_line(path):
    # silent-defaults: allow-contract -- An absent fixture CA omits the optional TOML field; supplied paths are serialized explicitly.
    return "" if path is None else "ca_file = " + json.dumps(str(path)) + "\n"


class ConfigFiles:
    # silent-defaults: allow-contract -- Author disposable example origins; tests explicitly replace trust and byte capacities for their scenario.
    def __init__(
        self,
        root,
        *,
        api_origin="https://api.example",
        model_origin="https://model.example",
        store_origin="https://store.example",
        ca_file=None,
        model_ca_file=None,
        store_ca_file=None,
        socket_group_id=None,
    ):
        self.root = Path(root)

        if socket_group_id is None:
            socket_group_id = os.getegid()

        self.credential = self.root / "signing.private.json"
        self.endpoint_directory = self.root / "interpreter.d"

        self.endpoint_directory.mkdir(mode=0o700, exist_ok=True)
        self.key = self.endpoint_directory / "interpreter.key"
        self.path = self.root / "provider.toml"
        self.state = self.root / "state"

        self.credential.write_bytes(encoded(document()))
        self.credential.chmod(0o600)
        self.key.write_bytes(b"PRIVATE_MODEL_KEY\n")
        self.key.chmod(0o600)
        ca = ca_line(ca_file)
        selected_model_ca = ca_file if model_ca_file is None else model_ca_file
        model_ca = ""

        if selected_model_ca is not None:
            sibling = self.endpoint_directory / "model-ca.pem"

            if Path(selected_model_ca).exists():
                sibling.write_bytes(Path(selected_model_ca).read_bytes())

            model_ca = ca_line(sibling.name)

        store_ca = ca if store_ca_file is None else ca_line(store_ca_file)
        self.endpoint = self.endpoint_directory / "00-primary.toml"

        self.endpoint.write_text(f"""url = {json.dumps(model_origin + "/chat")}
model = "fixture-model"
key_file = {json.dumps(self.key.name)}
{model_ca}""")

        self.endpoint.chmod(0o600)

        self.raw = f"""[logging]
level = "WARNING"
[logging.namespaces]
nmrnet_provider = "INFO"
nmrnet_inference = "INFO"
"provider_core.runner" = "INFO"
[diagnostics]
operator = ["public", "input", "operator"]
job = ["public", "input"]
model = ["public", "input"]
[api]
origin = {json.dumps(api_origin)}
profile = "dev-local"
topology = "dev-local"
provider_ref = "provider:example"
credential_file = {json.dumps(str(self.credential))}
exchange_seconds = 2
retirement_seconds = 1
{ca}
[interpreter]
directory = {json.dumps(str(self.endpoint_directory))}
[interpreter.policy]
interpretation_budget_seconds = 6
reject_combined_messages_and_tools_over_bytes = 65536
end_model_visit_after_turns = 12
end_model_visit_after_rejections = 3
total_http_attempts_per_turn = 2
connection_timeout_seconds = 10
retain_history_up_to_bytes = 1048576
retain_history_up_to_records = 48

[interpreter.transport]
retirement_seconds = 5
request_bytes = 65536
response_bytes = 262144
error_response_bytes = 262144
[uploads]
store_origin = {json.dumps(store_origin)}
per_source_bytes = 1048576
total_bytes = 2097152
requests = 8
recovery_attempts = 3
seconds = 10
exchange_seconds = 2
retirement_seconds = 1
{store_ca}
[preparation]
seed = 17
max_iterations = 200
max_geometries = 16
max_atoms = 128
seconds_per_conformer = 1
worker_overhead_seconds = 5
max_worker_calls = 2
max_upload_members = 4096
max_upload_listing_bytes = 16384
seconds = 45

[lifecycle]
consumer_id = "lane:fixture"
generation_id = "generation:stable-fixture"
lifetime_root = {json.dumps(str(self.state))}

[delivery]
socket_path = {json.dumps(str(self.root / "delivery/http.sock"))}
socket_group_id = {socket_group_id}

[service]
maximum_preparations = 1
maximum_terminal_bytes = 2097152
display_name = "NMRNet local fixture"
description = "NMRNet coordinate shifts"
allocation_seconds = 30
prediction_seconds = 90
source_seconds = 10

[service.limits]
maximum_attempts = 1
maximum_control_bytes = 262144
maximum_pending_terminal_bytes = 4194304
maximum_input_bytes = 16777216

[service.policy]
feed_seconds = 0.2
hello_seconds = 2
observation_seconds = 0.2
recovery_seconds = 30
retry_max_seconds = 30
settle_seconds = 5
start_window_seconds = 90
start_maximum_replays = 1
discovery_page_size = 50

[execution.host]
control_exchange_seconds = 2.0
""".encode()

        self.write(self.raw)

    def write(self, raw):
        self.path.write_bytes(raw)
        self.path.chmod(0o600)
