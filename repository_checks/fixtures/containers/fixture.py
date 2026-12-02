"""Provide isolated current-launcher copies and a finite offline engine double."""

from tools.container_guard import require_container

require_container()

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from repository_checks.fixtures.containers import engine_log
from repository_checks.quality.sources import ROOT
from tests.fixtures.image_outputs import image_output, publish_image
from tests.unit.wheel_pool_fixtures import locked, wheel
from make.bootstrap.acquisition.tools.work import allocate_run, complete_run

FIXTURES = ROOT / "repository_checks/fixtures/containers"


class LauncherFixture:
    def image_output(self):
        return image_output(self.root, "worker-cpu", "unix:///var/run/docker.sock")

    def __init__(self, root):
        self.root = root
        self.log = root / "engine.jsonl"
        self.log.mkdir()
        # Start with no containers exactly once. Later missing state is lost
        # proof, rather than permission to recreate an empty resource inventory.
        with (root / "containers.json").open("x") as registry:
            registry.write("{}\n")
        with (root / "acquisition-containers.json").open("x") as registry:
            registry.write("{}\n")
        self.scratch = set()
        (root / "tools").mkdir(parents=True)
        for name in (
            "container.sh",
            "core_image.sh",
            "docker.sh",
            "docker_client.sh",
            "user_namespace_map.sh",
            "check_git_inputs.sh",
            "inference_image.sh",
            "image_lifecycle.sh",
            "inference_inputs.sh",
            "wheelhouse_path.sh",
            "operator_guidance.sh",
            "worker_retirement.sh",
            "acquisition_interface.sh",
            "acquisition_run.sh",
            "acquisition_wheelhouse.sh",
            "wheelhouse_acquire.py",
            "git_inputs.sh",
            "git_metadata.sh",
            "packages.sh",
            "package_inputs.sh",
            "baseline.sh",
            "provider.sh",
        ):
            shutil.copyfile(ROOT / "tools" / name, root / "tools" / name)
        (root / "host").mkdir()
        (root / "make").mkdir()
        shutil.copytree(ROOT / "make/bootstrap", root / "make/bootstrap")
        shutil.copyfile(ROOT / "Makefile", root / "Makefile")
        for name in ("images.py",):
            shutil.copyfile(ROOT / "make" / name, root / "make" / name)
        shutil.copytree(ROOT / "containers", root / "containers")
        for name in ("container_guard.py", "artifacts.py", "wheelhouse.py", "build_unicore.py", "package_lock.py"):
            shutil.copyfile(ROOT / "tools" / name, root / "tools" / name)
        upstream = root / "NMRNetplusplus/uninmr"
        upstream.mkdir(parents=True)
        (upstream / "infer.py").write_bytes(b"pinned_source = 1\n")
        (root / "NMRNetplusplus/LICENSE").write_bytes(b"upstream license\n")
        # These are finite metadata-composition fixtures, not real Git object
        # stores. The real helper still validates topology and emits its actual
        # sanitized scaffold; test_git_inputs.py separately proves native Git.
        for database in (root / ".git", root / ".git/modules/nmrnet"):
            database.mkdir(parents=True)
            for directory in ("objects", "refs"):
                (database / directory).mkdir()
            (database / "HEAD").write_text("a" * 40 + "\n")
            (database / "config").write_text("[core]\nrepositoryformatversion = 0\nbare = false\n")
        (root / "NMRNetplusplus/.git").write_text("gitdir: ../.git/modules/nmrnet\n")
        for directory in ("tests", "repository_checks"):
            (root / directory).mkdir()
        (root / "bin").mkdir()
        for name, source in (
            ("docker", "docker.py"),
            ("git", "git.sh"),
            ("id", "id.sh"),
            ("stat", "stat.sh"),
            ("python3", "python.sh"),
        ):
            (root / "bin" / name).symlink_to(FIXTURES / source)
        shutil.copyfile(ROOT / "tools/wheelhouse.sh", root / "tools/wheelhouse.sh")
        (root / ".work/wheelhouse").mkdir(parents=True)
        (root / ".work/wheelhouse/.complete").write_text("{}\n")
        publish_image(root, "worker-cpu", "sha256:" + "b" * 64, "unix:///var/run/docker.sock")
        publish_image(root, "checker", "sha256:" + "b" * 64, "unix:///var/run/docker.sock")
        (root / "requirements").mkdir()
        for name in ("inference.in", "build.in", "unicore-source.json"):
            (root / "requirements" / name).write_text("fixture\n")
        (root / "requirements/inference.lock").write_text("fixture==1\n")
        for name in (
            "preparation.lock",
            "provider-core-install.lock",
            "provider-core-native-install.lock",
            "provider-core-assets.in",
            "nmr-input-install.lock",
            "nmr-input-assets.in",
            "wheelhouse-acquirer-assets.in",
            "wheelhouse-tool-assets.in",
        ):
            shutil.copyfile(ROOT / "requirements" / name, root / "requirements" / name)
        shutil.copyfile(ROOT / "requirements/provider-core-release.json", root / "requirements/provider-core-release.json")
        (root / "artifacts").mkdir()
        shutil.copyfile(ROOT / "artifacts/release.json", root / "artifacts/release.json")
        (root / "artifacts/nmrnet-source.paths").write_text("source_revision " + "a" * 40 + "\nLICENSE\nuninmr\n")
        manifest = "".join(
            hashlib.sha256((root / "NMRNetplusplus" / name).read_bytes()).hexdigest() + "  " + name + "\n"
            for name in ("LICENSE", "uninmr/infer.py")
        )
        (root / "artifacts/nmrnet-source.sha256").write_text(manifest)
        # The declaration now selects complete runtime package roots. Keep their
        # frozen leaves independently of the worktree mutations exercised below.
        for name in (root / "containers/inference/image-inputs.txt").read_text().splitlines():
            destination = root / name
            if destination.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if (ROOT / name).is_dir():
                shutil.copytree(ROOT / name, destination)
            else:
                shutil.copyfile(ROOT / name, destination)
        pool = root / ".work/wheelhouse"
        tool_pin = (root / "requirements/wheelhouse-tool-assets.in").read_text().splitlines()[-1]
        tool_name = tool_pin.split("#", 1)[0].rsplit("/", 1)[-1]
        tool = Path("/opt/checker-tools") / tool_name
        if hashlib.sha256(tool.read_bytes()).hexdigest() != tool_pin.rsplit("=", 1)[-1]:
            raise ValueError("Fixture streamer does not match the pinned released tool.")
        shutil.copyfile(tool, pool / tool_name)
        candidate = wheel(pool, "fixture", "1")
        for name in ("inference.lock", "provider-core-native-install.lock"):
            locked(root / "requirements" / name, [("fixture", "1", [candidate])])
        input_wheel = wheel(pool, "nmr-input", "0.2.5")
        locked(root / "requirements/nmr-input-install.lock", [("nmr-input", "0.2.5", [input_wheel])])
        archive = pool / ("Uni-Core-" + "a" * 40 + ".tar.gz")
        archive.write_bytes(b"synthetic source bytes")
        (root / "requirements/unicore-source.json").write_text(
            json.dumps(
                {
                    "name": "unicore",
                    "version": "0.0.1",
                    "commit": "a" * 40,
                    "url": "https://codeload.github.com/dptech-corp/Uni-Core/tar.gz/" + "a" * 40,
                    "size": archive.stat().st_size,
                    "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                }
            )
        )
        self.capture_committed_inputs()
        image_label_faults = {
            "NMRNET_FAKE_GEOMETRY_INPUTS",
            "NMRNET_FAKE_INFERENCE_INPUTS",
            "NMRNET_FAKE_INFERENCE_WHEELS",
            "NMRNET_FAKE_GEOMETRY_WHEELS",
        }
        ambient_environment = {name: value for name, value in os.environ.items() if name not in image_label_faults}
        self.environment = ambient_environment | {
            "NMRNET_FIXTURE_ROOT": str(root),
            "NMRNET_FIXTURE_UID": "1000",
            "NMRNET_FIXTURE_GID": "1000",
            "NMRNET_FIXTURE_PYTHON": sys.executable,
            "NMRNET_FAKE_IDENTITY_OWNER": "1000 1000",
            "NMRNET_FAKE_ACQ_CIDS": json.dumps(
                {"gateway": "1" * 64, "relay": "2" * 64, "worker-1": "3" * 64, "worker-2": "4" * 64, "worker-3": "5" * 64}
            ),
            "NMRNET_WHEELHOUSE_INPUT": str(root / ".work/wheelhouse"),
            "NMRNET_WHEELHOUSE_INPUT_ORIGIN": "command line",
            "NMRNET_SHARED_RUNTIME_IMAGE_INPUT": "sha256:" + "a" * 64,
            "NMRNET_DOCKER_CONTEXT_INPUT": "fixture-local",
            "NMRNET_DOCKER_CONTEXT_INPUT_ORIGIN": "command line",
            "NMRNET_DOCKER_ENDPOINT_INPUT": "unix:///var/run/docker.sock",
            "PATH": str(root / "bin") + ":" + str(Path(sys.executable).parent) + ":" + os.defpath,
            "PYTHONPATH": str(ROOT),
            "NMRNET_FAKE_ENGINE_LOG": str(self.log),
            # Ordinary shared completion belongs to this fixture; additions own faults.
            "NMRNET_FAKE_ENGINE_STATUS": "0",
            # The build producer owns its ordinary identity; additions own raw faults.
            "NMRNET_FAKE_BUILD_RESULT": "sha256:" + "b" * 64,
            # Removal success is owned input before it can change the registry.
            "NMRNET_FAKE_REMOVE_STATUS": "0",
            # Ordinary metadata belongs to this fixture; per-call additions
            # remain explicit fault stimuli, including malformed values.
            "NMRNET_FAKE_IMAGE_ID": "sha256:" + "b" * 64,
            "NMRNET_FAKE_IMAGE_REVISION": "a" * 40,
            # The constructor owns an ordinary worker result; additions own faults.
            "NMRNET_FAKE_WORKER_STATUS": "0",
            "NMRNET_FAKE_ACQ_WORKER_STATUSES": "{}",
            # State bytes and inspection status jointly describe the ordinary proxy.
            "NMRNET_FAKE_PROXY_STATE": "true",
            "NMRNET_FAKE_PROXY_INSPECT_STATUS": "0",
            # Log retrieval owns a result independently of the text already emitted.
            "NMRNET_FAKE_PROXY_LOG_STATUS": "0",
            # CREATE owns distinct deterministic role outputs; additions own raw faults.
            "NMRNET_FAKE_PROXY_CID": "c" * 64,
            "NMRNET_FAKE_WORKER_CID": "d" * 64,
        }

    def capture_committed_inputs(self):
        # Store independent committed bytes/modes before a probe mutates the
        # worktree. The Git double can answer only these finite object records.
        for source, namespace, paths, tree_name, selection_name in (
            (
                self.root,
                "parent",
                (self.root / "containers/inference/image-inputs.txt").read_text().splitlines(),
                "tree",
                "selection.paths",
            ),
            (self.root / "NMRNetplusplus", "module", ["LICENSE", "uninmr/infer.py"], "tree", "selection.paths"),
            (
                self.root,
                "parent",
                [
                    "containers/packages/Dockerfile.lock",
                    "containers/packages/Dockerfile.lock.dockerignore",
                    "tools/container_guard.py",
                    "tools/package_lock.py",
                ],
                "package-stage.tree",
                "package-stage.paths",
            ),
            (
                self.root,
                "parent",
                ["tools/container_guard.py", "tools/package_lock.py"],
                "package-apply.tree",
                "package-apply.paths",
            ),
        ):
            database = self.root / ".fake-git" / namespace
            database.mkdir(parents=True, exist_ok=True)
            tree = bytearray()
            leaves = []
            for name in paths:
                selected = source / name
                if selected.is_dir():
                    leaves.extend(str(path.relative_to(source)) for path in sorted(selected.rglob("*")) if path.is_file())
                else:
                    leaves.append(name)
            for name in sorted(leaves):
                content = (source / name).read_bytes()
                object_id = hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest()
                (database / object_id).write_bytes(content)
                # silent-defaults: allow-contract -- Encode the observed fixture executable bits as its canonical Git leaf mode; proof=repository_checks/test_inference_inputs.py::CapturedInputTests.test_source_executable_mode_is_materialized_from_the_committed_tree
                mode = "100755" if (source / name).stat().st_mode & 0o111 else "100644"
                tree.extend((mode + " blob " + object_id + "\t" + name).encode() + b"\0")
            (database / tree_name).write_bytes(tree)
            (database / "HEAD").write_text("a" * 40 + "\n")
            # silent-defaults: allow-contract -- The closed parent rows select their declared leaves and the module row selects LICENSE plus the uninmr directory; proof=repository_checks/test_inference_inputs.py::CapturedInputTests.test_git_double_requires_the_stored_commit_pathspec_controls_and_blob
            selection = paths if namespace == "parent" else ["LICENSE", "uninmr"]
            (database / selection_name).write_text("\n".join(selection) + "\n")
        (self.root / ".fake-git/parent/gitlink").write_text("160000 commit " + "a" * 40 + "\tNMRNetplusplus\n")
        (self.root / ".fake-git/parent/index-gitlink").write_text("160000 " + "a" * 40 + " 0 NMRNetplusplus\n")
        shutil.copyfile(self.root / "containers/inference/image-inputs.txt", self.root / ".fake-git/parent/declared-inputs")

    def baseline_inputs(self):
        shutil.copyfile(ROOT / 'make/baseline_outputs.py', self.root / 'make/baseline_outputs.py')
        (self.root / "nmrnet_inference").mkdir(exist_ok=True)
        shutil.copyfile(ROOT / "nmrnet_inference/model.py", self.root / "nmrnet_inference/model.py")
        for name in ("baseline_prepare", "baseline_model", "baseline_output", "baseline_result", "baseline_run"):
            shutil.copyfile(ROOT / "tools" / (name + ".py"), self.root / "tools" / (name + ".py"))
        (self.root / "artifacts").mkdir(exist_ok=True)
        for name in ("release.json", "checkpoints.selection.json", "data.selection.json", "weight.selection.json"):
            shutil.copyfile(ROOT / "artifacts" / name, self.root / "artifacts" / name)
        for name in ("data/prepared/checkpoints", "data/prepared/data", "data/prepared/weight"):
            directory = self.root / name
            directory.mkdir(parents=True)
            (directory / "provenance.json").write_text("{}\n")
        run = allocate_run(self.root, 'baseline-prepare',
                           {'engine': 'unix:///var/run/docker.sock', 'profile': 'worker-cpu',
                            'dependencies': []}, 'baseline.json')
        prepared = run / 'outputs/prepared'
        prepared.mkdir(parents=True)
        (prepared / 'provenance.json').write_text('{}')
        for element in ('H', 'C'):
            (prepared / element).mkdir()
            for name in ('valid.lmdb', 'valid_dbid.pkl', 'dict.txt'):
                (prepared / element / name).write_bytes(b'fixture')
        complete_run(self.root, run, {'receipt': 'outputs/prepared/provenance.json'}, 'success')
        return {
            "NMRNET_LABEL_ATOL_INPUT": "0",
            "NMRNET_ATOL_INPUT": "0",
            "NMRNET_RTOL_INPUT": "0",
            "NMRNET_RUN_ID_INPUT": "fixture-run",
        }

    def build_evidence(self):
        return json.loads((self.root / "build-evidence.json").read_text())

    @staticmethod
    def native_deadline_adapter(fixture, *, additions, budget):
        # This explicit CLI control owns the engine-client deadline. The fixture
        # timeout remains only a larger bound for cleaning up a failed probe.
        return fixture.run("inference_image.sh", "--timeout", str(budget), "import", additions=additions, timeout=3)

    # silent-defaults: allow-contract -- Ten seconds is the fixture per-wait observation budget; launcher deadlines and cleanup waits are separate; proof=repository_checks/test_operator_inputs_port.py::NativeCommandPostureTests.test_native_failure_keeps_private_output_out_of_publishable_diagnostic
    def run(self, launcher, *arguments, additions=None, timeout=60, corrupt_worker_receipt=None):
        try:
            command = ["bash", str(self.root / "tools" / launcher), *arguments]
            # silent-defaults: allow-contract -- Omitted per-call additions leave the fixture environment intact; explicit dictionaries overlay only their supplied entries; proof=repository_checks/test_operator_inputs_port.py::NativeCommandPostureTests.test_native_failure_keeps_private_output_out_of_publishable_diagnostic
            process = subprocess.Popen(
                command,
                env=self.environment | (additions or {}),
                cwd=self.root,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            try:
                if corrupt_worker_receipt is not None:
                    # Mutate only after the exact fixture attach client is
                    # running. This is a probe deadline, never operator policy.
                    ready = self.root / "attach-ready"
                    deadline = time.monotonic() + 10
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    if not ready.exists():
                        raise subprocess.TimeoutExpired("attach-ready before SIGTERM", 10)
                    receipt = Path((self.root / "worker-cid-path").read_text())
                    receipt.write_bytes(corrupt_worker_receipt)
                    process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                # A timed-out probe must not leave an engine double or a child
                # holding its output pipe. This group was created by this fixture.
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate(timeout=2)
                raise
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        finally:
            for call in self.calls():
                values = call["arguments"]
                if values[:1] == ["create"] and "--cidfile" in values:
                    path = Path(values[values.index("--cidfile") + 1]).parent
                    if path.parent == Path("/tmp") and path.name.startswith("nmrnet-proxy."):
                        self.scratch.add(path)
                    if path.parent.parent == Path("/tmp") and path.parent.name.startswith("acquisition."):
                        self.scratch.add(path.parent)

    def make(self, *arguments, additions=None):
        # silent-defaults: allow-contract -- Omitted Make additions leave the fixture environment intact; supplied entries remain inputs subject to the launcher's literal operator gates; proof=repository_checks/test_operator_inputs_port.py::OperatorInputTests.test_ambient_archive_and_stage_cannot_authorize_writes
        environment = self.environment | (additions or {})
        if shutil.which("make", path=environment["PATH"]) is None:
            raise AssertionError(
                "Cannot prove literal GNU Make input handoff: the maintained contained image has no make executable."
            )
        # Revoke inherited GNU Make controls from this operation's fresh copy.
        # An absent control already has the desired state; remove present ones.
        for name in ("MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES"):
            if name in environment:
                del environment[name]
        return subprocess.run(
            [
                "make",
                "--no-print-directory",
                "-C",
                str(self.root),
                "DOCKER_CONTEXT=fixture-local",
                f"WHEELHOUSE={self.root / '.work/wheelhouse'}",
                *arguments,
            ],
            env=environment,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )

    def calls(self):
        return engine_log.read_engine_calls(self.log)

    def dispose(self):
        # Only acquisition scratch recorded by this fixture's create calls is
        # owned here; never glob /tmp or delete an unrelated retained operation.
        for scratch in self.scratch:
            shutil.rmtree(scratch, ignore_errors=True)
