import gc
import hashlib
import io
import random
import socket
import struct
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

import piece_fetch
import scimag_fetch
from test_retrieval import Tracker, encode
from test_scimag_fetch import REAL_MEMBERS


class SeederTracker(Tracker):
    """Keep returning the original seeder even if a partial leecher says left=0."""

    def do_GET(self):
        params = parse_qs(urlsplit(self.path).query)
        if params.get("left") == ["0"] and not self.server.ready.is_set():
            self.server.port = int(params["port"][0])
            self.server.ready.set()
        peers = b""
        if self.server.ready.is_set() and self.server.port:
            peers = socket.inet_aton("127.0.0.1") + struct.pack("!H", self.server.port)
        data = encode({b"interval": 2, b"peers": peers})
        try:
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except BrokenPipeError:
            pass


class ExactZipFetch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        self.tracker = ThreadingHTTPServer(("127.0.0.1", 0), SeederTracker)
        self.tracker.ready = threading.Event()
        threading.Thread(target=self.tracker.serve_forever, daemon=True).start()
        self.addCleanup(self.tracker.server_close)
        self.addCleanup(self.tracker.shutdown)

        rng = random.Random(7)
        self.member, self.doi = REAL_MEMBERS[1]
        archive = io.BytesIO()
        with ZipFile(archive, "w", ZIP_DEFLATED) as zf:
            zf.writestr(REAL_MEMBERS[0][0], b"%PDF-other")
            for i in range(12):
                zf.writestr(f"filler-before-{i}.pdf", rng.randbytes(20_000))
            self.paper = b"%PDF-1.4\n" + rng.randbytes(18_000) + b"\n%%EOF\n"
            zf.writestr(self.member, self.paper)
            zf.writestr(REAL_MEMBERS[2][0], b"%PDF-third")
            for i in range(12):
                zf.writestr(f"filler-after-{i}.pdf", rng.randbytes(20_000))
        self.archive_bytes = archive.getvalue()

        piece_length = self.piece_length = 16_384
        cd_size = struct.unpack_from("<I", self.archive_bytes, -10)[0]
        tail_segment = 64
        self.assertGreater(cd_size, tail_segment)
        base_length = 180_000
        remainder = (base_length + len(self.archive_bytes)) % piece_length
        before_length = base_length + (tail_segment - remainder) % piece_length
        self.payloads = [
            ("before.bin", rng.randbytes(before_length)),
            ("archive.zip", self.archive_bytes),
            ("after.bin", rng.randbytes(180_000)),
        ]
        self.seed_root = self.root / "seed"
        torrent_root = self.seed_root / "pack"
        torrent_root.mkdir(parents=True)
        for name, data in self.payloads:
            (torrent_root / name).write_bytes(data)

        all_bytes = b"".join(data for _, data in self.payloads)
        pieces = b"".join(
            hashlib.sha1(all_bytes[i : i + piece_length]).digest()
            for i in range(0, len(all_bytes), piece_length)
        )
        info = {
            b"name": b"pack",
            b"piece length": piece_length,
            b"pieces": pieces,
            b"files": [
                {b"length": len(data), b"path": [name.encode()]}
                for name, data in self.payloads
            ],
        }
        self.btih = hashlib.sha1(encode(info)).hexdigest()
        self.torrent = self.root / "pack.torrent"
        self.torrent.write_bytes(
            encode(
                {
                    b"announce": (
                        f"http://127.0.0.1:{self.tracker.server_port}/announce"
                    ).encode(),
                    b"info": info,
                }
            )
        )

        lt = piece_fetch._load_libtorrent()
        settings = lt.default_settings()
        settings["listen_interfaces"] = "127.0.0.1:0"
        settings["enable_dht"] = False
        settings["enable_lsd"] = False
        settings["enable_upnp"] = False
        settings["enable_natpmp"] = False
        settings["stop_tracker_timeout"] = 0
        settings["allow_multiple_connections_per_ip"] = True
        self.seed_session = lt.session(settings)
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(str(self.torrent))
        params.save_path = str(self.seed_root)
        self.seed_handle = self.seed_session.add_torrent(params)
        self.seed_handle.force_reannounce()
        deadline = time.monotonic() + 8
        while not self.seed_handle.status().is_seeding:
            if time.monotonic() >= deadline:
                self.fail("local seeder did not finish checking")
            time.sleep(0.05)
        self.assertTrue(self.tracker.ready.wait(8), "local seeder did not announce")

    def tearDown(self):
        if getattr(self, "seed_session", None) is not None:
            self.seed_session.remove_torrent(self.seed_handle)
            self.seed_session = None
        gc.collect()

    def test_exact_zip_member_uses_selected_pieces(self):
        hit = {
            "md5": hashlib.md5(self.paper).hexdigest(),
            "name": "sm_00000000-00099999.torrent",
            "zip_name": "archive.zip",
        }
        output = self.root / "downloads"
        with (
            patch.object(scimag_fetch.scimag, "lookup", return_value=[hit]),
            patch.object(
                scimag_fetch,
                "_manifest",
                return_value=(self.torrent, self.btih),
            ),
            patch.object(
                scimag_fetch.retrieval,
                "transfer",
                side_effect=AssertionError("whole ZIP fallback was used"),
            ),
        ):
            saved = scimag_fetch.download(
                "https://doi.org/" + self.doi.upper(),
                output,
                timeout=15,
                local=True,
            )

        self.assertEqual(saved.read_bytes(), self.paper)
        self.assertEqual(list(output.iterdir()), [saved])
        uploaded = int(self.seed_handle.status().total_upload)
        self.assertGreater(uploaded, 0)
        self.assertLessEqual(uploaded, 10 * self.piece_length)
