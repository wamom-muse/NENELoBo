# マルチステージ: ネイティブモジュール（better-sqlite3 / sharp）の
# ビルドに必要な build-essential + python3 は builder にだけ入れ、
# 実行イメージには持ち込まない（本番実測 1.23GB の主因だった）。
FROM node:26-slim AS builder

WORKDIR /usr/src/app

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential python3 \
    && rm -rf /var/lib/apt/lists/*

COPY package*.json ./
# better-sqlite3（認証 verify 機能用）はネイティブモジュール。
# プリビルドが合わない環境では上の build-essential + python3 でソースビルドされる。
# devDependencies は無いが、将来増えても本番イメージへ入らないよう --omit=dev。
RUN npm ci --omit=dev

FROM node:26-slim

WORKDIR /usr/src/app

COPY --from=builder /usr/src/app/node_modules ./node_modules
COPY . .

CMD ["node", "bot.js"]
