# The processing service as a container. Built by Vercel (see ../vercel.json); works on any Docker host.
FROM python:3.12-slim-bookworm

# icc-profiles (Debian non-free): ISO Coated v2, PSO Coated v3, GRACoL and others, for the output profile list.
RUN sed -i 's/^Components: main$/Components: main contrib non-free/' /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends ghostscript icc-profiles icc-profiles-free \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra cloud --no-cache

# Vercel gives 2 GB of memory on the free plan: enough for the Fast model only.
ENV FC_HOST=0.0.0.0 FC_EPHEMERAL=1 FC_MODEL_IDS=fast FC_MODELS=/app/models FC_THREADS=2 \
    FC_MAX_REQUEST_MB=4 FC_MAX_PDF_MB=100 FC_MAX_IMAGE_MB=40 FC_MAX_IMAGE_MP=50 \
    FC_TTL_MINUTES=30 FC_CONVERT_TIMEOUT=270 PYTHONUNBUFFERED=1

COPY cutout ./cutout
RUN .venv/bin/python -c "from cutout import models as m; [m.download(x) for x in m.MODELS.values()]"
COPY . .

CMD ["sh", "-c", "exec .venv/bin/python main.py ${PORT:-80}"]
