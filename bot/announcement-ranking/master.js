// マスターデータ（musics.json / musicDifficulties.json）から
// 曲名を楽曲へ解決する。songpick のカタログは未公開曲・期間限定
// 期間外を除外するため、新曲追加直後の解決には使えない。
// ここでは生データを読み、publishedAt が未来の曲も解決できる。
import { promises as fs } from 'node:fs';
import path from 'node:path';
import { DIFFICULTIES } from './logic.js';

export const DEFAULT_ASSETS_DIR = process.env.SONGPICK_ASSETS_DIR || '/app/assets';

/** 表記揺れ吸収用の正規化（NFKC・空白除去・小文字化）。 */
export function normalizeSongTitle(title) {
  return String(title ?? '')
    .normalize('NFKC')
    .replace(/\s+/g, '')
    .toLowerCase();
}

/**
 * 生マスターデータから楽曲索引を作る純粋関数。
 * 戻り値: { byTitle: Map<title, song>, byNormalizedTitle: Map<norm, song[]> }
 * song: { id, title, publishedAt, jacket, difficulties: { EASY: {level,totalNotes}, ... } }
 */
export function buildSongIndex(musics, musicDifficulties) {
  const difficultiesByMusic = new Map();
  for (const diff of musicDifficulties ?? []) {
    if (!diff || !Number.isInteger(diff.musicId)) continue;
    const difficulty = String(diff.musicDifficulty ?? '').toUpperCase();
    if (!DIFFICULTIES.includes(difficulty)) continue;
    if (!Number.isInteger(diff.totalNoteCount)) continue;
    if (!difficultiesByMusic.has(diff.musicId)) {
      difficultiesByMusic.set(diff.musicId, {});
    }
    difficultiesByMusic.get(diff.musicId)[difficulty] = {
      level: diff.playLevel ?? null,
      totalNotes: diff.totalNoteCount,
    };
  }

  const byTitle = new Map();
  const byNormalizedTitle = new Map();
  for (const music of musics ?? []) {
    if (!music || !Number.isInteger(music.id) || !music.title) continue;
    const difficulties = difficultiesByMusic.get(music.id) ?? {};
    if (Object.keys(difficulties).length === 0) continue;
    const song = {
      id: music.id,
      title: music.title,
      publishedAt: typeof music.publishedAt === 'number' ? music.publishedAt : null,
      jacket: typeof music.assetbundleName === 'string'
        ? music.assetbundleName : null,
      difficulties,
    };
    // 同名曲が複数ある場合は新しい方（id が大きい方）を正とする
    const existing = byTitle.get(song.title);
    if (!existing || song.id > existing.id) byTitle.set(song.title, song);
    const normalized = normalizeSongTitle(song.title);
    if (!byNormalizedTitle.has(normalized)) byNormalizedTitle.set(normalized, []);
    byNormalizedTitle.get(normalized).push(song);
  }
  return { byTitle, byNormalizedTitle };
}

/**
 * 曲名を解決する。完全一致を優先し、無ければ正規化一致が
 * 一意な場合だけ採用する（曖昧なら null で保留・再試行）。
 */
export function resolveSong(index, title) {
  if (!index || !title) return null;
  const exact = index.byTitle.get(title);
  if (exact) return exact;
  const candidates = index.byNormalizedTitle.get(normalizeSongTitle(title)) ?? [];
  const uniqueIds = [...new Map(candidates.map((s) => [s.id, s])).values()];
  return uniqueIds.length === 1 ? uniqueIds[0] : null;
}

let cache = null; // { mtimes: [number|null, number|null], index }

/** assets のマスターデータを読み、更新時刻が変わったときだけ作り直す。 */
export async function loadSongIndex(assetsDir = DEFAULT_ASSETS_DIR) {
  const files = ['musics.json', 'musicDifficulties.json'];
  const mtimes = [];
  for (const file of files) {
    try {
      mtimes.push((await fs.stat(path.join(assetsDir, file))).mtimeMs);
    } catch {
      mtimes.push(null);
    }
  }
  if (cache && cache.mtimes[0] === mtimes[0] && cache.mtimes[1] === mtimes[1]) {
    return cache.index;
  }
  let musics;
  let musicDifficulties;
  try {
    musics = JSON.parse(await fs.readFile(path.join(assetsDir, files[0]), 'utf8'));
    musicDifficulties = JSON.parse(
      await fs.readFile(path.join(assetsDir, files[1]), 'utf8'));
  } catch {
    // ダウンローダーの書き込み途中など。前回の正常な索引があれば使い続ける
    if (cache) return cache.index;
    return buildSongIndex([], []);
  }
  const index = buildSongIndex(musics, musicDifficulties);
  cache = { mtimes, index };
  return index;
}

export function resetSongIndexCache() {
  cache = null;
}
