import assert from 'node:assert/strict';
import test from 'node:test';
import { buildSongIndex, resolveSong } from './master.js';

const musics = [
  { id: 1, title: '既存曲', publishedAt: 1000 },
  { id: 2, title: '新曲 テスト', publishedAt: 9999999999999 },
  { id: 3, title: 'APPENDなし曲', publishedAt: 2000 },
];
const difficulties = [
  { musicId: 1, musicDifficulty: 'master', playLevel: 30, totalNoteCount: 1000 },
  { musicId: 2, musicDifficulty: 'easy', playLevel: 5, totalNoteCount: 100 },
  { musicId: 2, musicDifficulty: 'master', playLevel: 31, totalNoteCount: 1100 },
  { musicId: 2, musicDifficulty: 'append', playLevel: 32, totalNoteCount: 1200 },
  { musicId: 3, musicDifficulty: 'master', playLevel: 28, totalNoteCount: 900 },
];

test('未公開曲も解決でき、難易度と総ノーツ数が付く', () => {
  const index = buildSongIndex(musics, difficulties);
  const song = resolveSong(index, '新曲 テスト');
  assert.equal(song.id, 2);
  assert.equal(song.publishedAt, 9999999999999);
  assert.equal(song.difficulties.MASTER.totalNotes, 1100);
  assert.equal(song.difficulties.APPEND.level, 32);
});

test('空白の表記揺れは正規化一致で解決する', () => {
  const index = buildSongIndex(musics, difficulties);
  assert.equal(resolveSong(index, '新曲テスト').id, 2);
});

test('マスターに無い曲はnull（保留・再試行対象）', () => {
  const index = buildSongIndex(musics, difficulties);
  assert.equal(resolveSong(index, 'まだ無い曲'), null);
});

test('APPENDが無い曲は難易度が欠けたまま解決する', () => {
  const index = buildSongIndex(musics, difficulties);
  const song = resolveSong(index, 'APPENDなし曲');
  assert.equal(song.difficulties.APPEND, undefined);
  assert.equal(song.difficulties.MASTER.totalNotes, 900);
});
