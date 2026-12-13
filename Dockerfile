FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    nodejs \
    npm \
    git \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Build bgutil PO Token server directly from GitHub
RUN git clone --single-branch --branch 1.2.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
    && cd /opt/bgutil/server \
    && npm install \
    && npx tsc

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt bgutil-ytdlp-pot-provider

COPY . .

CMD ["sh", "-c", "node /opt/bgutil/server/build/main.js --port 4416 & uvicorn main:app --host 0.0.0.0 --port 10000"]
