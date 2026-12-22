"""Inspection, conversion and validation of one PDF."""
from __future__ import annotations

import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pikepdf
import pypdfium2 as pdfium
from pikepdf import Array, Dictionary, Name, Stream
from PIL import Image, ImageCms

from . import ghostscript
from .color import ColorEngine, describe, open_profile
from .walker import Walker, convert_field_appearance
from .functions import floats

BOXES = ("/MediaBox", "/CropBox", "/TrimBox", "/BleedBox", "/ArtBox")
COMPARE_PAGES = 12


class UserError(Exception):
    """A problem worth explaining to the person using the app."""


def open_pdf(path: Path) -> pikepdf.Pdf:
    try:
        pdf = pikepdf.open(path)
    except pikepdf.PasswordError as exc:
        raise UserError("This PDF is password protected. Remove the password and try again.") from exc
    except pikepdf.PdfError as exc:
        raise UserError("This file is damaged or is not a valid PDF.") from exc
    if pdf.is_encrypted and not pdf.allow.modify_other:
        raise UserError("The owner of this PDF has disabled editing, so its colours cannot be changed.")
    if not len(pdf.pages):
        raise UserError("This PDF has no pages.")
    return pdf


def page_boxes(pdf):
    out = []
    for page in pdf.pages:
        boxes = {b.lstrip("/"): [round(x, 3) for x in floats(page.obj[b])] for b in BOXES if b in page.obj}
        boxes.setdefault("MediaBox", [round(float(x), 3) for x in page.mediabox])
        out.append({**boxes, "rotate": int(page.obj.get("/Rotate", 0)) % 360,
                    "unit": float(page.obj.get("/UserUnit", 1))})
    return out


def sizes(pdf):
    """Visible page sizes in points, grouped."""
    count, first = Counter(), {}
    for i, page in enumerate(pdf.pages, 1):
        box = [float(x) for x in page.cropbox]
        unit = float(page.obj.get("/UserUnit", 1))
        w, h = abs(box[2] - box[0]) * unit, abs(box[3] - box[1]) * unit
        if int(page.obj.get("/Rotate", 0)) % 180:
            w, h = h, w
        key = (round(w, 2), round(h, 2))
        count[key] += 1
        first.setdefault(key, i)
    return [{"width": k[0], "height": k[1], "pages": n, "first": first[k]} for k, n in count.most_common()]


def output_intent(pdf):
    for oi in pdf.Root.get("/OutputIntents", []):
        try:
            if "/DestOutputProfile" in oi:
                return describe(open_profile(oi.DestOutputProfile.read_bytes()))
            return str(oi.get("/OutputConditionIdentifier", "")) or None
        except Exception:
            continue
    return None


def summarise(stats, pdf) -> dict:
    painted = [{"object": k[0], "colour": k[1], "count": n} for k, n in sorted(stats.painted.items())]
    colours = Counter()
    for (_, colour), n in stats.painted.items():
        colours[colour] += n
    ppis = [i["ppi"] for i in stats.images if i["ppi"]]
    root = pdf.Root
    return {
        "pages": len(pdf.pages),
        "version": pdf.pdf_version,
        "sizes": sizes(pdf),
        "painted": painted,
        "colours": dict(colours),
        "fonts": [{"name": re.sub(r"^[A-Z]{6}\+", "", n), "type": f["type"], "embedded": f["embedded"]}
                  for n, f in sorted(stats.fonts.items())],
        "images": len([i for i in stats.images if i["space"] != "1-bit mask"]),
        "lowest_ppi": min(ppis) if ppis else None,
        "spots": sorted(stats.spots),
        "profiles": sorted(stats.profiles),
        "output_intent": output_intent(pdf),
        "transparency": sorted(stats.transparency),
        "overprint": stats.overprint,
        "layers": "/OCProperties" in root,
        "tagged": "/StructTreeRoot" in root,
        "forms": len(root.AcroForm.get("/Fields", [])) if "/AcroForm" in root else 0,
        "signed": bool("/AcroForm" in root and int(root.AcroForm.get("/SigFlags", 0)) & 1),
    }


