FROM node:26-slim

WORKDIR /usr/src/app

RUN apt-get update && apt-get install -y build-essential python3

COPY package*.json ./
# better-sqlite3（認証 verify 機能用）はネイティブモジュール。
# プリビルドが合わない環境では上の build-essential + python3 でソースビルドされる。
RUN npm ci

COPY . .

CMD ["node", "bot.js"]