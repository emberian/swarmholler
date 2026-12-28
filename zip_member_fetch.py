"""Read and verify one member from a ZIP-backed torrent file."""

import hashlib
import struct
import time
import zlib
from zipfile import ZipFile

import piece_fetch

# libtorrent marks the torrent finished and closes peers once one requested
# range completes. A finished handle does not reliably reconnect for later
# ranges, so each phase uses a short session and passes known peers forward.
# ZIP local extra fields use a 16-bit length. Prefetch that bound together with
# the compressed member so its header and data stay in one piece session. On a
# typical multi-megabyte SciMag piece this costs at most one extra piece.
MAX_LOCAL_EXTRA = 0xFFFF


class UnsupportedMember(Exception):
    """The ZIP member uses a feature the exact path does not support."""


class _DirectoryRangeReader:
    """Serve cached ZIP-tail bytes and fetch directory misses in fresh sessions."""

    def __init__(
        self,
        torrent_path,
        btih,
        file_index,
        stage,
        peers,
        file_size,
        cache_start,
        cache,
        deadline,
        local,
    ):
        self.torrent_path = torrent_path
        self.btih = btih
        self.file_index = file_index
        self.stage = stage
        self.peers = set(peers)
        self.outer_file_size = file_size
        self.cache_start = cache_start
        self.cache = cache
        self.deadline = deadline
        self.local = local
        self.sessions = 0

    def _fetch(self, start, end):
        self.sessions += 1
        with piece_fetch.PieceReader(
            self.torrent_path,
            self.btih,
            self.file_index,
            self.stage / str(self.sessions),
            peers=self.peers,
            timeout=_remaining(self.deadline),
            local=self.local,
        ) as reader:
            data = reader.read(start, end - start)
            self.peers.update(reader.known_peers())
            return data

    def read(self, start, length):
        if length < 0:
            raise ValueError("Negative read length")
        start = int(start)
        if start < 0:
            raise ValueError("Negative read offset")
        end = min(self.outer_file_size, start + int(length))
        if end <= start:
            return b""
        cache_end = self.cache_start + len(self.cache)
        parts = []
        position = start
        if position < self.cache_start:
            stop = min(end, self.cache_start)
            if position < stop:
                parts.append(self._fetch(position, stop))
                position = stop
        if self.cache_start <= position < cache_end and position < end:
            stop = min(end, cache_end)
            offset = position - self.cache_start
            parts.append(self.cache[offset : offset + stop - position])
            position = stop
        if position < end:
            parts.append(self._fetch(position, end))
        return b"".join(parts)


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise piece_fetch.PieceFetchError("Timed out fetching ZIP member")
    return left


def read_directory(
    torrent_path,
    btih,
    file_index,
    stage,
    *,
    deadline,
    local=False,
):
    """Read a torrent file's ZIP central directory and return (infos, peers)."""
    with piece_fetch.PieceReader(
        torrent_path,
        btih,
        file_index,
        stage / "directory-0",
        timeout=_remaining(deadline),
        local=local,
    ) as reader:
        file_size = reader.outer_file_size
        tail_piece = (
            (reader.file_offset + file_size - 1) // reader.piece_length
            if file_size
            else 0
        )
        cache_start = max(0, tail_piece * reader.piece_length - reader.file_offset)
        cache = reader.read(cache_start, file_size - cache_start)
        range_reader = _DirectoryRangeReader(
            torrent_path,
            btih,
            file_index,
            stage / "directory",
            reader.known_peers(),
            file_size,
            cache_start,
            cache,
            deadline,
            local,
        )

    with ZipFile(piece_fetch.PieceRangeFile(range_reader)) as archive:
        infos = archive.infolist()
    return infos, range_reader.peers


def _local_header_name(info):
    encoding = "utf-8" if info.flag_bits & 0x800 else "cp437"
    return info.orig_filename.encode(encoding)


def require_supported(info):
    """Reject encrypted or compression methods the exact path cannot extract."""
    if info.flag_bits & 0x1:
        raise ValueError("Encrypted ZIP members are not supported")
    if info.compress_type not in (0, 8):
        raise UnsupportedMember("Unsupported ZIP compression method")


