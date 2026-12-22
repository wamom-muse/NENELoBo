import dotenv from 'dotenv';
dotenv.config();  // .envファイルを読み込む

// 環境変数から設定を読み込む
export const token = process.env.DISCORD_TOKEN;
export const clientId = process.env.CLIENT_ID;
// 複数のチャンネルIDとサーバーIDを配列として取得
export const eventChannelIds = process.env.EVENT_CHANNEL_ID
  ? process.env.EVENT_CHANNEL_ID.split(',').map(id => id.trim())
  : [];
export const channelIds = process.env.ANNOUNCEMENT_CHANNEL_ID
  ? process.env.ANNOUNCEMENT_CHANNEL_ID.split(',').map(id => id.trim())
  : [];
export const guildIds = process.env.GUILD_ID
  ? process.env.GUILD_ID.split(',').map(id => id.trim())
  : [];
export const ANNOUNCEMENT_API = process.env.ANNOUNCEMENT_API || 'http://announce-fetcher:5000/announcements'; // PythonのAPIエンドポイント
export const ocrAlwaysChannelIds = process.env.OCR_ALWAYS_CHANNEL_ID
  ? process.env.OCR_ALWAYS_CHANNEL_ID.split(',').map(id => id.trim())
  : [];
export const spoilerChannelId = process.env.SPOILER_CHANNEL_ID
export const spoilerRoleId = process.env.SPOILER_ROLE_ID
export const spoilerGuildId = process.env.SPOILER_GUILD_ID
export const spoilerNoticeChannelId = process.env.SPOILER_NOTICE_CHANNEL_ID
export const mysekai_guildId = process.env.MYSEKAI_GUILD_ID
export const mysekai_titleChannelId = process.env.MYSEKAI_TITLE_CHANNEL
// OCR APIエンドポイント
export const OCR_API_URL = process.env.OCR_API_URL || 'http://python-result-calc:53744/ocr';
// OCR APIキー（python-result-calc 側で OCR_API_KEY を設定した場合のみ必要。
// 設定時は X-API-Key ヘッダーを付ける。docs/api.md 参照）
export const OCR_API_KEY = process.env.OCR_API_KEY || '';
// 画像ハッシュキャッシュの OCR 世代。OCR ロジックを改善したら
// 値を上げると、古い世代の予測キャッシュが無効化される
// （人間ラベルがある画像は世代によらずラベル値を返す）
export const OCR_CACHE_EPOCH = process.env.OCR_CACHE_EPOCH || '1';

export const mentionDeveloper = process.env.MENTION_USER_USUALLY_YOU

export const roleIds = process.env.ANNOUNCEMENT_ROLE_IDS
  ? process.env.ANNOUNCEMENT_ROLE_IDS.split(',').map(id => id.trim())
  : [];

// ダッシュボード（リザルト確認・SEKAI rec連携）の公開URL
export const dashboardUrl = process.env.DASHBOARD_URL || 'https://nenelobo.wamom.f5.si';
