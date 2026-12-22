"""HTTP API for the processing tools.

On a computer it is started by server.js and listens on that computer only. On Vercel it runs in a
container (see Dockerfile): instances come and go, so each job runs inside the request that started
it, streams its progress, and the browser sends the file again if its instance is gone.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit

import pikepdf
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

import parts as pieces
from cmyk import ghostscript, profiles
from cmyk.color import ProfileError, describe, open_profile
from cutout import models, remove

HERE = Path(__file__).resolve().parent
MB = 1024 * 1024
MAX_PDF = int(os.environ.get("FC_MAX_PDF_MB", 300)) * MB
MAX_IMAGE = int(os.environ.get("FC_MAX_IMAGE_MB", 60)) * MB
MAX_ICC = 8 * MB
TTL = int(os.environ.get("FC_TTL_MINUTES", 60)) * 60
CONVERT_TIMEOUT = int(os.environ.get("FC_CONVERT_TIMEOUT", 600))
MAX_JOBS = 60
MAX_REQUEST = int(os.environ.get("FC_MAX_REQUEST_MB", 0)) * MB       # 0: no limit from the host
EPHEMERAL = os.environ.get("FC_EPHEMERAL") == "1"                    # jobs may vanish between requests
ACCESS_CODE = os.environ.get("FC_ACCESS_CODE", "").strip()
ORIGINS = [o.strip() for o in os.environ.get("FC_ALLOWED_ORIGINS", "").split(",") if o.strip()]

# One folder per running copy, so copies never touch each other's files.
ROOT = Path(tempfile.gettempdir()) / "fileconverter-service" / f"run-{uuid.uuid4().hex}"
JOBS, ICC = ROOT / "jobs", ROOT / "profiles"
JOB_ID = re.compile(r"^[0-9a-f]{32}$")

pdf_pool = ThreadPoolExecutor(2, "pdf")
cut_pool = ThreadPoolExecutor(1, "cutout")     # one image at a time keeps memory predictable
preview_slots = threading.Semaphore(2)
jobs: dict[str, dict] = {}


def sweep():
    now = time.time()
    os.utime(ROOT)                             # shows other copies that this one is alive
    for path in list(JOBS.glob("*")):
        job = jobs.get(path.name)
        busy = job and job["state"] in ("queued", "working")
        if not busy and now - (job["touched"] if job else 0) > TTL:
            jobs.pop(path.name, None)
            shutil.rmtree(path, ignore_errors=True)


@asynccontextmanager
async def lifespan(_):
    JOBS.mkdir(parents=True, exist_ok=True)
    ICC.mkdir(parents=True, exist_ok=True)
    for old in ROOT.parent.glob("run-*"):      # left behind by a copy that was killed
        if old != ROOT and time.time() - old.stat().st_mtime > 3600:
            shutil.rmtree(old, ignore_errors=True)

    async def janitor():
        while True:
            await asyncio.sleep(120)
            await asyncio.to_thread(sweep)
    task = asyncio.create_task(janitor())
    yield
    task.cancel()
    shutil.rmtree(ROOT, ignore_errors=True)


app = FastAPI(title="File Converter service", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
if ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["content-type"], expose_headers=["content-disposition"])


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """Other websites must not be able to drive a service running on this computer."""
    origin = request.headers.get("origin")
    here = (request.headers.get("host"), request.headers.get("x-forwarded-host"))
    if origin and origin not in ORIGINS and urlsplit(origin).netloc not in here:
        return JSONResponse({"detail": "This website is not allowed to use the processing service."}, 403)
    if ACCESS_CODE and request.url.path != "/api/access" and not hmac.compare_digest(
            request.cookies.get("fc_access", ""), access_cookie()):
        return JSONResponse({"detail": "locked"}, 401)
    if request.headers.get("x-vercel-oidc-token"):       # short-lived; lets the Blob SDK sign in
        os.environ["VERCEL_OIDC_TOKEN"] = request.headers["x-vercel-oidc-token"]
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def access_cookie() -> str:
    return hmac.new(ACCESS_CODE.encode(), b"file-converter-access", hashlib.sha256).hexdigest()


class Access(BaseModel):
    code: str = Field(max_length=200)


@app.post("/api/access")
async def access(body: Access, request: Request):
    if not ACCESS_CODE or not hmac.compare_digest(body.code.strip().encode(), ACCESS_CODE.encode()):
        await asyncio.sleep(1)
        raise HTTPException(403, "That code is not correct.")
    response = JSONResponse({"ok": True})
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie("fc_access", access_cookie(), max_age=30 * 86400, httponly=True, secure=secure, samesite="strict")
    return response


# ------------------------------------------------------------------- helpers

def new_job(kind: str, name: str) -> tuple[str, Path]:
    sweep()
    if len(jobs) >= MAX_JOBS:
        raise HTTPException(503, "Too many files are open. Clear some finished files and try again.")
    jid = uuid.uuid4().hex
    folder = JOBS / jid
    folder.mkdir()
    jobs[jid] = {"id": jid, "kind": kind, "name": Path(name or "file").name[:180], "state": "queued",
                 "error": None, "result": None, "touched": time.time(), "cancel": False}
    return jid, folder


def get_job(jid: str, kind: str) -> tuple[dict, Path]:
    job = jobs.get(jid) if JOB_ID.match(jid) else None
    if not job or job["kind"] != kind:
        raise HTTPException(404, "This file is no longer available. Please add it again.")
    job["touched"] = time.time()
    return job, JOBS / jid


def drop_job(jid: str):
    job = jobs.pop(jid, None)
    if job:
        job["cancel"] = True
        proc = job.get("proc")
        if proc and proc.poll() is None:
            proc.kill()
        shutil.rmtree(JOBS / jid, ignore_errors=True)


async def save_upload(upload: UploadFile, dest: Path, limit: int):
    size = 0
    with open(dest, "wb") as f:
        while chunk := await upload.read(MB):
            size += len(chunk)
            if size > limit:
                raise HTTPException(413, f"This file is larger than the {limit // MB} MB limit.")
            f.write(chunk)
    if not size:
        raise HTTPException(400, "This file is empty.")
    return size


async def receive(file: UploadFile | None, parts: str, dest: Path, limit: int) -> int:
    """A file sent in this request, or in pieces before it ("parts" is "<upload id>:<count>")."""
    if file is not None:
        return await save_upload(file, dest, limit)
    uid, _, count = parts.partition(":")
    if not (pieces.available() and pieces.UPLOAD_ID.match(uid) and count.isdigit() and 0 < int(count) <= 500):
        raise HTTPException(400, "No file was received.")
    try:
        size = await asyncio.to_thread(pieces.join, uid, int(count), dest, limit)
    except Exception as exc:
        print("Joining an upload failed:", type(exc).__name__, flush=True)
        raise HTTPException(502, "The upload did not arrive completely. Please try again.") from exc
    if size is None:
        raise HTTPException(413, f"This file is larger than the {limit // MB} MB limit.")
    return size


@app.post("/api/parts/{uid}/{n}", status_code=204)
async def add_part(uid: str, n: int, request: Request):
    if not (pieces.available() and pieces.UPLOAD_ID.match(uid) and 0 <= n < 500):
        raise HTTPException(404, "Uploading in pieces is not available here.")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > 5 * MB:
            raise HTTPException(413, "This piece is too large.")
    try:
        await asyncio.to_thread(pieces.put, uid, n, bytes(data))
    except Exception as exc:
        print("Storing a piece failed:", type(exc).__name__, flush=True)
        raise HTTPException(502, "The upload could not be stored. Please try again.") from exc
    return Response(status_code=204)


def answer(request: Request, jid: str, kind: str):
    """The job as JSON or, when asked for, one JSON line per change until the job is finished."""
    if "application/x-ndjson" not in request.headers.get("accept", ""):
        return public(*get_job(jid, kind))

    async def lines():
        last, sent = None, 0.0
        while True:
            job = jobs.get(jid)
            if not job:
                return
            job["touched"] = time.time()
            text = json.dumps({**public(job, JOBS / jid), "report": job.get("report")})
            if text != last or time.time() - sent > 10:      # repeat now and then to keep the connection open
                yield text + "\n"
                last, sent = text, time.time()
            if job["state"] not in ("queued", "working"):
                return
            await asyncio.sleep(0.2)
    return StreamingResponse(lines(), media_type="application/x-ndjson", headers={"X-Accel-Buffering": "no"})


def public(job: dict, folder: Path) -> dict:
    out = {k: job[k] for k in ("id", "name", "state", "error", "result")}
    out["stage"] = job.get("stage")
    if job["kind"] == "pdf" and job["state"] == "working":
        try:
            out["stage"] = json.loads((folder / "stage.json").read_text("utf-8"))
        except (OSError, ValueError):
            pass
    return out


def attachment(path: Path, filename: str, media: str) -> FileResponse:
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", filename)
    return FileResponse(path, media_type=media, headers={
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"})


# -------------------------------------------------------------------- status

@app.get("/api/health")
def health():
    return {
        "ok": True,
        "ghostscript": ghostscript.executable() is not None,
        "limits": {"pdf_mb": MAX_PDF // MB, "image_mb": MAX_IMAGE // MB,
                   "image_mp": remove.MAX_PIXELS // 1_000_000, "keep_minutes": TTL // 60,
                   "request_mb": MAX_REQUEST // MB},
        "parts": pieces.available(),
        "ephemeral": EPHEMERAL,
        "models": [{"id": m.id, "name": m.name, "note": m.note, "licence": m.licence,
                    "size_mb": round(m.size / 1e6), "installed": models.installed(m)} for m in models.MODELS.values()],
    }


# ---------------------------------------------------------------- CMYK tool

def run_worker(jid: str, task: str):
    job, folder = jobs.get(jid), JOBS / jid
    if not job or job["cancel"]:
        return
    job["state"] = "working"
    try:
        proc = subprocess.Popen([sys.executable, "-m", "cmyk.worker", task, str(folder)], cwd=HERE,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        job["proc"] = proc
        try:
            proc.wait(CONVERT_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise RuntimeError("Processing took too long and was stopped.")
        if job["cancel"]:
            shutil.rmtree(folder, ignore_errors=True)
            return
        try:
            data = json.loads((folder / f"{task}.json").read_text("utf-8"))
        except (OSError, ValueError):
            raise RuntimeError("The converter stopped unexpectedly. The PDF may need more memory than is available.")
        if not data["ok"]:
            raise RuntimeError(data["error"])
        job.update(state="inspected" if task == "inspect" else "done", error=None,
                   result=data["result"] if task == "inspect" else job["result"],
                   report=data["result"] if task == "convert" else None)
    except RuntimeError as exc:
        # A failed conversion still leaves an inspected file that can be retried.
        job.update(state="inspected" if task == "convert" else "failed", error=str(exc))


@app.get("/api/cmyk/profiles")
def list_profiles():
    return [{k: v for k, v in p.items() if k != "path"} for p in profiles.catalogue(ICC)]


@app.post("/api/cmyk/profiles")
async def add_profile(file: UploadFile):
    tmp = ICC / f"{uuid.uuid4().hex}.part"
    try:
        await save_upload(file, tmp, MAX_ICC)
        try:
            prof = open_profile(tmp.read_bytes())
        except ProfileError:
            raise HTTPException(400, "This is not a readable ICC profile.")
        if prof.profile.xcolor_space.strip() != "CMYK":
            raise HTTPException(400, f"“{describe(prof)}” is not a CMYK profile. Choose the profile your printer supplied.")
        final = tmp.with_suffix(".icc")
        os.replace(tmp, final)
    finally:
        tmp.unlink(missing_ok=True)
    entries = profiles.catalogue(ICC)
    match = next(p for p in entries if p["path"] and p["path"].read_bytes() == final.read_bytes())
    if match["path"] != final:
        final.unlink(missing_ok=True)
    return {k: v for k, v in match.items() if k != "path"}


@app.post("/api/cmyk")
async def add_pdf(request: Request, file: UploadFile | None = None, parts: str = "", name: str = ""):
    jid, folder = new_job("pdf", file.filename if file else name)
    try:
        jobs[jid]["size"] = await receive(file, parts, folder / "input.pdf", MAX_PDF)
        with open(folder / "input.pdf", "rb") as f:
            if b"%PDF-" not in f.read(1024):
                raise HTTPException(400, "This file is not a PDF.")
    except HTTPException:
        drop_job(jid)
        raise
    pdf_pool.submit(run_worker, jid, "inspect")
    return answer(request, jid, "pdf")


@app.get("/api/cmyk/{jid}")
def pdf_status(jid: str):
    job, folder = get_job(jid, "pdf")
    return {**public(job, folder), "report": job.get("report")}


class ConvertOptions(BaseModel):
    profile: str = Field(max_length=64)
    source: Literal["srgb", "adobergb"] = "srgb"
    intent: Literal["perceptual", "relative", "saturation", "absolute"] = "relative"
    bpc: bool = True
    black: Literal["none", "black", "neutral"] = "black"
    cmyk: Literal["preserve", "retarget"] = "preserve"
    images: Literal["lossless", "jpeg"] = "lossless"


def adobe_rgb() -> Path | None:
    return next((d / f for f in ("AdobeRGB1998.icc", "compatibleWithAdobeRGB1998.icc")
                 for d in profiles.folders() if (d / f).is_file()), None)


@app.post("/api/cmyk/{jid}/convert")
def convert_pdf(request: Request, jid: str, options: ConvertOptions):
    job, folder = get_job(jid, "pdf")
    if job["state"] not in ("inspected", "done"):
        raise HTTPException(409, "This file is still being processed.")
    profile = profiles.find(options.profile, ICC)
    if not profile:
        raise HTTPException(400, "The selected CMYK profile is not installed.")
    source = None
    if options.source == "adobergb":
        source = adobe_rgb()
        if not source:
            raise HTTPException(400, "The Adobe RGB profile is not installed on this computer.")
    for stale in [folder / "output.pdf", folder / "convert.json", *folder.glob("after-*.png")]:
        stale.unlink(missing_ok=True)
    opts = options.model_dump(exclude={"profile", "source"})
    (folder / "request.json").write_text(json.dumps({
        "options": opts, "source_rgb": str(source) if source else None,
        "profile": {"path": str(profile["path"]), "name": profile["name"], "condition": profile["condition"]}}), "utf-8")
    job.update(state="queued", error=None, report=None, profile=str(profile["path"]))
    pdf_pool.submit(run_worker, jid, "convert")
    return answer(request, jid, "pdf")


@app.get("/api/cmyk/{jid}/preview/{which}/{page}")
def preview(jid: str, which: Literal["before", "after"], page: int, width: int = 900, profile: str = ""):
    job, folder = get_job(jid, "pdf")
    info = job["result"]
    if not info or not 1 <= page <= info["pages"]:
        raise HTTPException(404, "This page does not exist.")
    source = folder / ("input.pdf" if which == "before" else "output.pdf")
    if which == "after" and (job["state"] != "done" or not source.exists()):
        raise HTTPException(409, "Convert the file first.")
    width = min((600, 900, 1400, 2400), key=lambda w: abs(w - width))
    out = folder / f"{which}-{page}-{width}.png"
    if not out.exists():
        with pikepdf.open(folder / "input.pdf") as pdf:
            box = [float(x) for x in pdf.pages[page - 1].cropbox]
        side = max(abs(box[2] - box[0]), abs(box[3] - box[1]), 1)
        with preview_slots:
            if not out.exists():
                tmp = folder / f"{uuid.uuid4().hex}.png"
                try:
                    ghostscript.render(source, tmp, page, max(1, min(600, width / side * 72)),
                                       Path(job["profile"]) if job.get("profile") else None)
                except ghostscript.RenderError as exc:
                    raise HTTPException(422, str(exc))
                os.replace(tmp, out)
    return FileResponse(out, media_type="image/png")


@app.get("/api/cmyk/{jid}/download")
def download_pdf(jid: str, name: str = ""):
    job, folder = get_job(jid, "pdf")
    if job["state"] != "done":
        raise HTTPException(409, "Convert the file first.")
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name)[:150].strip(" .") or Path(job["name"]).stem + "-CMYK"
    return attachment(folder / "output.pdf", re.sub(r"\.pdf$", "", stem, flags=re.I) + ".pdf", "application/pdf")


@app.delete("/api/cmyk/{jid}", status_code=204)
def delete_pdf(jid: str):
    get_job(jid, "pdf")
    drop_job(jid)
    return Response(status_code=204)


# ------------------------------------------------------------ background tool

def run_cutout(jid: str, model_id: str, refine: bool, clean: bool):
    job, folder = jobs.get(jid), JOBS / jid
    if not job or job["cancel"]:
        return
    job["state"] = "working"

    def stage(name, done=None, total=None):
        job["stage"] = {"stage": name, "done": done, "total": total}

    try:
        model = models.MODELS[model_id]
        if not models.installed(model):
            models.download(model, lambda d, t: stage("Downloading model (first use only)", d, t))
        out = folder / f"{uuid.uuid4().hex}.png"
        result = remove.remove(folder / "input", out, model, refine, clean, stage)
        os.replace(out, folder / "output.png")
        job.update(state="done", result={**job["result"], **result, "bytes": (folder / "output.png").stat().st_size})
    except (remove.ImageError, models.ModelError) as exc:
        job.update(state="failed", error=str(exc))
    except MemoryError:
        job.update(state="failed", error="There was not enough memory for this image.")
    except Exception:
        if not job["cancel"]:
            import traceback
            traceback.print_exc()
        job.update(state="failed", error="This image could not be processed.")
    finally:
        if job["cancel"]:
            shutil.rmtree(folder, ignore_errors=True)


@app.post("/api/cutout")
async def add_image(request: Request, file: UploadFile | None = None, parts: str = "", name: str = "",
                    model: Literal["quality", "fast"] = models.DEFAULT,
                    refine_edges: bool = True, clean_edges: bool = True):
    if model not in models.MODELS:
        raise HTTPException(400, "This method is not available on this server.")
    jid, folder = new_job("image", file.filename if file else name)
    try:
        size = await receive(file, parts, folder / "input", MAX_IMAGE)
        try:
            info = await asyncio.to_thread(remove.describe, folder / "input")
        except remove.ImageError as exc:
            raise HTTPException(400, str(exc))
    except HTTPException:
        drop_job(jid)
        raise
    jobs[jid]["result"] = {**info, "input_bytes": size}
    cut_pool.submit(run_cutout, jid, model, refine_edges, clean_edges)
    return answer(request, jid, "image")


@app.get("/api/cutout/{jid}")
def image_status(jid: str):
    return public(*get_job(jid, "image"))


@app.get("/api/cutout/{jid}/download")
def image_file(jid: str):
    job, folder = get_job(jid, "image")
    if job["state"] != "done":
        raise HTTPException(409, "This image is not ready yet.")
    return attachment(folder / "output.png", Path(job["name"]).stem + "-no-background.png", "image/png")


@app.delete("/api/cutout/{jid}", status_code=204)
def delete_image(jid: str):
    get_job(jid, "image")
    drop_job(jid)
    return Response(status_code=204)
