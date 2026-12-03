"""Model the shared acquisition engine protocol with an explicit live registry."""

from tools.container_guard import require_container

require_container()

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path


def reject(reason):
    sys.stderr.write(f"Acquisition engine fixture refused operation: {reason}\n")
    raise SystemExit(97)


def option(arguments, name):
    if (arguments.count(name) != 1) or ((arguments.index(name) + 1) == len(arguments)):
        reject(f"one {name} value is required")

    return arguments[arguments.index(name) + 1]


class AcquisitionEngine:
    def __init__(self, root):
        self.root = root
        self.path = root / "acquisition-containers.json"
        self.containers = json.loads(self.path.read_text())
        self.identities = json.loads(os.environ["NMRNET_FAKE_ACQ_CIDS"])

    def save(self):
        self.path.write_text(json.dumps(self.containers) + "\n")

    def create(self, arguments):
        receipt = Path(option(arguments, "--cidfile"))
        role = receipt.parent.name

        if role not in self.identities:
            reject("create names an unmodeled acquisition role")

        identifier = self.identities[role]

        if (re.fullmatch("[0-9a-f]{64}", identifier) is None) or (identifier in self.containers):
            reject("create requires a fresh exact container identity")

        network = option(arguments, "--network")

        if role.startswith("worker-"):
            if "NMRNET_FAKE_ACQ_WORKER_MODES" in os.environ:
                modes = json.loads(os.environ["NMRNET_FAKE_ACQ_WORKER_MODES"])
                expected_mode = {"offline": "none", "online": "container:" + self.identities["relay"]}[modes[role]]

                if network != expected_mode:
                    reject("worker network differs from the fixture's declared mode")

            if network != "none":
                relay = self.identities["relay"]

                if (
                    (network != ("container:" + relay)) or
                    (relay not in self.containers) or
                    (self.containers[relay]["phase"] != "running")
                ):
                    reject("online worker requires its running admitted relay")
        elif network != {"gateway": "host", "relay": "none"}[role]:
            reject("role network mode differs from its admitted contract")

        container_user = option(arguments, "--user")

        mounts = {}
        readonly_mounts = set()

        for (index, argument) in enumerate(arguments):
            if argument == "--mount":
                components = arguments[index + 1].split(",")
                fields = dict(part.split("=", 1) for part in components if "=" in part)
                mounts[fields["dst"]] = fields["src"]

                if "readonly" in components:
                    readonly_mounts.add(fields["dst"])

        application_index = arguments.index("python3") if "python3" in arguments else len(arguments)
        application = arguments[application_index:]
        image = arguments[application_index - 1] if application_index else ""
        report_worker = (application[:5] == ["python3", "-B", "-m", "tools.wheelhouse", "report"])

        if report_worker:
            expected_mounts = {
                "/workspace/tools/wheelhouse.py",
                "/workspace/tools/artifacts.py",
                "/workspace/tools/container_guard.py",
                "/input/requirements.lock",
                "/wheelhouse",
            }

            if (role != "worker-1") or (container_user != "65532:65532"):
                reject("wheel report worker requires its declared unprivileged execution identity")

            if (set(mounts) != expected_mounts) or (readonly_mounts != expected_mounts):
                reject("wheel report worker requires only its exact read-only input mounts")

            expected_application = [
                "python3",
                "-B",
                "-m",
                "tools.wheelhouse",
                "report",
                "--lock",
                "/input/requirements.lock",
                "--lock-sha256",
                application[application.index("--lock-sha256") + 1]
                if ("--lock-sha256" in application) and ((application.index("--lock-sha256") + 1) < len(application))
                else "",
                "--pool",
                "/wheelhouse",
            ]

            if (
                (application != expected_application) or
                (
                    re.fullmatch(r"[0-9a-f]{64}", expected_application[8]) is None
                )
            ):
                reject("wheel report worker command differs from its bounded report operation")

            expected_options = [
                "--cidfile",
                str(receipt),
                "--pull",
                "never",
                "--user",
                "65532:65532",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,noexec,size=256m",
                "--workdir",
                "/workspace",
                "--env",
                "NMRNET_IN_CONTAINER=1",
            ]

            for destination in (
                "/workspace/tools/wheelhouse.py",
                "/workspace/tools/artifacts.py",
                "/workspace/tools/container_guard.py",
                "/input/requirements.lock",
                "/wheelhouse",
            ):
                expected_options.extend(
                    (
                        "--mount",
                        f"type=bind,src={mounts[destination]},dst={destination},readonly",
                    )
                )

            expected_options.extend(("--network", "none"))
            image_index = application_index - 1

            if arguments[1:image_index] != expected_options:
                reject("wheel report worker creation grants differ from its read-only offline contract")

            if not image.startswith("sha256:") or (re.fullmatch(r"sha256:[0-9a-f]{64}", image) is None):
                reject("wheel report worker requires the selected immutable image ID")
        elif container_user != os.environ["NMRNET_FAKE_IDENTITY_OWNER"].replace(" ", ":"):
            reject("role user differs from the admitted mapping")

        self.containers[identifier] = {
            "role": role,
            "network": network,
            "mounts": mounts,
            "phase": "created",
        }
        if report_worker:
            self.containers[identifier]["report_application"] = application

        self.save()

        if os.environ.get("NMRNET_FAKE_NUL_RECEIPT_ROLE") == role:
            receipt.write_bytes(identifier.encode("ascii") + b"\0")
        else:
            receipt.write_text(identifier + "\n")

        if role.startswith("worker-"):
            (self.root / "worker-cid-path").write_text(str(receipt))

        sys.stdout.write(f"{identifier}\n")

        return 0

    def run_wheelhouse_report(self, record):
        mounts = record["mounts"]
        script = Path(mounts["/workspace/tools/wheelhouse.py"])
        lock = Path(mounts["/input/requirements.lock"])
        pool = Path(mounts["/wheelhouse"])

        if (
            script.is_symlink() or
            not script.is_file() or
            lock.is_symlink() or
            not lock.is_file() or
            pool.is_symlink() or
            not pool.is_dir()
        ):
            reject("wheel report worker inputs are not the admitted regular files and directory")

        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "tools.wheelhouse",
                "report",
                "--lock",
                str(lock),
                "--lock-sha256",
                record["report_application"][8],
                "--pool",
                str(pool),
            ],
            check=False,
            capture_output=True,
            text=True,
            cwd=script.parent.parent,
        )

        sys.stderr.write(result.stderr)

        if result.returncode == 0:
            report = json.loads(result.stdout)

            for item in report["install"]:
                url = item["download_info"]["url"]
                item["download_info"]["url"] = "file:///wheelhouse/" + url.rsplit("/", 1)[-1]

            json.dump(report, sys.stdout)

        return result.returncode

    def start(self, arguments):
        identifier = arguments[-1]
        record = self.containers[identifier]

        if record["phase"] != "created":
            reject("start requires its original unstarted container")

        role = record["role"]

        if (role in {"gateway", "relay"}) and (os.environ.get("NMRNET_FAKE_ACQ_READINESS_ROLE") == role):
            if arguments != [identifier]:
                reject("readiness fixture requires a detached start")

            scenario = os.environ["NMRNET_FAKE_ACQ_READINESS_SCENARIO"]

            # silent-defaults: allow-contract -- The stopped readiness scenario models an exited container; other modeled scenarios keep it running.
            record["phase"] = "exited" if scenario == "stopped" else "running"

            self.save()

            return 0

        if role == "gateway":
            if arguments != [identifier]:
                reject("gateway start must be detached")

            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(Path(record["mounts"]["/gateway"]) / "proxy.sock"))

            (Path(record["mounts"]["/ready"]) / "socket").write_text("/gateway/proxy.sock\n")
            record["phase"] = "running"
        elif role == "relay":
            if arguments != [identifier]:
                reject("relay start must be detached")

            (Path(record["mounts"]["/ready"]) / "port").write_text("12345\n")
            record["phase"] = "running"
        else:
            if arguments != ["--attach", identifier]:
                reject("worker start must be attached")

            report_worker = "report_application" in record

            if os.environ.get("NMRNET_FAKE_HOLD_ATTACH") == "1":
                record["phase"] = "running"

                self.save()

                def retire_attach(signum, _frame):
                    (self.root / "attach-retired").write_text(str(os.getpid()))
                    raise SystemExit(128 + signum)

                signal.signal(signal.SIGTERM, retire_attach)
                (self.root / "attach-ready").write_text(str(os.getpid()))

                while True:
                    signal.pause()

            if report_worker:
                report_status = self.run_wheelhouse_report(record)
                record["exit_status"] = report_status
                statuses = json.loads(os.environ["NMRNET_FAKE_ACQ_WORKER_STATUSES"])

                if role in statuses:
                    record["exit_status"] = int(statuses[role])
                elif os.environ["NMRNET_FAKE_WORKER_STATUS"] != "0":
                    record["exit_status"] = int(os.environ["NMRNET_FAKE_WORKER_STATUS"])
            elif "NMRNET_FAKE_WORKER_STDOUT" in os.environ:
                sys.stdout.write(os.environ["NMRNET_FAKE_WORKER_STDOUT"])
                sys.stdout.flush()

            if "NMRNET_FAKE_WORKER_STDERR" in os.environ:
                sys.stderr.write(os.environ["NMRNET_FAKE_WORKER_STDERR"])
                sys.stderr.flush()

            record["phase"] = "exited"

            if not report_worker:
                statuses = json.loads(os.environ["NMRNET_FAKE_ACQ_WORKER_STATUSES"])

                record["exit_status"] = int(
                    statuses[role] if role in statuses else os.environ["NMRNET_FAKE_WORKER_STATUS"]
                )

        self.save()

        if role.startswith("worker-"):
            if "NMRNET_FAKE_CORRUPT_COMPLETED_WORKER_RECEIPT" in os.environ:
                receipt = Path((self.root / "worker-cid-path").read_text())

                receipt.write_text(os.environ["NMRNET_FAKE_CORRUPT_COMPLETED_WORKER_RECEIPT"] + "\n")
                (self.root / "attach-completed").write_text(str(os.getpid()))

            return record["exit_status"]

        return 0

    def inspect(self, arguments):
        if (len(arguments) != 3) or (arguments[0] != "--format"):
            reject("inspect requires one exact projection and identity")

        record = self.containers[arguments[2]]
        projection = arguments[1]

        if (
            (projection == "{{.State.Running}}") and
            (
                os.environ.get("NMRNET_FAKE_ACQ_READINESS_ROLE") == record["role"]
            )
        ):
            scenario = os.environ["NMRNET_FAKE_ACQ_READINESS_SCENARIO"]

            # silent-defaults: allow-contract -- Readiness inspection must agree with the phase selected by the authored stopped or running scenario.
            if record["phase"] != ("exited" if scenario == "stopped" else "running"):
                reject("readiness observation disagrees with modeled state")

            if scenario == "inspect-failed":
                sys.stderr.write("private inspect cause\n")

                return 37

            states = {"stopped": "false\n", "malformed": "private malformed state\n", "exhausted": "true\n"}

            if scenario not in states:
                reject("readiness scenario is not modeled")

            sys.stdout.write(states[scenario])
        elif projection == "{{.HostConfig.NetworkMode}}":
            sys.stdout.write(f"{record['network']}\n")
        elif projection == "{{.HostConfig.NetworkMode}} {{.State.Running}}":
            # silent-defaults: allow-contract -- Docker inspect renders the modeled running phase as true and every other phase as false.
            running = "true" if record["phase"] == "running" else "false"

            sys.stdout.write(f"{record['network']} {running}\n")
        elif (projection == "{{.State.Running}} {{.State.ExitCode}}") and (record["phase"] == "exited"):
            sys.stdout.write(f"false {record['exit_status']}\n")
        else:
            reject("inspect projection is outside the modeled lifecycle")

        return 0

    def remove(self, arguments):
        if (len(arguments) != 2) or (arguments[0] != "--force"):
            reject("removal requires an exact forced identity")

        identifier = arguments[1]
        record = self.containers[identifier]
        held_role = os.environ.get("NMRNET_FAKE_ACQ_REMOVE_HOLD_ROLE")

        if held_role is not None:
            worker_roles = {role for role in self.identities if role.startswith("worker-")}

            if held_role not in worker_roles:
                reject("held removal must select one modeled worker role")

            if record["role"] == held_role:
                ready = self.root / "worker-removal-ready.json"
                release = self.root / "worker-removal-release"
                pending = ready.with_suffix(".pending")

                with pending.open("x") as receipt:
                    json.dump(
                        {
                            "pid": os.getpid(),
                            "group": os.getpgrp(),
                            "role": held_role,
                            "arguments": arguments,
                            "identifier": identifier,
                        },
                        receipt,
                    )

                pending.replace(ready)

                while not release.exists():
                    time.sleep(0.01)

                if release.is_symlink() or (release.read_bytes() != b"release\n"):
                    reject("held worker removal release must contain the exact fixture signal")

        if os.environ.get("NMRNET_FAKE_ACQ_REMOVE_FAIL") == record["role"]:
            return 37

        del self.containers[identifier]
        self.save()

        return 0

    def logs(self, arguments):
        if (len(arguments) != 3) or (arguments[:2] != ["--tail", "80"]):
            reject("readiness logs require the exact bounded request")

        identifier = arguments[2]

        if (
            (identifier not in self.containers) or
            (
                self.containers[identifier]["role"] != os.environ["NMRNET_FAKE_ACQ_READINESS_ROLE"]
            )
        ):
            reject("readiness logs require the still-owned role")

        sys.stdout.write("private container stdout\n")
        sys.stderr.write("private container stderr\n")

        return int(os.environ["NMRNET_FAKE_ACQ_READINESS_LOG_STATUS"])

    def census(self, arguments):
        if (len(arguments) != 5) or (arguments[:4] != ["--all", "--quiet", "--no-trunc", "--filter"]):
            reject("absence requires an exact full-ID census")

        selector = arguments[4]

        if not selector.startswith("id=") or (re.fullmatch("[0-9a-f]{64}", selector[3:]) is None):
            reject("absence selector must be one complete container ID")

        if selector[3:] in self.containers:
            sys.stdout.write(selector[3:] + "\n")

        return 0

    def run(self, arguments):
        handlers = {
            "create": self.create,
            "start": self.start,
            "inspect": self.inspect,
            "logs": self.logs,
            "rm": self.remove,
            "ps": self.census,
        }

        if (not arguments) or (arguments[0] not in handlers):
            reject("engine command is outside the acquisition protocol")

        return handlers[arguments[0]](arguments[1:])
