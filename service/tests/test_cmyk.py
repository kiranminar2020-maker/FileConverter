import sys
from pathlib import Path

import numpy as np
import pikepdf
import pytest
from PIL import Image

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
import pdf_fixtures as fx
from cmyk import ghostscript, pipeline, profiles

OPTIONS = {"intent": "relative", "bpc": True, "black": "black", "cmyk": "preserve", "images": "lossless"}
PROFILE = profiles.find("fogra39") or next((p for p in profiles.catalogue() if p["available"]), None)
needs_profile = pytest.mark.skipif(not PROFILE, reason="no CMYK profile installed")
needs_gs = pytest.mark.skipif(not ghostscript.executable(), reason="Ghostscript not installed")
pytestmark = needs_profile


def run(tmp_path, build, **opts):
    src, dst = tmp_path / "in.pdf", tmp_path / "out.pdf"
    build(src)
    return src, dst, pipeline.convert(src, dst, {**OPTIONS, **opts}, PROFILE, None)


@pytest.mark.parametrize("build", [fx.simple, fx.complex_pdf])
@pytest.mark.parametrize("images", ["lossless", "jpeg"])
def test_everything_is_preserved_and_nothing_stays_rgb(tmp_path, build, images):
    _, dst, rep = run(tmp_path, build, images=images)
    assert all(c["status"] == "pass" for c in rep["checks"]), rep["checks"]
    assert not rep["after"]["colours"].get("RGB") and not rep["after"]["colours"].get("Lab")
    if rep["after"].get("visual"):
        assert rep["after"]["visual"]["mean_delta_e"] < 8


def test_no_rgb_token_left_anywhere(tmp_path):
    _, dst, _ = run(tmp_path, fx.complex_pdf)
    with pikepdf.open(dst) as pdf:
        dump = "".join(repr(o) for o in pdf.objects if not isinstance(o, pikepdf.Stream))
        dump += "".join(str(o.stream_dict) if hasattr(o, "stream_dict") else repr(o) for o in pdf.objects if isinstance(o, pikepdf.Stream))
        assert "DeviceRGB" not in dump


def test_spot_inks_survive(tmp_path):
    _, _, rep = run(tmp_path, fx.complex_pdf)
    assert rep["before"]["spots"] == rep["after"]["spots"] == ["Brand Orange", "Teal"]


def test_black_text_is_k_only(tmp_path):
    _, dst, _ = run(tmp_path, fx.simple)
    with pikepdf.open(dst) as pdf:
        content = pdf.pages[0].Contents.read_bytes()
    assert b"0 0 0 1 k" in content


def test_existing_cmyk_numbers_untouched(tmp_path):
    _, dst, _ = run(tmp_path, fx.complex_pdf)
    with pikepdf.open(dst) as pdf:
        page = pdf.pages[0]
        assert b"0.1 0.2 0.3 0.4 k" in page.Contents.read_bytes()
        assert set(page.Resources.XObject.Ck.read_bytes()) == {60}


@needs_gs
@pytest.mark.parametrize("build,page", [(fx.simple, 1), (fx.complex_pdf, 1), (fx.complex_pdf, 2)])
def test_geometry_matches_when_rendered(tmp_path, build, page):
    """Edges must land on the same pixels before and after."""
    src, dst, _ = run(tmp_path, build)
    icc = Path(PROFILE["path"])
    arr = []
    for i, f in enumerate((src, dst)):
        out = tmp_path / f"{i}.png"
        ghostscript.render(f, out, page, 72, icc)
        arr.append(np.asarray(Image.open(out).convert("L"), float))
    assert arr[0].shape == arr[1].shape
    paper = [a > 250 for a in arr]
    assert (paper[0] != paper[1]).mean() < 0.01


def test_encrypted_and_broken_files_are_explained(tmp_path):
    src = tmp_path / "x.pdf"
    fx.simple(src, 1)
    with pikepdf.open(src) as pdf:
        pdf.save(tmp_path / "enc.pdf", encryption=pikepdf.Encryption(user="a", owner="b"))
    with pytest.raises(pipeline.UserError, match="password"):
        pipeline.inspect(tmp_path / "enc.pdf")
    (tmp_path / "bad.pdf").write_bytes(b"%PDF-1.4 nonsense")
    with pytest.raises(pipeline.UserError, match="damaged"):
        pipeline.inspect(tmp_path / "bad.pdf")
