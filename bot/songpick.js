// /songpick の選曲ロジック。
// データは assetdata-downloader が /app/assets に置くマスターデータJSON
// （musics / musicDifficulties / musicTags / musicCollaborations /
//   limitedTimeMusics）と、削除曲用の music_skip.json、
// song-pronu が生成する song_pronunciation.json（フレーズ表示用・任意）。
// Discord には依存しない純粋ロジックとして切り出し、テスト可能にしている。

import { promises as fs } from 'fs';
import path from 'path';

export const ASSETS_DIR = process.env.SONGPICK_ASSETS_DIR || '/app/assets';

export const DIFFICULTIES = ['easy', 'normal', 'hard', 'expert', 'master', 'append'];
export const DIFFICULTY_LABELS = {
  easy: 'EASY', normal: 'NORMAL', hard: 'HARD',
  expert: 'EXPERT', master: 'MASTER', append: 'APPEND',
};

// musicTags.json のタグ → 表示名
export const UNIT_LABELS = {
  light_music_club: 'Leo/need',
  idol: 'MORE MORE JUMP！',
  street: 'Vivid BAD SQUAD',
  theme_park: 'ワンダーランズ×ショウタイム',
  school_refusal: '25時、ナイトコードで。',
  vocaloid: 'バーチャル・シンガー',
  other: 'その他',
};

const UNIT_COLORS = {
  light_music_club: 0x4455dd,
  idol: 0x88dd44,
  street: 0xee1166,
  theme_park: 0xff9900,
  school_refusal: 0x884499,
  vocaloid: 0x33ccbb,
  other: 0x888888,
};

const REQUIRED_FILES = ['musics.json', 'musicDifficulties.json'];
const OPTIONAL_FILES = [
  'musicTags.json',
  'musicCollaborations.json',
  'limitedTimeMusics.json',
  'music_skip.json',
  'song_pronunciation.json',
];

// --- カタログ構築（純粋関数） ---

// 公開期間外の期間限定曲ID集合。複数期間ある場合はどれか1つでも期間内なら含める。
export function limitedTimeExcludedIds(entries, nowMs) {
  const periodsByMusic = new Map();
  if (!Array.isArray(entries)) return new Set();
  for (const entry of entries) {
    if (!entry || typeof entry !== 'object') continue;
    const { musicId, startAt, endAt } = entry;
    if (!Number.isInteger(musicId)) continue;
    if (typeof startAt !== 'number' || typeof endAt !== 'number') continue;
    if (!periodsByMusic.has(musicId)) periodsByMusic.set(musicId, []);
    periodsByMusic.get(musicId).push([startAt, endAt]);
  }
  const excluded = new Set();
  for (const [musicId, periods] of periodsByMusic) {
    if (!periods.some(([startAt, endAt]) => startAt <= nowMs && nowMs <= endAt)) {
      excluded.add(musicId);
    }
  }
  return excluded;
}

// マスターデータ一式から「今選べる曲」のカタログを作る。
// data: { musics, musicDifficulties, musicTags?, musicCollaborations?,
//         limitedTimeMusics?, musicSkip?, songPronunciation? }
export function buildCatalog(data, nowMs = Date.now()) {
  const tagsByMusic = new Map();
  for (const tag of data.musicTags ?? []) {
    if (!tag || tag.musicTag === 'all') continue;
    if (!tagsByMusic.has(tag.musicId)) tagsByMusic.set(tag.musicId, []);
    tagsByMusic.get(tag.musicId).push(tag.musicTag);
  }

  const difficultiesByMusic = new Map();
  for (const diff of data.musicDifficulties ?? []) {
    if (!diff) continue;
    if (!difficultiesByMusic.has(diff.musicId)) {
      difficultiesByMusic.set(diff.musicId, {});
    }
    difficultiesByMusic.get(diff.musicId)[diff.musicDifficulty] = {
      level: diff.playLevel,
      plus: diff.isPlus === true,
      notes: diff.totalNoteCount,
    };
  }

  const collaborationLabels = new Map(
    (data.musicCollaborations ?? []).map(c => [c.id, c.label]),
  );

  const phraseByTitle = new Map();
  for (const song of data.songPronunciation ?? []) {
    const phrase = song?.search_phrases?.[0];
    if (song?.title && phrase) phraseByTitle.set(song.title, phrase);
  }

  const skipIds = new Set(Array.isArray(data.musicSkip) ? data.musicSkip : []);
  const limitedExcluded = limitedTimeExcludedIds(data.limitedTimeMusics, nowMs);

  const songs = [];
  for (const music of data.musics ?? []) {
    if (!music || !Number.isInteger(music.id)) continue;
    if (typeof music.publishedAt === 'number' && music.publishedAt > nowMs) continue;
    if (skipIds.has(music.id)) continue; // 削除曲（マスターデータに印が無い）
    if (limitedExcluded.has(music.id)) continue; // 期間限定・期間外
    const difficulties = difficultiesByMusic.get(music.id) ?? {};
    if (Object.keys(difficulties).length === 0) continue;
    songs.push({
      id: music.id,
      title: music.title,
      phrase: phraseByTitle.get(music.title) ?? null,
      composer: music.composer ?? null,
      newlyWritten: music.isNewlyWrittenMusic === true,
      sec: typeof music.secForMusicScoreMaker === 'number'
        ? music.secForMusicScoreMaker
        : null,
      jacket: music.assetbundleName ?? null,
      tags: tagsByMusic.get(music.id) ?? [],
      collaborationId: music.musicCollaborationId ?? null,
      collaborationLabel: collaborationLabels.get(music.musicCollaborationId) ?? null,
      difficulties,
    });
  }

  return { songs, collaborationLabels };
}

