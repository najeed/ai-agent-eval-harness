# [P1.6/V05] UI build stage: the Visual Suite is built from source so images
# never depend on CDN-loaded prototypes and air-gapped deploys get the full UX.
# Node 22: required by Vite 8 / Astro 7 toolchains.
FROM node:22-alpine AS ui-build

WORKDIR /build/ui/visual-console

# Install pinned dependencies first for layer caching
COPY ui/visual-console/package.json ui/visual-console/package-lock.json ./
RUN npm ci

# Build the production bundle (tsc -b && vite build)
COPY ui/visual-console/ ./
RUN npm run build && test -f dist/index.html

# Use a slim Debian Trixie Python image for a smaller footprint
FROM python:3.12-slim-trixie

# Upgrade OS packages to apply security patches and create non-root user
RUN apt-get update && apt-get upgrade -y && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 agentv \
    && useradd --uid 10001 --gid 10001 --home-dir /app --no-create-home agentv

ENV PROJECT_ROOT=/app \
    AGENTV_UI_BUILD_DIR=/app/ui/visual-console/dist

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt "setuptools>=77.0.0" wheel

COPY pyproject.toml README.md LICENSE NOTICE CHANGELOG.md COMPLIANCE.md ./
COPY .aes/config ./.aes/config
COPY LICENSES ./LICENSES
COPY agentv_runtime ./agentv_runtime
COPY eval_runner ./eval_runner
COPY dataproc_engine ./dataproc_engine
COPY industries ./industries
COPY spec ./spec
COPY scenarios ./scenarios
COPY samples ./samples
COPY sample_agent ./sample_agent
COPY walkthroughs ./walkthroughs
COPY --from=ui-build /build/ui/visual-console/dist ./ui/visual-console/dist

RUN test ! -e enterprise \
    && test -f ui/visual-console/dist/index.html \
    && pip install --no-cache-dir --no-deps --no-build-isolation . \
    && mkdir -p reports/trajectories \
    && chown -R 10001:10001 /app

USER agentv

ENTRYPOINT ["agentv"]
CMD ["--help"]
