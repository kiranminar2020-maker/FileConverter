"""ICC colour management on top of LittleCMS (through Pillow)."""
from __future__ import annotations

import io

import numpy as np
from PIL import Image, ImageCms

BPC = 0x2000          # cmsFLAGS_BLACKPOINTCOMPENSATION
HIGH_PRECISION = 0x0400  # cmsFLAGS_HIGHRESPRECALC
INTENTS = {"perceptual": 0, "relative": 1, "saturation": 2, "absolute": 3}
MODES = {"RGB": 3, "LAB": 3, "CMYK": 4}


class ProfileError(Exception):
    pass


def open_profile(data: bytes, expect: str | None = None):
    try:
        prof = ImageCms.ImageCmsProfile(io.BytesIO(data))
        space = prof.profile.xcolor_space.strip().upper()
    except Exception as exc:
        raise ProfileError("not a readable ICC profile") from exc
    if expect and space != expect:
        raise ProfileError(f"profile is for {space}, expected {expect}")
    return prof


def describe(prof) -> str:
    return (prof.profile.profile_description or "Unnamed profile").strip().strip("\x00")


def to_image(a: np.ndarray, mode: str) -> Image.Image:
    # merge() rather than frombytes(): the LAB raw mode would flip the a/b sign bit.
    return Image.merge(mode, [Image.fromarray(a[:, :, i]) for i in range(a.shape[2])])


class ColorEngine:
    """Converts RGB, Lab and tagged CMYK to the output CMYK profile."""

    def __init__(self, output: bytes, source_rgb: bytes | None = None, intent="relative",
                 bpc=True, black="black"):
        self.output = open_profile(output, "CMYK")
        self.rgb = open_profile(source_rgb, "RGB") if source_rgb else ImageCms.ImageCmsProfile(
            ImageCms.createProfile("sRGB"))
        self.lab = ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB"))
        self.intent = INTENTS[intent]
        # Black-point compensation is undefined for absolute colorimetric.
        self.flags = HIGH_PRECISION | (BPC if bpc and intent != "absolute" else 0)
        self.black = black
        self._cache: dict = {}
        self._k = None

    def _transform(self, mode: str, profile: bytes | None):
        key = (mode, profile)
        if key not in self._cache:
            if profile is not None:
                src = open_profile(profile, mode)
            else:
                src = {"RGB": self.rgb, "LAB": self.lab}[mode]
            self._cache[key] = ImageCms.buildTransform(
                src, self.output, mode, "CMYK", renderingIntent=self.intent, flags=self.flags)
        return self._cache[key]

    def pixels(self, a: np.ndarray, mode="RGB", profile: bytes | None = None) -> np.ndarray:
        """uint8 [H, W, n] -> uint8 [H, W, 4]; 255 is full ink."""
        out = ImageCms.applyTransform(to_image(a, mode), self._transform(mode, profile))
        return np.asarray(out)

    def values(self, v: np.ndarray, mode="RGB", profile: bytes | None = None) -> np.ndarray:
        """float 0..1 [N, n] -> float 0..1 [N, 4]. Lab is passed pre-encoded to 0..1."""
        a = np.round(np.clip(v, 0, 1) * 255).astype(np.uint8)[None]
        return self.pixels(a, mode, profile)[0] / 255.0

    def vector(self, v: np.ndarray, mode="RGB", profile: bytes | None = None) -> np.ndarray:
        """Like values(), but routes black (and optionally all greys) to the K plate only."""
        out = self.values(v, mode, profile)
        if mode != "RGB" or self.black == "none":
            return out
        neutral = np.ptp(v, axis=1) < 0.002
        pick = neutral & (v.max(axis=1) < 0.002) if self.black == "black" else neutral
        if pick.any():
            out = out.copy()
            out[pick] = 0
            out[pick, 3] = self.gray_to_k(v[pick, 0], profile)
        return out

    def gray_to_k(self, g: np.ndarray, profile: bytes | None = None) -> np.ndarray:
        """K amount whose lightness matches an RGB grey, read from the output profile."""
        if self._k is None:
            ramp = np.zeros((1, 256, 4), np.uint8)
            ramp[0, :, 3] = np.arange(256)
            t = ImageCms.buildTransform(self.output, self.lab, "CMYK", "LAB", 1, BPC)
            light = np.asarray(ImageCms.applyTransform(to_image(ramp, "CMYK"), t).getchannel(0))[0]
            self._k = np.minimum.accumulate(light.astype(float))
        src = open_profile(profile, "RGB") if profile else self.rgb
        t = ImageCms.buildTransform(src, self.lab, "RGB", "LAB", 1, BPC)
        rgb = np.repeat(np.round(g * 255).astype(np.uint8)[None, :, None], 3, axis=2)
        want = np.asarray(ImageCms.applyTransform(to_image(rgb, "RGB"), t).getchannel(0))[0]
        k = np.interp(want, self._k[::-1], np.arange(255, -1, -1)) / 255
        return np.where(g < 0.002, 1.0, np.where(g > 0.998, 0.0, k))
