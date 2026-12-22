"""HTTP API for the processing tools. Started by server.js; listens on this computer only."""
from __future__ import annotations

import asyncio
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
from fastapi.responses import FileResponse, JSONResponse, Response
from PIL import Image
from pydantic import BaseModel, Field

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
ORIGINS = [o.strip() for o in os.environ.get("FC_ALLOWED_ORIGINS", "").split(",") if o.strip()]

ROOT = Path(tempfile.gettempdir()) / "fileconverter-service"
JOBS, ICC = ROOT / "jobs", ROOT / "profiles"
JOB_ID = re.compile(r"^[0-9a-f]{32}$")

pdf_pool = ThreadPoolExecutor(2, "pdf")
cut_pool = ThreadPoolExecutor(1, "cutout")     # one image at a time keeps memory predictable
preview_slots = threading.Semaphore(2)
jobs: dict[str, dict] = {}


def sweep(everything=False):
    now = time.time()
    for path in list(JOBS.glob("*")):
        job = jobs.get(path.name)
        busy = job and job["state"] in ("queued", "working")
        if everything or (not busy and now - (job["touched"] if job else 0) > TTL):
            jobs.pop(path.name, None)
            shutil.rmtree(path, ignore_errors=True)


@asynccontextmanager
async def lifespan(_):
    JOBS.mkdir(parents=True, exist_ok=True)
    ICC.mkdir(parents=True, exist_ok=True)
    sweep(everything=True)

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
    if origin and origin not in ORIGINS and urlsplit(origin).netloc != request.headers.get("host"):
        return JSONResponse({"detail": "This website is not allowed to use the processing service."}, 403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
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
                   "image_mp": remove.MAX_PIXELS // 1_000_000, "keep_minutes": TTL // 60},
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
async def add_pdf(file: UploadFile):
    jid, folder = new_job("pdf", file.filename)
    try:
        jobs[jid]["size"] = await save_upload(file, folder / "input.pdf", MAX_PDF)
        with open(folder / "input.pdf", "rb") as f:
            if b"%PDF-" not in f.read(1024):
                raise HTTPException(400, "This file is not a PDF.")
    except HTTPException:
        drop_job(jid)
        raise
    pdf_pool.submit(run_worker, jid, "inspect")
    return public(*get_job(jid, "pdf"))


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
    return next((d / "AdobeRGB1998.icc" for d in profiles.folders() if (d / "AdobeRGB1998.icc").is_file()), None)


@app.post("/api/cmyk/{jid}/convert")
def convert_pdf(jid: str, options: ConvertOptions):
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
    return public(job, folder)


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
        with Image.open(folder / "output.png") as im:
            im.thumbnail((1600, 1600))
            im.save(folder / "preview.png", compress_level=3)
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
async def add_image(file: UploadFile, model: Literal["quality", "fast"] = "quality",
                    refine_edges: bool = True, clean_edges: bool = True):
    jid, folder = new_job("image", file.filename)
    try:
        size = await save_upload(file, folder / "input", MAX_IMAGE)
        try:
            info = await asyncio.to_thread(remove.describe, folder / "input")
        except remove.ImageError as exc:
            raise HTTPException(400, str(exc))
    except HTTPException:
        drop_job(jid)
        raise
    jobs[jid]["result"] = {**info, "input_bytes": size}
    cut_pool.submit(run_cutout, jid, model, refine_edges, clean_edges)
    return public(*get_job(jid, "image"))


class CutoutOptions(BaseModel):
    model: Literal["quality", "fast"] = "quality"
    refine_edges: bool = True
    clean_edges: bool = True


@app.post("/api/cutout/{jid}/run")
def rerun_image(jid: str, options: CutoutOptions):
    job, folder = get_job(jid, "image")
    if job["state"] in ("queued", "working"):
        raise HTTPException(409, "This image is still being processed.")
    job.update(state="queued", error=None, stage=None)
    cut_pool.submit(run_cutout, jid, options.model, options.refine_edges, options.clean_edges)
    return public(job, folder)


@app.get("/api/cutout/{jid}")
def image_status(jid: str):
    return public(*get_job(jid, "image"))


@app.get("/api/cutout/{jid}/{what}")
def image_file(jid: str, what: Literal["preview", "download"]):
    job, folder = get_job(jid, "image")
    if job["state"] != "done":
        raise HTTPException(409, "This image is not ready yet.")
    if what == "preview":
        return FileResponse(folder / "preview.png", media_type="image/png")
    return attachment(folder / "output.png", Path(job["name"]).stem + "-no-background.png", "image/png")


@app.delete("/api/cutout/{jid}", status_code=204)
def delete_image(jid: str):
    get_job(jid, "image")
    drop_job(jid)
    return Response(status_code=204)
