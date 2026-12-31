import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  aggregateLabelingRanking,
  buildRankingEmbed,
  cronMatchesJst,
  jstParts,
  labelingWindowDays,
  nextCronRunJst,
  parseAuditLog,
} from './rankingLogic.js';

function parsed(cron) {
  const [minute, hour, day, month, dayOfWeek] = cron.split(' ')
    .map((part) => (part === '*' ? '*' : Number(part)));
  return { minute, hour, day, month, dayOfWeek };
}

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

test('cronMatchesJst: 日間8:01 JSTはUTC前日23:01に一致する', () => {
  const daily = parsed('1 8 * * *');
  // 2026-12-31 08:01 JST = 2026-12-30 23:01 UTC（コンテナ時刻）
  assert.equal(cronMatchesJst(daily, new Date('2026-12-30T23:01:00Z')), true);
  // 旧挙動で投稿されていた17:01 JSTには一致しない
  assert.equal(cronMatchesJst(daily, new Date('2026-12-31T08:01:00Z')), false);
  assert.deepEqual(jstParts(new Date('2026-12-30T23:01:00Z')), {
    year: 2026, month: 12, date: 31, dayOfWeek: 4, hour: 8, minute: 1,
  });
});

test('cronMatchesJst: 年境界 12月31日23:55 JST', () => {
  const yearly = parsed('55 23 31 12 *');
  assert.equal(cronMatchesJst(yearly, new Date('2026-12-31T14:55:00Z')), true);
  // 翌年1月1日0:55 JST（UTC 12月31日15:55）には一致しない
  assert.equal(cronMatchesJst(yearly, new Date('2026-12-31T15:55:00Z')), false);
  // 12月30日23:55 JSTにも一致しない
  assert.equal(cronMatchesJst(yearly, new Date('2026-12-30T14:55:00Z')), false);
});

test('cronMatchesJst: 月境界 1日8:02 JSTと曜日境界 金曜17:01 JST', () => {
  const monthly = parsed('2 8 1 * *');
  // 2027-01-01 08:02 JST = 2026-12-31 23:02 UTC（月も年もUTCとずれる）
  assert.equal(cronMatchesJst(monthly, new Date('2026-12-31T23:02:00Z')), true);
  assert.equal(cronMatchesJst(monthly, new Date('2027-01-01T08:02:00Z')), false);

  const weekly = parsed('1 17 * * 5');
  // 2027-01-01は金曜。17:01 JST = 08:01 UTC
  assert.equal(cronMatchesJst(weekly, new Date('2027-01-01T08:01:00Z')), true);
  // 土曜17:01 JSTには一致しない
  assert.equal(cronMatchesJst(weekly, new Date('2027-01-02T08:01:00Z')), false);
});

test('nextCronRunJst: 次回時刻をJST基準で返す', () => {
  // 日間: 2026-12-31 17:17 JST時点で次は翌日8:01 JST
  assert.equal(
    nextCronRunJst(parsed('1 8 * * *'), new Date('2026-12-31T08:17:00Z'))
      .toISOString(),
    '2026-12-31T23:01:00.000Z');
  // 年間: 2026-12-31 17:17 JST時点で次は同日23:55 JST
  assert.equal(
    nextCronRunJst(parsed('55 23 31 12 *'), new Date('2026-12-31T08:17:00Z'))
      .toISOString(),
    '2026-12-31T14:55:00.000Z');
  // 年間を過ぎたら翌年
  assert.equal(
    nextCronRunJst(parsed('55 23 31 12 *'), new Date('2026-12-31T15:00:00Z'))
      .toISOString(),
    '2027-12-31T14:55:00.000Z');
  // 週間: 木曜17:17 JST時点で次は金曜17:01 JST
  assert.equal(
    nextCronRunJst(parsed('1 17 * * 5'), new Date('2026-12-31T08:17:00Z'))
      .toISOString(),
    '2027-01-01T08:01:00.000Z');
  // 月間: 12月31日時点で次は1月1日8:02 JST
  assert.equal(
    nextCronRunJst(parsed('2 8 1 * *'), new Date('2026-12-31T08:17:00Z'))
      .toISOString(),
    '2026-12-31T23:02:00.000Z');
  assert.equal(nextCronRunJst(null, new Date()), null);
});