def member_range(reader, info):
    """Validate the local header and return its compressed data range."""
    zip_size = reader.outer_file_size
    if info.header_offset < 0 or info.header_offset + 30 > zip_size:
        raise ValueError("ZIP member header is outside the archive")
    header = reader.read(info.header_offset, 30)
    if len(header) != 30:
        raise ValueError("Short read from ZIP local header")
    (
        signature,
        _version,
        flags,
        method,
        _mtime,
        _mdate,
        crc,
        compressed_size,
        file_size,
        name_length,
        extra_length,
    ) = struct.unpack("<4s5H3I2H", header)
    if signature != b"PK\x03\x04":
        raise ValueError("Unreadable ZIP local header")
    if flags != info.flag_bits:
        raise ValueError("ZIP local header flags differ from the directory")
    if method != info.compress_type:
        raise ValueError("ZIP local header method differs from the directory")
    expected_name = _local_header_name(info)
    if name_length != len(expected_name):
        raise ValueError("ZIP local header name length differs from the directory")
    if reader.read(info.header_offset + 30, name_length) != expected_name:
        raise ValueError("ZIP local header name differs from the directory")
    if not info.flag_bits & 0x8:
        if crc != info.CRC:
            raise ValueError("ZIP local header CRC differs from the directory")
        if compressed_size != 0xFFFFFFFF and compressed_size != info.compress_size:
            raise ValueError("ZIP local header size differs from the directory")
        if file_size != 0xFFFFFFFF and file_size != info.file_size:
            raise ValueError("ZIP local header size differs from the directory")
    data_start = info.header_offset + 30 + name_length + extra_length
    data_end = data_start + info.compress_size
    if data_end > zip_size:
        raise ValueError("ZIP member data is outside the archive")
    return data_start, data_end


def extract_member(reader, info, data_start, data_end, output):
    """Extract one validated member and return its MD5 hex digest."""
    require_supported(info)
    md5 = hashlib.md5()
    crc = 0
    size = 0
    decompressor = (
        zlib.decompressobj(-zlib.MAX_WBITS) if info.compress_type == 8 else None
    )

    def emit(out, data):
        nonlocal crc, size
        if not data:
            return
        size += len(data)
        if size > info.file_size:
            raise ValueError("ZIP member expanded beyond its declared length")
        crc = zlib.crc32(data, crc)
        md5.update(data)
        out.write(data)

    try:
        with output.open("xb") as out:
            position = data_start
            while position < data_end:
                block = reader.read(position, min(1024 * 1024, data_end - position))
                if not block:
                    raise ValueError("Short read from ZIP member")
                position += len(block)
                if decompressor is None:
                    emit(out, block)
                    continue
                pending = block
                while pending:
                    output_data = decompressor.decompress(pending, 1024 * 1024)
                    pending = decompressor.unconsumed_tail
                    emit(out, output_data)
            if decompressor is not None:
                if not decompressor.eof:
                    raise ValueError("Truncated deflate stream in ZIP member")
                emit(out, decompressor.flush())
    except zlib.error as exc:
        raise ValueError("Unreadable deflate stream in ZIP member") from exc
    if size != info.file_size or (crc & 0xFFFFFFFF) != info.CRC:
        raise ValueError("ZIP member size or CRC mismatch")
    return md5.hexdigest()


def read_member(
    torrent_path,
    btih,
    file_index,
    info,
    stage,
    *,
    output,
    peers,
    deadline,
    local=False,
):
    """Fetch one ZIP member with a single short piece session and return its MD5."""
    require_supported(info)
    with piece_fetch.PieceReader(
        torrent_path,
        btih,
        file_index,
        stage / "member",
        peers=peers,
        timeout=_remaining(deadline),
        local=local,
    ) as reader:
        header_and_name = 30 + len(_local_header_name(info))
        fetch_end = min(
            reader.outer_file_size,
            info.header_offset + header_and_name + MAX_LOCAL_EXTRA + info.compress_size,
        )
        reader.ensure_range(info.header_offset, fetch_end)
        data_start, data_end = member_range(reader, info)
        return extract_member(reader, info, data_start, data_end, output)
