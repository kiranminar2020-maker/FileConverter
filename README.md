# File Converter

Four tools for photo and print work.

| Tool | What it does | Runs in |
|---|---|---|
| ARW to JPG | Develops Sony RAW photos (.ARW, .SRF, .SR2) | Your browser |
| Background Remover | Cuts out the subject as a transparent PNG | Python service |
| PDF to PNG | Exports one, some or all pages as `1.png`, `2.png`, … | Your browser |
| RGB to CMYK | Converts a PDF's colours for professional printing | Python service |

The browser tools never upload anything and also work on a static host such as GitHub Pages.
The other two need the Python service: run the app on a computer, or deploy it to Vercel (below).

## Run it on your computer

1. Install [Node.js](https://nodejs.org) and [uv](https://docs.astral.sh/uv/).
2. Optional: install [Ghostscript](https://ghostscript.com/releases/gsdnld.html) for the RGB to CMYK previews and ink measurement. Conversion works without it.
3. Double-click `start.bat` (Windows) or `start.command` (Mac), or run `node server.js`, then open http://localhost:8080.

The first start installs the Python packages, which can take a few minutes. The first background removal downloads its model (about 180 or 220 MB). After that, both work offline.

The app listens on this computer only. Opening `index.html` directly from disk does not work.

## Run it on Vercel

`vercel.json` deploys two services: the static site, and `service/Dockerfile` as a container behind `/api`. Containers and services are beta features of Vercel.

1. Import the GitHub repository at https://vercel.com/new and choose the **Services** application preset.
2. Under Storage, create a **private** Blob store, connect it to the project and tick the option that adds a read-write token. Vercel limits requests to 4.5 MB, so larger files go up in pieces that wait in this store. They are deleted as soon as the file is put together. Without the store, files are limited to 4 MB.
3. Recommended: add an environment variable `FC_ACCESS_CODE`. The two service tools then ask for that code, so strangers cannot use up your allowance.
4. Redeploy after changing storage or variables.

Differences from running it on your computer: only the Fast background model (Best quality needs about 5 GB of memory), PDFs up to 100 MB, photos up to 40 MB and 50 megapixels, slower processing, and a wait of some seconds after a quiet period. The limits are set in the Dockerfile. Vercel's free plan has a monthly allowance and is for non-commercial use.

The container installs Debian's `icc-profiles` package (ISO Coated v2, PSO Coated v3, GRACoL, SWOP and others). Those profiles have their own terms from ECI, Idealliance and others.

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
| `FC_ACCESS_CODE` | | Code people must enter to use the service |
| `FC_MODEL_IDS` | `quality,fast` | Background models to offer |
| `FC_MAX_IMAGE_MP` | `80` | Largest photo, in megapixels |
| `FC_MAX_REQUEST_MB` | | Larger files are sent in pieces; needs Vercel Blob |
| `FC_EPHEMERAL` | | `1` when the server may forget jobs; the browser then keeps the results |
| `FC_ALLOWED_ORIGINS` | | Other websites allowed to use this service, comma separated |
| `GHOSTSCRIPT` | found automatically | Path to the Ghostscript program |

There are no user accounts. Before putting the service on the internet, set `FC_ACCESS_CODE` and use HTTPS (Vercel does this for you).

## Code

- `index.html`, `style.css`: markup and design tokens
- `shell.js`: navigation, home screen, theme, drag and drop. `ui.js`, `api.js`, `viewer.js`: shared parts
- `app.js` (ARW), `pdf2png.js`, `cmyk.js`, `cutout.js`: one file per tool
- `site/`: collects the website's files for Vercel
- `server.js`: static files, and starting and forwarding to the Python service
- `service/cmyk`, `service/cutout`: the two processing engines, independent of each other

Tests: `cd service`, then `uv run pytest -n 3`.

## Licences

LibRaw (LGPL/CDDL), PDF.js (Apache 2.0), pikepdf (MPL 2.0), Little CMS (MIT), BiRefNet (MIT), IS-Net (Apache 2.0), Hanken Grotesk (OFL). Ghostscript is AGPL; it is a separate program and is not included. IS-Net was trained on the DIS5K dataset, which has its own terms: check them before commercial use, or use Best quality only.
