# マルチステージ: build-essential + python3 は builder にだけ入れ、
# 実行イメージには持ち込まない（本番実測 981MB の主因だった）。
FROM node:26-slim AS builder

WORKDIR /usr/src/app

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential python3 \
    && rm -rf /var/lib/apt/lists/*

COPY package*.json ./
# devDependencies は無いが、将来増えても本番イメージへ入らないよう --omit=dev。
RUN npm ci --omit=dev
# NOTE: better-sqlite3 is not required by the bot-mini source in this repo.
# Installing native modules can cause malloc/native crashes in some envs
# (architecture mismatch / incompatible prebuilt binary). Omit the
# separate install here; add build-time deps and rebuild from source only
# if you actually need better-sqlite3.

FROM node:26-slim

WORKDIR /usr/src/app

COPY --from=builder /usr/src/app/node_modules ./node_modules
COPY . .

CMD ["node", "bot.js"]
