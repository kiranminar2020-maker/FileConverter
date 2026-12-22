import io
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
import pdf_fixtures as fx
import app as service
from cmyk import profiles
from cutout import models, remove


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    # Own folder, so tests never touch a running service's files.
    root = tmp_path_factory.mktemp("svc")
    service.ROOT, service.JOBS, service.ICC = root, root / "jobs", root / "profiles"
    with TestClient(service.app, base_url="http://localhost") as c:
        yield c


def wait(client, url, until=("done", "failed", "inspected"), limit=60):
    end = time.time() + limit
    while time.time() < end:
        s = client.get(url).json()
        if s["state"] in until:
            return s
        time.sleep(0.2)
    raise AssertionError("timed out")


def test_pdf_round_trip(client, tmp_path):
    fx.simple(tmp_path / "a.pdf")
    job = client.post("/api/cmyk", files={"file": ("कार्ड ../a.pdf", (tmp_path / "a.pdf").read_bytes())}).json()
    url = f"/api/cmyk/{job['id']}"
    assert wait(client, url)["result"]["pages"] == 3
    pid = next(p["id"] for p in client.get("/api/cmyk/profiles").json() if p["available"])
    assert client.get(url + "/download").status_code == 409
    client.post(url + "/convert", json={"profile": pid})
    done = wait(client, url)
    assert done["state"] == "done" and done["report"]["ok"]
    assert str(service.JOBS) not in client.get(url).text          # no server paths leak out
    res = client.get(url + "/download")
    assert res.content.startswith(b"%PDF-") and "attachment" in res.headers["content-disposition"]
    assert client.delete(url).status_code == 204
    assert client.get(url).status_code == 404 and not (service.JOBS / job["id"]).exists()


@pytest.mark.parametrize("url,name,data", [
    ("/api/cmyk", "x.pdf", b"MZ not a pdf"), ("/api/cmyk", "x.pdf", b""),
    ("/api/cutout", "x.png", b"<svg onload=alert(1)>"), ("/api/cmyk/profiles", "x.icc", b"junk"),
])
def test_bad_uploads_are_rejected(client, url, name, data):
    res = client.post(url, files={"file": (name, data)})
    assert res.status_code == 400 and res.json()["detail"]


def test_rgb_profile_refused_as_output(client):
    from PIL import ImageCms
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    assert "not a CMYK" in client.post("/api/cmyk/profiles", files={"file": ("s.icc", icc)}).json()["detail"]


def test_size_limit_and_foreign_origin(client, monkeypatch):
    monkeypatch.setattr(service, "MAX_IMAGE", 10)
    assert client.post("/api/cutout", files={"file": ("a.png", b"x" * 50)}).status_code == 413
    assert client.get("/api/health", headers={"origin": "https://evil.example"}).status_code == 403
    assert client.get("/api/health", headers={"origin": "http://localhost"}).status_code == 200


def subject(w, h, mode="RGB"):
    y, x = np.mgrid[0:h, 0:w]
    a = np.full((h, w, 3), 235, np.uint8)
    a[((x - w / 2) / (w * .3)) ** 2 + ((y - h / 2) / (h * .3)) ** 2 < 1] = (180, 30, 40)
    return Image.fromarray(a).convert(mode)


@pytest.mark.skipif(not models.installed(models.MODELS["fast"]), reason="model not downloaded")
@pytest.mark.parametrize("fmt,size,mode", [("PNG", (90, 60), "RGB"), ("JPEG", (3000, 2000), "RGB"),
                                           ("WEBP", (700, 1100), "RGB"), ("PNG", (400, 300), "RGBA"),
                                           ("JPEG", (400, 300), "CMYK"), ("PNG", (400, 300), "P"), ("PNG", (400, 300), "L")])
def test_cutout_keeps_size_and_has_alpha(client, fmt, size, mode):
    buf = io.BytesIO()
    subject(*size, mode).save(buf, fmt)
    job = client.post("/api/cutout?model=fast", files={"file": (f"shot.{fmt.lower()}", buf.getvalue())}).json()
    url = f"/api/cutout/{job['id']}"
    done = wait(client, url)
    assert done["state"] == "done", done
    res = client.get(url + "/download")
    out = Image.open(io.BytesIO(res.content))
    assert out.format == "PNG" and out.mode == "RGBA" and out.size == size
    a = np.asarray(out)[..., 3]
    assert a[2, 2] < 10 and a[size[1] // 2, size[0] // 2] > 245
    assert "shot-no-background.png" in res.headers["content-disposition"]


def test_rotated_photo_is_upright(tmp_path):
    im = subject(400, 200)
    ex = im.getexif(); ex[0x0112] = 6
    im.save(tmp_path / "r.jpg", exif=ex)
    assert remove.describe(tmp_path / "r.jpg")["width"] == 200


def test_opaque_pixels_are_not_altered():
    rgb = np.random.default_rng(1).integers(0, 255, (80, 80, 3), np.uint8)
    alpha = np.tile(np.linspace(0, 1.2, 80).clip(0, 1).astype(np.float32), (80, 1))
    out = remove.clean_colours(rgb, alpha)
    assert (out[alpha >= 0.995] == rgb[alpha >= 0.995]).all()


def test_streamed_status_and_upload_in_pieces(client, tmp_path, monkeypatch):
    monkeypatch.setattr(service.pieces, "FOLDER", str(tmp_path / "parts"))
    path = tmp_path / "a.pdf"
    fx.simple(path)
    data, uid, step = path.read_bytes(), "ab" * 16, 10_000
    chunks = [data[i:i + step] for i in range(0, len(data), step)]
    for n, chunk in enumerate(chunks):
        assert client.post(f"/api/parts/{uid}/{n}", content=chunk).status_code == 204
    r = client.post(f"/api/cmyk?parts={uid}:{len(chunks)}&name=a.pdf", headers={"accept": "application/x-ndjson"})
    states = [json.loads(line) for line in r.text.splitlines()]
    assert states[-1]["state"] == "inspected" and states[-1]["result"]["pages"] == 3
    assert not list((tmp_path / "parts").rglob("*/0")), "pieces must be deleted"
    assert client.post(f"/api/cmyk?parts={uid}:1").status_code == 502
    assert client.post("/api/cmyk?parts=../../x:1").status_code == 400
    assert client.post(f"/api/parts/{uid}/0", content=b"x" * (6 << 20)).status_code == 413


def test_access_code(client, monkeypatch):
    monkeypatch.setattr(service, "ACCESS_CODE", "letmein")
    assert client.get("/api/health").status_code == 401
    assert client.post("/api/access", json={"code": "nope"}).status_code == 403
    assert client.post("/api/access", json={"code": "letmein"}).status_code == 200
    assert client.get("/api/health").status_code == 200
    client.cookies.clear()


def test_copies_do_not_delete_each_others_files(tmp_path, monkeypatch):
    def use(root):
        monkeypatch.setattr(service, "ROOT", root)
        monkeypatch.setattr(service, "JOBS", root / "jobs")
        monkeypatch.setattr(service, "ICC", root / "profiles")
    other, killed = tmp_path / "run-other", tmp_path / "run-killed"
    for d in (other, killed):
        (d / "jobs").mkdir(parents=True)
    os.utime(killed, (0, 0))
    use(tmp_path / "run-mine")
    with TestClient(service.app, base_url="http://localhost") as c:
        assert c.get("/api/health").status_code == 200
        assert not killed.exists()
    assert other.exists() and not (tmp_path / "run-mine").exists()
