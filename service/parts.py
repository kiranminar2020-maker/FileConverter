"""Uploads that arrive in pieces, for hosts that limit the size of a request (Vercel: 4.5 MB).

Pieces can reach different server instances, so there they wait in a private Vercel Blob store.
They are deleted as soon as the file has been put together; forgotten ones after an hour.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

PREFIX = "parts/"
UPLOAD_ID = re.compile(r"^[0-9a-f]{32}$")
FOLDER = os.environ.get("FC_PARTS_FOLDER")         # a shared folder instead of Blob; used by the tests


def available() -> bool:
    return bool(FOLDER or os.environ.get("BLOB_STORE_ID") or os.environ.get("BLOB_READ_WRITE_TOKEN"))


def _path(uid: str, n: int) -> str:
    return f"{PREFIX}{uid}/{n}"


def put(uid: str, n: int, data: bytes):
    if FOLDER:
        dest = Path(FOLDER, _path(uid, n))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return
    from vercel.blob import sync as blob
    blob.put_blob(_path(uid, n), data, access="private", allow_overwrite=True,
                  content_type="application/octet-stream", cache_control_max_age=60)


def join(uid: str, count: int, dest: Path, limit: int) -> int | None:
    """Write the pieces to dest and delete them. Returns the size, or None when it is over the limit."""
    names, size = [_path(uid, n) for n in range(count)], 0
    try:
        with open(dest, "wb") as f:
            for name in names:
                if FOLDER:
                    data = Path(FOLDER, name).read_bytes()
                else:
                    from vercel.blob import sync as blob
                    data = blob.get_blob(name, access="private").body
                size += len(data)
                if size > limit:
                    return None
                f.write(data)
        return size
    finally:
        remove(names)


def remove(names: list[str]):
    if FOLDER:
        for name in names:
            Path(FOLDER, name).unlink(missing_ok=True)
        return
    from vercel.blob import sync as blob
    try:
        blob.delete_blob(names)
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        stale = [b.pathname for b in blob.query_blobs(prefix=PREFIX) if b.uploaded_at < old]
        if stale:
            blob.delete_blob(stale)
    except blob.BlobError as exc:
        print("Could not clean up uploaded pieces:", type(exc).__name__, flush=True)