def inspect(path: Path, stage=lambda *a: None) -> dict:
    stage("Inspecting PDF")
    with open_pdf(path) as pdf:
        w = Walker(pdf)
        w.on_page = lambda d, t: stage("Reading colour spaces", d, t)
        return summarise(w.run(), pdf)


# ------------------------------------------------------------------ conversion

def soft_masks(pdf):
    """Yield every graphics-state dictionary that carries a soft mask."""
    seen = set()

    def dig(obj, depth):
        if isinstance(obj, Dictionary):
            if isinstance(obj.get("/SMask"), Dictionary) and "/G" in obj["/SMask"]:
                yield obj
            for k in obj.keys():
                v = obj[k]
                if depth < 8 and not getattr(v, "is_indirect", False) and isinstance(v, (Dictionary, Array)):
                    yield from dig(v, depth + 1)
        elif isinstance(obj, Array):
            for v in obj:
                if depth < 8 and not getattr(v, "is_indirect", False) and isinstance(v, (Dictionary, Array)):
                    yield from dig(v, depth + 1)

    for obj in list(pdf.objects):
        if isinstance(obj, Stream):
            res = obj.get("/Resources")
            if isinstance(res, Dictionary) and not res.is_indirect:
                yield from dig(res, 0)
        elif isinstance(obj, (Dictionary, Array)) and obj.objgen not in seen:
            seen.add(obj.objgen)
            yield from dig(obj, 0)


def neutralise_masks(pdf) -> int:
    """Luminosity masks only steer transparency. Express them in grey so no RGB is left
    in the file, on private copies so shared artwork is unaffected."""
    memo, changed = {}, 0
    for gs in list(soft_masks(pdf)):
        mask = gs.SMask
        form = mask.G
        key = form.objgen
        if key not in memo:
            probe = Walker(pdf)
            probe.form(form, form.get("/Resources"))
            coloured = any(c not in ("Grayscale", "Pattern", "Unknown") for _, c in probe.stats.painted)
            cs = form.get("/Group", {}).get("/CS")
            space = probe.resolve(cs, form.get("/Resources")) if cs is not None else None
            if not coloured and (space is None or space.kind == "gray"):
                memo[key] = (None, None)
            else:
                with pikepdf.new() as scratch:
                    copy = pdf.copy_foreign(scratch.copy_foreign(form))
                Walker(pdf, target="gray").form(copy, copy.get("/Resources"))
                if "/Group" in copy:
                    copy.Group.CS = Name.DeviceGray
                memo[key] = (copy, space)
        copy, space = memo[key]
        if copy is None:
            continue
        mask.G = copy
        if "/BC" in mask and space is not None and space.kind in ("rgb", "cmyk"):
            grey = Walker(pdf, target="gray").to_out(space, [floats(mask.BC)])[0]
            mask.BC = Array([round(float(grey[0]), 4)])
        changed += 1
    return changed


