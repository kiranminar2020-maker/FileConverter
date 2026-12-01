# ARW → JPG Converter

Convert Sony RAW files (.ARW / .SRF / .SR2) to JPEG directly in the browser. Files are processed on your device and never uploaded.

- **Full RAW decode** using [LibRaw](https://www.libraw.org/) compiled to WebAssembly ([libraw-wasm](https://www.npmjs.com/package/libraw-wasm))
- **Embedded preview** mode for instant extraction of the camera's built-in JPEG
- JPEG quality, max size, white balance, brightness, batch + ZIP download

## Use it
Open the GitHub Pages link for this repository. Works on Mac, Windows and Linux in Chrome, Edge, Firefox or Safari.

## Run locally
```
node server.js
```
then open http://localhost:8080 (opening `index.html` directly from disk will not work).
