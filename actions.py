"""Explicit, user-initiated downloads for the loopback interface."""

import itertools
import json
import re
import subprocess
import threading
from pathlib import Path

import cancellable
import open_papers
import retrieval
import scimag_fetch
from federation import sources
from manifests import infohash
from releases import cached_manifest

DOWNLOADS = Path(__file__).resolve().parent / "downloads"
CAPACITY = threading.BoundedSemaphore(2)
JOBS = {}  # number -> job: running until it gets a "name" or an "error"
NUMBERS = itertools.count(1)
JOBS_LOCK = threading.Lock()


def mapped(args, search):
    digest = args["md5"]
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{32}", digest):
        raise ValueError("Invalid catalog MD5")
    choices = [
        r for r in sources(search, digest) if str(r["source_id"]) == str(args["id"])
    ]
    if len(choices) != 1:
        raise ValueError("No unique local mapping for this edition")
    return choices[0]


def manifest(args, search):
    """Return (filename, bytes) of the verified .torrent holding one edition."""
    hit = mapped(args, search)
    data = cached_manifest(hit).read_bytes()
    if infohash(data) != hit["btih"]:
        raise ValueError("Torrent infohash mismatch")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(hit["name"]).name).strip("._")
    if not name.endswith(".torrent"):
        name = (name or hit["btih"]) + ".torrent"
    return name, data


def save(args, search):
    mode = args.get("mode")
    if not CAPACITY.acquire(blocking=False):
        return {"error": "Two transfers are already running."}
    try:
        if mode == "open":
            path = open_papers.download(args["doi"], DOWNLOADS)
        elif mode == "scimag":
            from scimag import lookup

            hits = lookup(args["doi"])
            if len(hits) != 1 or hits[0]["md5"] != args["md5"]:
                raise ValueError("No unique file matching this edition")
            path = scimag_fetch.download(args["doi"], DOWNLOADS)
        elif mode == "file":
            hit = mapped(args, search)
            path = retrieval.download(cached_manifest(hit), hit, DOWNLOADS)
        else:
            raise ValueError("Unknown retrieval method")
        return {"path": str(path)}
    except subprocess.TimeoutExpired:
        return {"error": "Transfer timed out. Try again later."}
    except subprocess.SubprocessError:
        return {"error": "Transfer failed. Check aria2c and peer availability."}
    except FileExistsError as exc:
        # An earlier transfer already verified and published this file.
        return {"path": exc.filename2 or str(exc).removeprefix("Already exists: ")}
    except (ValueError, OSError) as exc:
        return {"error": str(exc)}
    finally:
        CAPACITY.release()


def start(args, search):
    """Save in the background. Return the id of the job, reusing a live one."""
    title = str(args.pop("title", ""))
    key = json.dumps(args, sort_keys=True)
    with JOBS_LOCK:
        for number, job in list(JOBS.items()):
            if job["key"] != key:
                continue
            if "error" not in job and (
                "name" not in job or (DOWNLOADS / job["name"]).is_file()
            ):
                return {"job": number}
            del JOBS[number]  # failed, or its file is gone: try again
        number = next(NUMBERS)
        job = JOBS[number] = {"key": key, "title": title, "stop": threading.Event()}

    def work():
        cancellable.current.stop = job["stop"]
        try:
            result = save(args, search)
        except cancellable.Cancelled:
            return
        except Exception:
            result = {"error": "Transfer failed."}
        if "path" in result:
            job["name"] = Path(result["path"]).name
        else:
            job["error"] = result["error"]

    threading.Thread(target=work, daemon=True).start()
    return {"job": number}


def listed(name):
    """Return the path of a finished download, or None if there is no such file."""
    path = DOWNLOADS / name
    if (
        re.fullmatch(r"[a-z0-9_-][a-z0-9._-]*", name)
        and not path.is_symlink()
        and path.is_file()
    ):
        return path


def downloads():
    """Describe the web downloads and the files in the downloads folder."""
    with JOBS_LOCK:
        jobs = [
            {"job": number, **{k: job[k] for k in ("title", "name", "error") if k in job}}
            for number, job in JOBS.items()
        ]
    titles = {job["name"]: job["title"] for job in jobs if "name" in job}
    found = DOWNLOADS.iterdir() if DOWNLOADS.is_dir() else []
    files = [
        {"name": p.name, "title": titles.get(p.name), "size": p.stat().st_size}
        for p in sorted(found)
        if listed(p.name)
    ]
    return {"jobs": jobs, "files": files}


def delete(args):
    """Stop or dismiss a job, or remove a finished file."""
    with JOBS_LOCK:
        if "job" in args:
            job = JOBS.pop(args["job"], None)
            if job:
                job["stop"].set()
        else:
            path = listed(args["name"])
            if path:
                path.unlink()
            for number, job in list(JOBS.items()):
                if job.get("name") == args["name"]:
                    del JOBS[number]
    return {}
