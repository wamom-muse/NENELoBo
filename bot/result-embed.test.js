import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  buildSingleResultEmbed,
  buildTeamResultEmbed,
  buildMedleyResultEmbed,
} from './result-embed.js';

const milkCrown = {
  perfect: 1486, great: 4, good: 0, bad: 0, miss: 5, score: 4466,
  song_title: 'ミルククラウン・オン・ソーネチカ',
  song_difficulty: 'APPEND', song_level: 31,
};

test('single: スコア・達成率と APPEND の + 表記', () => {
  const embed = buildSingleResultEmbed(milkCrown);
  assert.equal(embed.title, 'スコア・達成率');
  assert.equal(embed.description, '**ミルククラウン・オン・ソーネチカ** ・ APPEND Lv.31+');
  const byName = Object.fromEntries(embed.fields.map(f => [f.name, f.value]));
  assert.match(byName.PERFECT, /\*\*1,486\*\*（99\.4%）/);
  assert.match(byName.SCORE, /\*\*4,466\*\* \/ 4,485\n99\.58%/);
  assert.match(byName.RATE, /\*\*99\.61%\*\*/);
  assert.equal(byName.NOTES, '**1,495**');
});

test('single: 曲名・難易度不明でも落ちない', () => {
  const embed = buildSingleResultEmbed({
    perfect: 10, great: 0, good: 0, bad: 0, miss: 0,
    song_title: null, song_difficulty: null, song_level: null,
  });
  assert.equal(embed.description, '**曲名不明** ・ 難易度不明');
});

test('team: スコア順に順位付けし、同点は同率', () => {
  const ap = { ...milkCrown, perfect: 1495, great: 0, miss: 0, score: 4485 };
  const embed = buildTeamResultEmbed([milkCrown, ap, { ...milkCrown }]);
  assert.deepEqual(
    embed.fields.map(f => f.name),
    ['1位 Player_2', '2位 Player_1', '2位 Player_3（同率）'],
  );
});

test('medley: 合計達成率は総ノーツ加重', () => {
  const embed = buildMedleyResultEmbed([
    milkCrown,
    {
      perfect: 1240, great: 18, good: 2, bad: 0, miss: 1,
      song_title: '熱異常', song_difficulty: 'MASTER', song_level: 32,
    },
  ]);
  assert.equal(embed.title, '2曲メドレースコア');
  // 合計 8224 / RATE 99.59%（単純平均 99.585% とは別計算）
  assert.match(embed.description, /合計 \*\*8,224\*\* ・ RATE \*\*99\.59%\*\*/);
  assert.equal(embed.fields.length, 2);
});

test('team: 名前があれば順位表示に使う', () => {
  const embed = buildTeamResultEmbed([
    { ...milkCrown, name: 'わもむ?' },
    { ...milkCrown, name: 'セカイのにゃんこ', perfect: 1400, score: 4200 },
  ]);
  assert.deepEqual(
    embed.fields.map(f => f.name),
    ['1位 わもむ?', '2位 セカイのにゃんこ'],
  );
});
