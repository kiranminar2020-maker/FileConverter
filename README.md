# File Converter

Browser-based file converters. Files are processed on your device and never uploaded.

## ARW → JPG
Convert Sony RAW files (.ARW / .SRF / .SR2) to JPEG.
- **Full RAW decode** using [LibRaw](https://www.libraw.org/) compiled to WebAssembly ([libraw-wasm](https://www.npmjs.com/package/libraw-wasm))
- **Embedded preview** mode for instant extraction of the camera's built-in JPEG
- JPEG quality, max size, white balance, brightness, batch + ZIP download

## PDF → PNG
Convert PDF pages to PNG images using [PDF.js](https://mozilla.github.io/pdf.js/).
- Pages are named by number: `1.png`, `2.png`, `3.png` …
- Download a single page, a selection (tick pages or type `1, 3, 5-8`), or all pages as a ZIP
- 72 / 150 / 300 DPI output; password-protected PDFs supported

## Use it
Open the GitHub Pages link for this repository (`#pdf` at the end of the link opens the PDF tool directly).

## Run locally
```
node server.js
```
then open http://localhost:8080 (opening `index.html` directly from disk will not work).
