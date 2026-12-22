"""Colour-managed page previews and ink measurement.

Ghostscript is used only to look at PDFs. It never produces the downloaded file.
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
from pathlib import Path


class RenderError(Exception):
    pass


def executable() -> str | None:
    if os.environ.get("GHOSTSCRIPT"):
        return os.environ["GHOSTSCRIPT"]
    for name in ("gswin64c", "gswin32c", "gs"):
        if shutil.which(name):
            return shutil.which(name)
    hits = sorted(glob.glob(r"C:\Program Files\gs\gs*\bin\gswin64c.exe"))
    return hits[-1] if hits else None


def render(pdf: Path, out: Path, page: int, dpi: float, cmyk_profile: Path | None = None,
           inks=False, timeout=60):
    gs = executable()
    if not gs:
        raise RenderError("Ghostscript is not installed")
    args = [gs, "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-dNOPROMPT",
            f"-sDEVICE={'tiff32nc' if inks else 'png16m'}", f"-r{dpi:.2f}",
            f"-dFirstPage={page}", f"-dLastPage={page}", "-dUseCropBox",
            "-dRenderIntent=1", "-dBlackPtComp=1"]
    if not inks:
        args += ["-dTextAlphaBits=4", "-dGraphicsAlphaBits=4"]
    if cmyk_profile:
        args += [f"--permit-file-read={cmyk_profile.as_posix()}", f"-sDefaultCMYKProfile={cmyk_profile.as_posix()}"]
        if inks:
            args.append(f"-sOutputICCProfile={cmyk_profile.as_posix()}")
    # %% keeps a literal percent sign in the path from being read as a page counter.
    args += [f"-sOutputFile={str(out).replace('%', '%%')}", str(pdf)]
    try:
        done = subprocess.run(args, capture_output=True, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise RenderError("Rendering this page took too long") from exc
    if done.returncode or not out.exists() or not out.stat().st_size:
        out.unlink(missing_ok=True)
        raise RenderError("This page could not be rendered")
