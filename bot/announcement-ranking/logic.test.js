import assert from 'node:assert/strict';
import test from 'node:test';
import {
  aggregateRanking,
  difficultyPoints,
  formatRankingMessage,
  parseSongAnnouncementTitle,
  rankingPeriod,
} from './logic.js';

test('楽曲追加タイトルから曲名を取り出す', () => {
  assert.equal(parseSongAnnouncementTitle('楽曲「テスト曲」追加！'), 'テスト曲');
  assert.equal(
    parseSongAnnouncementTitle('楽曲「a」b」追加！'),
    'a」b',
  );
  assert.equal(parseSongAnnouncementTitle('イベント「x」開催！'), null);
  assert.equal(parseSongAnnouncementTitle('楽曲「」追加！'), null);
});

test('期間は公開日から数えて7日目の23:59 JSTまで', () => {
  // 2026-12-27 15:00 JST = 06:00 UTC
  const published = Date.UTC(2026, 11, 27, 6, 0, 0);
  const period = rankingPeriod(published);
  assert.equal(period.startMs, published);
  // 2027-01-02 23:59:59.999 JST = 14:59:59.999 UTC
  assert.equal(period.endMs, Date.UTC(2027, 0, 2, 14, 59, 59, 999));
});

test('点数は達成率＋AP2点・FC1点', () => {
  const ap = difficultyPoints(
    { perfect: 100, great: 0, good: 0, bad: 0, miss: 0 }, 100);
  assert.equal(ap.rate, 101);
  assert.equal(ap.points, 103);
  const fc = difficultyPoints(
    { perfect: 99, great: 1, good: 0, bad: 0, miss: 0 }, 100);
  assert.equal(fc.ap, false);
  assert.equal(fc.fc, true);
  assert.ok(Math.abs(fc.points - (100.7475 + 1)) < 1e-9);
});

function makeRanking() {
  const difficulties = {};
  for (const d of ['EASY', 'NORMAL', 'HARD', 'EXPERT', 'MASTER', 'APPEND']) {
    difficulties[d] = { level: 30, totalNotes: 100 };
  }
  return {
    guildId: 'g1',
    channelId: 'c1',
    songTitle: 'テスト曲',
    startMs: 1000,
    endMs: 100000,
    difficulties,
  };
}

function entry(userId, difficulty, counts, postedMs, overrides = {}) {
  return {
    key: `img:${userId}-${difficulty}-${postedMs}.png`,
    kind: 'solo',
    song_title: 'テスト曲',
    image_name: `${userId}-${difficulty}-${postedMs}.png`,
    players: [{ difficulty, ...counts }],
    records: [{
      author_id: userId,
      guild_id: 'g1',
      channel_id: 'c1',
      posted_at: new Date(postedMs).toISOString(),
      original_message_id: `m-${userId}-${postedMs}`,
      message_id: `r-${userId}-${postedMs}`,
    }],
    ...overrides,
  };
}

const AP = { perfect: 100, great: 0, good: 0, bad: 0, miss: 0 };
const ALL = ['EASY', 'NORMAL', 'HARD', 'EXPERT', 'MASTER', 'APPEND'];

test('全難易度APは全員1位で達成順に並ぶ', () => {
  const ranking = makeRanking();
  const entries = [];
  // user-b が先に全AP、user-a が後に全AP
  ALL.forEach((d, i) => entries.push(entry('user-b', d, AP, 2000 + i)));
  ALL.forEach((d, i) => entries.push(entry('user-a', d, AP, 5000 + i)));
  entries.push(entry('user-c', 'MASTER', AP, 3000));
  const rows = aggregateRanking(entries, ranking);
  assert.deepEqual(
    rows.map((r) => [r.rank, r.userId]),
    [[1, 'user-b'], [1, 'user-a'], [2, 'user-c']],
  );
  assert.equal(rows[0].points, 618);
});

test('自己ベストだけが残り、同点は同順位になる', () => {
  const ranking = makeRanking();
  const weak = { perfect: 90, great: 10, good: 0, bad: 0, miss: 0 };
  const entries = [
    entry('u1', 'MASTER', AP, 2000),
    entry('u1', 'MASTER', weak, 3000),
    entry('u2', 'MASTER', AP, 4000),
  ];
  const rows = aggregateRanking(entries, ranking);
  assert.equal(rows.length, 2);
  assert.equal(rows[0].rank, 1);
  assert.equal(rows[1].rank, 1);
  assert.equal(rows[0].userId, 'u1');
});

test('対象外形式・整合性NG・期間外・別チャンネルは入らない', () => {
  const ranking = makeRanking();
  const entries = [
    entry('u1', 'MASTER', AP, 2000, { kind: 'multi' }),
    entry('u2', 'MASTER', { ...AP, perfect: 99 }, 2000),
    entry('u3', 'MASTER', AP, 999999),
    entry('u4', 'MASTER', AP, 2000, {
      records: [{
        author_id: 'u4', guild_id: 'g1', channel_id: 'other',
        posted_at: new Date(2000).toISOString(),
      }],
    }),
    entry('u5', 'MASTER', AP, 2000, { kind: 'medley' }),
  ];
  const rows = aggregateRanking(entries, ranking);
  assert.deepEqual(rows.map((r) => r.userId), ['u5']);
});

test('同じ画像の再投稿は重複排除され、最初の投稿で判定する', () => {
  const ranking = makeRanking();
  const first = entry('u1', 'MASTER', AP, 2000);
  const repost = entry('u2', 'MASTER', AP, 3000, {
    key: first.key,
    image_name: first.image_name,
  });
  const rows = aggregateRanking([repost, first], ranking);
  assert.deepEqual(rows.map((r) => r.userId), ['u1']);
});

test('管理者除外はメッセージIDとキーで効く', () => {
  const ranking = makeRanking();
  const e1 = entry('u1', 'MASTER', AP, 2000);
  const e2 = entry('u2', 'MASTER', AP, 3000);
  const rows = aggregateRanking([e1, e2], ranking, {
    keys: [],
    messageIds: ['m-u1-2000'],
  });
  assert.deepEqual(rows.map((r) => r.userId), ['u2']);
});

test('ランキング表示は2000文字以内で内訳を含む', () => {
  const ranking = makeRanking();
  const entries = [];
  for (let i = 0; i < 30; i += 1) {
    entries.push(entry(`user-${i}`, 'MASTER', AP, 2000 + i));
  }
  const rows = aggregateRanking(entries, ranking);
  const text = formatRankingMessage(ranking, rows);
  assert.ok(text.length <= 2000);
  assert.match(text, /618点満点/);
  assert.match(text, /M:AP/);
  assert.match(text, /ほか10人/);
});
