"""Project selected and unfinished builds to the existing image owner."""

import argparse
from pathlib import Path
import re
import sys

from bootstrap.acquisition.tools.work import latest_output, read_image_id, require_settled_engine_runs, run_lock, run_snapshot


def image_identity(facts):
    identities = {image["id"] for image in facts["images"]}
    if len(identities) != 1:
        raise ValueError("Cannot select image output: its tags must identify one built image")
    identity = identities.pop()
    if re.fullmatch(r"sha256:[0-9a-f]{64}", identity) is None:
        raise ValueError("Cannot select image output: its image ID is incomplete")
    return identity


def protected_images(checkout, engine):
    # The caller holds the checkout image lease; only operation owners can
    # settle unfinished runs, including those with no returned image receipt.
    require_settled_engine_runs(checkout, engine)
    with run_lock(checkout) as parent:
        entries, protected = run_snapshot(parent)
        for name in sorted(protected):
            directory, request, facts, _completed = entries[name]
            if (request["operation"], request["engine"]) != ("build", engine):
                continue
            if facts is not None:
                if facts["outcome"] == "success":
                    yield image_identity(facts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    selected = commands.add_parser("selected")
    selected.add_argument("--engine", required=True)
    selected.add_argument("--profile", required=True)
    protected = commands.add_parser("protected")
    protected.add_argument("--engine", required=True)
    iid = commands.add_parser("iid")
    iid.add_argument("receipt", type=Path)
    options = parser.parse_args()
    checkout = Path(__file__).resolve().parents[1]
    try:
        if options.action == "selected":
            _path, facts = latest_output(checkout, "build", options.engine, options.profile)
            print(image_identity(facts))
        elif options.action == "protected":
            for identity in protected_images(checkout, options.engine):
                print(identity)
        elif options.action == "iid":
            print(read_image_id(options.receipt))
    except (OSError, TypeError, ValueError, LookupError, RuntimeError) as error:
        sys.stderr.write(f"Cannot read retained image output: {error}\n")
        raise SystemExit(2) from error
