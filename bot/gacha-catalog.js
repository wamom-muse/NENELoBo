// 実プロセカ連動ガチャのカタログ読込と表示ヘルパー。
// Bumpガチャ（BumpNotice.js）と /gacha コマンドで共有する。
// カタログは assetdata-downloader が /app/assets/gacha-catalog.json に
// 生成する軽量JSONで、bot はこれだけを読む。
import fs from 'fs';
import { normalizeCatalog } from './bump-gacha.js';

const GACHA_CATALOG_PATH = process.env.BUMP_GACHA_CATALOG_PATH || '/app/assets/gacha-catalog.json';
let catalogCache = { mtimeMs: null, catalog: null };

// カタログは mtime が変わったときだけ読み直す。読めなければ null
// （呼び出し側は絵文字抽選へフォールバックし、通知・コマンドは止めない）。
export function loadGachaCatalog() {
  try {
    const stat = fs.statSync(GACHA_CATALOG_PATH);
    if (catalogCache.mtimeMs === stat.mtimeMs) return catalogCache.catalog;
    const raw = JSON.parse(fs.readFileSync(GACHA_CATALOG_PATH, 'utf-8'));
    catalogCache = { mtimeMs: stat.mtimeMs, catalog: normalizeCatalog(raw) };
    return catalogCache.catalog;
  } catch (err) {
    if (err.code !== 'ENOENT') {
      console.error('❌ ガチャカタログの読み込みに失敗しました:', err);
    }
    catalogCache = { mtimeMs: null, catalog: null };
    return null;
  }
}

// レアリティ絵文字。env未設定時はテキスト表記にフォールバックする。
export function emojiForRarity(rarity) {
  switch (rarity) {
    case 'rarity_1': return process.env.EMOJI_STAR1 || '☆';
    case 'rarity_2': return process.env.EMOJI_STAR2 || '★2';
    case 'rarity_3': return process.env.EMOJI_STAR3 || '★3';
    // バースデーは星4絵文字が登録されていればそちらで出す。
    case 'rarity_birthday': return process.env.EMOJI_STAR4 || process.env.EMOJI_BIRTHDAY || '🎂';
    default: return process.env.EMOJI_STAR4 || '★4';
  }
}

// 終了日時を JST の M/D HH:mm 形式にする（ヘッダーの分類行用）。
export function formatEndAtJst(endAtMs) {
  const parts = new Intl.DateTimeFormat('ja-JP', {
    timeZone: 'Asia/Tokyo',
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(new Date(endAtMs));
  const get = (type) => parts.find((p) => p.type === type)?.value ?? '';
  return `${get('month')}/${get('day')} ${get('hour')}:${get('minute')}`;
}
