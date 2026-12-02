"""Author real retained image outputs for isolated launcher checkouts."""

import shutil
from pathlib import Path

from make.work import allocate_run, latest_output, publish_images


ROOT = Path("/workspace")


def publish_image(checkout, profile, identity, engine):
    (checkout / "make").mkdir(exist_ok=True)
    for name in ("work.py", "images.py"):
        shutil.copyfile(ROOT / "make" / name, checkout / "make" / name)
    request = {"profile": profile, "engine": engine, "revision": "a" * 40, "dependencies": []}
    run = allocate_run(checkout, "build", request, "images.json")
    receipt = run / "inputs/build/built-image-id"
    receipt.parent.mkdir()
    receipt.write_text(identity + "\n")
    publish_images(checkout, run, receipt, [])
    output, _facts = latest_output(checkout, "build", engine, profile)
    return output


def image_output(checkout, profile, engine):
    output, _facts = latest_output(checkout, "build", engine, profile)
    return output
