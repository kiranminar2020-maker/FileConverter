"""Turns a photo into a transparent PNG at its original size."""
from __future__ import annotations

import io
import os
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageCms, ImageOps

from . import models

FORMATS = {"PNG", "JPEG", "WEBP"}
MAX_PIXELS = int(os.environ.get("FC_MAX_IMAGE_MP", 80)) * 1_000_000
BAND_PIXELS = 4_000_000
SIDE = 1024
Image.MAX_IMAGE_PIXELS = MAX_PIXELS


class ImageError(Exception):
    pass


def open_image(path: Path) -> Image.Image:
    """Validate by content, not by file name. Only the header is read here."""
    try:
        im = Image.open(path, formats=sorted(FORMATS))
    except Image.DecompressionBombError as exc:
        raise ImageError(f"This image is larger than {MAX_PIXELS // 1_000_000} megapixels.") from exc
    except Exception as exc:
        raise ImageError("This file is not a readable PNG, JPEG or WebP image.") from exc
    if im.width * im.height > MAX_PIXELS:
        raise ImageError(f"This image is larger than {MAX_PIXELS // 1_000_000} megapixels.")
    return im


def describe(path: Path) -> dict:
    with open_image(path) as im:
        w, h = im.size
        if im.getexif().get(0x0112, 1) in (5, 6, 7, 8):
            w, h = h, w
        return {"width": w, "height": h, "format": im.format}


