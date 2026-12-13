"""Explicit reader policy for isolated geometry fixtures."""

from functools import partial
from pathlib import Path
import tomllib

from nmrnet_provider import upload_archive

_preparation = tomllib.loads(Path('/workspace/config/provider.toml.example').read_text())['preparation']
UPLOAD_LIMITS = {
    'max_members': _preparation['max_upload_members'],
    'max_listing_bytes': _preparation['max_upload_listing_bytes'],
}
inspect_upload = partial(upload_archive.inspect_upload, **UPLOAD_LIMITS)
select_member = partial(upload_archive.select_member, max_members=UPLOAD_LIMITS['max_members'])
