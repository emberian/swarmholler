import hashlib
import io
import struct
import tempfile
import unittest
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import zip_member_fetch as zmf


class BytesReader:
    def __init__(self, data):
        self.data = data
        self.outer_file_size = len(data)

    def read(self, start, length):
        return self.data[start : start + length]


def zip_bytes(entries, compression=ZIP_STORED):
    stream = io.BytesIO()
    with ZipFile(stream, "w", compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return stream.getvalue()


class ZipMemberFetchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = b"%PDF-1.4\nAn original synthetic test payload\n%%EOF\n"
        self.name = "book.pdf"

    def info(self, archive, name=None):
        with ZipFile(io.BytesIO(archive)) as zf:
            return zf.getinfo(name or self.name)

    def test_extracts_stored_and_deflated_members(self):
        for compression in (ZIP_STORED, ZIP_DEFLATED):
            with self.subTest(compression=compression):
                archive = zip_bytes([(self.name, self.data)], compression)
                info = self.info(archive)
                reader = BytesReader(archive)
                start, end = zmf.member_range(reader, info)
                output = self.root / f"member-{compression}"
                digest = zmf.extract_member(reader, info, start, end, output)
                self.assertEqual(output.read_bytes(), self.data)
                self.assertEqual(digest, hashlib.md5(self.data).hexdigest())

    def test_rejects_bad_headers_crc_and_unsupported_members(self):
        archive = zip_bytes([(self.name, self.data)])
        info = self.info(archive)
        start, end = zmf.member_range(BytesReader(archive), info)

        mutations = {
            "flags": (6, b"\x08\x00"),
            "method": (8, struct.pack("<H", 8)),
            "crc": (14, struct.pack("<I", info.CRC ^ 1)),
            "name": (30, b"x"),
        }
        for label, (offset, replacement) in mutations.items():
            with self.subTest(label=label):
                broken = bytearray(archive)
                broken[offset : offset + len(replacement)] = replacement
                with self.assertRaises(ValueError):
                    zmf.member_range(BytesReader(broken), info)

        corrupt = self.info(archive)
        corrupt.CRC ^= 1
        with self.assertRaisesRegex(ValueError, "CRC mismatch"):
            zmf.extract_member(
                BytesReader(archive),
                corrupt,
                start,
                end,
                self.root / "bad-crc",
            )

        unsupported = self.info(archive)
        unsupported.compress_type = 12
        with self.assertRaises(zmf.UnsupportedMember):
            zmf.extract_member(
                BytesReader(archive),
                unsupported,
                start,
                end,
                self.root / "unsupported",
            )

        encrypted = self.info(archive)
        encrypted.flag_bits |= 0x1
        with self.assertRaisesRegex(ValueError, "Encrypted"):
            zmf.extract_member(
                BytesReader(archive),
                encrypted,
                start,
                end,
                self.root / "encrypted",
            )