def in_bands(fn, margin: int, out: np.ndarray, *arrays):
    """Run fn on strips of rows and write to out. The margin gives filters the rows they look at
    beyond the strip, so the result is the same as in one go, with far less memory."""
    h, w = out.shape[:2]
    step = max(64, BAND_PIXELS // w)
    for y in range(0, h, step):
        a, b, end = max(0, y - margin), min(h, y + step + margin), min(h, y + step)
        out[y:end] = fn(a, b, *(x[a:b] for x in arrays))[y - a : end - a]
    return out


def guided_filter(guide: np.ndarray, src: np.ndarray, radius: int, eps: float) -> np.ndarray:
    """Snaps a soft mask to the edges in the photo (He et al., grey guide)."""
    k = (2 * radius + 1,) * 2
    box = lambda a: cv2.boxFilter(a, -1, k, borderType=cv2.BORDER_REFLECT)
    mg, ms = box(guide), box(src)
    a = (box(guide * src) - mg * ms) / (box(guide * guide) - mg * mg + eps)
    return box(a) * guide + box(ms - a * mg)


def refine(alpha: np.ndarray, rgb: np.ndarray) -> np.ndarray:
    """The model works at 1024 px. On larger photos, recover edge detail from the photo itself."""
    scale = max(alpha.shape) / SIDE
    if scale <= 1.05:
        return alpha
    radius = max(2, round(2 * scale))
    reach = max(3, round(3 * scale)) | 1
    kernel = np.ones((reach, reach), np.uint8)

    def strip(_a, _b, al, colour):
        guide = cv2.cvtColor(colour, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255
        fine = np.clip(guided_filter(guide, al, radius, 1e-4), 0, 1)
        # Use it only around the outline, so flat areas stay fully opaque or fully clear.
        edge = ((al > 0.02) & (al < 0.98)).astype(np.uint8)
        band = cv2.GaussianBlur(cv2.dilate(edge, kernel).astype(np.float32), (0, 0), reach / 3)
        return al * (1 - band) + fine * band
    return in_bands(strip, 2 * radius + 3 * reach + 4, np.empty_like(alpha), alpha, rgb)


def _blur_fusion(img, alpha, start, radius):
    k = (2 * radius + 1,) * 2
    a = alpha[..., None]
    f = cv2.blur((img if start is None else start) * a, k) / (cv2.blur(alpha, k)[..., None] + 1e-5)
    b = cv2.blur(img * (1 - a), k) / (cv2.blur(1 - alpha, k)[..., None] + 1e-5)
    return np.clip(f + a * (img - a * f - (1 - a) * b), 0, 1)


def clean_colours(rgb: np.ndarray, alpha: np.ndarray) -> np.ndarray:
    """Replace background colour that has bled into soft edges (the usual white halo).

    Blur-fusion foreground estimation, Forte & Pitie 2021. Opaque pixels keep
    their exact original values.
    """
    soft = alpha < 0.995
    if not soft.any() or not (alpha > 0.02).any():
        return rgb
    # A wide, coarse pass finds the general colour; it does not need full resolution.
    h, w = alpha.shape
    k = min(1, 1000 / max(h, w))
    size = (max(1, round(w * k)), max(1, round(h * k)))
    coarse = _blur_fusion(cv2.resize(rgb, size, interpolation=cv2.INTER_AREA).astype(np.float32) / 255,
                          cv2.resize(alpha, size, interpolation=cv2.INTER_AREA), None, 16)
    across = (np.arange(w, dtype=np.float32) + 0.5) * (size[0] / w) - 0.5

    def strip(a, b, part, al, edge):
        if not edge.any():
            return part
        down = (np.arange(a, b, dtype=np.float32) + 0.5) * (size[1] / h) - 0.5
        start = cv2.remap(coarse, np.tile(across, (b - a, 1)), np.repeat(down[:, None], w, 1),
                          cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        fg = _blur_fusion(part.astype(np.float32) / 255, al, start, 6)
        done = part.copy()
        done[edge] = np.round(fg[edge] * 255).astype(np.uint8)
        return done
    return in_bands(strip, 8, np.empty_like(rgb), rgb, alpha, soft)


def to_srgb(im: Image.Image, icc: bytes | None) -> Image.Image:
    if icc:
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            return ImageCms.profileToProfile(im, src, ImageCms.createProfile("sRGB"), outputMode="RGB")
        except ImageCms.PyCMSError:
            pass
    return im.convert("RGB")


def remove(src: Path, dst: Path, model: models.Model, refine_edges=True, clean_edges=True,
           stage=lambda name: None, timeout=180) -> dict:
    stage("Reading image")
    im = open_image(src)
    try:
        im.load()
    except Exception as exc:
        raise ImageError("This image is damaged or incomplete.") from exc
    icc, dpi = im.info.get("icc_profile"), im.info.get("dpi")
    im = ImageOps.exif_transpose(im)
    own = None
    if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
        im = im.convert("RGBA")
        own = np.asarray(im.getchannel("A"), np.float32) / 255
    if im.mode == "CMYK" or (im.mode not in ("RGB", "RGBA") and icc):
        im, icc = to_srgb(im, icc if im.mode in ("CMYK", "L") else None), None
    if own is not None:
        # Show the model the visible picture, not colours hidden under transparency.
        flat = Image.new("RGB", im.size, (255, 255, 255))
        flat.paste(im, mask=im.getchannel("A"))
        view = np.asarray(flat)
    rgb = np.asarray(im.convert("RGB"))
    if own is None:
        view = rgb
    h, w = rgb.shape[:2]

    stage("Finding the subject")
    small = cv2.resize(view, (SIDE, SIDE), interpolation=cv2.INTER_AREA if max(h, w) > SIDE else cv2.INTER_CUBIC)
    mask = models.predict(model, small, timeout)

    stage("Refining edges")
    alpha = np.clip(cv2.resize(mask, (w, h), interpolation=cv2.INTER_CUBIC if max(h, w) > SIDE else cv2.INTER_AREA), 0, 1)
    if refine_edges:
        alpha = refine(alpha, view)
    alpha = np.clip((alpha - 0.01) / 0.98, 0, 1).astype(np.float32)
    if own is not None:
        alpha = alpha * own
    coverage = float((alpha > 0.5).mean())
    colour = clean_colours(rgb, alpha) if clean_edges else rgb

    stage("Writing PNG")
    out = np.dstack([colour, np.round(alpha * 255).astype(np.uint8)])
    extra = {k: v for k, v in (("icc_profile", icc), ("dpi", dpi)) if v}
    Image.fromarray(out).save(dst, "PNG", compress_level=4, **extra)
    return {"width": w, "height": h, "coverage": round(coverage, 4),
            "warning": "No clear subject was found in this image." if coverage < 0.002 else None}
