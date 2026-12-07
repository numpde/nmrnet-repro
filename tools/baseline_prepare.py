"""Select intact reference records from already verified release data."""

from acquisition_tool.installer.tools.container_guard import require_container

require_container()

import argparse
import hashlib
import json
import math
import os
import pickle
import re
import tempfile
from pathlib import Path

from tools import artifacts

# Extraction receipts describe a small selected member set, never archive data.
# Cap the actual read so a damaged/growing receipt cannot exhaust the lane.
# repo-check: allow-module-constant
MAX_EXTRACTION_RECEIPT_BYTES = 1024 * 1024


def select_records(records, *, element, dictionary_tokens, count, max_atoms, max_tokens):
    """Take the first eligible records, retaining their original keys and bytes.

    The caller owns release verification before yielding pickled LMDB values.
    Iteration order determines reference order. max_atoms counts source atoms;
    max_tokens also counts the two boundary tokens. No coordinate, atom, mask,
    or target transformation occurs here.
    Receipts map the derived dataset indices back to original atom positions.
    """

    if element not in ("H", "C"):
        raise ValueError(f"Cannot select baseline records: element {element!r} must be H or C")

    for (name, value, minimum) in (("count", count, 1), ("max_atoms", max_atoms, 1), ("max_tokens", max_tokens, 3)):
        if not ((type(value) is int) and (minimum <= value)):
            raise ValueError(f"Cannot select baseline records: {name} must be an integer >= {minimum}")

    vocabulary = set(dictionary_tokens)
    selected = []
    receipt = []
    seen_keys = set()

    skipped = {
        "over atom/token limit": 0,
        "no labeled element atom": 0,
        "non-finite coordinates": 0,
        "non-finite targets": 0,
    }

    for (key, raw) in records:
        if key in seen_keys:
            raise ValueError(f"Cannot select baseline records: duplicate source key {key.hex()!r}")

        seen_keys.add(key)

        try:
            record = pickle.loads(raw)
            atoms = record["atoms"]
            atom_count = len(atoms)
            coordinates = record["coordinates"]
            targets = record["atoms_target"]
            mask = record["atoms_target_mask"]

            for (field, values) in (("coordinates", coordinates), ("atoms_target", targets), ("atoms_target_mask", mask)):
                if len(values) != atom_count:
                    raise ValueError(f"Cannot select record: {field} must align with {atom_count} atoms")

            if any((len(row) != 3) for row in coordinates):
                raise ValueError("Cannot select record: coordinates must have three values per atom")

            if any((value not in (0, 1)) for value in mask):
                raise ValueError("Cannot select record: atoms_target_mask must contain only 0 or 1")

            for atom in atoms:
                if atom not in vocabulary:
                    raise ValueError(f"Cannot select record: dictionary has no dedicated token for {atom!r}")
        except Exception as error:
            error.add_note(f"Source LMDB key: {key.hex()}")
            raise

        # Upstream CroppingDataset changes atoms/coordinates but leaves targets
        # and masks intact; reject oversized records to preserve atom alignment.
        # https://github.com/numpde/fork-of-NMRNetplusplus/blob/3ba8b9c2f3d0a390d00685d238618345c6ab24d7/uninmr/data/cropping_dataset.py#L27-L38
        if (atom_count > max_atoms) or ((atom_count + 2) > max_tokens):
            skipped["over atom/token limit"] += 1

            continue

        indices = [index for (index, atom) in enumerate(atoms) if (atom == element) and (mask[index] == 1)]

        if len(indices) == 0:
            skipped["no labeled element atom"] += 1

            continue

        try:
            finite_coordinates = all(math.isfinite(value) for row in coordinates for value in row)
        except Exception as error:
            error.add_note(f"Source LMDB key: {key.hex()}")
            raise

        if not finite_coordinates:
            skipped["non-finite coordinates"] += 1

            continue

        try:
            finite_targets = all(math.isfinite(value) for value in targets)
        except Exception as error:
            error.add_note(f"Source LMDB key: {key.hex()}")
            raise

        if not finite_targets:
            skipped["non-finite targets"] += 1

            continue

        # SolventDataset distinguishes a missing key (0) from an unknown value
        # (3), including explicit None. Record its effective category unchanged.
        # https://github.com/numpde/fork-of-NMRNetplusplus/blob/3ba8b9c2f3d0a390d00685d238618345c6ab24d7/uninmr/data/key_dataset.py#L23-L40
        try:
            solvent_present = ("nmr_solvent" in record)
            solvent = record.get("nmr_solvent")

            # silent-defaults: allow-contract -- Preserve pinned SolventDataset missing/known/other categories; proof=tests/test_baseline_prepare.py::SelectionTests.test_solvent_receipt_matches_upstream_categories
            category = {"CDCl3": 1, "DMSO-d6": 2}.get(solvent, 3) if solvent_present else 0
        except Exception as error:
            error.add_note(f"Source LMDB key: {key.hex()}")
            raise

        receipt.append(
            {
                "dataset_index": len(selected),
                "key_hex": key.hex(),
                "raw_sha256": hashlib.sha256(raw).hexdigest(),
                "atom_count": atom_count,
                "selected_atom_indices": indices,
                "selected_labels": [
                    float(targets[index])
                    for index in indices
                ],
                "solvent_present": solvent_present,
                "raw_solvent": solvent,
                "effective_solvent_category": category,
            }
        )

        selected.append((key, raw))

        if len(selected) == count:
            return (selected, receipt)

    skipped_summary = ", ".join(f"{reason}: {count}" for (reason, count) in skipped.items() if count)

    if not skipped_summary:
        skipped_summary = "none"

    raise ValueError(
        f"Cannot select {element} baseline: requested {count} records, found {len(selected)} "
        f"with finite labels and coordinates within max_atoms={max_atoms}, max_tokens={max_tokens}; "
        f"skipped candidates: {skipped_summary}"
    )


