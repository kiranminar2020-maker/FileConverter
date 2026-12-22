"""Segmentation models: download, verification and session caching.

Licences were checked for the weights as well as the code (December 2026):
  BiRefNet lite  MIT         https://huggingface.co/ZhengPeng7/BiRefNet_lite
  IS-Net         Apache-2.0  https://github.com/xuebinqin/DIS
BRIA RMBG was ruled out: its weights need a paid licence for commercial use.
"""
from __future__ import annotations

import hashlib
import os
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import onnxruntime as ort

FOLDER = Path(os.environ.get("FC_MODELS", Path(__file__).resolve().parent.parent / "models"))
RELEASE = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/"


@dataclass(frozen=True)
class Model:
    id: str
    name: str
    note: str
    licence: str
    file: str
    url: str
    sha256: str
    size: int
    mean: tuple
    std: tuple
    logits: bool


ALL = (
    Model("quality", "Best quality", "BiRefNet. Hair, fur and fine edges.", "MIT", "birefnet-lite.onnx",
          RELEASE + "BiRefNet-general-bb_swin_v1_tiny-epoch_232.onnx",
          "5600024376f572a557870a5eb0afb1e5961636bef4e1e22132025467d0f03333", 224005088,
          (0.485, 0.456, 0.406), (0.229, 0.224, 0.225), True),
    Model("fast", "Fast", "IS-Net. Products and clear outlines.", "Apache-2.0", "isnet.onnx",
          RELEASE + "isnet-general-use.onnx",
          "60920e99c45464f2ba57bee2ad08c919a52bbf852739e96947fbb4358c0d964a", 178648008,
          (0.5, 0.5, 0.5), (1.0, 1.0, 1.0), False),
)
# Best quality needs about 5 GB of memory, so small servers offer fewer models.
_offered = os.environ.get("FC_MODEL_IDS", "quality,fast").split(",")
MODELS = {m.id: m for m in ALL if m.id in _offered}
DEFAULT = next(iter(MODELS))

_sessions: dict[str, ort.InferenceSession] = {}
_lock = threading.Lock()


class ModelError(Exception):
    pass


def installed(model: Model) -> bool:
    path = FOLDER / model.file
    return path.is_file() and path.stat().st_size == model.size


def download(model: Model, progress=lambda done, total: None):
    """Fetch once, verify the checksum, then move into place."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    part = FOLDER / (model.file + ".part")
    digest, done = hashlib.sha256(), 0
    try:
        with urllib.request.urlopen(model.url, timeout=30) as res, open(part, "wb") as f:
            while chunk := res.read(1 << 20):
                f.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                progress(done, model.size)
    except OSError as exc:
        part.unlink(missing_ok=True)
        raise ModelError("The model could not be downloaded. Check the internet connection and try again.") from exc
    if digest.hexdigest() != model.sha256:
        part.unlink(missing_ok=True)
        raise ModelError("The downloaded model failed its integrity check and was discarded.")
    os.replace(part, FOLDER / model.file)


def session(model: Model) -> ort.InferenceSession:
    """Loaded once, then reused for every request."""
    with _lock:
        if model.id not in _sessions:
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = int(os.environ.get("FC_THREADS", 0)) or max(1, (os.cpu_count() or 4) - 2)   # keep the computer responsive
            opts.enable_cpu_mem_arena = False                               # return memory between images
            wanted = ["CUDAExecutionProvider", "CoreMLExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider"]
            have = ort.get_available_providers()
            _sessions[model.id] = ort.InferenceSession(
                str(FOLDER / model.file), opts, providers=[p for p in wanted if p in have])
        return _sessions[model.id]


def predict(model: Model, rgb: np.ndarray, timeout: float) -> np.ndarray:
    """rgb is [1024, 1024, 3] uint8; returns a float mask of the same size in 0..1."""
    x = (rgb.astype(np.float32) / 255 - np.array(model.mean, np.float32)) / np.array(model.std, np.float32)
    sess = session(model)
    run = ort.RunOptions()
    timer = threading.Timer(timeout, lambda: setattr(run, "terminate", True))
    timer.start()
    try:
        out = sess.run(None, {sess.get_inputs()[0].name: x.transpose(2, 0, 1)[None]}, run)[0][0, 0]
    except Exception as exc:
        raise ModelError("Processing took too long and was stopped." if run.terminate
                         else "The model could not process this image.") from exc
    finally:
        timer.cancel()
    out = out.astype(np.float32)
    if model.logits:
        return 1 / (1 + np.exp(-out))
    lo, hi = float(out.min()), float(out.max())
    return (out - lo) / (hi - lo) if hi - lo > 1e-6 else np.zeros_like(out)
