"""Authored protocol data; these coordinates are not a native scientific witness."""

from provider_core.container_guard import require_container

require_container()

import hashlib
import json

from nmrnet_provider.smiles import GeneratedConformer, GeneratedConformers
from nmrnet_provider.source_contribution import ConformerCollection, ConformerResult, _encoded_result


def typed_result_size(reply):
    """Measure the same SDK typed result envelope used by the contribution."""

    return len(_encoded_result(ConformerResult(outcome=ConformerCollection(document=reply))))


SOURCE = b"C"
SETTINGS = {"seed": 17, "max_iterations": 200, "timeout_seconds": 1, "max_atoms": 128}

NATIVE_SETTINGS = {
    "randomSeed": 17,
    "numThreads": 1,
    "maxIterations": 200,
    "timeout": 1,
    "pruneRmsThresh": -1.0,
    "enforceChirality": True,
    "clearConfs": True,
    "trackFailures": True,
}


# silent-defaults: allow-contract -- These defaults select the authored two-conformer fixture; shortfall cases explicitly supply their IDs and count.
def collection(identifiers=(2, 0), *, requested=2):
    """Freeze recognizable IDs and bytes without loading RDKit or a model."""

    metadata = {
        "source_sha256": hashlib.sha256(SOURCE).hexdigest(),
        "requested_count": requested,
        "source_atoms": [
            {
                "source_atom_index": 0,
                "element": "C",
                "isotope": 0,
                "atom_map_number": 0,
                "formal_charge": 0,
                "chiral_tag": "CHI_UNSPECIFIED",
                "cip_code": None,
            }
        ],
        "source_bonds": [],
        "added_hydrogen_parents": [
            [index, 0]
            for index in range(1, 5)
        ],
        "component_count": 1,
        "model_projection": "Authored protocol fixture only.",
        "runtime": {"python": "fixture", "rdkit": "fixture"},
        "parser": {"sanitize": True, "removeHs": False, "allowCXSMILES": False, "parseName": False},
        "hydrogen_expansion": {"explicitOnly": False, "addCoords": False},
        "embedding": {
            "preset": "ETKDGv3",
            "requested_settings": NATIVE_SETTINGS,
            "parameters": {},
            "failure_counts": [0] * 15,
        },
    }

    stereo = json.dumps({"origin": "generated_coordinates", "method": "fixture", "atoms": [], "bonds": []}).encode()
    conformers = []

    for identifier in identifiers:
        request = (
            json
            .dumps(
                {
                    "coordinate_unit": "angstrom",
                    "atoms": ["C", "H", "H", "H", "H"],
                    "coordinates": [[identifier, 0, 0], [1, 1, 1], [-1, -1, 1], [-1, 1, -1], [1, -1, -1]],
                }
            )
            .encode()
        )

        conformers.append(GeneratedConformer(identifier, request, stereo))

    return GeneratedConformers(tuple(conformers), json.dumps(metadata).encode(), "PRIVATE_NATIVE_DIAGNOSTIC")
