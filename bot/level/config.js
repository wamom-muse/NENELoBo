// レベル（level）機能の設定解決。
// 旧 discord-level-bot の環境変数を LEVEL_ 接頭辞へ移したもの。
// LEVEL_* が1つも無ければ「未設定」として静かに無効化し、
// 一部だけ設定されていれば不足分を警告して無効化する（本体は落とさない）。
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// 本番（compose）では共有データボリューム /app/data/level/ 配下、
// ローカル実行時は bot/level/data/ 配下を既定にする。
// DB・設定ファイル名は旧レベルBotと同じにして、そのままコピー移行できるようにする。
function defaultDataDir() {
  if (fs.existsSync('/app/data')) {
    return path.join('/app/data', 'level');
  }
  return path.join(__dirname, 'data');
}

export function resolveLevelConfig(env = process.env) {
  const configured = Object.keys(env).some(
    (key) => key.startsWith('LEVEL_') && env[key],
  );

  const required = [
    ['LEVEL_GUILD_ID', env.LEVEL_GUILD_ID],
    // ギルドコマンド登録に本体のトークンと Client ID が要る
    ['DISCORD_TOKEN', env.DISCORD_TOKEN],
    ['CLIENT_ID', env.CLIENT_ID],
  ];
  const missing = required.filter(([, value]) => !value).map(([name]) => name);

  const config = {
    guildId: env.LEVEL_GUILD_ID || '',
    dataDir: env.LEVEL_DATA_DIR || defaultDataDir(),
    rankingChannelId: env.LEVEL_RANKING_CHANNEL_ID || null,
    // 異常通知・/level-reload 実行者の判定に使う。本体と共通の変数を流用する
    mentionUserId: env.MENTION_USER_USUALLY_YOU || null,
    token: env.DISCORD_TOKEN || '',
    clientId: env.CLIENT_ID || '',
    logLevel: env.LEVEL_LOG_LEVEL || env.LOG_LEVEL || 'INFO',
  };

  return {
    configured,
    missing,
    enabled: configured && missing.length === 0,
    config,
  };
}
