// マスターデータ（musics.json / musicDifficulties.json）から
// 曲名を楽曲へ解決する。songpick のカタログは未公開曲・期間限定
// 期間外を除外するため、新曲追加直後の解決には使えない。
// ここでは生データを読み、publishedAt が未来の曲も解決できる。
import { promises as fs } from 'node:fs';
import path from 'node:path';
import { limitedTimeExcludedIds } from '../songpick.js';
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
 * song: { id, title, publishedAt, jacket, difficulties: { EASY: {level,plus,totalNotes}, ... } }
 */
export function buildSongIndex(musics, musicDifficulties, extras = {}) {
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
      plus: diff.isPlus === true,
      totalNotes: diff.totalNoteCount,
    };
  }

  const byTitle = new Map();
  const byNormalizedTitle = new Map();
  const songs = [];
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
    songs.push(song);
  }
  return {
    byTitle,
    byNormalizedTitle,
    songs,
    // 復刻ピックの母集団判定用（songpick と同じ除外条件）
    limitedTimeMusics: Array.isArray(extras.limitedTimeMusics)
      ? extras.limitedTimeMusics : [],
    musicSkip: Array.isArray(extras.musicSkip) ? extras.musicSkip : [],
  };
}

/** 公開済み曲のうち最も新しい publishedAt。無ければ null。 */
export function latestPublishedAt(index, nowMs) {
  let latest = null;
  for (const song of index?.songs ?? []) {
    if (typeof song.publishedAt !== 'number') continue;
    if (song.publishedAt > nowMs) continue;
    if (latest == null || song.publishedAt > latest) {
      latest = song.publishedAt;
    }
  }
  return latest;
}

/**
 * 復刻チャレンジのランダムピック母集団。
 * 開始時点で公開済み・現在プレイ可能な既存曲だけを残す。
 * 期間限定で期間外の曲と削除曲（music_skip）は songpick と
 * 同じ条件で除外する。同名曲は新しい方だけ残す（台帳が曲名
 * キーのため）。譜面レベルが欠けた難易度がある曲も除外する
 * （点数枠が決まらないため）。
 */
export function revivalSongPool(index, nowMs) {
  if (!index) return [];
  const limitedExcluded = limitedTimeExcludedIds(
    index.limitedTimeMusics, nowMs);
  const skipIds = new Set(index.musicSkip ?? []);
  const byTitle = new Map();
  for (const song of index.songs ?? []) {
    if (typeof song.publishedAt !== 'number' || song.publishedAt > nowMs) {
      continue;
    }
    if (limitedExcluded.has(song.id) || skipIds.has(song.id)) continue;
    const difficulties = Object.values(song.difficulties ?? {});
    if (!difficulties.length) continue;
    if (difficulties.some(
      (d) => !(Number(d.level) > 0) || !(Number(d.totalNotes) > 0))) {
      continue;
    }
    const existing = byTitle.get(song.title);
    if (!existing || song.id > existing.id) byTitle.set(song.title, song);
  }
  return [...byTitle.values()].sort((a, b) => a.id - b.id);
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

let cache = null; // { mtimes: Array<number|null>, index }

/** assets のマスターデータを読み、更新時刻が変わったときだけ作り直す。 */
export async function loadSongIndex(assetsDir = DEFAULT_ASSETS_DIR) {
  const files = [
    'musics.json', 'musicDifficulties.json',
    'limitedTimeMusics.json', 'music_skip.json',
  ];
  const mtimes = [];
  for (const file of files) {
    try {
      mtimes.push((await fs.stat(path.join(assetsDir, file))).mtimeMs);
    } catch {
      mtimes.push(null);
    }
  }
  if (cache && cache.mtimes.every((mtime, i) => mtime === mtimes[i])) {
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
  // 限定曲・削除曲リストは任意。読めなければ空として扱う
  // （songpick と同じ。母集団が少し広がるだけ）
  const readOptional = async (file) => {
    try {
      const parsed = JSON.parse(
        await fs.readFile(path.join(assetsDir, file), 'utf8'));
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  };
  const index = buildSongIndex(musics, musicDifficulties, {
    limitedTimeMusics: await readOptional(files[2]),
    musicSkip: await readOptional(files[3]),
  });
  cache = { mtimes, index };
  return index;
}

export function resetSongIndexCache() {
  cache = null;
}
