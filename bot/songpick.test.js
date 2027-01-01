import { test } from 'node:test';
import assert from 'node:assert/strict';
import { promises as fs } from 'fs';
import os from 'os';
import path from 'path';
import {
  buildCatalog,
  filterSongs,
  pickSongs,
  availableCollaborations,
  resolveCollaboration,
  buildSongEmbed,
  formatLevel,
  encodeRerollId,
  decodeRerollId,
  loadCatalog,
} from './songpick.js';

const NOW = 1_800_000_000_000;

function music(id, overrides = {}) {
  return {
    id,
    title: `曲${id}`,
    pronunciation: 'きょく',
    composer: '作曲者',
    publishedAt: NOW - 1000,
    isNewlyWrittenMusic: false,
    secForMusicScoreMaker: 125,
    assetbundleName: `jacket_s_${String(id).padStart(3, '0')}`,
    musicCollaborationId: null,
    ...overrides,
  };
}

function difficulties(id, levels = { expert: 24, master: 29 }, plus = []) {
  return Object.entries(levels).map(([musicDifficulty, playLevel]) => ({
    musicId: id,
    musicDifficulty,
    playLevel,
    isPlus: plus.includes(musicDifficulty),
    totalNoteCount: 1000,
  }));
}

function sampleData() {
  return {
    musics: [
      music(1, { title: '通常曲', isNewlyWrittenMusic: true }),
      music(2, { title: '未公開曲', publishedAt: NOW + 1000 }),
      music(3, { title: '削除曲' }),
      music(4, { title: '期間外限定曲' }),
      music(5, { title: '期間内限定曲', musicCollaborationId: 6 }),
      music(6, { title: 'コラボ曲', musicCollaborationId: 6 }),
      music(7, { title: '期間切れコラボ曲', musicCollaborationId: 99 }),
    ],
    musicDifficulties: [
      ...difficulties(1),
      ...difficulties(2),
      ...difficulties(3),
      ...difficulties(4),
      ...difficulties(5),
      ...difficulties(6, { expert: 26, master: 31, append: 33 }, ['master']),
      ...difficulties(7),
    ],
    musicTags: [
      { musicId: 1, musicTag: 'all' },
      { musicId: 1, musicTag: 'idol' },
      { musicId: 6, musicTag: 'all' },
      { musicId: 6, musicTag: 'vocaloid' },
      { musicId: 6, musicTag: 'street' },
    ],
    musicCollaborations: [
      { id: 6, label: '東方Projectコラボ' },
      { id: 99, label: '終わったコラボ' },
    ],
    limitedTimeMusics: [
      { musicId: 4, startAt: NOW - 2000, endAt: NOW - 1000 },
      { musicId: 5, startAt: NOW - 1000, endAt: NOW + 1000 },
      // 7 はコラボ曲だが期間限定で期間外 → コラボ99は候補ゼロになる
      { musicId: 7, startAt: NOW - 2000, endAt: NOW - 1000 },
    ],
    musicSkip: [3],
    songPronunciation: [{ title: '通常曲', search_phrases: ['つうじ'] }],
  };
}

test('buildCatalog: 未公開・削除曲・期間外限定曲を除外し、期間内は含める', () => {
  const catalog = buildCatalog(sampleData(), NOW);
  assert.deepEqual(catalog.songs.map(s => s.id), [1, 5, 6]);
  assert.equal(catalog.songs[0].phrase, 'つうじ');
  assert.deepEqual(catalog.songs[2].tags, ['vocaloid', 'street']);
});

test('formatLevel: isPlus の難易度だけ + 表記になる', () => {
  const catalog = buildCatalog(sampleData(), NOW);
  const song = catalog.songs.find(s => s.id === 6);
  assert.equal(song.difficulties.master.plus, true);
  assert.equal(song.difficulties.append.plus, false);
  assert.equal(formatLevel(song.difficulties.master), '31+');
  assert.equal(formatLevel(song.difficulties.append), '33');
  assert.equal(formatLevel(null), '');
  // レベル範囲フィルタは数値のまま（31+ は Lv.31 として扱う）
  assert.deepEqual(
    filterSongs(catalog, { difficulty: 'master', levelMax: 31 })
      .map(s => s.id),
    [1, 5, 6]);
});

