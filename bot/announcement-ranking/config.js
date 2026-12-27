// お知らせ連動・新曲チャレンジの設定解決。
// サーバーごとの連動設定は Discord 上の管理者コマンドで変更し
// 状態ファイルへ保存する。環境変数は保存先と初期移行元だけ。
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function defaultDataDir() {
  if (fs.existsSync('/app/data')) {
    return path.join('/app/data', 'announcement-ranking');
  }
  return path.join(__dirname, 'data');
}

function parseIdList(value) {
  if (!value) return [];
  return String(value).split(',').map((id) => id.trim()).filter(Boolean);
}

export function resolveAnnouncementRankingConfig(env = process.env) {
  const dataDir = env.ANNOUNCEMENT_RANKING_DATA_DIR || defaultDataDir();
  return {
    dataDir,
    // 旧 announce-fetcher の last_check.txt。初回移行時のカーソル
    // 決定にだけ読む（書き込みはしない）。
    lastCheckPath: env.LAST_CHECK_FILE
      || path.join(path.dirname(dataDir), 'last_check.txt'),
    announcementApi: env.ANNOUNCEMENT_API
      || 'http://announce-fetcher:5000/announcements',
    assetsDir: env.SONGPICK_ASSETS_DIR || '/app/assets',
    token: env.DISCORD_TOKEN || '',
    clientId: env.CLIENT_ID || '',
    // 空なら参加中の全ギルド。絞る場合だけ指定する。
    guildIds: parseIdList(env.ANNOUNCEMENT_RANKING_GUILD_IDS),
    // ランキングボード画像の描画先（python-result-calc /render-card）
    ocrApiUrl: env.OCR_API_URL || 'http://python-result-calc:53744/ocr',
    // DM送信間隔（短時間に大量のDMを開かないため。既定1秒/人）
    dmIntervalMs: Number.parseInt(env.ANNOUNCEMENT_DM_INTERVAL_MS, 10) >= 0
      ? Number.parseInt(env.ANNOUNCEMENT_DM_INTERVAL_MS, 10)
      : 1000,
    env,
  };
}
