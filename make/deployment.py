"""Project NMRNet's fixed deployment inputs to the shared deployment owner."""

import argparse
import json
from pathlib import Path

from hub.deployment import compose_argv, observed_service_images, configuration_probe, write_argv


ROLES = ("provider", "prediction", "reader", "smiles")

# These named volumes carry sockets or provider runtime state. Config probes
# validate the retained files and model declarations without borrowing runtime
# sockets or opening the provider's persistent attempt store.
RUNTIME_VOLUMES = frozenset(
    {
        "prediction",
        "reader",
        "smiles",
        "provider-lifetime",
        "api-proxy",
        "api-outbox",
    }
)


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


def admit(rendered_path, image_facts_path, inputs):
    rendered = json.loads(Path(rendered_path).read_text())

    facts = observed_service_images(rendered, ROLES, image_facts_path=Path(image_facts_path))

    if facts['reader']["id"] != facts['smiles']["id"]:
        raise ValueError("Cannot start NMRNet: reader and SMILES must use the same declared geometry image")

    probes = []

    for (role, image) in facts.items():
        configuration_probe(rendered, role, image, Path(inputs) / f"config-{role}", mounts=_probe_mounts(rendered, role))

        probes.append(f"config-{role}")

    write_argv(Path(inputs) / "config-probes.argv", probes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    compose = commands.add_parser("compose-argv")

    compose.add_argument("root")
    compose.add_argument("deployment")
    compose.add_argument("output")
    admission = commands.add_parser("admit")

    admission.add_argument("rendered")
    admission.add_argument("image_facts")
    admission.add_argument("inputs")
    options = parser.parse_args()

    if options.action == "compose-argv":
        write_argv(options.output, compose_argv(options.root, options.deployment, inference=True, provider=True))
    else:
        admit(
            options.rendered,
            options.image_facts,
            options.inputs,
        )


if __name__ == "__main__":
    main()
