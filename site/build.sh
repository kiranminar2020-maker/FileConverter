#!/bin/sh
# Vercel only: collect the website's files in site/dist, without server.js and the service.
set -e
cd "$(dirname "$0")"
rm -rf dist
mkdir dist
cp ../index.html ../*.css ../*.svg ../*.js dist/
rm dist/server.js
cp -r ../fonts ../lib dist/
