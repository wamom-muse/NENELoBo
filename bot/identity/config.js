// アカウント統合（identity）機能の設定解決。
//
// 既定で有効。連携状態は共有データボリューム配下のJSONに保存し、
// level 機能が無効でも temp-channels 側で使えるよう独立させる。
// 環境変数は「有効/無効・保存先・対象ギルドの絞り込み」だけ。
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function defaultDataDir() {
  if (fs.existsSync('/app/data')) {
    return path.join('/app/data', 'identity');
  }
  return path.join(__dirname, 'data');
}

function parseBoolean(value, defaultValue) {
  if (value == null || value === '') return defaultValue;
  return !['0', 'false', 'no', 'off'].includes(String(value).trim().toLowerCase());
}

function parseIdList(value) {
  if (!value) return [];
  return String(value)
    .split(',')
    .map((id) => id.trim())
    .filter(Boolean);
}

export function resolveIdentityConfig(env = process.env) {
  const enabled = parseBoolean(env.IDENTITY_ENABLED, true);
  const config = {
    dataDir: env.IDENTITY_DATA_DIR || defaultDataDir(),
    // 空なら Bot が参加している全ギルドでコマンドを登録する。
    guildIds: parseIdList(env.IDENTITY_GUILD_IDS),
    token: env.DISCORD_TOKEN || '',
    clientId: env.CLIENT_ID || '',
  };
  return { enabled, config };
}
