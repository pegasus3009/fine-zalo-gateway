FROM node:22-bookworm-slim
ENV NODE_ENV=production DATA_DIR=/data PORT=8080
# python3: bộ tải file Zalo (fine-zalo-files) chạy trong gateway; xử lý/OCR ở container riêng.
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates && rm -rf /var/lib/apt/lists/*
# javis-zalo v1.14.0 (MIT) đóng gói sẵn trong vendor/ vì kho gốc trên GitHub không còn tải công khai.
COPY vendor/javis-zalo /opt/javis-zalo
RUN npm install -g --omit=dev --install-links /opt/javis-zalo && npm cache clean --force
WORKDIR /app
COPY package.json ./
RUN npm install --omit=dev && npm cache clean --force
COPY src ./src
COPY fine-zalo-files ./fine-zalo-files
RUN mkdir -p /data /originals && chown -R node:node /data /originals
USER node
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD node -e "fetch('http://127.0.0.1:8080/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"
CMD ["node", "src/server.js"]
