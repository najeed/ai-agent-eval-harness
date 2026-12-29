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

# Use a Debian Trixie slim Python image for a smaller footprint and CVE floor
FROM python:3.12-slim-trixie

# Upgrade OS packages to apply security patches
RUN apt-get update && apt-get upgrade -y && apt-get clean && rm -rf /var/lib/apt/lists/*

# Ensure non-editable installs resolve /app as PROJECT_ROOT and serve the built UI bundle
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PROJECT_ROOT=/app \
    AGENTV_UI_BUILD_DIR=/app/ui/visual-console/dist

# Set the working directory in the container
WORKDIR /app

# Copy the requirements first to leverage Docker cache
COPY requirements.txt .

# Install build backend and runtime dependencies in the cached layer
RUN pip install --no-cache-dir "setuptools>=77.0.0" -r requirements.txt

# Copy the rest of the application code
COPY . .

# Overlay the freshly built Visual Suite (source tree may ship without dist)
COPY --from=ui-build /build/ui/visual-console/dist ./ui/visual-console/dist

# Fail the image build if the UI bundle is missing (defense in depth)
RUN test -f ui/visual-console/dist/index.html

# Install the package non-editably without network or build-isolation fetches
RUN pip install --no-cache-dir --no-deps --no-build-isolation .

# Create non-root user and runtime writable directories
RUN groupadd --system --gid 10001 agentv \
    && useradd --system --uid 10001 --gid agentv --home-dir /app --shell /usr/sbin/nologin agentv \
    && mkdir -p /app/reports/trajectories /app/runs /app/results /app/workspace /app/.aes/keys \
    && chown -R agentv:agentv /app/reports /app/runs /app/results /app/workspace /app/.aes /app/scenarios

USER agentv

EXPOSE 5000

# Set the entrypoint to the agentv CLI registered in pyproject.toml
ENTRYPOINT ["agentv"]

# Default command shows help
CMD ["--help"]
