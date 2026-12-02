"""Compare preparation science with the pinned historical receipt."""

import hashlib
import json


def reference_preparation(content, reference):
    """Keep current provenance while checking every non-execution receipt field."""
    receipt = json.loads(content)
    if content != (json.dumps(receipt, indent=2, sort_keys=True) + '\n').encode():
        raise ValueError('Cannot compare preparation: receipt bytes are not canonical producer output')
    if not isinstance(receipt.get('execution'), dict):
        raise ValueError('Cannot compare preparation: its execution provenance is missing')
    # Only this comparison copy uses the reference execution. Neither receipt
    # is rewritten, and the original reference packet remains the oracle.
    comparison = receipt | {'execution': reference['preparation_execution']}
    encoded = (json.dumps(comparison, indent=2, sort_keys=True) + '\n').encode()
    expected = reference['evidence_identities']['prepared_receipt']
    if len(encoded) != expected['size'] or hashlib.sha256(encoded).hexdigest() != expected['sha256']:
        raise ValueError('Current preparation differs from the pinned scientific reference')
    return receipt
