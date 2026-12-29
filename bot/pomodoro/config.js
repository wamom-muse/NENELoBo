// ポモドーロ機能の設定解決。
//
// temp-channels と同じ方式: 既定で有効、対象ギルドは未指定なら
// 参加中の全ギルド、状態はデータボリューム内 pomodoro/state.json。
// 音は TTS-Bot 内部API（既存の TTS_INTERNAL_API_URL /
// TTS_INTERNAL_API_SECRET を再利用）。未設定ならテキストのみで動く。
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { resolveTtsLinkConfig } from '../temp-channels/tts-link.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function defaultDataDir() {
  if (fs.existsSync('/app/data')) {
    return path.join('/app/data', 'pomodoro');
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

export function resolvePomodoroConfig(env = process.env) {
  const enabledFlag = parseBoolean(env.POMODORO_ENABLED, true);
  const config = {
    dataDir: env.POMODORO_DATA_DIR || defaultDataDir(),
    // 空なら Bot が参加している全ギルドでコマンドを登録する。
    // 絞りたい場合はカンマ区切りでギルドIDを指定する。
    guildIds: parseIdList(env.POMODORO_GUILD_IDS),
    token: env.DISCORD_TOKEN || '',
    clientId: env.CLIENT_ID || '',
    // オーナー判定は dashboard と同じ env パターン
    // （LABELING_OWNER_ID、無ければ既存の TTS_OWNER_ID）。
    // bot は env_file で .env 全体を読むのでどちらも届く。
    // 短時間（デバッグ用1分等）・多サイクル設定の免除に使う。
    ownerId: (env.LABELING_OWNER_ID || env.TTS_OWNER_ID || '').trim(),
    // TTS-Bot 内部API連携（鳩時計の再生依頼）。temp-voice 自動
    // 読み上げと同じ env・同じ設定解決を再利用する。
    ttsLink: resolveTtsLinkConfig(env),
  };

  if (!enabledFlag) {
    return { enabled: false, reason: 'disabled-by-env', config };
  }
  if (!config.token || !config.clientId) {
    return { enabled: false, reason: 'missing-token-or-client-id', config };
  }
  return { enabled: true, reason: null, config };
}
