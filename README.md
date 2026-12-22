# File Converter

Four tools for photo and print work.

| Tool | What it does | Runs in |
|---|---|---|
| ARW to JPG | Develops Sony RAW photos (.ARW, .SRF, .SR2) | Your browser |
| Background Remover | Cuts out the subject as a transparent PNG | Python service |
| PDF to PNG | Exports one, some or all pages as `1.png`, `2.png`, … | Your browser |
| RGB to CMYK | Converts a PDF's colours for professional printing | Python service |

The browser tools never upload anything and also work on the static site (GitHub Pages, Vercel).
Static hosts cannot run Python, so the other two tools need the app running on a computer or server.

## Run it on your computer

1. Install [Node.js](https://nodejs.org) and [uv](https://docs.astral.sh/uv/).
2. Optional: install [Ghostscript](https://ghostscript.com/releases/gsdnld.html) for the RGB to CMYK previews and ink measurement. Conversion works without it.
3. Double-click `start.bat` (Windows) or `start.command` (Mac), or run `node server.js`, then open http://localhost:8080.

The first start installs the Python packages, which can take a few minutes. The first background removal downloads its model (about 180 or 220 MB). After that, both work offline.

The app listens on this computer only. Opening `index.html` directly from disk does not work.

## RGB to CMYK

Colour values inside the PDF are rewritten through ICC profiles. Pages are never turned into images: text, fonts, vectors, page boxes, spot inks and image resolution stay as they were, and each result is checked for this.

**Profiles.** If your printer names a profile, use that one. The app finds common CMYK profiles already installed on the computer or shipped with Ghostscript. FOGRA51, FOGRA52 and GRACoL 2013 usually have to be added: download them (FOGRA from https://www.eci.org) and use "Add a printer's ICC profile", or put the `.icc` file in `service/profiles/` to keep it.

**Know before you print**
- CMYK cannot show every screen colour. Vivid blues, greens and oranges become duller in any converter.
- Transparency and blend modes are calculated in CMYK afterwards, so blended areas can look different.
- 16-bit images are converted at 8 bits per channel.
- The result has an output intent but is not certified as PDF/X.
- Password-protected PDFs are refused. Digital signatures become invalid, as with any edit.

## Background Remover

- **Best quality** (BiRefNet lite): hair, fur and fine edges, around 20 seconds per photo on a laptop, longer the first time.
- **Fast** (IS-Net): products and clear outlines, around 4 seconds.

The PNG keeps the original size. Glass, smoke and other see-through things are difficult: the background visible through them may stay.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `PORT`, `HOST` | `8080`, `127.0.0.1` | Address of the app |
| `FC_SERVICE` | | `off` starts without the Python service |
| `FC_MAX_PDF_MB`, `FC_MAX_IMAGE_MB` | `300`, `60` | Upload limits |
| `FC_TTL_MINUTES` | `60` | Uploaded files are deleted after this time |
| `FC_CONVERT_TIMEOUT` | `600` | Seconds before a PDF conversion is stopped |
| `FC_MODELS` | `service/models` | Folder for the background models |
| `FC_ALLOWED_ORIGINS` | | Other websites allowed to use this service, comma separated |
| `GHOSTSCRIPT` | found automatically | Path to the Ghostscript program |

There are no user accounts. Add sign-in and HTTPS in front of it before putting the service on the internet.

## Code

- `index.html`, `style.css`: markup and design tokens
- `shell.js`: navigation, home screen, theme, drag and drop. `ui.js`, `api.js`, `viewer.js`: shared parts
- `app.js` (ARW), `pdf2png.js`, `cmyk.js`, `cutout.js`: one file per tool
- `server.js`: static files, and starting and forwarding to the Python service
- `service/cmyk`, `service/cutout`: the two processing engines, independent of each other

Tests: `cd service`, then `uv run pytest -n 3`.

## Licences

LibRaw (LGPL/CDDL), PDF.js (Apache 2.0), pikepdf (MPL 2.0), Little CMS (MIT), BiRefNet (MIT), IS-Net (Apache 2.0), Hanken Grotesk (OFL). Ghostscript is AGPL; it is a separate program and is not included. IS-Net was trained on the DIS5K dataset, which has its own terms: check them before commercial use, or use Best quality only.
