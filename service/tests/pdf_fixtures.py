"""Builds deliberately awkward PDFs for the converter tests."""
import io
import zlib

import numpy as np
import pikepdf
from pikepdf import Array, Dictionary, Name, String
from PIL import Image, ImageCms
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
import reportlab, os


def photo(w=300, h=200):
    y, x = np.mgrid[0:h, 0:w]
    return np.dstack([x * 255 // w, y * 255 // h, (x + y) * 255 // (w + h)]).astype(np.uint8)


def simple(path, pages=3):
    """RGB text in an embedded font, vectors, a JPEG and mixed page sizes."""
    fonts = os.path.join(os.path.dirname(reportlab.__file__), "fonts")
    pdfmetrics.registerFont(TTFont("Vera", os.path.join(fonts, "Vera.ttf")))
    jpg = io.BytesIO()
    Image.fromarray(photo()).save(jpg, "JPEG", quality=92)
    jpg.seek(0)
    c = canvas.Canvas(str(path))
    for i in range(pages):
        c.setPageSize([(595.28, 841.89), (841.89, 595.28), (300, 420.5)][i % 3])
        c.setFillColorRGB(0, 0, 0)
        c.setFont("Vera", 18)
        c.drawString(40, 380, f"Black text on page {i + 1}")
        c.setFillColorRGB(0.8, 0.1, 0.2)
        c.drawString(40, 350, "Red text, selectable")
        c.setStrokeColorRGB(0, 0.4, 0.9)
        c.setFillColorRGB(0.1, 0.7, 0.3)
        c.roundRect(40, 250, 120, 70, 12, stroke=1, fill=1)
        c.setFillColorCMYK(0.2, 0.4, 0, 0.1)
        c.rect(180, 250, 60, 70, stroke=0, fill=1)
        c.drawImage(ImageReader(jpg), 40, 60, 225, 150)
        c.showPage()
    c.save()


def img(pdf, data, w, h, cs, bpc=8, **extra):
    return pdf.make_stream(zlib.compress(data), Type=Name.XObject, Subtype=Name.Image, Width=w, Height=h,
                           ColorSpace=cs, BitsPerComponent=bpc, Filter=Name.FlateDecode, **extra)


def complex_pdf(path):
    pdf = pikepdf.new()
    mk = pdf.make_indirect
    rgb = Name.DeviceRGB
    a = photo(60, 40)

    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    icc = mk(Array([Name.ICCBased, pdf.make_stream(srgb, N=3)]))
    spot = mk(Array([Name.Separation, Name("/Brand Orange"), rgb,
                     Dictionary(FunctionType=2, Domain=[0, 1], C0=[1, 1, 1], C1=[1, 0.45, 0.05], N=1)]))
    ps_spot = mk(Array([Name.Separation, Name.Teal, rgb, pdf.make_stream(
        b"{ dup 1 exch sub exch dup 0.4 mul 1 exch sub exch 0.5 mul 1 exch sub }",
        FunctionType=4, Domain=[0, 1], Range=[0, 1] * 3)]))
    lab = Array([Name.Lab, Dictionary(WhitePoint=[0.9642, 1, 0.8249], Range=[-128, 127, -128, 127])])

    stitched = Dictionary(FunctionType=3, Domain=[0, 1], Bounds=[0.5], Encode=[0, 1, 0, 1], Functions=[
        Dictionary(FunctionType=2, Domain=[0, 1], C0=[1, 0, 0], C1=[1, 1, 0], N=1),
        Dictionary(FunctionType=2, Domain=[0, 1], C0=[1, 1, 0], C1=[0, 0, 1], N=1)])
    axial = Dictionary(ShadingType=2, ColorSpace=rgb, Coords=[20, 0, 180, 0], Function=stitched, Extend=[True, True])
    radial = Dictionary(ShadingType=3, ColorSpace=icc, Coords=[250, 60, 0, 250, 60, 50], Function=stitched)

    def vertex(f, x, y, c):
        return bytes([f]) + int(x / 400 * 65535).to_bytes(2, "big") + int(y / 400 * 65535).to_bytes(2, "big") + bytes(c)
    tri = vertex(0, 320, 20, (255, 0, 0)) + vertex(0, 390, 20, (0, 255, 0)) + vertex(0, 355, 100, (0, 0, 255))
    mesh = mk(pdf.make_stream(tri, ShadingType=4, ColorSpace=rgb, BitsPerCoordinate=16, BitsPerComponent=8,
                              BitsPerFlag=8, Decode=[0, 400, 0, 400, 0, 1, 0, 1, 0, 1]))
    pts = [(20, 300), (20, 320), (20, 340), (20, 360), (40, 370), (60, 350), (80, 360), (80, 340), (80, 320),
           (80, 300), (60, 290), (40, 310)]
    coons = b"\0" + b"".join(int(v / 400 * 65535).to_bytes(2, "big") for p in pts for v in p) + bytes(
        [255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 0])
    patch = mk(pdf.make_stream(coons, ShadingType=6, ColorSpace=rgb, BitsPerCoordinate=16, BitsPerComponent=8,
                               BitsPerFlag=8, Decode=[0, 400, 0, 400, 0, 1, 0, 1, 0, 1]))

    alpha = img(pdf, np.tile(np.linspace(0, 255, 60).astype(np.uint8), (40, 1)).tobytes(), 60, 40, Name.DeviceGray)
    soft = img(pdf, a.tobytes(), 60, 40, rgb, SMask=alpha)
    pal = bytes(sum(([i * 16, 255 - i * 16, 128] for i in range(16)), []))
    idx = np.tile(np.arange(16), 2)[None].repeat(8, 0).astype(np.uint8)
    indexed = img(pdf, ((idx[:, ::2] << 4) | idx[:, 1::2]).tobytes(), 32, 8, Array([Name.Indexed, rgb, 15, String(pal)]), 4)
    keyed = a.copy(); keyed[10:30, 20:40] = 255
    keyed = img(pdf, keyed.tobytes(), 60, 40, rgb, Mask=[255, 255, 255, 255, 255, 255])
    deep = img(pdf, (a.astype(">u2") * 257).astype(">u2").tobytes(), 60, 40, icc, 16)
    cmyk_img = img(pdf, np.full((4, 4, 4), 60, np.uint8).tobytes(), 4, 4, Name.DeviceCMYK)
    spot_img = img(pdf, np.arange(64, dtype=np.uint8).tobytes(), 8, 8, spot)

    form = pdf.make_stream(b"0.2 0.6 0.9 rg 0 0 40 40 re f /Im Do", Type=Name.XObject, Subtype=Name.Form,
                           BBox=[0, 0, 100, 100], Matrix=[1, 0, 0, 1, 0, 0],
                           Group=Dictionary(S=Name.Transparency, CS=rgb),
                           Resources=Dictionary(XObject=Dictionary(Im=soft)))
    tiles = pdf.make_stream(b"1 0 0 rg 0 0 5 5 re f 0 0 1 rg 5 5 5 5 re f", PatternType=1, PaintType=1, TilingType=1,
                            BBox=[0, 0, 10, 10], XStep=10, YStep=10, Resources=Dictionary())
    stencil = pdf.make_stream(b"0 0 4 4 re f", PatternType=1, PaintType=2, TilingType=1,
                              BBox=[0, 0, 8, 8], XStep=8, YStep=8, Resources=Dictionary())
    maskform = pdf.make_stream(b"/S sh", Type=Name.XObject, Subtype=Name.Form, BBox=[0, 0, 400, 400],
                               Group=Dictionary(S=Name.Transparency, CS=rgb),
                               Resources=Dictionary(Shading=Dictionary(S=Dictionary(
                                   ShadingType=2, ColorSpace=rgb, Coords=[200, 0, 380, 0], Extend=[True, True],
                                   Function=Dictionary(FunctionType=2, Domain=[0, 1], C0=[1, 1, 1], C1=[0, 0, 0], N=1)))))
    res = Dictionary(
        Font=Dictionary(F1=Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica)),
        ColorSpace=Dictionary(CsIcc=icc, CsSpot=spot, CsPs=ps_spot, CsLab=lab, CsPat=Array([Name.Pattern, rgb])),
        ExtGState=Dictionary(Mul=Dictionary(BM=Name.Multiply, ca=0.7),
                             Msk=Dictionary(SMask=Dictionary(S=Name.Luminosity, G=maskform, BC=[0, 0, 0])),
                             Off=Dictionary(SMask=Name("/None"), BM=Name.Normal, ca=1)),
        XObject=Dictionary(Fm=form, Idx=indexed, Key=keyed, Deep=deep, Ck=cmyk_img, Sp=spot_img),
        Shading=Dictionary(Tri=mesh, Coons=patch, Rad=radial),
        Pattern=Dictionary(Ax=Dictionary(PatternType=2, Shading=axial), Ti=tiles, St=stencil))
    content = b"""
q /Pattern cs /Ax scn 20 20 160 80 re f Q
/Rad sh /Tri sh /Coons sh
q /CsIcc cs 0.9 0.3 0.1 sc 100 300 40 40 re f /CsSpot cs 1 scn 150 300 40 40 re f 0.4 scn 150 345 40 20 re f
/CsPs cs 0.8 scn 200 300 40 40 re f /CsLab cs 60 50 -40 sc 250 300 40 40 re f Q
q /Pattern cs /Ti scn 300 300 40 40 re f /CsPat cs 0.6 0 0.6 /St scn 345 300 40 40 re f Q
q 1 0 0 1 20 200 cm /Fm Do Q
q 60 0 0 40 130 200 cm /Idx Do Q q 60 0 0 40 200 200 cm /Key Do Q q 60 0 0 40 270 200 cm /Deep Do Q
q 20 0 0 20 340 200 cm /Ck Do Q q 20 0 0 20 365 200 cm /Sp Do Q
q /Mul gs 1 0.8 0 rg 60 130 100 40 re f 0 0.5 1 rg 110 145 100 40 re f Q
q /Msk gs 0.1 0.2 0.7 rg 230 130 150 40 re f Q
0 0 0 rg BT /F1 14 Tf 20 180 Td (Inline and black) Tj ET 0.5 g 20 370 30 10 re f
0.1 0.2 0.3 0.4 k 60 370 30 10 re f
q 30 0 0 10 100 370 cm BI /W 3 /H 1 /CS /RGB /BPC 8 /F /AHx ID ff000000ff000000ff> EI Q
"""
    page = pdf.add_blank_page(page_size=(400, 400))
    page.obj.Resources = res
    page.obj.Contents = pdf.make_stream(content)
    page.obj.Group = Dictionary(S=Name.Transparency, CS=rgb)
    page.obj.TrimBox = Array([5, 5, 395, 395])
    ap = pdf.make_stream(b"1 0 1 rg 0 0 10 10 re f", Type=Name.XObject, Subtype=Name.Form, BBox=[0, 0, 10, 10],
                         Resources=Dictionary())
    page.obj.Annots = Array([mk(Dictionary(Type=Name.Annot, Subtype=Name.Square, Rect=[380, 380, 390, 390],
                                           C=[1, 0, 1], F=4, AP=Dictionary(N=ap)))])
    # A second page sharing the first page's resources catches double conversion.
    second = pdf.add_blank_page(page_size=(200, 300))
    second.obj.Resources = page.obj.Resources = mk(res)
    second.obj.Contents = pdf.make_stream(b"/CsIcc cs 1 0 0 sc 20 20 50 50 re f 0 1 0 RG 5 w 20 100 100 100 re S q 60 0 0 60 100 20 cm /Key Do Q")
    second.obj.Rotate = 90
    pdf.save(path)