test('availableCollaborations: 今選べる曲があるコラボだけ返す', () => {
  const catalog = buildCatalog(sampleData(), NOW);
  assert.deepEqual(availableCollaborations(catalog), [
    { id: 6, label: '東方Projectコラボ', count: 2 },
  ]);
});

test('resolveCollaboration: ID・ラベル完全一致・部分一致で引ける', () => {
  const catalog = buildCatalog(sampleData(), NOW);
  assert.equal(resolveCollaboration(catalog, '6').id, 6);
  assert.equal(resolveCollaboration(catalog, '東方Projectコラボ').id, 6);
  assert.equal(resolveCollaboration(catalog, '東方').id, 6);
  assert.equal(resolveCollaboration(catalog, '終わったコラボ'), null);
  assert.equal(resolveCollaboration(catalog, '99'), null);
});

test('filterSongs: 難易度・レベル帯・ユニット・コラボ・書き下ろしで絞る', () => {
  const catalog = buildCatalog(sampleData(), NOW);
  const ids = conditions => filterSongs(catalog, conditions).map(s => s.id);
  assert.deepEqual(ids({ difficulty: 'master' }), [1, 5, 6]);
  assert.deepEqual(ids({ difficulty: 'append' }), [6]);
  assert.deepEqual(ids({ difficulty: 'master', levelMin: 30 }), [6]);
  assert.deepEqual(ids({ difficulty: 'master', levelMax: 29 }), [1, 5]);
  assert.deepEqual(ids({ difficulty: 'master', unit: 'idol' }), [1]);
  assert.deepEqual(ids({ difficulty: 'master', unit: 'vocaloid' }), [6]);
  assert.deepEqual(ids({ difficulty: 'master', collaborationId: 6 }), [5, 6]);
  assert.deepEqual(ids({ difficulty: 'master', newlyWrittenOnly: true }), [1]);
});

test('pickSongs: 重複なしで指定曲数を選ぶ', () => {
  const candidates = [{ id: 1 }, { id: 2 }, { id: 3 }];
  const picked = pickSongs(candidates, 3, () => 0);
  assert.deepEqual(picked.map(s => s.id), [1, 2, 3]);
  assert.equal(pickSongs(candidates, 5, () => 0).length, 3);
});

test('buildSongEmbed: レベル一覧・ノーツ・長さ・ジャケット参照を含む', () => {
  const catalog = buildCatalog(sampleData(), NOW);
  const song = catalog.songs.find(s => s.id === 6);
  const embed = buildSongEmbed(song, { difficulty: 'master' }, 3);
  assert.equal(embed.title, '🎵 コラボ曲');
  assert.match(embed.description, /東方Projectコラボ/);
  const byName = Object.fromEntries(embed.fields.map(f => [f.name, f.value]));
  assert.match(byName['レベル'], /\*\*MASTER 31\+\*\*/);
  assert.match(byName['レベル'], /APPEND 33/);
  assert.equal(byName['MASTER ノーツ'], '1,000');
  assert.equal(byName['長さ'], '約2:05');
  assert.equal(embed.thumbnail.url, 'attachment://jacket_6.png');
  assert.match(embed.footer.text, /候補3曲/);
});

test('reroll customId: 往復できて100文字以内', () => {
  const conditions = {
    difficulty: 'append',
    levelMin: 28,
    levelMax: 32,
    unit: 'school_refusal',
    collaborationId: 14,
    newlyWrittenOnly: true,
  };
  const customId = encodeRerollId(conditions, 5, '123456789012345678');
  assert.ok(customId.length <= 100);
  assert.deepEqual(decodeRerollId(customId), {
    conditions,
    count: 5,
    userId: '123456789012345678',
  });
  assert.equal(decodeRerollId('songpick|bogus||||||1|2'), null);
  assert.equal(decodeRerollId('other'), null);
});

test('loadCatalog: 実ファイルから読み、任意ファイルが無くても動く', async () => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'songpick-'));
  const data = sampleData();
  await fs.writeFile(path.join(dir, 'musics.json'), JSON.stringify(data.musics));
  await fs.writeFile(
    path.join(dir, 'musicDifficulties.json'),
    JSON.stringify(data.musicDifficulties),
  );
  // musicTags 等が無い状態でも、未公開だけ除外されて読める
  const catalog = await loadCatalog(dir, NOW);
  assert.deepEqual(catalog.songs.map(s => s.id), [1, 3, 4, 5, 6, 7]);
});
