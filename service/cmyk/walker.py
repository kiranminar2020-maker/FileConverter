"""Walks every colour-bearing object in a PDF and optionally converts it in place.

The same walker is used three ways:
  * inspect  - record what is there, change nothing
  * convert  - rewrite RGB/Lab colours as CMYK
  * validate - inspect the converted file again

Only colour values are touched. Text operators, fonts, paths, positions, page
boxes, layers, links and structure stay exactly as they were. Pages are never
rendered.
"""
from __future__ import annotations

import hashlib
import io
import math
import re
import os
import zlib
from concurrent.futures import ThreadPoolExecutor
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import numpy as np
import pikepdf
from pikepdf import Array, Dictionary, Name, Operator, Stream, StreamDecodeLevel
from PIL import Image

from .color import ColorEngine, ProfileError, open_profile, to_image
from .functions import UnsupportedFunction, floats, make_evaluator, sampled_function

MAX_PIXELS = 300_000_000
TILE_ROWS = 512
GRADIENT_SAMPLES = 1024
PROCESS_INKS = {"Cyan", "Magenta", "Yellow", "Black", "All", "None"}

PAINT_FILL = {"f", "F", "f*"}
PAINT_STROKE = {"S", "s"}
PAINT_BOTH = {"B", "B*", "b", "b*"}
SHOW_TEXT = {"Tj", "TJ", "'", '"'}
INLINE_CS = {"/G": Name.DeviceGray, "/RGB": Name.DeviceRGB, "/CMYK": Name.DeviceCMYK, "/I": Name.Indexed}


@dataclass
class Space:
    kind: str                       # gray rgb lab cmyk sep devn indexed pattern unknown
    n: int = 1
    label: str = ""                 # key used in reports
    obj: object = None
    profile: bytes | None = None    # embedded ICC data
    base: "Space | None" = None     # alternate, indexed base, or pattern underlying
    tint: object = None
    lab_range: tuple = (-100, 100, -100, 100)


@dataclass
class Stats:
    painted: Counter = field(default_factory=Counter)      # (object kind, colour label)
    images: list = field(default_factory=list)
    fonts: dict = field(default_factory=dict)
    spots: set = field(default_factory=set)
    profiles: set = field(default_factory=set)
    warnings: Counter = field(default_factory=Counter)
    ops: Counter = field(default_factory=Counter)          # structural fingerprint
    transparency: set = field(default_factory=set)
    overprint: bool = False
    mask_rgb: int = 0


def is_indirect(obj) -> bool:
    return getattr(obj, "is_indirect", False)


