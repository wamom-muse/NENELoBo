// 認証（verify）機能の設定解決。
// 旧 toS-Verify-Bot の環境変数を VERIFY_ 接頭辞へ移したもの。
// VERIFY_* が1つも無ければ「未設定」として静かに無効化し、
// 一部だけ設定されていれば不足分を警告して無効化する（本体は落とさない）。
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// 本番（compose）では共有データボリューム /app/data/verify/ 配下、
// ローカル実行時は bot/verify/ 配下を既定にする。
// DBファイル名は旧 auth-Bot の db/data.sqlite と同じにして、そのままコピー移行できるようにする。
function defaultDataPath(fileName) {
  if (fs.existsSync('/app/data')) {
    return path.join('/app/data', 'verify', fileName);
  }
  return path.join(__dirname, fileName);
}

function toPositiveNumber(value, fallback) {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

export function resolveVerifyConfig(env = process.env) {
  // VERIFY_BIND は compose のポートバインド用で、機能の有効化とは無関係なので数えない
  const configured = Object.keys(env).some(
    (key) => key.startsWith('VERIFY_') && key !== 'VERIFY_BIND' && env[key],
  );

  const clientId = env.VERIFY_DISCORD_CLIENT_ID || env.CLIENT_ID || '';
  // ダッシュボードと同一の Discord アプリを使うため、シークレットは流用できる
  const clientSecret = env.VERIFY_DISCORD_CLIENT_SECRET
    || env.DASHBOARD_DISCORD_CLIENT_SECRET
    || '';
  const baseUrl = (env.VERIFY_BASE_URL || '').replace(/\/+$/, '');

  const required = [
    ['VERIFY_GUILD_ID', env.VERIFY_GUILD_ID],
    ['VERIFY_VERIFIED_ROLE_ID', env.VERIFY_VERIFIED_ROLE_ID],
    ['VERIFY_UNVERIFIED_ROLE_ID', env.VERIFY_UNVERIFIED_ROLE_ID],
    ['VERIFY_SESSION_SECRET', env.VERIFY_SESSION_SECRET],
    ['VERIFY_TURNSTILE_SITE_KEY', env.VERIFY_TURNSTILE_SITE_KEY],
    ['VERIFY_TURNSTILE_SECRET_KEY', env.VERIFY_TURNSTILE_SECRET_KEY],
    ['VERIFY_BASE_URL', baseUrl],
    ['CLIENT_ID（または VERIFY_DISCORD_CLIENT_ID）', clientId],
    ['VERIFY_DISCORD_CLIENT_SECRET（または DASHBOARD_DISCORD_CLIENT_SECRET）', clientSecret],
  ];
  const missing = required.filter(([, value]) => !value).map(([name]) => name);

  const config = {
    guildId: env.VERIFY_GUILD_ID || '',
    verifiedRoleId: env.VERIFY_VERIFIED_ROLE_ID || '',
    unverifiedRoleId: env.VERIFY_UNVERIFIED_ROLE_ID || '',
    welcomeChannelId: env.VERIFY_WELCOME_CHANNEL_ID || '',
    baseUrl,
    clientId,
    clientSecret,
    redirectUri: env.VERIFY_REDIRECT_URI
      || (baseUrl ? `${baseUrl}/auth/discord/callback` : ''),
    sessionSecret: env.VERIFY_SESSION_SECRET || '',
    turnstileSiteKey: env.VERIFY_TURNSTILE_SITE_KEY || '',
    turnstileSecretKey: env.VERIFY_TURNSTILE_SECRET_KEY || '',
    port: toPositiveNumber(env.VERIFY_PORT, 53752),
    joinTimeoutHours: toPositiveNumber(env.VERIFY_JOIN_TIMEOUT_HOURS, 24),
    cooldownMinutes: toPositiveNumber(env.VERIFY_COOLDOWN_MINUTES, 1),
    maxWrongStreak: toPositiveNumber(env.VERIFY_MAX_WRONG_STREAK, 3),
    quizQuestionCount: toPositiveNumber(env.VERIFY_QUIZ_QUESTION_COUNT, 3),
    dbPath: env.VERIFY_DB_PATH || defaultDataPath('data.sqlite'),
    questionsPath: env.VERIFY_QUESTIONS_PATH || defaultDataPath('questions.json'),
  };

  return {
    configured,
    missing,
    enabled: configured && missing.length === 0,
    config,
  };
}
