// 一時チャンネル（チケット / 一時VC）機能の設定解決。
//
// verify / level と違い、サーバー側の設定（パネルやVCの入口）は
// Discord 上の管理者コマンドで作って状態ファイルに保存する。
// そのため環境変数は「有効/無効・保存先・対象ギルドの絞り込み」だけ。
// 既定で有効。止めたいときは TEMP_CHANNELS_ENABLED=0。
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { resolveTtsLinkConfig } from './tts-link.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function defaultDataDir() {
  if (fs.existsSync('/app/data')) {
    return path.join('/app/data', 'temp-channels');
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

export function resolveTempChannelsConfig(env = process.env) {
  const enabledFlag = parseBoolean(env.TEMP_CHANNELS_ENABLED, true);
  const config = {
    dataDir: env.TEMP_CHANNELS_DATA_DIR || defaultDataDir(),
    // 空なら Bot が参加している全ギルドでコマンドを登録する。
    // 絞りたい場合はカンマ区切りでギルドIDを指定する。
    guildIds: parseIdList(env.TEMP_CHANNELS_GUILD_IDS),
    token: env.DISCORD_TOKEN || '',
    clientId: env.CLIENT_ID || '',
    // 最後の人が抜けてから一時VCを消すまでの猶予（秒）。
    // 回線落ちで即消えるのを避けるため既定5秒。
    emptyGraceSeconds: Math.max(
      0,
      Number.parseInt(env.TEMP_CHANNELS_EMPTY_GRACE_SECONDS ?? '5', 10) || 0,
    ),
    // TTS-Bot 内部API連携（temp-voice 自動読み上げ）。URL と
    // シークレットの両方が揃ったときだけ有効。未設定なら従来動作。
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