def convert(src: Path, dst: Path, options: dict, profile: dict, source_rgb: bytes | None,
            stage=lambda *a: None) -> dict:
    icc = Path(profile["path"]).read_bytes()
    engine = ColorEngine(icc, source_rgb, options["intent"], options["bpc"], options["black"])
    notes = []
    with open_pdf(src) as pdf:
        stage("Reading colour spaces")
        before = Walker(pdf)
        before.run()
        original = summarise(before.stats, pdf)
        boxes = page_boxes(pdf)
        masks = neutralise_masks(pdf)

        stage("Applying ICC conversion", 0, len(pdf.pages))
        w = Walker(pdf, engine, retarget_cmyk=options["cmyk"] == "retarget", image_mode=options["images"])
        w.on_page = lambda d, t: stage("Applying ICC conversion", d, t)
        w.run()
        warnings = [f"{text} ({n}×)" if n > 1 else text for text, n in w.stats.warnings.items()]

        for obj in pdf.objects:
            if isinstance(obj, Dictionary) and "/DA" in obj:
                text = str(obj.DA)
                swapped = convert_field_appearance(text, engine)
                if swapped != text:
                    obj.DA = pikepdf.String(swapped)

        stage("Preserving PDF objects")
        private = 0
        for holder in [pdf.Root, *(p.obj for p in pdf.pages)]:
            if "/PieceInfo" in holder:
                del holder["/PieceInfo"]
                private += 1
        if private:
            notes.append("Private editing data from the authoring app was removed, because it held a second RGB copy of the artwork.")
        if masks:
            notes.append(f"{masks} transparency mask{'s' if masks > 1 else ''} rewritten in greyscale. Masks control opacity only and do not print as colour.")
        if "/OutputIntents" in pdf.Root and output_intent(pdf):
            notes.append("The previous output intent was replaced by the selected CMYK profile.")
        stream = pdf.make_stream(icc, N=4, Alternate=Name.DeviceCMYK)
        pdf.Root.OutputIntents = Array([pdf.make_indirect(Dictionary(
            Type=Name.OutputIntent, S=Name.GTS_PDFX,
            OutputConditionIdentifier=pikepdf.String(profile["condition"]),
            Info=pikepdf.String(profile["name"]), DestOutputProfile=stream))])
        pdf.save(dst)

    if original["overprint"]:
        warnings.append("This PDF uses overprint. RGB objects set to overprint can behave differently once they are CMYK; check separations with your printer.")
    if "RGB blending" in original["transparency"] or ("blend modes" in original["transparency"] and original["colours"].get("RGB")):
        warnings.append("Transparency is now blended in CMYK instead of RGB, so blended and semi-transparent areas can look visibly different. Compare them in the preview.")
    if original["signed"]:
        warnings.append("The digital signature is no longer valid, because the document has changed.")

    stage("Validating the result")
    report = validate(src, dst, before.stats, original, boxes, Path(profile["path"]))
    report["warnings"] = warnings + report["warnings"]
    report["notes"] = notes
    report["profile"] = profile["name"]
    report["options"] = options
    return report


# ------------------------------------------------------------------ validation

def page_texts(path: Path) -> list[str]:
    doc = pdfium.PdfDocument(path)
    try:
        return [doc[i].get_textpage().get_text_range() for i in range(len(doc))]
    finally:
        doc.close()