def file_identity(path):
    digest = hashlib.sha256()
    size = 0

    with artifacts.regular_file(path, os.O_RDONLY) as stream:
        while chunk := stream.read(artifacts.CHUNK_BYTES):
            size += len(chunk)

            digest.update(chunk)

    return {"size": size, "sha256": digest.hexdigest()}


def execution_identity(*, image_id, repository_revision, tool_sources):
    """Record mounted tool bytes separately from the caller's Git/image identities.

    tools/baseline.sh supplies repository-relative names paired with their
    read-only mount paths. HEAD identifies the parent revision; tool hashes
    also identify uncommitted edits. The image owns scientific dependencies
    and upstream model source.
    """

    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("Cannot record baseline provenance: image_id must be an immutable sha256 image ID")

    if not re.fullmatch(r"[0-9a-f]{40}", repository_revision):
        raise ValueError("Cannot record baseline provenance: repository_revision must be a full Git commit ID")

    tool_identities = {}

    for (name, mounted_path) in tool_sources:
        if not isinstance(name, str):
            raise ValueError("Cannot record baseline provenance: tool source name must be an exact repository-relative path")

        path_parts = name.split("/")

        if (not path_parts) or any((part in ("", ".", "..")) for part in path_parts):
            raise ValueError("Cannot record baseline provenance: tool source name must be an exact repository-relative path")

        if name in tool_identities:
            raise ValueError(f"Cannot record baseline provenance: duplicate tool source name {name!r}")

        path = Path(mounted_path)

        if not path.is_absolute():
            raise ValueError(f"Cannot record baseline provenance: mounted tool source path for {name!r} must be absolute")

        tool_identities[name] = file_identity(path)

    return {
        "image_id": image_id,
        "repository_revision": repository_revision,
        "runtime_identity_source": "caller",
        "tool_sources": tool_identities,
    }


def _member_source(prepared, archive, selection):
    """Resolve one selected member and its extraction receipt without reading it."""
    names = selection["members"]

    if not isinstance(names, list) or (len(names) != 1):
        raise ValueError("Cannot prepare baseline: each source selection must name exactly one member")

    name = artifacts.safe_member_name(names[0])
    limit = selection["max_bytes"]

    if not ((type(limit) is int) and (limit > 0)):
        raise ValueError("Cannot prepare baseline: selection max_bytes must be a positive integer")

    with artifacts.regular_file(prepared / "provenance.json", os.O_RDONLY) as stream:
        receipt_bytes = stream.read(MAX_EXTRACTION_RECEIPT_BYTES + 1)

    if not (len(receipt_bytes) <= MAX_EXTRACTION_RECEIPT_BYTES):
        raise ValueError("Cannot prepare baseline: extraction provenance exceeds the 1 MiB byte limit")

    provenance = json.loads(receipt_bytes)

    if provenance["archive"] != archive:
        raise ValueError(f"Cannot prepare baseline: {archive['name']!r} disagrees with the extraction archive provenance")

    if name not in provenance["members"]:
        raise ValueError(f"Cannot prepare {name!r}: member is missing from extraction provenance")

    path = prepared / name

    if not path.resolve().is_relative_to(prepared.resolve()):
        raise ValueError(f"Cannot prepare {name!r}: member resolves outside its extracted directory")

    return (path, name, limit, provenance["archive_sha256"], provenance["members"][name])


