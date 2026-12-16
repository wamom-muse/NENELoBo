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

test('single: スコア・達成率と難易度のみ表示（レベルなし）', () => {
  const embed = buildSingleResultEmbed(milkCrown);
  assert.equal(embed.title, 'スコア・達成率');
  // 旧データに song_level が残っていても表示しない
  assert.equal(embed.description, '**ミルククラウン・オン・ソーネチカ** ・ APPEND');
  assert.doesNotMatch(embed.description, /Lv\./);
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
  assert.match(embed.fields[0].value, /^APPEND ・ /);
  assert.match(embed.fields[1].value, /^MASTER ・ /);
  assert.doesNotMatch(embed.fields.map(f => f.value).join('\n'), /Lv\./);
});

test('team: 難易度は各行に表示し、見出しは曲名のみ（MASTER/EXPERT混在＋切断）', () => {
  const base = { song_title: 'Calc.', great: 0, good: 0, bad: 0, miss: 0 };
  const embed = buildTeamResultEmbed([
    { ...base, name: 'Alice', song_difficulty: 'MASTER', perfect: 1000, score: 3000 },
    { ...base, name: 'Bob', song_difficulty: 'EXPERT', perfect: 900, score: 2700 },
    { ...base, name: 'Carol', song_difficulty: null, disconnected: true, perfect: 0, score: 0 },
  ]);
  // 同じ曲で難易度が違っても「複数曲」にせず曲名のみ
  assert.equal(embed.description, '**Calc.**');
  assert.match(embed.fields[0].value, /^MASTER ・ \*\*3,000\*\*/);
  assert.match(embed.fields[1].value, /^EXPERT ・ \*\*2,700\*\*/);
  // 切断・null は難易度表示なし
  assert.match(embed.fields[2].value, /^\*\*0\*\*/);
  assert.doesNotMatch(
    embed.fields.map(f => f.value).join('\n'), /Lv\.|難易度不明/);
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
