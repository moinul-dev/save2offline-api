# bgutil PO-token server needs Node >= 22 (2.0.2); build it in a Node
# stage and copy the server + node binary into the Python image.
FROM node:22-bookworm-slim AS bgutil-build

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ca-certificates \
    python3 \
    make \
    g++ \
    pkg-config \
    libpixman-1-dev \
    libcairo2-dev \
    libpango1.0-dev \
    libjpeg-dev \
    libgif-dev \
    librsvg2-dev \
    && rm -rf /var/lib/apt/lists/*

# Build bgutil PO Token server directly from GitHub (pinned to match the
# bgutil-ytdlp-pot-provider plugin version in requirements.txt).
RUN git clone --single-branch --branch 2.0.2 --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
    && cd /opt/bgutil/server \
    && npm ci \
    && npx tsc

FROM python:3.11-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=bgutil-build /usr/local/bin/node /usr/local/bin/node
COPY --from=bgutil-build /opt/bgutil /opt/bgutil

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["sh", "-c", "node --max-old-space-size=128 /opt/bgutil/server/build/main.js --port 4416 & uvicorn main:app --host 0.0.0.0 --port 10000"]