def _check_member_identity(name, actual, expected):
    for field in ("size", "sha256"):
        if actual[field] != expected[field]:
            raise ValueError(f"Cannot prepare {name!r}: {field} differs from extraction provenance")


def verified_member(prepared, archive, selection):
    """Recheck an extracted member against the acquisition owner's receipt.

    The preparation lane must mount these source directories read-only. This
    binds extracted bytes to the checked archive receipt, without claiming that
    the locally computed member SHA-256 independently authenticates the release.
    """
    (path, name, limit, archive_sha256, expected) = _member_source(prepared, archive, selection)

    if not (path.stat().st_size <= limit):
        raise ValueError(f"Cannot prepare {name!r}: size exceeds selection max_bytes={limit}")

    actual = file_identity(path)

    _check_member_identity(name, actual, expected)

    return (path, {"archive": archive, "archive_sha256": archive_sha256, "member": name, **actual})


def verified_member_bytes(prepared, archive, selection):
    """Return bounded bytes only when their identity matches extraction provenance."""
    (path, name, limit, archive_sha256, expected) = _member_source(prepared, archive, selection)
    content = bytearray()

    with artifacts.regular_file(path, os.O_RDONLY) as stream:
        if not (os.fstat(stream.fileno()).st_size <= limit):
            raise ValueError(f"Cannot prepare {name!r}: size exceeds selection max_bytes={limit}")

        while len(content) <= limit:
            remaining = limit + 1 - len(content)
            chunk = stream.read(min(artifacts.CHUNK_BYTES, remaining))

            if chunk == b"":
                break

            content.extend(chunk)

    if not (len(content) <= limit):
        raise ValueError(f"Cannot prepare {name!r}: source exceeds selection max_bytes={limit}")

    actual = {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}

    _check_member_identity(name, actual, expected)

    return (bytes(content), {"archive": archive, "archive_sha256": archive_sha256, "member": name, **actual})


def write_split(directory, selected, dictionary):
    """Write original LMDB values, then reopen both files to verify their mapping."""

    # Keep LMDB loading at the write boundary so source and selector checks
    # remain usable without the scientific execution dependencies.
    import lmdb  # noqa: PLC0415

    directory.mkdir()
    database = directory / "valid.lmdb"
    keys = [key for (key, _) in selected]
    map_size = (1 << 20) + 4 * sum((len(key) + len(raw)) for (key, raw) in selected)

    with lmdb.open(str(database), subdir=False, map_size=map_size) as environment:
        with environment.begin(write=True) as transaction:
            for (key, raw) in selected:
                if not transaction.put(key, raw, overwrite=False):
                    raise ValueError(f"Cannot prepare {directory.name}: duplicate LMDB key {key.hex()!r}")

        environment.sync()

    (directory / "valid.lmdb-lock").unlink()

    # LMDBDataset consumes this ordered key cache or creates it beside the data.
    # Supply it now so inference can mount the prepared split read-only.
    # https://github.com/numpde/fork-of-NMRNetplusplus/blob/3ba8b9c2f3d0a390d00685d238618345c6ab24d7/uninmr/data/lmdb_dataset.py#L17-L33
    companion = directory / "valid_dbid.pkl"

    companion.write_bytes(pickle.dumps(keys, protocol=4))
    (directory / "dict.txt").write_bytes(dictionary)

    copied_keys = pickle.loads(companion.read_bytes())

    if copied_keys != keys:
        raise ValueError(f"Cannot prepare {directory.name}: valid_dbid.pkl changed record order")

    with (
        lmdb.open(str(database), subdir=False, readonly=True, lock=False) as environment,
        environment.begin() as transaction,
    ):
        if transaction.stat()["entries"] != len(keys):
            raise ValueError(f"Cannot prepare {directory.name}: copied LMDB record count differs")

        for (key, original) in selected:
            if transaction.get(key) != original:
                raise ValueError(f"Cannot prepare {directory.name}: copied bytes differ for key {key.hex()!r}")

    return {name: file_identity(directory / name) for name in ("valid.lmdb", "valid_dbid.pkl", "dict.txt")}


