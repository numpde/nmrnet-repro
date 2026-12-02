"""Author retained lock outputs for finite package launcher fixtures."""

from make.bootstrap.acquisition.tools.work import allocate_run, complete_run


def publish_lock(checkout, profile, engine, identity):
    request = {"profile": profile, "engine": engine, "revision": "a" * 40, "dependencies": []}
    run = allocate_run(checkout, "lock", request, "stage.json")
    payload = run / "inputs/stage"
    payload.mkdir(mode=0o700)
    (payload / "image-id").write_text(identity + "\n")
    (payload / (profile + ".lock")).write_bytes(b"reviewed fixture lock\n")
    report = "advisories.json" if profile == "inference" else "preparation-advisories.json"
    (payload / report).write_bytes(b"reviewed fixture report\n")
    complete_run(checkout, run, {"stage": "inputs/stage"}, "success")
    return run.with_name(run.name.removesuffix(".in-progress")) / "inputs/stage"
