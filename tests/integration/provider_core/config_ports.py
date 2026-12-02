"""Explicit disposable startup files; their credentials have no deployed authority."""

import json
import os
from pathlib import Path

from tests.fakes.credential import document, encoded


def ca_line(path):
    # silent-defaults: allow-contract -- An absent fixture CA omits the optional TOML field; supplied paths are serialized explicitly.
    return "" if path is None else "ca_file = " + json.dumps(str(path)) + "\n"


def execution_source_files(root):
    """Actual source files and explicit names, with no observation handoff files."""
    root = Path(root) / "execution-sources"
    (root / "tools").mkdir(parents=True, mode=0o700)
    (root / "requirements").mkdir(mode=0o700)
    names = ("requirements/inference.lock", "tools/reader.py", "tools/worker.py")
    for name, content in zip(names, (b"lock entry\n" * 10000, b"reader source\n", b"worker source\n"), strict=True):
        (root / name).write_bytes(content)
    return root, names


class ConfigFiles:
    # silent-defaults: allow-contract -- Author a valid disposable configuration with inert example origins and two live slots; tests replace origins, trust and capacity for their scenario.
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
        maximum_live_attempts=2,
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
        self.raw = f"""schema_id = "nmrnet.provider.runtime_config.v4"

[api]
origin = {json.dumps(api_origin)}
profile = "dev-local"
topology = "dev-local"
provider_ref = "provider:example"
credential_file = {json.dumps(str(self.credential))}
exchange_seconds = 2
retirement_seconds = 1
{ca}
[scientific_retry]
max_retries = 0

[interpreter]
directory = {json.dumps(str(self.endpoint_directory))}
timeout_seconds = 6
[uploads]
store_origin = {json.dumps(store_origin)}
per_source_bytes = 1048576
total_bytes = 2097152
requests = 8
seconds = 10
exchange_seconds = 2
retirement_seconds = 1
{store_ca}
[preparation]
seed = 17
max_iterations = 200
timeout_seconds = 1
generation_seconds = 5
max_worker_calls = 2
seconds = 45

[lifecycle]
consumer_id = "lane:fixture"
generation_id = "generation:stable-fixture"
lifetime_root = {json.dumps(str(self.state))}
maximum_live_attempts = {maximum_live_attempts}
maximum_control_bytes = 262144
maximum_pending_terminal_bytes = 4194304
start_replays = 1
start_seconds = 90
allowed_job_states = ["open"]
poll_seconds = 0.2
task_settle_seconds = 1
observation_gap_seconds = 30

[delivery]
socket_path = {json.dumps(str(self.root / "delivery/http.sock"))}
socket_group_id = {socket_group_id}
retry_initial_seconds = 0.01
retry_max_seconds = 0.1

[service]
display_name = "NMRNet local fixture"
description = "NMRNet coordinate shifts"
page_size = 1
maximum_pages = 2
idle_seconds = 0.2
api_backoff_max_seconds = 30
hello_seconds = 2
drain_seconds = 1
settle_seconds = 5
allocation_seconds = 30
prediction_seconds = 90
source_seconds = 10
""".encode()
        self.write(self.raw)

    def write(self, raw):
        self.path.write_bytes(raw)
        self.path.chmod(0o600)