def prepare(
    prepared_root,
    declaration_path,
    data_selection_path,
    dictionary_selection_path,
    output,
    *,
    image_id,
    repository_revision,
    tool_sources,
    count,
    max_atoms,
    max_tokens,
):
    """Publish both reference subsets only after every copy and identity check."""

    from acquisition_tool.context import publish_directory

    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Cannot prepare baseline: output {str(output)!r} already exists")

    execution = execution_identity(
        image_id=image_id,
        repository_revision=repository_revision,
        tool_sources=tool_sources
    )

    declaration = artifacts.load_declaration(declaration_path)
    archives = {item["name"]: item for item in declaration["files"]}
    sources = {}
    paths = {}

    for (role, selection_path) in (("data", data_selection_path), ("dictionary", dictionary_selection_path)):
        if not selection_path.name.endswith(".selection.json"):
            raise ValueError("Cannot prepare baseline: source declarations must be named <archive>.selection.json")

        stem = selection_path.name.removesuffix(".selection.json")
        archive_name = stem + ".zip"

        if archive_name not in archives:
            raise ValueError(f"Cannot prepare baseline: archive {archive_name!r} is not declared")

        selection = json.loads(selection_path.read_text())
        (paths[role], sources[role]) = verified_member(prepared_root / stem, archives[archive_name], selection)

    # Load the scientific stack only after source receipt checks; source/unit
    # checks must remain usable without those execution dependencies.
    import lmdb  # noqa: PLC0415

    from unicore.data import Dictionary  # noqa: PLC0415

    dictionary_bytes = paths["dictionary"].read_bytes()
    dictionary = Dictionary.load(str(paths["dictionary"]))
    symbols_before_mask = list(dictionary.symbols)

    # Match UniNMRTask's dictionary extension so receipts use runtime indices.
    # https://github.com/numpde/fork-of-NMRNetplusplus/blob/3ba8b9c2f3d0a390d00685d238618345c6ab24d7/uninmr/tasks/uninmr.py#L174-L180
    mask_index = dictionary.add_symbol("[MASK]", is_special=True)

    tokens = list(dictionary.symbols)

    output.parent.mkdir(parents=True, exist_ok=True)
    staged = Path(tempfile.mkdtemp(prefix=f".{output.name}.partial-", dir=output.parent))

    # Preserve partial scientific output in the owning dated run after failure.
    receipt = {
        "record_id": declaration["record_id"],
        "doi": declaration["doi"],
        "execution": execution,
        "sources": sources,
        "dictionary": {
            "symbols_before_task": symbols_before_mask,
            "symbols": tokens,
            "task_special_token": {"symbol": "[MASK]", "index": mask_index},
        },
        "selection": {"count_per_element": count, "max_atoms": max_atoms, "max_tokens": max_tokens},
        "elements": {},
    }

    with (
        lmdb.open(
            str(paths["data"]),
            subdir=False,
            readonly=True,
            lock=False,
            readahead=False,
            meminit=False
        ) as environment,
        environment.begin() as transaction,
    ):
        for element in ("H", "C"):
            with transaction.cursor() as cursor:
                (selected, records) = select_records(
                    cursor,
                    element=element,
                    dictionary_tokens=tokens,
                    count=count,
                    max_atoms=max_atoms,
                    max_tokens=max_tokens,
                )

            files = write_split(staged / element, selected, dictionary_bytes)

            receipt["elements"][element] = {
                "records": records,
                "record_count": len(records),
                "selected_atom_count": sum(
                    len(record["selected_atom_indices"])
                    for record in records
                ),
                "files": files,
            }

    (staged / "provenance.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")

    for (root, _, files) in os.walk(staged, topdown=False):
        for name in files:
            with (Path(root) / name).open("rb") as stream:
                os.fsync(stream.fileno())

        artifacts.fsync_directory(Path(root))

    publish_directory(staged, output)
    artifacts.fsync_directory(output.parent)

    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--prepared-root", type=Path, required=True)
    parser.add_argument("--declaration", type=Path, required=True)
    parser.add_argument("--data-selection", type=Path, required=True)
    parser.add_argument("--dictionary-selection", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--image-id", required=True)
    parser.add_argument("--repository-revision", required=True)

    parser.add_argument(
        "--tool-source",
        nargs=2,
        action="append",
        required=True,
        metavar=("REPOSITORY_PATH", "MOUNTED_PATH")
    )

    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--max-atoms", type=int, required=True)
    parser.add_argument("--max-tokens", type=int, required=True)
    args = parser.parse_args()

    prepare(
        args.prepared_root,
        args.declaration,
        args.data_selection,
        args.dictionary_selection,
        args.output,
        image_id=args.image_id,
        repository_revision=args.repository_revision,
        tool_sources=[
            (name, Path(path))
            for (name, path) in args.tool_source
        ],
        count=args.count,
        max_atoms=args.max_atoms,
        max_tokens=args.max_tokens,
    )


if __name__ == "__main__":
    main()