// 今選べる曲が1曲以上あるコラボだけを返す（期間切れコラボは出さない）。
export function availableCollaborations(catalog) {
  const counts = new Map();
  for (const song of catalog.songs) {
    if (song.collaborationId == null) continue;
    counts.set(song.collaborationId, (counts.get(song.collaborationId) ?? 0) + 1);
  }
  return [...counts.entries()]
    .map(([id, count]) => ({
      id,
      label: catalog.collaborationLabels.get(id) ?? `コラボ${id}`,
      count,
    }))
    .sort((a, b) => a.id - b.id);
}

// --- 絞り込みと抽選 ---

// conditions: { difficulty, levelMin?, levelMax?, unit?, collaborationId?,
//               newlyWrittenOnly? }
export function filterSongs(catalog, conditions) {
  const difficulty = conditions.difficulty ?? 'master';
  return catalog.songs.filter(song => {
    const entry = song.difficulties[difficulty];
    if (!entry) return false;
    if (conditions.levelMin != null && entry.level < conditions.levelMin) return false;
    if (conditions.levelMax != null && entry.level > conditions.levelMax) return false;
    if (conditions.unit && !song.tags.includes(conditions.unit)) return false;
    if (conditions.collaborationId != null
      && song.collaborationId !== conditions.collaborationId) return false;
    if (conditions.newlyWrittenOnly && !song.newlyWritten) return false;
    return true;
  });
}

export function pickSongs(candidates, count, rng = Math.random) {
  const pool = [...candidates];
  const picked = [];
  const n = Math.min(count, pool.length);
  for (let i = 0; i < n; i++) {
    const index = Math.floor(rng() * pool.length);
    picked.push(pool.splice(index, 1)[0]);
  }
  return picked;
}

// コラボ指定の解決。オートコンプリート経由ならID文字列、
// 手入力ならラベルの完全一致→部分一致で引く。見つからなければ null。
export function resolveCollaboration(catalog, input) {
  if (input == null || input === '') return null;
  const available = availableCollaborations(catalog);
  const asId = Number(input);
  if (Number.isInteger(asId)) {
    return available.find(c => c.id === asId) ?? null;
  }
  return available.find(c => c.label === input)
    ?? available.find(c => c.label.includes(input))
    ?? null;
}

// --- 表示 ---

// 難易度エントリのレベル表示（例: 29 / 29+）。数値計算には level を使う。
export function formatLevel(entry) {
  if (!entry || entry.level == null) return '';
  return `${entry.level}${entry.plus ? '+' : ''}`;
}

export function formatSec(sec) {
  if (sec == null) return null;
  const minutes = Math.floor(sec / 60);
  const seconds = Math.round(sec % 60);
  return `${minutes}:${String(seconds).padStart(2, '0')}`;
}

export function describeConditions(conditions) {
  const parts = [DIFFICULTY_LABELS[conditions.difficulty ?? 'master']];
  if (conditions.levelMin != null && conditions.levelMax != null) {
    parts.push(conditions.levelMin === conditions.levelMax
      ? `Lv.${conditions.levelMin}`
      : `Lv.${conditions.levelMin}〜${conditions.levelMax}`);
  } else if (conditions.levelMin != null) {
    parts.push(`Lv.${conditions.levelMin}以上`);
  } else if (conditions.levelMax != null) {
    parts.push(`Lv.${conditions.levelMax}以下`);
  }
  if (conditions.unit) parts.push(UNIT_LABELS[conditions.unit] ?? conditions.unit);
  if (conditions.collaborationLabel) parts.push(conditions.collaborationLabel);
  if (conditions.newlyWrittenOnly) parts.push('書き下ろし');
  return parts.join(' / ');
}