class Walker:
    def __init__(self, pdf: pikepdf.Pdf, engine: ColorEngine | None = None, *,
                 retarget_cmyk=False, image_mode="lossless", target="cmyk"):
        self.pdf = pdf
        self.engine = engine
        self.convert = engine is not None or target == "gray"
        self.retarget = retarget_cmyk
        self.image_mode = image_mode
        self.target = target          # "gray" is used for luminosity masks only
        self.stats = Stats()
        self.seen: set = set()
        self.deferred: list = []      # resource swaps applied after all content is rewritten
        self.placements = defaultdict(list)
        self.image_info: dict = {}
        self.form_matrix: dict = {}
        self.on_page = None           # optional progress callback(done, total)
        self.inline_count = 0
        self._cs_memo: dict = {}
        self._space_memo: dict = {}

    # ------------------------------------------------------------------ driver
    def run(self):
        roots = []
        for page in self.pdf.pages:
            obj = page.obj
            res = page.resources
            key = ("page", len(roots))
            roots.append(key)
            self.resources(res)
            self.page_content(page, res, key)
            self.group(obj)
            if self.on_page:
                self.on_page(len(roots), len(self.pdf.pages))
            for annot in obj.get("/Annots", []):
                self.annotation(annot, res)
        form = self.pdf.Root.get("/AcroForm")
        if form is not None and "/DR" in form:
            self.resources(form.DR)
        for container, key, value in self.deferred:
            container[key] = value
        self.measure_images(roots)
        return self.stats

    def once(self, obj, tag="") -> bool:
        """True the first time an indirect object is met; direct objects belong to their parent."""
        if not is_indirect(obj):
            return True
        key = (obj.objgen, tag)
        if key in self.seen:
            return False
        self.seen.add(key)
        return True

    def warn(self, text):
        self.stats.warnings[text] += 1

    # ------------------------------------------------------------ colour spaces
    def resolve(self, cs, res) -> Space:
        if is_indirect(cs):
            key = cs.objgen
            if key not in self._space_memo:
                self._space_memo[key] = self._resolve(cs, res)
            return self._space_memo[key]
        return self._resolve(cs, res)

    def _resolve(self, cs, res) -> Space:
        spaces = res.get("/ColorSpace", {}) if res is not None else {}
        if isinstance(cs, Name):
            cs = INLINE_CS.get(str(cs), cs)
            name = str(cs)
            simple = {"/DeviceGray": ("gray", 1, "Grayscale"), "/DeviceRGB": ("rgb", 3, "RGB"),
                      "/DeviceCMYK": ("cmyk", 4, "CMYK")}.get(name)
            if simple:
                if name == "/DeviceRGB" and "/DefaultRGB" in spaces:
                    alt = self.resolve(spaces["/DefaultRGB"], None)
                    if alt.kind == "rgb":
                        return alt
                return Space(*simple, obj=cs)
            if name == "/Pattern":
                return Space("pattern", 0, "Pattern", obj=cs)
            if name in spaces and spaces[name] != cs:
                return self.resolve(spaces[name], res)
            return Space("unknown", 0, "Unknown", obj=cs)
        if not isinstance(cs, Array) or not len(cs):
            return Space("unknown", 0, "Unknown", obj=cs)
        if len(cs) == 1:
            return self.resolve(cs[0], res)

        head = str(cs[0])
        if head == "/ICCBased":
            return self._icc_space(cs)
        if head == "/CalRGB":
            return Space("rgb", 3, "RGB", obj=cs)
        if head == "/CalGray":
            return Space("gray", 1, "Grayscale", obj=cs)
        if head == "/Lab":
            rng = tuple(floats(cs[1].get("/Range", [-100, 100, -100, 100])))
            return Space("lab", 3, "Lab", obj=cs, lab_range=rng)
        if head in ("/Indexed", "/I"):
            base = self.resolve(cs[1], res)
            return Space("indexed", 1, base.label, obj=cs, base=base)
        if head == "/Pattern":
            return Space("pattern", 0, "Pattern", obj=cs, base=self.resolve(cs[1], res))
        if head in ("/Separation", "/DeviceN"):
            names = [str(cs[1])] if head == "/Separation" else [str(x) for x in cs[1]]
            names = [re.sub(r"#([0-9A-Fa-f]{2})", lambda m: chr(int(m[1], 16)), n[1:]) for n in names]
            spots = [n for n in names if n not in PROCESS_INKS]
            self.stats.spots.update(spots)
            label = "Spot colour" if spots else "CMYK"
            return Space("sep" if head == "/Separation" else "devn", len(names), label,
                         obj=cs, base=self.resolve(cs[2], res), tint=cs[3])
        return Space("unknown", 0, "Unknown", obj=cs)

    def _icc_space(self, cs) -> Space:
        n = int(cs[1].get("/N", 0))
        data = cs[1].read_bytes()
        mode, kind, label = {1: ("GRAY", "gray", "Grayscale"), 3: ("RGB", "rgb", "RGB"),
                             4: ("CMYK", "cmyk", "CMYK")}.get(n, (None, "unknown", "Unknown"))
        if mode is None:
            return Space("unknown", n, "Unknown", obj=cs)
        try:
            prof = open_profile(data, mode)
            desc = (prof.profile.profile_description or "").strip()
            self.stats.profiles.add(f"{desc or 'Unnamed profile'} ({label})")
        except ProfileError:
            self.warn("An embedded ICC profile is damaged; the assumed source profile was used instead.")
            data = None
        return Space(kind, n, label, obj=cs, profile=data)

    def needs(self, sp: Space | None) -> bool:
        """Does a direct use of this space have to be rewritten?"""
        if sp is None or not self.convert:
            return False
        if self.target == "gray":
            return sp.kind in ("rgb", "lab", "cmyk", "sep", "devn")
        if sp.kind == "cmyk":
            return self.retarget and sp.profile is not None
        return sp.kind in ("rgb", "lab")

    @property
    def out_name(self):
        return Name.DeviceGray if self.target == "gray" else Name.DeviceCMYK

    @property
    def out_n(self):
        return 1 if self.target == "gray" else 4

    def to_out(self, sp: Space, v: np.ndarray, vector=False) -> np.ndarray:
        """Native component values [N, n] -> output components 0..1."""
        v = np.asarray(v, dtype=float)
        if sp.kind in ("sep", "devn", "indexed"):
            if sp.kind == "indexed":
                v = self.palette(sp)[np.clip(v[:, 0].astype(int), 0, None)]
            else:
                v = make_evaluator(sp.tint)(v)
            return self.to_out(sp.base, v)
        if sp.kind == "gray":
            if self.target == "gray":
                return v[:, :1]
            return np.hstack([np.zeros((len(v), 3)), 1 - v[:, :1]])
        if self.target == "gray":
            # Luminosity as defined for soft masks in the PDF specification.
            if sp.kind == "rgb":
                return np.clip(v, 0, 1) @ np.array([[0.3], [0.59], [0.11]])
            if sp.kind == "cmyk":
                return 1 - np.minimum(1, v @ np.array([[0.3], [0.59], [0.11], [1.0]]))
            return np.clip(v[:, :1] / 100, 0, 1) ** 2.2
        if sp.kind == "rgb":
            fn = self.engine.vector if vector else self.engine.values
            return fn(v, "RGB", sp.profile)
        if sp.kind == "lab":
            enc = np.column_stack([v[:, 0] / 100, (v[:, 1] + 128) / 255, (v[:, 2] + 128) / 255])
            return self.engine.values(enc, "LAB")
        if sp.kind == "cmyk":
            return self.engine.values(v, "CMYK", sp.profile) if self.needs(sp) else v
        raise UnsupportedFunction(f"colour space {sp.kind}")

    def palette(self, sp: Space) -> np.ndarray:
        """Indexed lookup table in the base space's native value range."""
        lookup = sp.obj[3]
        raw = lookup.read_bytes() if isinstance(lookup, Stream) else bytes(lookup)
        count = int(sp.obj[2]) + 1
        a = np.frombuffer(raw.ljust(count * sp.base.n, b"\0")[: count * sp.base.n], np.uint8)
        return self.scale(sp.base, a.reshape(count, sp.base.n) / 255.0)

    @staticmethod
    def scale(sp: Space, unit: np.ndarray, decode=None) -> np.ndarray:
        """Map 0..1 samples to native values using /Decode or the space's default range."""
        if decode is None:
            if sp.kind != "lab":
                return unit
            decode = [0, 100, *sp.lab_range]
        d = np.array(decode, float).reshape(-1, 2)
        return d[:, 0] + unit * (d[:, 1] - d[:, 0])

    def converted_space(self, cs, res):
        """Colour-space object to use in place of `cs` wherever it is defined."""
        key = (cs.objgen, self.target) if is_indirect(cs) else None
        if key and key in self._cs_memo:
            return self._cs_memo[key]
        out = self._converted_space(cs, res)
        if key:
            if out is not cs and isinstance(out, Array):
                out = self.pdf.make_indirect(out)
            self._cs_memo[key] = out
        return out

    def _converted_space(self, cs, res):
        sp = self.resolve(cs, res)
        if not self.convert:
            return cs
        if self.needs(sp):
            return self.out_name
        if sp.kind == "pattern" and sp.base is not None:
            under = sp.obj[1]
            new = self.converted_space(under, res)
            return cs if new is under else Array([Name.Pattern, new])
        if sp.kind == "indexed":
            if self.needs(sp.base):
                table = self.to_out(sp.base, self.palette(sp))
                data = np.round(table * 255).astype(np.uint8).tobytes()
                return Array([Name.Indexed, self.out_name, sp.obj[2], pikepdf.String(data)])
            base = sp.obj[1]
            new = self.converted_space(base, res)
            return cs if new is base else Array([Name.Indexed, new, sp.obj[2], sp.obj[3]])
        if sp.kind in ("sep", "devn") and sp.base.kind in ("rgb", "lab", "cmyk") and self.needs(sp.base):
            # Keep the ink itself; only its on-screen/composite fallback changes.
            steps = {1: 256, 2: 33, 3: 17, 4: 9}.get(sp.n)
            if steps is None:
                self.warn("A multi-ink colour space with an RGB fallback was left as is; its inks are preserved.")
                return cs
            axis = np.linspace(0, 1, steps)
            grid = np.stack(np.meshgrid(*[axis] * sp.n, indexing="ij"), -1).reshape(-1, sp.n)[:, ::-1]
            try:
                values = self.to_out(sp.base, make_evaluator(sp.tint)(grid))
            except UnsupportedFunction:
                self.warn("A spot colour uses an unsupported tint function; the ink is preserved, its fallback is not converted.")
                return cs
            fn = sampled_function(self.pdf, [[0, 1]] * sp.n, [steps] * sp.n, values)
            return Array([sp.obj[0], sp.obj[1], self.out_name, self.pdf.make_indirect(fn), *list(sp.obj)[4:]])
        return cs

    def swap_space(self, holder, res):
        cs = holder.ColorSpace        # keep one wrapper: identity tells us whether it changed
        new = self.converted_space(cs, res)
        if new is not cs:
            holder.ColorSpace = new

    # ---------------------------------------------------------------- resources
    def resources(self, res):
        if res is None or not self.once(res, "res"):
            return
        for key, cs in self.subdict(res, "/ColorSpace"):
            self.resolve(cs, res)      # records spot names and embedded profiles
            if self.convert and key not in ("/DefaultRGB", "/DefaultGray", "/DefaultCMYK"):
                new = self.converted_space(cs, res)
                if new is not cs:
                    self.deferred.append((res["/ColorSpace"], key, new))
            elif self.convert and key == "/DefaultRGB":
                self.deferred.append((res["/ColorSpace"], key, Name.DeviceRGB))
        for _, gs in self.subdict(res, "/ExtGState"):
            self.graphics_state(gs)
        for _, font in self.subdict(res, "/Font"):
            self.font(font, res)
        for _, xobj in self.subdict(res, "/XObject"):
            self.xobject(xobj, res)
        for _, sh in self.subdict(res, "/Shading"):
            self.shading(sh, res)
        for _, pat in self.subdict(res, "/Pattern"):
            self.pattern(pat, res)

    def subdict(self, res, name):
        sub = res.get(name)
        if not isinstance(sub, Dictionary) or not self.once(sub, name):
            return []
        return [(k, sub[k]) for k in list(sub.keys())]

    def graphics_state(self, gs):
        if not self.once(gs, "gs"):
            return
        t = self.stats.transparency
        if float(gs.get("/ca", 1)) < 1 or float(gs.get("/CA", 1)) < 1:
            t.add("opacity")
        bm = gs.get("/BM", Name.Normal)
        modes = [str(m) for m in bm] if isinstance(bm, Array) else [str(bm)]
        if modes and modes[0] not in ("/Normal", "/Compatible"):
            t.add("blend modes")
        if isinstance(gs.get("/SMask"), Dictionary):
            t.add("soft masks")
        if gs.get("/OP", False) or gs.get("/op", False):
            self.stats.overprint = True

    def font(self, font, res):
        if not self.once(font, "font"):
            return
        kind = str(font.get("/Subtype", ""))
        name = str(font.get("/BaseFont", font.get("/Name", "Type 3 font"))).lstrip("/")
        if kind == "/Type3":
            self.stats.fonts[name] = {"type": "Type3", "embedded": True, "digest": ""}
            inner = font.get("/Resources", res)
            self.resources(inner)
            for _, proc in self.subdict(font, "/CharProcs"):
                if self.once(proc, "content"):
                    self.stream_content(proc, inner, ("proc", proc.objgen))
            return
        desc = font
        if kind == "/Type0":
            desc = font.DescendantFonts[0]
        fd = desc.get("/FontDescriptor")
        program = None
        if fd is not None:
            program = next((fd[k] for k in ("/FontFile", "/FontFile2", "/FontFile3") if k in fd), None)
        self.stats.fonts[name] = {
            "type": kind.lstrip("/"), "embedded": program is not None,
            "digest": hashlib.sha1(program.read_bytes()).hexdigest() if program is not None else "",
        }

    def xobject(self, xobj, res):
        if not isinstance(xobj, Stream) or not self.once(xobj, "xobj"):
            return
        sub = xobj.get("/Subtype")
        if sub == Name.Image:
            self.image(xobj, res)
        elif sub == Name.Form:
            self.form(xobj, res)

    def form(self, form, res):
        inner = form.get("/Resources", res)
        self.resources(inner)
        if "/Matrix" in form:
            self.form_matrix[form.objgen] = tuple(floats(form.Matrix))
        self.stream_content(form, inner, ("obj", form.objgen))
        self.group(form)

    def group(self, holder):
        g = holder.get("/Group")
        if g is None or g.get("/S") != Name.Transparency or not self.once(g, "group"):
            return
        if "/CS" in g:
            sp = self.resolve(g.CS, holder.get("/Resources"))
            if sp.kind == "rgb":
                self.stats.transparency.add("RGB blending")
                if self.convert:
                    g.CS = self.out_name

    def pattern(self, pat, res):
        if not self.once(pat, "pattern"):
            return
        if int(pat.get("/PatternType", 1)) == 2:
            self.shading(pat.Shading, res)
            if "/ExtGState" in pat:
                self.graphics_state(pat.ExtGState)
            return
        inner = pat.get("/Resources", res)
        self.resources(inner)
        if int(pat.get("/PaintType", 1)) == 1:
            self.stream_content(pat, inner, ("obj", pat.objgen))

    def annotation(self, annot, res):
        if not isinstance(annot, Dictionary) or not self.once(annot, "annot"):
            return
        ap = annot.get("/AP")
        if isinstance(ap, Dictionary):
            for state in ("/N", "/R", "/D"):
                entry = ap.get(state)
                if isinstance(entry, Stream):
                    streams = [entry]
                elif isinstance(entry, Dictionary):
                    streams = [entry[k] for k in entry.keys()]
                else:
                    continue
                for s in streams:
                    if isinstance(s, Stream) and self.once(s, "xobj"):
                        self.form(s, res)
        if not self.convert:
            return
        rgb = Space("rgb", 3, "RGB")
        targets = [(annot, "/C"), (annot, "/IC")]
        if isinstance(annot.get("/MK"), Dictionary):
            targets += [(annot.MK, "/BC"), (annot.MK, "/BG")]
        for holder, key in targets:
            value = holder.get(key)
            if isinstance(value, Array) and len(value) == 3:
                holder[key] = Array(self.numbers(self.to_out(rgb, [floats(value)], vector=True)[0]))

    # ------------------------------------------------------------------ content
    def page_content(self, page, res, key):
        if "/Contents" not in page.obj:
            return
        out, changed = self.rewrite(page, res, key)
        if changed:
            page.obj.Contents = self.pdf.make_stream(pikepdf.unparse_content_stream(out))

    def stream_content(self, stream, res, key):
        out, changed = self.rewrite(stream, res, key)
        if changed:
            stream.write(pikepdf.unparse_content_stream(out))

    @staticmethod
    def numbers(values):
        return [round(float(v), 4) for v in values]

    def color_op(self, values, stroke):
        op = {("cmyk", True): "K", ("cmyk", False): "k", ("gray", True): "G", ("gray", False): "g"}
        return pikepdf.ContentStreamInstruction(self.numbers(values), Operator(op[self.target, stroke]))

    def rewrite(self, source, res, key):
        """Return (instructions, changed), converting colour operators on the way through."""
        out, changed = [], False
        black = Space("gray", 1, "Grayscale")
        fill = stroke = black
        ctm = (1, 0, 0, 1, 0, 0)
        stack = []
        tally = self.stats.painted
        res = res if res is not None else Dictionary()

        for ins in pikepdf.parse_content_stream(source):
            op, args = str(ins.operator), ins.operands
            self.stats.ops[op if op in SHOW_TEXT or op in ("m", "l", "c", "v", "y", "re", "Do", "sh") else ""] += 1
            new = None
            if op == "d1":
                return [], False      # uncoloured glyph: colour operators are ignored by definition
            if op == "q":
                stack.append((fill, stroke, ctm))
            elif op == "Q":
                if stack:
                    fill, stroke, ctm = stack.pop()
            elif op == "cm" and len(args) == 6:
                ctm = multiply(floats(args), ctm)
            elif op in SHOW_TEXT:
                tally["Text", fill.label] += 1
            elif op in PAINT_FILL:
                tally["Vector graphics", fill.label] += 1
            elif op in PAINT_STROKE:
                tally["Vector graphics", stroke.label] += 1
            elif op in PAINT_BOTH:
                tally["Vector graphics", fill.label] += 1
                tally["Vector graphics", stroke.label] += 1
            elif op == "Do":
                target = res.get("/XObject", {}).get(str(args[0]))
                if isinstance(target, Stream):
                    self.placements[key].append((target.objgen, ctm))
            elif op in ("g", "G", "rg", "RG", "k", "K"):
                device = {"g": Name.DeviceGray, "rg": Name.DeviceRGB, "k": Name.DeviceCMYK}[op.lower()]
                sp = self.resolve(device, res)
                if op.isupper():
                    stroke = sp
                else:
                    fill = sp
                if self.needs(sp):
                    new = [self.color_op(self.to_out(sp, [floats(args)], vector=True)[0], op.isupper())]
            elif op in ("cs", "CS"):
                sp = self.resolve(args[0], res)
                if op == "CS":
                    stroke = sp
                else:
                    fill = sp
                if self.needs(sp):
                    initial = np.ones((1, sp.n)) if sp.kind in ("sep", "devn") else np.zeros((1, sp.n))
                    if sp.kind == "cmyk":
                        initial[0, 3] = 1
                    new = [self.color_op(self.to_out(sp, initial, vector=True)[0], op == "CS")]
            elif op in ("sc", "scn", "SC", "SCN"):
                up = op.isupper()
                sp = stroke if up else fill
                named = len(args) and isinstance(args[-1], Name)
                if named and sp.kind == "pattern" and self.needs(sp.base) and len(args) > 1:
                    vals = self.to_out(sp.base, [floats(args[:-1])], vector=True)[0]
                    new = [pikepdf.ContentStreamInstruction([*self.numbers(vals), args[-1]], ins.operator)]
                elif not named and self.needs(sp) and len(args) == sp.n:
                    new = [self.color_op(self.to_out(sp, [floats(args)], vector=True)[0], up)]
            elif op == "INLINE IMAGE":
                new = self.inline_image(args[0], res, key, ctm)

            if new is None:
                out.append(ins)
            else:
                changed = True
                out.extend(new)
        return out, changed

    def inline_image(self, pim, res, key, ctm):
        """Inline images needing conversion become ordinary image XObjects, drawn identically."""
        img = self.pdf.make_stream(pim.read_raw_bytes())
        for k, v in pim.obj.items():
            img[k] = v
        img.Type, img.Subtype = Name.XObject, Name.Image
        self.placements[key].append((img.objgen, ctm))
        before = str(img.get("/ColorSpace", ""))
        raw = img.read_raw_bytes()
        self.image(img, res)
        if not self.convert or (str(img.get("/ColorSpace", "")) == before and img.read_raw_bytes() == raw):
            return None
        self.inline_count += 1
        name = Name(f"/FcInline{self.inline_count}")
        if "/XObject" not in res:
            res.XObject = Dictionary()
        res.XObject[name] = img
        return [pikepdf.ContentStreamInstruction([name], Operator("Do"))]

    # ------------------------------------------------------------------- images
    def image(self, img, res):
        w, h = int(img.Width), int(img.Height)
        if img.get("/ImageMask", False):
            self.image_info[img.objgen] = {"width": w, "height": h, "space": "1-bit mask", "bits": 1}
            return
        if "/SMask" in img:
            self.stats.transparency.add("image masks")
        filters = img.get("/Filter", [])
        filters = [str(f) for f in filters] if isinstance(filters, Array) else [str(filters)]
        jpx = "/JPXDecode" in filters
        decoded = None
        if "/ColorSpace" in img:
            sp = self.resolve(img.ColorSpace, res)
        elif jpx:
            decoded = self.open_jpx(img)
            sp = {"RGB": Space("rgb", 3, "RGB"), "RGBA": Space("rgb", 3, "RGB"),
                  "CMYK": Space("cmyk", 4, "CMYK")}.get(decoded.mode if decoded else "", Space("gray", 1, "Grayscale"))
        else:
            sp = Space("unknown", 0, "Unknown")
        bits = int(img.get("/BitsPerComponent", 8))
        info = {"width": w, "height": h, "space": sp.label, "bits": bits,
                "filter": filters[-1].lstrip("/") if filters and filters[-1] else "None"}
        self.image_info[img.objgen] = info
        self.stats.painted["Images", sp.label] += 1

        if not self.convert:
            return
        if not self.needs(sp):
            if "/ColorSpace" in img:
                self.swap_space(img, res)
            return
        if w * h > MAX_PIXELS:
            self.warn(f"An image of {w} × {h} pixels exceeds the size limit and was left in RGB.")
            return
        try:
            self.convert_image(img, sp, w, h, bits, filters, decoded)
        except (pikepdf.PdfError, ValueError, OSError, NotImplementedError, zlib.error) as exc:
            self.warn(f"An image ({w} × {h}) could not be decoded and was left in RGB: {type(exc).__name__}.")

    def open_jpx(self, img):
        try:
            im = Image.open(io.BytesIO(img.read_raw_bytes()))
            im.load()
            return im
        except Exception:
            return None

    def samples(self, img, n, w, h, bits, filters, decoded):
        """Decoded samples as an array [h, w, n], plus the maximum code value."""
        if "/JPXDecode" in filters:
            im = decoded or self.open_jpx(img)
            if im is None:
                raise ValueError("JPEG 2000")
            a = np.asarray(im)
            a = a[:, :, None] if a.ndim == 2 else a
            if a.shape[:2] != (h, w) or a.shape[2] < n or a.dtype != np.uint8:
                raise ValueError("JPEG 2000 layout")
            return a[:, :, :n], 255
        data = img.read_bytes(StreamDecodeLevel.all)
        row = (w * n * bits + 7) // 8
        if len(data) < row * h:
            raise ValueError("truncated image data")
        if bits == 8:
            return np.frombuffer(data, np.uint8, row * h).reshape(h, w, n), 255
        if bits == 16:
            return np.frombuffer(data, ">u2", w * n * h).reshape(h, w, n), 65535
        rows = np.unpackbits(np.frombuffer(data, np.uint8, row * h).reshape(h, row), axis=1)
        rows = rows[:, : w * n * bits].reshape(h, w, n, bits)
        weights = (1 << np.arange(bits - 1, -1, -1)).astype(np.uint8)
        return (rows * weights).sum(-1, dtype=np.uint8), (1 << bits) - 1

    def convert_image(self, img, sp, w, h, bits, filters, decoded):
        a, top = self.samples(img, sp.n, w, h, bits, filters, decoded)
        if bits == 16:
            self.warn("16-bit images were converted at 8 bits per channel.")
        decode = floats(img.Decode) if "/Decode" in img else None
        if decode == [0, 1] * sp.n:
            decode = None

        key_mask = None
        if isinstance(img.get("/Mask"), Array):
            lim = np.array([int(x) for x in img.Mask]).reshape(-1, 2)
            key_mask = np.all((a >= lim[:, 0]) & (a <= lim[:, 1]), axis=2)

        smask = img.get("/SMask")
        matte = floats(smask.Matte) if smask is not None and "/Matte" in smask else None
        alpha = None
        if matte is not None:
            sa, st = self.samples(smask, 1, w, h, int(smask.get("/BitsPerComponent", 8)),
                                  [str(smask.get("/Filter", ""))], None)
            alpha = sa / st

        out = np.empty((h, w, self.out_n), np.uint8)
        fast = top == 255 and decode is None and matte is None and sp.kind in ("rgb", "cmyk") and self.target == "cmyk"
        for y in range(0, h, TILE_ROWS):
            part = a[y : y + TILE_ROWS]
            if fast:
                out[y : y + TILE_ROWS] = self.engine.pixels(part, sp.kind.upper(), sp.profile)
                continue
            v = self.scale(sp, part / top, decode)
            if matte is not None:
                al = np.maximum(alpha[y : y + TILE_ROWS], 1 / 255)
                v = np.clip(np.array(matte) + (v - np.array(matte)) / al, 0, 1)
            flat = self.to_out(sp, v.reshape(-1, sp.n))
            out[y : y + TILE_ROWS] = np.round(flat * 255).reshape(-1, w, self.out_n)

        if matte is not None:
            del smask["/Matte"]
        if key_mask is not None:
            bits_out = np.packbits(key_mask, axis=1).tobytes()
            img.Mask = self.pdf.make_stream(
                bits_out, Type=Name.XObject, Subtype=Name.Image, Width=w, Height=h,
                ImageMask=True, BitsPerComponent=1)
        for k in ("/Decode", "/DecodeParms", "/SMaskInData"):
            if k in img:
                del img[k]
        img.ColorSpace = self.out_name
        img.BitsPerComponent = 8
        if self.image_mode == "jpeg" and "/DCTDecode" in filters and self.out_n == 4:
            buf = io.BytesIO()
            to_image(out, "CMYK").save(buf, "JPEG", quality=97, subsampling=0)
            img.write(buf.getvalue(), filter=Name.DCTDecode)
            img.Decode = Array([1, 0] * 4)     # Pillow stores CMYK JPEGs inverted, as Photoshop does
            return
        img.write(self.deflate(out), filter=Name.FlateDecode,
                  decode_parms=Dictionary(Predictor=15, Colors=self.out_n, BitsPerComponent=8, Columns=w))

    @staticmethod
    def deflate(a: np.ndarray) -> bytes:
        """Lossless PNG-style compression using the 'Up' row predictor.

        Blocks of rows are compressed on several threads (zlib releases the GIL) and joined into
        one ordinary zlib stream, the way pigz does it.
        """
        h = a.shape[0]
        rows = a.reshape(h, -1)
        step = max(1, min(TILE_ROWS, (4 << 20) // rows.shape[1]))

        def block(y):
            chunk = rows[y : y + step]
            above = rows[y - 1 : y - 1 + len(chunk)] if y else np.vstack([np.zeros_like(rows[:1]), chunk[:-1]])
            tagged = np.empty((len(chunk), rows.shape[1] + 1), np.uint8)
            tagged[:, 0] = 2
            tagged[:, 1:] = chunk - above
            raw = tagged.tobytes()
            c = zlib.compressobj(5, zlib.DEFLATED, -15)
            last = y + step >= h
            return raw, c.compress(raw) + c.flush(zlib.Z_FINISH if last else zlib.Z_FULL_FLUSH)

        parts, check = [b"\x78\x9c"], 1
        with ThreadPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
            for raw, packed in pool.map(block, range(0, h, step)):
                check = zlib.adler32(raw, check)
                parts.append(packed)
        parts.append(check.to_bytes(4, "big"))
        return b"".join(parts)

    # ---------------------------------------------------------------- gradients
    def shading(self, sh, res):
        if not self.once(sh, "shading"):
            return
        sp = self.resolve(sh.ColorSpace, res)
        self.stats.painted["Gradients", sp.label] += 1
        if not self.convert:
            return
        if not self.needs(sp):
            self.swap_space(sh, res)
            return
        try:
            kind = int(sh.ShadingType)
            if "/Function" in sh:
                sh.Function = self.gradient_function(sh, sp, kind)
            elif kind >= 4:
                self.mesh(sh, sp, kind)
        except (UnsupportedFunction, ValueError, IndexError) as exc:
            self.warn(f"A gradient could not be converted and was left in RGB ({exc}).")
            return
        if "/Background" in sh:
            sh.Background = Array(self.numbers(self.to_out(sp, [floats(sh.Background)])[0]))
        sh.ColorSpace = self.out_name

    def gradient_function(self, sh, sp, kind):
        evaluate = make_evaluator(sh.Function)
        if kind == 1:
            domain = np.array(floats(sh.get("/Domain", [0, 1, 0, 1]))).reshape(2, 2)
            n = 129
            xs, ys = (np.linspace(*domain[i], n) for i in (0, 1))
            points = np.array([(x, y) for y in ys for x in xs])
            size = [n, n]
        else:
            domain = floats(sh.get("/Domain", [0, 1])) if kind in (2, 3) else floats(sh.Decode)[4:6]
            points = np.linspace(*domain, GRADIENT_SAMPLES)[:, None]
            size = [GRADIENT_SAMPLES]
        values = evaluate(points)
        # A purely neutral ramp may stay on the black plate; a mixed one must not jump.
        neutral = sp.kind == "rgb" and self.engine and self.engine.black == "neutral" and np.ptp(values, axis=1).max() < 0.002
        return self.pdf.make_indirect(
            sampled_function(self.pdf, domain, size, self.to_out(sp, values, vector=bool(neutral))))

    def mesh(self, sh, sp, kind):
        bc, bcomp = int(sh.BitsPerCoordinate), int(sh.BitsPerComponent)
        bf = int(sh.get("/BitsPerFlag", 0)) if kind != 5 else 0
        decode = floats(sh.Decode)
        ranges = np.array(decode[4:]).reshape(-1, 2)
        data = sh.read_bytes()
        pos, out, colors, layout = 0, [], [], []
        top = 2.0**bcomp - 1
        total = len(data) * 8
        value = int.from_bytes(data, "big") if len(data) < 65536 else None

        def take(n):
            nonlocal pos
            first, last = pos // 8, (pos + n + 7) // 8
            if value is not None:
                r = value >> (total - pos - n) & ((1 << n) - 1)
            else:
                r = int.from_bytes(data[first:last], "big") >> (last * 8 - pos - n) & ((1 << n) - 1)
            pos += n
            return r

        while pos + bf + 2 * bc <= total:
            flag = take(bf) if bf else 0
            pts, cols = 1, 1
            if kind in (6, 7):
                full = 12 if kind == 6 else 16
                pts, cols = (full, 4) if flag & 3 == 0 else (full - 4, 2)
            if pos + pts * 2 * bc + cols * sp.n * bcomp > total:
                break
            coords = [take(bc) for _ in range(pts * 2)]
            layout.append((flag, coords, cols))
            for _ in range(cols):
                colors.append([take(bcomp) / top for _ in range(sp.n)])
            pos = (pos + 7) // 8 * 8
        if not colors:
            raise ValueError("empty mesh")
        native = ranges[:, 0] + np.array(colors) * (ranges[:, 1] - ranges[:, 0])
        conv = np.round(self.to_out(sp, native) * 65535).astype(int)
        i = 0
        for flag, coords, cols in layout:
            acc, bits = flag, bf
            for c in coords:
                acc, bits = acc << bc | c, bits + bc
            for row in conv[i : i + cols]:
                for c in row:
                    acc, bits = acc << 16 | int(c), bits + 16
            i += cols
            pad = -bits % 8
            out.append((acc << pad).to_bytes((bits + pad) // 8, "big"))
        sh.write(b"".join(out))
        sh.BitsPerComponent = 16
        sh.Decode = Array([*decode[:4], *[0, 1] * self.out_n])

    # ------------------------------------------------------------- measurements
    def measure_images(self, roots):
        """Effective resolution of each placed image, following nested forms."""
        best: dict = {}
        budget = 200_000

        def visit(key, matrix, page, depth):
            nonlocal budget
            for objgen, ctm in self.placements.get(key, ()):
                budget -= 1
                if budget < 0 or depth > 12:
                    return
                m = multiply(ctm, matrix)
                if objgen in self.image_info:
                    width, height = math.hypot(m[0], m[1]), math.hypot(m[2], m[3])
                    if width > 0 and height > 0:
                        info = self.image_info[objgen]
                        ppi = min(info["width"] / width, info["height"] / height) * 72
                        if objgen not in best or ppi < best[objgen][0]:
                            best[objgen] = (ppi, page)
                else:
                    own = self.form_matrix.get(objgen)
                    visit(("obj", objgen), multiply(own, m) if own else m, page, depth + 1)

        for number, root in enumerate(roots, 1):
            visit(root, (1, 0, 0, 1, 0, 0), number, 0)
        for objgen, info in self.image_info.items():
            ppi, page = best.get(objgen, (None, None))
            self.stats.images.append({**info, "ppi": round(ppi) if ppi else None, "page": page})


def multiply(m, n):
    a, b, c, d, e, f = m
    g, h, i, j, k, o = n
    return (a * g + b * i, a * h + b * j, c * g + d * i, c * h + d * j, e * g + f * i + k, e * h + f * j + o)


DA_RGB = re.compile(r"([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+rg\b")


def convert_field_appearance(text: str, engine: ColorEngine) -> str:
    """Default-appearance strings of form fields carry their own colour operator."""
    def swap(m):
        v = engine.vector(np.array([[float(x) for x in m.groups()]]))[0]
        return " ".join(f"{x:.4g}" for x in v) + " k"
    return DA_RGB.sub(swap, text)
