"""Project selected and unfinished provider builds to the existing image owner."""

import argparse
from pathlib import Path
import re

from work import latest_output, read_image_id, run_lock, run_snapshot


def image_identity(facts):
    identities = {image["id"] for image in facts["images"]}
    if len(identities) != 1:
        raise ValueError("Cannot select provider output: its tags must identify one built image")
    identity = identities.pop()
    if re.fullmatch(r"sha256:[0-9a-f]{64}", identity) is None:
        raise ValueError("Cannot select provider output: its image ID is incomplete")
    return identity


def protected_images(checkout, engine):
    with run_lock(checkout) as parent:
        entries, protected = run_snapshot(parent)
        for name in sorted(protected):
            directory, request, facts, _completed = entries[name]
            if (request["operation"], request["engine"], request["profile"]) != ("build", engine, "provider"):
                continue
            if facts is not None:
                if facts["outcome"] == "success":
                    yield image_identity(facts)
            else:
                receipt = directory / "inputs/build/built-image-id"
                if receipt.exists() or receipt.is_symlink():
                    yield read_image_id(receipt)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("selected", "protected"))
    parser.add_argument("--engine", required=True)
    options = parser.parse_args()
    checkout = Path(__file__).resolve().parents[1]
    if options.action == "selected":
        _path, facts = latest_output(checkout, "build", options.engine, "provider")
        print(image_identity(facts))
    else:
        for identity in protected_images(checkout, options.engine):
            print(identity)
