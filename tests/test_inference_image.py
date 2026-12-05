"""Verify pinned source admission before setup execution and image lane authority."""

import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import build_unicore


class SourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()

        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.pool = self.root / "wheelhouse"

        self.pool.mkdir()
        self.archive = self.pool / ("Uni-Core-" + "a" * 40 + ".tar.gz")
        self.declaration = self.root / "source.json"
        self.prefix = "Uni-Core-" + "a" * 40

    def write_archive(self, members):
        with tarfile.open(self.archive, "w:gz") as archive:
            for (name, kind, body) in members:
                info = tarfile.TarInfo(name)
                info.type = kind

                # silent-defaults: allow-contract -- Regular tar fixture members carry their declared payload length; nonregular rejection stimuli carry no payload; proof=tests/test_inference_image.py::SourceTests.test_unsafe_paths_links_duplicates_and_wrong_root_never_execute
                info.size = len(body) if kind == tarfile.REGTYPE else 0

                if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                    info.linkname = "../../outside"

                archive.addfile(info, io.BytesIO(body))

        body = self.archive.read_bytes()

        self.declaration.write_text(
            json.dumps(
                {
                    "name": "unicore",
                    "version": "0.0.1",
                    "commit": "a" * 40,
                    "url": "https://codeload.github.com/dptech-corp/Uni-Core/tar.gz/" + "a" * 40,
                    "size": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                }
            )
        )

    def build(self):
        with build_unicore.source_tree(self.pool, self.declaration) as source:
            self.assertEqual(b"setup", (source / "setup.py").read_bytes())

    def test_verified_source_is_admitted_without_backend_execution(self):
        self.write_archive([(self.prefix + "/setup.py", tarfile.REGTYPE, b"setup")])
        self.build()

    def test_hash_mismatch_is_rejected_before_archive_processing(self):
        self.write_archive([(self.prefix + "/setup.py", tarfile.REGTYPE, b"setup")])
        self.archive.write_bytes(b"changed")

        with (
            patch.object(build_unicore.tarfile, "open", side_effect=AssertionError("archive parsed")),
            self.assertRaisesRegex(ValueError, "hash|size"),
        ):
            self.build()

    def test_unsafe_paths_links_duplicates_and_wrong_root_never_execute(self):
        bad_members = [
            [(self.prefix + "/../outside", tarfile.REGTYPE, b"bad")],
            [("/absolute", tarfile.REGTYPE, b"bad")],
            [("another-root/setup.py", tarfile.REGTYPE, b"bad")],
            [(self.prefix + "/link", tarfile.SYMTYPE, b"")],
            [(self.prefix + "/link", tarfile.LNKTYPE, b"")],
            [(self.prefix + "/pipe", tarfile.FIFOTYPE, b"")],
            [(self.prefix + "/same", tarfile.REGTYPE, b"a"), (self.prefix + "/same", tarfile.REGTYPE, b"b")],
        ]

        for members in bad_members:
            with self.subTest(members=members):
                self.write_archive([(self.prefix + "/setup.py", tarfile.REGTYPE, b"setup"), *members])

                with (
                    self.assertRaises(ValueError),
                ):
                    self.build()

                self.assertFalse((self.root / "outside").exists())

    def test_expanded_archive_and_member_count_are_bounded(self):
        self.write_archive([(self.prefix + "/setup.py", tarfile.REGTYPE, b"x" * 4096)])

        with (
            patch.object(build_unicore, "MAX_ARCHIVE_BYTES", 1024),
            self.assertRaisesRegex(ValueError, "limit"),
        ):
            self.build()

        with patch.object(build_unicore, "MAX_MEMBERS", 0), self.assertRaisesRegex(ValueError, "members"):
            self.build()

    def test_missing_setup_is_rejected(self):
        for members in (
            [(self.prefix + "/README.md", tarfile.REGTYPE, b"readme")],
            [(self.prefix + "/setup.py", tarfile.DIRTYPE, b"")],
        ):
            self.write_archive(members)

            with (
                self.assertRaisesRegex(ValueError, "setup.py"),
            ):
                self.build()
