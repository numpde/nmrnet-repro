"""Author real retained image outputs for isolated launcher checkouts."""

import shutil
from pathlib import Path

from make.bootstrap.acquisition.tools.work import allocate_run, latest_output, publish_images


ROOT = Path("/workspace")


def publish_image(checkout, profile, identity, engine):
    (checkout / "make").mkdir(exist_ok=True)
    shutil.copytree(ROOT / "make/bootstrap", checkout / "make/bootstrap", dirs_exist_ok=True)
    for name in ("images.py",):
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
