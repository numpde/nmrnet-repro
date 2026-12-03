"""Install the released provider core and NMRNet bindings without building core.

The shared owner supplies the wheel and complete installation lock. This
consumer combines that closure with each existing scientific environment;
it never builds core or resolves replacement scientific dependencies.
"""

from tools.container_guard import require_container

require_container()

import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from acquisition_tool.installer.tools.adapters.pip_install import (
    check_environment_command,
    install_locked_wheels_command,
)

from tools.wheelhouse import requirements, wheel_inputs_from_report


def _install_dependencies(python, lock, runtime_wheels):
    installed = json.loads(
        subprocess.check_output(
            [
                str(python),
                "-I",
                "-B",
                "-c",
                "import importlib.metadata,json,re; print(json.dumps({re.sub(r'[-_.]+','-',d.metadata['Name']).lower():d.version for d in importlib.metadata.distributions()}))",
            ],
            text=True,
        )
    )

    for (name, version) in requirements(lock):
        if (name in installed) and (installed[name] != version):
            raise ValueError(f"Cannot extend interpreter: installed {name}=={installed[name]} differs from {lock.name} version {version}; review the locks before changing installed versions.")

    with tempfile.TemporaryDirectory(prefix="provider-install-") as temporary:
        report = Path(temporary) / "runtime-install.json"

        subprocess.run(
            install_locked_wheels_command(
                python,
                lock,
                runtime_wheels,
                report,
                (),
                constraints=None,
            ),
            check=True,
        )

        identities = wheel_inputs_from_report(lock, runtime_wheels, report)

        subprocess.run(check_environment_command(python), check=True)

    return identities


def _install_runtime(python, lock, runtime_wheels, evidence_root, input_lock):
    """Install the selected role's locks and retain their separate provenance."""
    identities = {"runtime": _install_dependencies(python, lock, runtime_wheels)}
    shutil.copyfile(lock, evidence_root / "provider-core-install.lock")
    if input_lock is not None:
        identities["input"] = _install_dependencies(python, input_lock, runtime_wheels)
        shutil.copyfile(input_lock, evidence_root / "nmr-input-install.lock")
    (evidence_root / "dependency-inputs.json").write_text(json.dumps(identities, sort_keys=True) + "\n")


def _install_binding(python, source):
    # Bindings live beside the core wheel so -I excludes ambient source while
    # still finding image-owned code. They are not a second distribution.
    location = (
        subprocess
        .check_output(
            [str(python), "-I", "-B", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True,
        )
        .strip()
    )

    installed = Path(location)

    for name in ("nmrnet_provider", "nmrnet_inference"):
        shutil.copytree(source / name, installed / name)

    support = installed / "tools"

    support.mkdir()

    for name in ("container_guard.py", "artifacts.py", "baseline_prepare.py", "container_resources.py"):
        shutil.copyfile(source / "tools" / name, support / name)


def install_provider(root, source, install_lock, runtime_wheels, *, input_lock=None):
    root.mkdir(mode=0o755)

    # Existing scientific images extend their interpreter after build-only SDK files are removed.
    from acquisition_tool.installer.tools.installer import create_environment  # noqa: PLC0415

    python = create_environment(root / "environment")

    _install_runtime(python, install_lock, runtime_wheels, root, input_lock)
    _install_binding(python, source)

    return python


def install_provider_into(python, source, install_lock, runtime_wheels, evidence_root, *, input_lock=None):
    """Keep scientific versions unchanged while adding the pinned core closure."""
    _install_runtime(python, install_lock, runtime_wheels, evidence_root, input_lock)
    _install_binding(python, source)

    return python


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)

    for name in ("root", "source", "install-lock", "runtime-wheels"):
        parser.add_argument("--" + name, type=Path, required=True)

    parser.add_argument(
        "--python",
        type=Path,
        help="Extend this existing scientific interpreter; otherwise create the controller environment.",
    )

    parser.add_argument("--input-lock", type=Path, help="Install archive-reader dependencies for geometry or mixed consumer tests.")
    options = parser.parse_args()

    if options.python is None:
        install_provider(options.root, options.source, options.install_lock, options.runtime_wheels, input_lock=options.input_lock)
    else:
        install_provider_into(
            options.python,
            options.source,
            options.install_lock,
            options.runtime_wheels,
            options.root,
            input_lock=options.input_lock,
        )
