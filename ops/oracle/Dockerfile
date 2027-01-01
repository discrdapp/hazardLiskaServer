FROM node:22-bookworm-slim AS node
WORKDIR /app
COPY package.json package-lock.json render-build.cjs ./
RUN npm ci --omit=dev --no-audit --no-fund

FROM python:3.12-slim-bookworm
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 NODE_ENV=production
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 ca-certificates curl libstdc++6
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /app/node_modules ./node_modules
COPY livefelt/apps/api ./livefelt/apps/api
RUN python -m venv .blackjack-runtime && .blackjack-runtime/bin/pip install --no-cache-dir './livefelt/apps/api[postgres]'
COPY livefelt/packages/shared-types/cards.json ./livefelt/packages/shared-types/
COPY livefelt/services/vision/*.py ./livefelt/services/vision/
RUN mkdir -p livefelt/services/vision/models && curl -fsSL --retry 3 https://huggingface.co/sroot/lgd-cards-gen3/resolve/b2e9e89cc0138a70fc3ac5661922f99b4e3ae135/model.onnx -o livefelt/services/vision/models/lgd-gen3.onnx && echo "8b767cdfed2c8e954a9134013ac3d2f2c53be048768d559675be01277a8a8fd1  livefelt/services/vision/models/lgd-gen3.onnx" | sha256sum -c -
COPY accounts.js battles.js server.js showcase.js socket-access.js wallet.js render-engine.cjs ./
COPY ops/oracle/health.cjs ./
USER 65534:65534
RUN node -e "require('bcrypt');require('mongodb')" && cd livefelt/apps/api && PYTHONPATH=/app/livefelt /app/.blackjack-runtime/bin/python -c "import cv2,numpy as np; from services.vision.detector import ONNXServerDetector; ONNXServerDetector('/app/livefelt/services/vision/models/lgd-gen3.onnx').detect(np.zeros((480,640,3),np.uint8))"
CMD ["node","server.js"]
