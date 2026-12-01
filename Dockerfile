# syntax=docker/dockerfile:1
# Веб-деплой learnharness (Next.js) для Coolify. Десктопный Electron-контур сюда не входит.
# Образ собирается локально (scripts/release.py) и публикуется в GHCR как ghcr.io/<owner>/<repo>:sha-<SHA>.

FROM node:24-bookworm-slim AS build
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1 \
    ELECTRON_SKIP_BINARY_DOWNLOAD=1
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
# Порядок как в README: plugins:setup перед сборкой; prune убирает electron/dev-зависимости из образа.
RUN npm run plugins:setup \
 && npm run build \
 && npm prune --omit=dev

FROM node:24-bookworm-slim
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    HOSTNAME=0.0.0.0 \
    PORT=3000 \
    # Мутабельные данные (чаты, граф, настройки) и ключи BYOK — на отдельном volume,
    # см. LH_DATA_DIR / LH_AUTH_FILE в config.ts. В Coolify смонтируйте volume в /data.
    LH_DATA_DIR=/data \
    LH_AUTH_FILE=/data/auth.json
COPY --from=build --chown=node:node /app ./
RUN mkdir -p /data && chown node:node /data
USER node
EXPOSE 3000
# package.json стартует на localhost — внутри контейнера нужен 0.0.0.0.
CMD ["npx", "next", "start", "-H", "0.0.0.0", "-p", "3000"]
