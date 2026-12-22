import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  aggregateLabelingRanking,
  buildRankingEmbed,
  labelingWindowDays,
  parseAuditLog,
} from './rankingLogic.js';

const SINCE = new Date('2026-12-15T00:00:00+09:00');
const UNTIL = new Date('2026-12-22T00:00:00+09:00');

function record(user_id, image, at, extra = {}) {
  return {
    at, user_id, username: `user${user_id}`, role: 'member',
    action: 'label_save', image, ...extra,
  };
}

test('aggregateLabelingRanking: 期間フィルタとユニーク化', () => {
  const records = [
    record('111', 'a.png', '2026-12-16T10:00:00+09:00'),
    record('111', 'a.png', '2026-12-17T10:00:00+09:00'), // 同画像の再保存
    record('111', 'b.png', '2026-12-18T10:00:00+09:00'),
    record('222', 'c.png', '2026-12-14T10:00:00+09:00'), // 期間前
    record('222', 'd.png', '2026-12-15T00:00:00+09:00'), // since ちょうどは除外
    record('222', 'e.png', '2026-12-22T00:00:00+09:00'), // until ちょうどは含む
    record('222', 'f.png', '2026-12-23T10:00:00+09:00'), // 期間後
  ];
  const top = aggregateLabelingRanking(records, { since: SINCE, until: UNTIL });
  assert.deepEqual(top, [
    { user_id: '111', count: 2 },
    { user_id: '222', count: 1 },
  ]);
});

test('aggregateLabelingRanking: owner/internal と label_save 以外を除外', () => {
  const records = [
    record('999', 'a.png', '2026-12-16T10:00:00+09:00', { role: 'owner' }),
    record('888', 'b.png', '2026-12-16T10:00:00+09:00', { role: 'internal' }),
    record('111', 'c.png', '2026-12-16T10:00:00+09:00',
      { action: 'not_result_report' }),
    record('111', 'd.png', '2026-12-16T10:00:00+09:00'),
    record(null, 'e.png', '2026-12-16T10:00:00+09:00'),
  ];
  const top = aggregateLabelingRanking(records, { since: SINCE, until: UNTIL });
  assert.deepEqual(top, [{ user_id: '111', count: 1 }]);
});

test('aggregateLabelingRanking: 上位5件まで', () => {
  const records = [];
  for (let user = 1; user <= 7; user += 1) {
    for (let i = 0; i < user; i += 1) {
      records.push(record(String(user), `img${user}-${i}.png`,
        '2026-12-16T10:00:00+09:00'));
    }
  }
  const top = aggregateLabelingRanking(records, { since: SINCE, until: UNTIL });
  assert.equal(top.length, 5);
  assert.deepEqual(top[0], { user_id: '7', count: 7 });
  assert.deepEqual(top[4], { user_id: '3', count: 3 });
});

test('parseAuditLog: 壊れた行を読み飛ばす', () => {
  const text = [
    JSON.stringify(record('111', 'a.png', '2026-12-16T10:00:00+09:00')),
    '{broken json',
    '',
    JSON.stringify(record('222', 'b.png', '2026-12-16T10:00:00+09:00')),
  ].join('\n');
  assert.equal(parseAuditLog(text).length, 2);
  assert.deepEqual(parseAuditLog(''), []);
  assert.deepEqual(parseAuditLog(null), []);
});

test('labelingWindowDays: table名から遡及窓を決める', () => {
  assert.equal(labelingWindowDays('daily_cache'), 1);
  assert.equal(labelingWindowDays('weekly_cache'), 7);
  assert.equal(labelingWindowDays('monthly_cache'), 31);
  assert.equal(labelingWindowDays('yearly_cache'), 366);
  assert.equal(labelingWindowDays('unknown'), 7);
});

test('buildRankingEmbed: ラベリング部門フィールド', () => {
  const data = { topText: [], topVoice: [], topTotal: [] };
  const embed = buildRankingEmbed('週間', data, [
    { user_id: '111', count: 12 },
    { user_id: '222', count: 3 },
  ]);
  const field = embed.fields.find((f) => f.name.includes('ラベリング'));
  assert.ok(field);
  assert.equal(field.name, '🏷️ ラベリング部門');
  assert.match(field.value, /\*\*1\.\*\* <@111> : \*\*12件\*\*/);
  assert.match(field.value, /\*\*2\.\*\* <@222> : \*\*3件\*\*/);

  const empty = buildRankingEmbed('週間', data, []);
  assert.equal(
    empty.fields.find((f) => f.name.includes('ラベリング')).value,
    '［該当者なし］');

  // labelingTop 未指定（旧呼び出し）ではフィールドを足さない
  const legacy = buildRankingEmbed('週間', data);
  assert.equal(legacy.fields.length, 3);
});