// Discord Embed のプレーンオブジェクトを作る。ジャケットは添付ファイル参照。
export function buildSongEmbed(song, conditions, candidateCount) {
  const difficulty = conditions.difficulty ?? 'master';
  const entry = song.difficulties[difficulty];

  const descriptionParts = [];
  if (song.phrase) descriptionParts.push(song.phrase);
  if (song.composer) descriptionParts.push(`作曲: ${song.composer}`);
  if (song.newlyWritten) descriptionParts.push('書き下ろし');
  if (song.collaborationLabel) descriptionParts.push(song.collaborationLabel);
  const unitNames = song.tags
    .map(tag => UNIT_LABELS[tag])
    .filter(Boolean);
  if (unitNames.length) descriptionParts.push(unitNames.join('・'));

  const levelText = DIFFICULTIES
    .filter(d => song.difficulties[d])
    .map(d => {
      const text = `${DIFFICULTY_LABELS[d]} ${formatLevel(song.difficulties[d])}`;
      return d === difficulty ? `**${text}**` : text;
    })
    .join(' / ');

  const fields = [{ name: 'レベル', value: levelText, inline: false }];
  if (entry) {
    fields.push({
      name: `${DIFFICULTY_LABELS[difficulty]} ノーツ`,
      value: entry.notes.toLocaleString('ja-JP'),
      inline: true,
    });
  }
  const length = formatSec(song.sec);
  if (length) fields.push({ name: '長さ', value: `約${length}`, inline: true });

  const embed = {
    title: `🎵 ${song.title}`,
    description: descriptionParts.join('\n'),
    color: UNIT_COLORS[song.tags.find(tag => UNIT_COLORS[tag])] ?? 0x33ccbb,
    fields,
    footer: {
      text: `${describeConditions(conditions)}・候補${candidateCount}曲から選曲`,
    },
  };
  if (song.jacket) {
    embed.thumbnail = { url: `attachment://jacket_${song.id}.png` };
  }
  return embed;
}

// --- 引き直しボタンの customId（100文字制限に収める短縮形式） ---

export function encodeRerollId(conditions, count, userId) {
  const parts = [
    'songpick',
    conditions.difficulty ?? 'master',
    conditions.levelMin ?? '',
    conditions.levelMax ?? '',
    conditions.unit ?? '',
    conditions.collaborationId ?? '',
    conditions.newlyWrittenOnly ? '1' : '',
    count,
    userId,
  ];
  return parts.join('|');
}

export function decodeRerollId(customId) {
  const parts = String(customId).split('|');
  if (parts.length !== 9 || parts[0] !== 'songpick') return null;
  const [, difficulty, levelMin, levelMax, unit, collaborationId, newly, count, userId] = parts;
  if (!DIFFICULTIES.includes(difficulty)) return null;
  const toIntOrNull = value => (value === '' ? null : Number.parseInt(value, 10));
  const conditions = {
    difficulty,
    levelMin: toIntOrNull(levelMin),
    levelMax: toIntOrNull(levelMax),
    unit: unit === '' ? null : unit,
    collaborationId: toIntOrNull(collaborationId),
    newlyWrittenOnly: newly === '1',
  };
  if ([conditions.levelMin, conditions.levelMax, conditions.collaborationId]
    .some(value => value != null && !Number.isInteger(value))) {
    return null;
  }
  const parsedCount = Number.parseInt(count, 10);
  if (!Number.isInteger(parsedCount) || parsedCount < 1) return null;
  return { conditions, count: parsedCount, userId };
}

// --- ファイル読み込みとキャッシュ ---

let cache = null; // { mtimes: Map<string, number|null>, catalog }

async function readJsonIfExists(filePath) {
  try {
    return JSON.parse(await fs.readFile(filePath, 'utf-8'));
  } catch {
    return null;
  }
}

// assets のJSON群を読み、カタログを返す。ファイルの更新時刻が変わったときだけ
// 読み直す。ダウンローダーの書き込み途中で壊れたJSONを掴んだ場合は、
// 前回の正常なカタログを使い続ける。
export async function loadCatalog(assetsDir = ASSETS_DIR, nowMs = Date.now()) {
  const fileNames = [...REQUIRED_FILES, ...OPTIONAL_FILES];
  const mtimes = new Map();
  for (const fileName of fileNames) {
    try {
      const stat = await fs.stat(path.join(assetsDir, fileName));
      mtimes.set(fileName, stat.mtimeMs);
    } catch {
      mtimes.set(fileName, null);
    }
  }

  // 期間限定曲の開始・終了をまたいだ場合に備え、1時間で作り直す
  const unchanged = cache
    && nowMs - cache.builtAtMs < 60 * 60 * 1000
    && fileNames.every(name => cache.mtimes.get(name) === mtimes.get(name));
  if (unchanged) return cache.catalog;

  const data = {};
  for (const fileName of fileNames) {
    const key = {
      'musics.json': 'musics',
      'musicDifficulties.json': 'musicDifficulties',
      'musicTags.json': 'musicTags',
      'musicCollaborations.json': 'musicCollaborations',
      'limitedTimeMusics.json': 'limitedTimeMusics',
      'music_skip.json': 'musicSkip',
      'song_pronunciation.json': 'songPronunciation',
    }[fileName];
    data[key] = await readJsonIfExists(path.join(assetsDir, fileName));
  }

  if (!Array.isArray(data.musics) || !Array.isArray(data.musicDifficulties)) {
    if (cache) return cache.catalog;
    throw new Error('楽曲データ（musics.json / musicDifficulties.json）が読めません');
  }

  const catalog = buildCatalog(data, nowMs);
  cache = { mtimes, catalog, builtAtMs: nowMs };
  return catalog;
}

export function jacketPath(song, assetsDir = ASSETS_DIR) {
  if (!song.jacket) return null;
  return path.join(assetsDir, 'jackets', `${song.jacket}.png`);
}
