"""Fetch selected BitTorrent pieces for one file in a local torrent manifest."""

import io
import time
from pathlib import Path

_libtorrent = None


class PieceFetchUnavailable(OSError):
    """The required libtorrent backend is not installed."""


class PieceFetchError(OSError):
    """A selected piece could not be fetched or verified."""


def _load_libtorrent():
    global _libtorrent
    if _libtorrent is not None:
        return _libtorrent
    try:
        import libtorrent as lt
    except (ImportError, OSError) as exc:
        raise PieceFetchUnavailable(
            "libtorrent Python bindings are required for SciMag retrieval; "
            "install with `python -m pip install libtorrent`"
        ) from exc
    _libtorrent = lt
    return lt


class PieceReader:
    """Download only the pieces intersecting requested ranges of one torrent file."""

    def __init__(
        self,
        torrent_path,
        btih,
        file_index,
        save_folder,
        *,
        timeout=600,
        local=False,
        peers=(),
    ):
        self.lt = _load_libtorrent()
        self.torrent_path = Path(torrent_path)
        self.btih = str(btih).lower()
        self.file_index = int(file_index)
        self.deadline = time.monotonic() + float(timeout)
        self.local = local
        self.save_folder = Path(save_folder)
        self.save_folder.mkdir(parents=True, exist_ok=True)
        self.session = None
        self.handle = None
        self.seen_peers = set()
        self._closed = False
        self._file = None

        try:
            self.info = self.lt.torrent_info(str(self.torrent_path.resolve()))
        except RuntimeError as exc:
            raise PieceFetchError(f"Unreadable torrent manifest: {exc}") from exc
        try:
            manifest_hash = str(self.info.info_hashes().v1).lower()
        except Exception as exc:
            raise PieceFetchError("Torrent has no v1 infohash") from exc
        if manifest_hash in ("", "0" * 40):
            raise PieceFetchError("Torrent has no v1 infohash")
        if manifest_hash != self.btih:
            raise PieceFetchError("Torrent infohash mismatch")

        layout = (
            self.info.layout() if hasattr(self.info, "layout") else self.info.files()
        )
        if not 0 <= self.file_index < layout.num_files():
            raise PieceFetchError("Selected torrent file does not exist")
        self.file_offset = int(layout.file_offset(self.file_index))
        self.file_size = int(layout.file_size(self.file_index))
        self.piece_length = int(self.info.piece_length())
        self.num_pieces = int(self.info.num_pieces())
        candidate = (
            self.save_folder / Path(layout.file_path(self.file_index))
        ).resolve()
        root = self.save_folder.resolve()
        if candidate != root and root not in candidate.parents:
            raise PieceFetchError("Torrent file path escapes staging directory")
        self.file_path = candidate

        settings = self.lt.default_settings()
        settings["enable_lsd"] = False
        settings["enable_upnp"] = False
        settings["enable_natpmp"] = False
        settings["stop_tracker_timeout"] = 0
        settings["alert_mask"] = int(
            self.lt.alert.category_t.connect_notification
        ) | int(self.lt.alert.category_t.error_notification)
        if local:
            settings["listen_interfaces"] = "127.0.0.1:0"
            settings["enable_dht"] = False
            settings["allow_multiple_connections_per_ip"] = True
        self.session = self.lt.session(settings)

        params = self.lt.add_torrent_params()
        params.ti = self.info
        params.save_path = str(self.save_folder)
        params.storage_mode = self.lt.storage_mode_t.storage_mode_sparse
        flags = int(params.flags)
        flags |= int(self.lt.torrent_flags.default_dont_download)
        flags &= ~int(self.lt.torrent_flags.paused)
        params.flags = flags
        file_priorities = [0] * layout.num_files()
        file_priorities[self.file_index] = 4
        params.file_priorities = file_priorities
        params.piece_priorities = [0] * self.num_pieces
        self.handle = self.session.add_torrent(params)
        for host, port in peers:
            endpoint = (str(host), int(port))
            self.handle.connect_peer(endpoint, 0)
            self.seen_peers.add(endpoint)
        if local and not peers:
            self.handle.force_reannounce()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    @property
    def outer_file_size(self):
        return self.file_size

    def pieces_for_range(self, start, end):
        """Return piece indices intersecting a half-open range in the file."""
        start = max(0, int(start))
        end = min(self.file_size, int(end))
        if end <= start:
            return range(0)
        absolute_start = self.file_offset + start
        absolute_end = self.file_offset + end
        first = absolute_start // self.piece_length
        last = (absolute_end - 1) // self.piece_length
        return range(max(0, first), min(self.num_pieces - 1, last) + 1)

    def ensure_range(self, start, end):
        """Wait until all pieces covering [start, end) are present and verified."""
        if self._closed:
            raise PieceFetchError("Piece reader is closed")
        pieces = list(self.pieces_for_range(start, end))
        if not pieces:
            return
        for piece in pieces:
            if not self.handle.have_piece(piece):
                self.handle.piece_priority(piece, 4)
        if all(self.handle.have_piece(piece) for piece in pieces):
            return

        while True:
            self._collect_peers()
            status = self.handle.status()
            error = status.errc
            if error.value() != 0:
                raise PieceFetchError(
                    f"BitTorrent error while fetching pieces: {error.message()}"
                )
            missing = [piece for piece in pieces if not self.handle.have_piece(piece)]
            if not missing:
                self.handle.flush_cache()
                return
            if time.monotonic() >= self.deadline:
                raise PieceFetchError(
                    "Timed out fetching selected pieces "
                    f"({len(missing)} missing, {status.num_peers} peers)"
                )
            time.sleep(0.05)

    def _collect_peers(self):
        if self.handle is None or self.session is None:
            return
        for peer in self.handle.get_peer_info():
            endpoint = peer.ip
            if isinstance(endpoint, tuple) and len(endpoint) == 2:
                self.seen_peers.add((str(endpoint[0]), int(endpoint[1])))
        for alert in self.session.pop_alerts():
            if isinstance(alert, self.lt.peer_connect_alert):
                endpoint = alert.endpoint
                if isinstance(endpoint, tuple) and len(endpoint) == 2:
                    self.seen_peers.add((str(endpoint[0]), int(endpoint[1])))

    def known_peers(self):
        self._collect_peers()
        return set(self.seen_peers)

    def read(self, start, length):
        if length < 0:
            raise ValueError("Negative read length")
        start = int(start)
        if start < 0:
            raise ValueError("Negative read offset")
        end = min(self.file_size, start + int(length))
        if end <= start:
            return b""
        self.ensure_range(start, end)
        if self._file is None:
            self._file = self.file_path.open("rb")
        self._file.seek(start)
        return self._file.read(end - start)

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._file is not None:
            self._file.close()
            self._file = None
        if self.handle is not None and self.session is not None:
            try:
                self.handle.flush_cache()
                self.session.remove_torrent(self.handle)
            except RuntimeError:
                pass
        self.handle = None
        self.session = None


class PieceRangeFile(io.RawIOBase):
    """Small seekable view over one torrent file backed by PieceReader."""

    def __init__(self, reader):
        super().__init__()
        self.reader = reader
        self.position = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def writable(self):
        return False

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        if whence == io.SEEK_SET:
            position = offset
        elif whence == io.SEEK_CUR:
            position = self.position + offset
        elif whence == io.SEEK_END:
            position = self.reader.outer_file_size + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        if position < 0:
            raise ValueError("Negative seek position")
        self.position = int(position)
        return self.position

    def read(self, size=-1):
        remaining = max(0, self.reader.outer_file_size - self.position)
        if size is None or size < 0:
            size = remaining
        else:
            size = min(int(size), remaining)
        if size == 0:
            return b""
        data = self.reader.read(self.position, size)
        self.position += len(data)
        return data

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)
