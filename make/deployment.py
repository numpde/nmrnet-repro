"""Project NMRNet's fixed deployment inputs to the shared deployment owner."""

import argparse
import json
from pathlib import Path
import re

from make.bootstrap.acquisition.tools.deployment import service_probe, write_argv


ROLES = ("provider", "prediction", "reader", "smiles")

# These named volumes carry sockets or provider runtime state. Config probes
# validate the retained files and model declarations without borrowing runtime
# sockets or opening the provider's persistent attempt store.
RUNTIME_VOLUMES = frozenset(
    {
        "prediction",
        "reader",
        "smiles",
        "interpreter-socket",
        "provider-lifetime",
        "api-proxy",
        "api-outbox",
    }
)


def compose_argv(root, deployment):
    root = Path(root).resolve(strict=True)
    directory = root / "deployments" / deployment

    if (re.fullmatch(r"[a-z0-9][a-z0-9_-]*", deployment) is None) or not directory.is_dir():
        raise ValueError(f"Cannot select {deployment=}: choose an existing deployment")

    return [
        "compose",
        "--project-directory",
        str(root),
        "--env-file",
        "/dev/null",
        "-f",
        str(root / "compose/inference.yaml"),
        "-f",
        str(directory / "compose.yaml"),
        "-f",
        str(root / "compose/provider.yaml"),
        "-f",
        str(directory / "provider.yaml"),
    ]


def image_refs(rendered, output):
    services = rendered["services"]
    references = []

    for role in ROLES:
        image = services[role]["image"]

        if not isinstance(image, str) or (not image):
            raise ValueError(f"Cannot admit deployment: {role} has no literal image reference")

        references.append(image)

    write_argv(output, references)


def _probe_mounts(rendered, role):
    selected = []

    for binding in rendered["services"][role].get("volumes", []):
        kind = binding.get("type")

        if kind == "bind":
            if binding.get("read_only") is not True:
                raise ValueError(f"Cannot admit {role}: configuration probes require read-only bind mounts")

            selected.append(binding)
        elif kind == "volume":
            source = binding.get("source")

            if source in RUNTIME_VOLUMES:
                continue

            if binding.get("read_only") is not True:
                raise ValueError(f"Cannot admit {role}: unclassified writable volume {source!r}")

            selected.append(binding)
        else:
            raise ValueError(f"Cannot admit {role}: unsupported Compose mount type {kind!r}")

    return selected


def admit(rendered_path, selected_path, image_facts_path, inputs):
    rendered = json.loads(Path(rendered_path).read_text())
    selected = Path(selected_path).read_text().strip()


    facts = [json.loads(line) for line in Path(image_facts_path).read_text().splitlines() if line]

    if len(facts) != len(ROLES):
        raise ValueError(f"Cannot admit NMRNet deployment: inspected {len(facts)} images for {len(ROLES)} roles")

    if facts[0]["id"] != selected:
        raise ValueError("Cannot start NMRNet: the Compose provider image differs from the latest successful build for this engine")

    if facts[2]["id"] != facts[3]["id"]:
        raise ValueError("Cannot start NMRNet: reader and SMILES must use the same declared geometry image")

    probes = []

    for (role, image) in zip(ROLES, facts, strict=True):
        service = rendered["services"][role]
        application = service.get("command")

        if not isinstance(application, list) or not all(isinstance(word, str) for word in application):
            raise ValueError(f"Cannot admit {role}: Compose command must be a literal argument list")

        service_probe(
            rendered,
            role,
            image,
            Path(inputs) / f"config-{role}",
            [*application, "--check-config"],
            _probe_mounts(rendered, role),
        )

        probes.append(f"config-{role}")

    write_argv(Path(inputs) / "config-probes.argv", probes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    compose = commands.add_parser("compose-argv")

    compose.add_argument("root")
    compose.add_argument("deployment")
    compose.add_argument("output")
    refs = commands.add_parser("image-refs")

    refs.add_argument("rendered")
    refs.add_argument("output")
    admission = commands.add_parser("admit")

    admission.add_argument("rendered")
    admission.add_argument("selected")
    admission.add_argument("image_facts")
    admission.add_argument("inputs")
    options = parser.parse_args()

    if options.action == "compose-argv":
        write_argv(options.output, compose_argv(options.root, options.deployment))
    elif options.action == "image-refs":
        image_refs(json.loads(Path(options.rendered).read_text()), options.output)
    else:
        admit(
            options.rendered,
            options.selected,
            options.image_facts,
            options.inputs,
        )


if __name__ == "__main__":
    main()