def validate(src: Path, dst: Path, before, original: dict, boxes, icc: Path) -> dict:
    checks, warnings = [], []

    def check(name, ok, detail):
        checks.append({"name": name, "status": "pass" if ok else "fail", "detail": detail})

    with pikepdf.open(dst) as pdf:
        problems = pdf.check_pdf_syntax() if hasattr(pdf, "check_pdf_syntax") else pdf.check()
        w = Walker(pdf)
        after = w.run()
        result = summarise(after, pdf)
        new_boxes = page_boxes(pdf)
        embedded = output_intent(pdf)

    with pikepdf.open(src) as pdf:
        known = pdf.check_pdf_syntax() if hasattr(pdf, "check_pdf_syntax") else pdf.check()
    fresh = [p for p in problems if p not in known]
    check("File integrity", not fresh, "No structural errors" if not fresh else f"{len(fresh)} new structural problem(s)")
    check("Page count", result["pages"] == original["pages"], f"{result['pages']} of {original['pages']} pages")
    check("Page boxes and rotation", new_boxes == boxes, "Identical on every page" if new_boxes == boxes else "Page geometry changed")

    old_text, new_text = page_texts(src), page_texts(dst)
    chars = sum(map(len, new_text))
    check("Text", old_text == new_text,
          (f"{chars:,} characters, identical extraction" if chars else "No live text in the original")
          if old_text == new_text else "Extracted text differs")
    same = before.fonts == after.fonts
    missing = [f["name"] for f in result["fonts"] if not f["embedded"]]
    check("Fonts", same, f"{len(after.fonts)} font{'s' * (len(after.fonts) != 1)}, font programs byte-identical" if same else "Font set changed")
    if missing:
        warnings.append(f"Fonts not embedded in the original: {', '.join(sorted(set(missing))[:6])}. Your printer may ask for them.")

    def shape(stats):
        return Counter((i["width"], i["height"], i["ppi"]) for i in stats.images)
    ok = shape(before) == shape(after)
    n = result["images"]
    check("Images", ok, (f"{n} image{'s' if n != 1 else ''}, same pixel dimensions and resolution" if n else "No images in the original")
          if ok else "Image dimensions changed")

    keep = {k: v for k, v in before.ops.items() if k and k not in ("Do",)}
    now = {k: v for k, v in after.ops.items() if k and k not in ("Do",)}
    paths = sum(v for k, v in now.items() if k in ("m", "l", "c", "v", "y", "re"))
    check("Vector graphics", keep == now, f"{paths:,} path segments, all still vector" if keep == now else "Drawing operators changed")

    left = result["colours"].get("RGB", 0) + result["colours"].get("Lab", 0)
    checks.append({"name": "Colour spaces", "status": "pass" if not left else "warn",
                   "detail": "No RGB or Lab objects remain" if not left else f"{left} RGB object(s) could not be converted"})
    check("Output profile", bool(embedded), f"{embedded} embedded as output intent" if embedded else "Missing")

    visual = compare(src, dst, result["pages"], icc)
    if visual:
        if visual["max_ink"] > 340:
            warnings.append(f"Peak ink coverage is {visual['max_ink']}%. Many presses limit it to 300–330%; ask your printer.")
        result["visual"] = visual
    return {"checks": checks, "warnings": warnings, "before": original, "after": result,
            "ok": all(c["status"] != "fail" for c in checks)}


def compare(src, dst, pages, icc) -> dict | None:
    """Render sample pages of both files the same way; report colour difference and peak ink."""
    if not ghostscript.executable():
        return None
    count = min(pages, COMPARE_PAGES)
    picks = sorted({round(i * (pages - 1) / max(count - 1, 1)) + 1 for i in range(count)})
    lab = ImageCms.buildTransform(ImageCms.createProfile("sRGB"), ImageCms.createProfile("LAB"), "RGB", "LAB")

    def one(page):
        base = dst.with_name(f"cmp-{page}")
        a, b, t = base.with_suffix(".a.png"), base.with_suffix(".b.png"), base.with_suffix(".tif")
        try:
            ghostscript.render(src, a, page, 50, icc)
            ghostscript.render(dst, b, page, 50, icc)
            ghostscript.render(dst, t, page, 50, icc, inks=True)
            arrays = []
            for f in (a, b):
                with Image.open(f) as im:
                    bands = ImageCms.applyTransform(im.convert("RGB"), lab).split()
                    x = np.stack([np.asarray(c, dtype=np.float32) for c in bands], -1)
                    x[..., 0] *= 100 / 255
                    arrays.append(x)
            if arrays[0].shape != arrays[1].shape:
                return None
            diff = np.sqrt(((arrays[0] - arrays[1]) ** 2).sum(-1))
            with Image.open(t) as im:
                ink = np.asarray(im, dtype=np.uint16).sum(-1).max() / 2.55
            return float(diff.mean()), float(ink)
        except ghostscript.RenderError:
            return None
        finally:
            for f in (a, b, t):
                f.unlink(missing_ok=True)

    with ThreadPoolExecutor(3) as pool:
        done = [r for r in pool.map(one, picks) if r]
    if not done:
        return None
    return {"pages": len(done), "mean_delta_e": round(sum(d for d, _ in done) / len(done), 1),
            "max_ink": round(max(i for _, i in done))}
