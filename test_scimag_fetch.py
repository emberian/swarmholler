import hashlib
import io
import json
import shutil
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

import scimag_fetch as sf
from test_retrieval import encode

REAL_MEMBERS = (
    (
        "10.1002/%28sici%29%281997%295%3A1%3C1%3A%3Aaid-nt1%3E3.0.co%3B2-8.pdf",
        "10.1002/(sici)(1997)5:1<1::aid-nt1>3.0.co;2-8",
    ),
    (
        "10.1002/%28sici%291096-8628%2819960712%2964%3A1%3C1%3A%3Aaid-ajmg1%3E3.0.co%3B2-z.pdf",
        "10.1002/(sici)1096-8628(19960712)64:1<1::aid-ajmg1>3.0.co;2-z",
    ),
    (
        "10.1002/%28sici%29%281997%295%3A1%3C14%3A%3Aaid-nt2%3E3.0.co%3B2-8.pdf",
        "10.1002/(sici)(1997)5:1<14::aid-nt2>3.0.co;2-8",
    ),
    (
        "10.1111/j.1745-4565.2004.tb00378.x.pdf",
        "10.1111/j.1745-4565.2004.tb00378.x",
    ),
    (
        "10.1016/j.nmd.2012.06.261.pdf",
        "10.1016/j.nmd.2012.06.261",
    ),
    (
        "10.1061/40853%28217%2913.pdf",
        "10.1061/40853(217)13",
    ),
)


def zip_bytes(entries, compression=ZIP_DEFLATED):
    stream = io.BytesIO()
    with ZipFile(stream, "w", compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return stream.getvalue()


class SciMagMemberSelection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paper = b"%PDF-1.4\nAn original synthetic test payload\n%%EOF\n"

    def test_resolves_real_url_encoded_doi_name(self):
        for name, doi in REAL_MEMBERS:
            with self.subTest(doi=doi):
                archive = zip_bytes([(name, self.paper)])
                with ZipFile(io.BytesIO(archive)) as zf:
                    info = sf._named_member(
                        zf.infolist(), "https://doi.org/" + doi.upper()
                    )
                self.assertEqual(info.filename, name)

    def test_member_must_be_unique(self):
        name = REAL_MEMBERS[0][0]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            archive = zip_bytes([(name, b"%PDF-first"), (name, b"%PDF-second")])
        with (
            ZipFile(io.BytesIO(archive)) as zf,
            self.assertRaises(sf._TryWholeArchive),
        ):
            sf._named_member(zf.infolist(), REAL_MEMBERS[0][1])

    def test_wrong_member_digest_uses_whole_zip_fallback(self):
        name = REAL_MEMBERS[1][0]
        full_zip = zip_bytes([(name, self.paper)])
        with ZipFile(io.BytesIO(full_zip)) as zf:
            info = zf.getinfo(name)
        hit = {
            "md5": hashlib.md5(self.paper).hexdigest(),
            "name": "sm_00000000-00099999.torrent",
            "zip_name": "libgen.scimag00000000-00000999.zip",
        }

        def deliver_member(*args, output, **kwargs):
            output.write_bytes(self.paper)
            return "f" * 32

        def deliver_archive(path, idx, stage, timeout, local=False):
            archive = stage / "book"
            archive.write_bytes(full_zip)
            return archive

        output = self.root / "out"
        with (
            patch.object(sf.scimag, "lookup", return_value=[hit]),
            patch.object(
                sf, "_manifest", return_value=(Path("unused.torrent"), "0" * 40)
            ),
            patch.object(sf, "select", return_value=(1, len(full_zip))),
            patch.object(
                sf.zip_member_fetch, "read_directory", return_value=([info], set())
            ),
            patch.object(
                sf.zip_member_fetch, "read_member", side_effect=deliver_member
            ),
            patch.object(sf.retrieval, "transfer", side_effect=deliver_archive),
        ):
            saved = sf.download(
                "https://doi.org/" + REAL_MEMBERS[1][1], output, local=True
            )
        self.assertEqual(saved.read_bytes(), self.paper)
        self.assertEqual(list(output.iterdir()), [saved])


@unittest.skipUnless(shutil.which("aria2c"), "needs aria2c")
class SciMagFetch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out"
        self.paper = b"%PDF-1.4\nAn original synthetic test payload\n%%EOF\n"
        self.hit = {
            "md5": hashlib.md5(self.paper).hexdigest(),
            "name": "sm_00000000-00099999.torrent",
            "zip_name": "libgen.scimag00000000-00000999.zip",
        }
        data = io.BytesIO()
        with ZipFile(data, "w", ZIP_DEFLATED) as z:
            z.writestr("irrelevant.pdf", b"%PDF-other")
            z.writestr("../../escape.pdf", self.paper)
        self.payload = data.getvalue()
        info = {
            b"name": b"00000000",
            b"piece length": 16384,
            b"pieces": hashlib.sha1(b"x" + self.payload).digest(),
            b"files": [
                {b"length": 1, b"path": [b"not-this.zip"]},
                {
                    b"length": len(self.payload),
                    b"path": [self.hit["zip_name"].encode()],
                },
            ],
        }
        (self.root / self.hit["name"]).write_bytes(encode({b"info": info}))
        self.btih = hashlib.sha1(encode(info)).hexdigest()
        (self.root / "torrents.json").write_text(
            json.dumps(
                [
                    dict(
                        display_name=self.hit["name"],
                        group_name="scihub",
                        url="",
                        btih=self.btih,
                    )
                ]
            )
        )
        self.enterContext(patch.object(sf.scimag, "ROOT", self.root))
        self.enterContext(patch.object(sf.scimag, "lookup", return_value=[self.hit]))
        self.enterContext(
            patch.object(
                sf,
                "_named_download",
                side_effect=sf._TryWholeArchive,
            )
        )
        self.transfer = self.enterContext(
            patch.object(sf.retrieval, "transfer", side_effect=self.deliver)
        )

    def deliver(self, path, idx, stage, timeout, local=False):
        self.assertEqual(idx, 2)
        archive = stage / "book"
        archive.write_bytes(self.payload)
        return archive

    def test_single_pdf(self):
        saved = sf.download("10.1234/demo", self.out)
        self.assertEqual(saved.read_bytes(), self.paper)
        self.assertEqual(list(self.out.iterdir()), [saved])
        self.assertFalse((self.root / "escape.pdf").exists())
        with self.assertRaises(FileExistsError):
            sf.download("10.1234/demo", self.out)
        self.transfer.assert_called_once()

    def test_bad_md5(self):
        self.hit["md5"] = "f" * 32
        with self.assertRaisesRegex(ValueError, "No PDF"):
            sf.download("10.1234/demo", self.out)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_missing_zip(self):
        self.hit["zip_name"] = "something.zip"
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            sf.download("10.1234/demo", self.out)
        self.transfer.assert_not_called()

    def test_space(self):
        with patch("scimag_fetch.shutil.disk_usage") as usage:
            usage.return_value.free = 1
            with self.assertRaises(OSError):
                sf.download("10.1234/demo", self.out)
            self.transfer.assert_not_called()

    def test_missing_libtorrent_is_not_a_fallback(self):
        with (
            patch.object(
                sf,
                "_named_download",
                side_effect=sf.piece_fetch.PieceFetchUnavailable("missing"),
            ),
            self.assertRaises(sf.piece_fetch.PieceFetchUnavailable),
        ):
            sf.download("10.1234/demo", self.out)
        self.transfer.assert_not_called()
