"""Retrieve one DOI from a scimag ZIP. Only the digest-matched PDF is published."""

import hashlib
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote
from zipfile import BadZipFile, ZipFile

import archive_map
import gather_manifests
import piece_fetch
import retrieval
import scimag
import zip_member_fetch
from manifests import verify

RESERVE = 512 * 1024**2
DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)


class _TryWholeArchive(Exception):
    """The selected ZIP member cannot be identified without scanning its bytes."""


class _MemberMismatch(_TryWholeArchive):
    """A filename-selected member did not match the catalog hash."""


def select(path, btih, zip_name):
    listing = verify(path, btih)
    matches = re.findall(
        rb"^ *([0-9]+)\|\./(?:[^\r\n]+/)?"
        + re.escape(zip_name.encode())
        + rb"\r?\n *\|[^\r\n]*\(([0-9,]+)\)\r?$",
        listing,
        re.M,
    )
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous scimag ZIP in manifest")
    idx, size = matches[0]
    return int(idx), int(size.replace(b",", b""))


def _member(zf, digest):
    # Scan untrusted member bytes without ever using their names as filesystem paths.
    for info in zf.infolist():
        if info.is_dir():
            continue
        with zf.open(info) as data:
            head = data.read(1024)
            if b"%PDF-" not in head:
                continue
            md5 = hashlib.md5(head)
            while block := data.read(1024 * 1024):
                md5.update(block)
            if md5.hexdigest() == digest:
                return info
    raise ValueError("No PDF matched this scimag MD5")


def _normalize_doi(value):
    return DOI_PREFIX.sub("", str(value or "").strip()).strip()


def _named_member(infos, doi):
    """Resolve the unique ZIP member named by a URL-encoded DOI."""
    expected = unquote(_normalize_doi(doi)).casefold() + ".pdf"
    matches = [
        info
        for info in infos
        if not info.is_dir() and unquote(info.filename).casefold() == expected
    ]
    if len(matches) != 1:
        raise _TryWholeArchive()
    return matches[0]


def _commit(payload, target):
    payload.chmod(0o600)
    os.link(payload, target)
    return target


def _publish(archive, target, digest):
    payload = archive.parent / "paper"
    try:
        with ZipFile(archive) as zf:
            info = _member(zf, digest)
            if shutil.disk_usage(target.parent).free < info.file_size + RESERVE:
                raise OSError("Insufficient disk space for PDF")
            with zf.open(info) as data, payload.open("xb") as out:
                shutil.copyfileobj(data, out, length=1024 * 1024)
    except (BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError("Unreadable scimag ZIP") from exc
    with payload.open("rb") as f:
        if hashlib.file_digest(f, "md5").hexdigest() != digest:
            raise ValueError("Extracted PDF hash mismatch")
    return _commit(payload, target)


def _manifest(hit):
    record = archive_map.inventory(scimag.ROOT / "torrents.json").get(hit["name"])
    if record is None or record[2] != "scihub":
        raise ValueError("No unique matching scimag release")
    btih, name, _, url = record
    path = scimag.ROOT / name
    if not path.exists():
        gather_manifests.CACHE.mkdir(exist_ok=True)
        path = gather_manifests.CACHE / (btih + ".torrent")
        if not path.exists():
            gather_manifests.fetch({"url": url}, path, "20261210000000")
    return path, btih


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise piece_fetch.PieceFetchError("Timed out fetching scimag ZIP member")
    return left


def _named_download(path, btih, index, hit, doi, stage, deadline, local):
    stage.mkdir(parents=True, exist_ok=True)
    payload = stage / "paper"
    if int(index) < 1:
        raise _TryWholeArchive()

    try:
        infos, peers = zip_member_fetch.read_directory(
            path,
            btih,
            int(index) - 1,
            stage,
            deadline=deadline,
            local=local,
        )
    except (BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ValueError("Unreadable scimag ZIP") from exc
    info = _named_member(infos, doi)
    if shutil.disk_usage(payload.parent).free < info.file_size + RESERVE:
        raise OSError("Insufficient disk space for PDF")
    try:
        digest = zip_member_fetch.read_member(
            path,
            btih,
            int(index) - 1,
            info,
            stage,
            peers=peers,
            deadline=deadline,
            local=local,
            output=payload,
        )
    except zip_member_fetch.UnsupportedMember:
        raise _TryWholeArchive() from None
    with payload.open("rb") as f:
        if b"%PDF-" not in f.read(1024):
            raise ValueError("ZIP member is not a PDF")
    if digest != hit["md5"]:
        raise _MemberMismatch()
    return payload


def download(doi, folder, timeout=600, *, local=False):
    hits = [h for h in scimag.lookup(doi) if re.fullmatch("[a-f0-9]{32}", h["md5"])]
    if len(hits) != 1:
        raise ValueError("No unique scimag record with a known MD5")
    hit = hits[0]
    target = Path(folder) / (hit["md5"] + ".pdf")
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    if timeout <= 0:
        raise ValueError("Timeout must be positive")
    path, btih = _manifest(hit)
    idx, size = select(path, btih, hit["zip_name"])
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".swarmholler-") as tmp:
        stage = Path(tmp).resolve()
        try:
            payload = _named_download(
                path, btih, idx, hit, doi, stage / "exact", deadline, local
            )
        except _TryWholeArchive:
            pass
        else:
            return _commit(payload, target)

        if shutil.disk_usage(target.parent).free < size + RESERVE:
            raise OSError("Insufficient disk space for scimag ZIP")
        archive = retrieval.transfer(
            path, idx, stage, _remaining(deadline), local=local
        )
        if (
            archive.is_symlink()
            or not archive.is_file()
            or archive.stat().st_size != size
        ):
            raise ValueError("Selected ZIP missing or wrong size")
        return _publish(archive, target, hit["md5"])
