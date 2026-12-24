import csv
import hashlib
import io
import lzma
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import scimag


class SciMag(unittest.TestCase):
    def test_lookup(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(scimag, "INDEX", Path(tmp) / "db"),
        ):
            self.assertFalse(scimag.status()["ready"])
            self.assertEqual(scimag.lookup("10.1234/foo"), [])
            scimag.INDEX.mkdir()
            data = io.StringIO()
            writer = csv.writer(data, delimiter="\t")
            writer.writerow(["ID", "DOI"] + [""] * 14 + ["MD5"])
            digest = "0123456789abcdef" * 2
            writer.writerow(
                [44768452, "10.1234/Foo", "line\nbreak\ttab"] + [""] * 13 + [digest]
            )
            writer.writerow([44768453, "10.1234/foo"] + [""] * 15)
            writer.writerow([44768454, ""] + [""] * 15)
            data.seek(0)
            scimag._index(data, scimag.INDEX)
            self.assertEqual(
                scimag.status(), dict(ready=True, count=2, missing_doi=1, missing_md5=1)
            )
            rows = scimag.lookup("https://doi.org/10.1234/foo")
            self.assertEqual(
                rows[0],
                dict(
                    scimag_id=44768452,
                    md5=digest,
                    name="sm_44700000-44799999.torrent",
                    zip_name="libgen.scimag44768000-44768999.zip",
                ),
            )
            self.assertEqual(rows[1]["md5"], "")
            self.assertEqual(scimag.lookup(" DOI: 10.1234/FOO  "), rows)
            self.assertFalse(scimag.lookup("10.1234/not-present"))

    def test_build_uses_stdlib_lzma(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "scimag.tsv.xz"
            index = root / "db"
            digest = "0123456789abcdef" * 2
            with lzma.open(archive, "wt", encoding="utf8", newline="") as out:
                writer = csv.writer(out, delimiter="\t")
                writer.writerow(["ID", "DOI"] + [""] * 14 + ["MD5"])
                writer.writerow([44768452, "10.1234/Foo"] + [""] * 14 + [digest])
                writer.writerow([44768453, ""] + [""] * 15)
            sha = hashlib.sha256(archive.read_bytes()).hexdigest()
            with (
                patch.object(scimag, "ROOT", root),
                patch.object(scimag, "INPUT", archive),
                patch.object(scimag, "INDEX", index),
                patch.object(scimag, "SHA256", sha),
                patch.object(scimag, "EXPECTED_RECORDS", 2),
                patch.object(
                    scimag.subprocess,
                    "Popen",
                    side_effect=AssertionError("external xz should not be called"),
                ),
            ):
                stats = scimag.build()
                self.assertEqual(stats, dict(count=1, missing_md5=0, missing_doi=1))
                self.assertEqual(scimag.lookup("10.1234/foo")[0]["md5"], digest)
