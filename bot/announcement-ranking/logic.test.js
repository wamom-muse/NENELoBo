import assert from 'node:assert/strict';
import test from 'node:test';
import {
  aggregateRanking,
  bandRatio,
  difficultyCap,
  difficultyPoints,
  fallbackDisplayName,
  maxPoints,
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

test('脱退済み表示名はIDハッシュで安定している', () => {
  // dashboard 側 best_ledger.fallback_display_name と同じ値
  assert.equal(
    fallbackDisplayName('111111111111111111'), 'セカイの住人#2698');
  assert.equal(
    fallbackDisplayName('111111111111111111'),
    fallbackDisplayName('111111111111111111'));
  assert.notEqual(
    fallbackDisplayName('111111111111111111'),
    fallbackDisplayName('222222222222222222'));
});

test('期間は公開日から数えて7日目の23:59 JSTまで', () => {
  // 2026-12-27 15:00 JST = 06:00 UTC
  const published = Date.UTC(2026, 11, 27, 6, 0, 0);
  const period = rankingPeriod(published);
  assert.equal(period.startMs, published);
  // 2027-01-02 23:59:59.999 JST = 14:59:59.999 UTC
  assert.equal(period.endMs, Date.UTC(2027, 0, 2, 14, 59, 59, 999));
});

test('点数は枠（レベル^1.5÷4）×帯の割合', () => {
  const cap30 = difficultyCap(30);
  assert.ok(Math.abs(cap30 - 41.0792) < 1e-3);
  const ap = difficultyPoints(
    { perfect: 100, great: 0, good: 0, bad: 0, miss: 0 }, 100, 30);
  assert.equal(ap.rate, 101);
  assert.equal(ap.points, cap30);
  const fc = difficultyPoints(
    { perfect: 99, great: 1, good: 0, bad: 0, miss: 0 }, 100, 30);
  assert.equal(fc.ap, false);
  assert.equal(fc.fc, true);
  // 達成率100.7475 → FC帯 75% + 20%×(2.7475/3)
  assert.ok(Math.abs(fc.points - cap30 * (0.75 + 0.20 * 2.7475 / 3)) < 1e-9);
  const clear = difficultyPoints(
    { perfect: 99, great: 0, good: 0, bad: 0, miss: 1 }, 100, 30);
  assert.equal(clear.fc, false);
  // 達成率99.99 → クリア帯 15% + 10%×(4.99/6)
  assert.ok(Math.abs(clear.points - cap30 * (0.15 + 0.10 * 4.99 / 6)) < 1e-6);
  // 帯の端はクランプされる
  assert.equal(bandRatio(101, true, true), 1);
  assert.equal(bandRatio(90, false, true), 0.75);
  assert.equal(bandRatio(101, false, true), 0.95);
  assert.equal(bandRatio(80, false, false), 0.15);
  assert.equal(bandRatio(101, false, false), 0.25);
  // レベル不明では点数を出さない
  assert.equal(difficultyPoints(
    { perfect: 100, great: 0, good: 0, bad: 0, miss: 0 }, 100, null), null);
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
  assert.ok(Math.abs(rows[0].points - 6 * difficultyCap(30)) < 1e-9);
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
  assert.match(text, /246\.5点満点/);
  assert.match(text, /M:AP/);
  assert.match(text, /ほか10人/);
});

import {
  boardDescription,
  boardDisplayRows,
  buildBoardPayload,
  buildMyRankPayload,
  difficultySegments,
  formatBoardFallback,
  formatMyRank,
  formatNewSongXpNotice,
  formatReminderNotice,
  formatStartNotice,
  remainingLabel,
} from './logic.js';

test('ボードpayloadは1〜3位が大きい行、4〜5位が小さい行でセグメント付き', () => {
  const ranking = makeRanking();
  const entries = [];
  // user-0: 全AP、user-1..11: MASTER APのみ（同順位）
  ALL.forEach((d, i) => entries.push(entry('user-0', d, AP, 2000 + i)));
  for (let i = 1; i < 12; i += 1) {
    entries.push(entry(`user-${i}`, 'MASTER', AP, 3000 + i));
  }
  const rows = aggregateRanking(entries, ranking);
  const names = new Map(rows.map((r) => [r.userId, `名前${r.userId}`]));

  const payload = buildBoardPayload(
    [{ ranking, rows }], names, { nowMs: 1000 });
  const song = payload.songs[0];
  assert.equal(song.phase, 'active');
  assert.equal(song.participants, 12);
  assert.equal(song.all_ap_count, 1);
  assert.equal(song.max_points, 246.48);
  // 1位1人＋2位（同順位）の大きい行は最大6行、残りは要約へ
  assert.equal(song.rows.filter((r) => r.size === 'large').length, 6);
  assert.equal(song.omitted_rows, 4);
  const top = song.rows[0];
  assert.equal(top.points, 246.48);
  assert.equal(top.segments.length, 6);
  assert.ok(top.segments.every(
    (seg) => seg.status === 'ap' && seg.points === 41.08
      && seg.cap === 41.08));
  // セグメント合計が満点と一致する（バー100%）
  assert.ok(Math.abs(
    top.segments.reduce((sum, seg) => sum + seg.points, 0)
    - song.max_points) < 0.01);
  const second = song.rows[1];
  const master = second.segments.find((seg) => seg.difficulty === 'MASTER');
  assert.equal(master.status, 'ap');
  assert.equal(
    second.segments.find((seg) => seg.difficulty === 'EASY').status,
    'missing');
});

test('boardDisplayRowsは同順位を大きい行へ最大6行まで入れる', () => {
  const rows = [
    ...Array.from({ length: 7 }, (_, i) => ({ rank: 1, userId: `a${i}` })),
    { rank: 2, userId: 'b' },
    { rank: 4, userId: 'c' },
    { rank: 5, userId: 'd' },
    { rank: 6, userId: 'e' },
  ];
  const { large, small, omitted } = boardDisplayRows(rows);
  assert.equal(large.length, 6);
  assert.deepEqual(small.map((r) => r.userId), ['a6', 'b']);
  assert.equal(omitted, 3); // 4位・5位・6位
});

test('APPEND無し曲は5難易度分の枠が満点でセグメントが5つ', () => {
  const ranking = makeRanking();
  delete ranking.difficulties.APPEND;
  const entries = ALL.slice(0, 5)
    .map((d, i) => entry('user-1', d, AP, 2000 + i));
  const rows = aggregateRanking(entries, ranking);
  const segments = difficultySegments(rows[0], ranking);
  assert.equal(segments.length, 5);
  assert.ok(Math.abs(segments.reduce((sum, seg) => sum + seg.points, 0) - 205.4) < 0.01);
  const payload = buildBoardPayload([{ ranking, rows }], new Map());
  assert.equal(payload.songs[0].max_points, 205.4);
});

test('残り表示と最終結果payloadのphase', () => {
  const day = 24 * 60 * 60 * 1000;
  assert.equal(remainingLabel(3 * day, 0), 'あと3日');
  assert.equal(remainingLabel(12 * 60 * 60 * 1000, 0), 'あと12時間');
  assert.equal(remainingLabel(0, 1), '終了');
  const ranking = makeRanking();
  const rows = aggregateRanking(
    [entry('user-1', 'MASTER', AP, 2000)], ranking);
  const final = buildBoardPayload(
    [{ ranking, rows }], new Map(), { phase: 'final', nowMs: 200000 });
  assert.equal(final.songs[0].phase, 'final');
  assert.equal(final.songs[0].remaining, '終了');
});

test('自分の順位payloadは未参加でも空セグメントを持つ', () => {
  const ranking = makeRanking();
  const rows = aggregateRanking(
    [entry('user-1', 'MASTER', AP, 2000)], ranking);
  const mine = buildMyRankPayload(
    [{ ranking, rows }], 'user-1', 'わも', { nowMs: 1000 });
  assert.equal(mine.mode, 'my-rank');
  assert.equal(mine.songs[0].rows[0].rank, 1);
  assert.deepEqual(
    mine.songs[0].missing,
    ['EASY', 'NORMAL', 'HARD', 'EXPERT', 'APPEND']);
  const empty = buildMyRankPayload(
    [{ ranking, rows }], 'nobody', 'だれか', { nowMs: 1000 });
  assert.equal(empty.songs[0].rows[0].rank, null);
  assert.ok(empty.songs[0].rows[0].segments.every(
    (seg) => seg.status === 'missing' && seg.points === 0));
  assert.equal(empty.songs[0].missing.length, 6);
});

test('ボードのテキストフォールバックとalt textに順位要約が入る', () => {
  const ranking = makeRanking();
  const rows = aggregateRanking(
    [entry('user-1', 'MASTER', AP, 2000)], ranking);
  const items = [{ ranking, rows }];
  assert.match(formatBoardFallback(items), /1位 <@user-1> 41\.08点/);
  assert.match(boardDescription(items), /参加者1人/);
  assert.match(boardDescription([]), /開催中のランキングはありません/);
});

test('開始・リマインド通知は複数曲を1投稿へ集約できる', () => {
  const rankings = [
    { songTitle: '曲A', endMs: 100000 },
    { songTitle: '曲B', endMs: 100000 },
  ];
  const start = formatStartNotice(rankings, 'https://example.com/board');
  assert.match(start, /新曲「曲A」追加/);
  assert.match(start, /新曲「曲B」追加/);
  assert.match(start, /投稿しよう/);
  const reminder = formatReminderNotice([
    { ranking: rankings[0], boardUrl: 'https://example.com/a' },
    { ranking: rankings[1], boardUrl: 'https://example.com/b' },
  ]);
  assert.match(reminder, /「曲A」.*残り1日.*https:\/\/example\.com\/a/);
  assert.match(reminder, /「曲B」.*残り1日.*https:\/\/example\.com\/b/);
});

test('EXP獲得お知らせは獲得者一覧を出し、獲得者なしでは空', () => {
  const ranking = { songTitle: 'テスト曲' };
  assert.deepEqual(formatNewSongXpNotice(ranking, []), []);
  assert.deepEqual(
    formatNewSongXpNotice(ranking, [{ userId: 'u1', xp: 0 }]), []);
  const chunks = formatNewSongXpNotice(ranking, [
    { userId: '111', xp: 1000, difficultyCount: 5, bonus: true },
    { userId: '222', xp: 300, difficultyCount: 3, bonus: false },
  ]);
  assert.equal(chunks.length, 1);
  assert.match(chunks[0].content, /🎵 新曲チャレンジEXP獲得「テスト曲」/);
  assert.match(
    chunks[0].content, /<@111> \*\*1,000EXP\*\*（全難易度ボーナス込み）/);
  assert.match(chunks[0].content, /<@222> \*\*300EXP\*\*（3難易度分）/);
  assert.deepEqual(chunks[0].userIds, ['111', '222']);

  // 2000文字制限を超えたら分割し、各投稿は制限内に収まる
  const many = Array.from({ length: 80 }, (_, i) => ({
    userId: String(100000000000000000n + BigInt(i)),
    xp: 1000 - i,
    difficultyCount: 5,
    bonus: true,
  }));
  const split = formatNewSongXpNotice(ranking, many);
  assert.ok(split.length > 1);
  assert.ok(split.every((chunk) => chunk.content.length <= 2000));
  assert.equal(
    split.reduce((sum, chunk) => sum + chunk.userIds.length, 0), 80);
});

test('自分の順位は未投稿難易度と未参加曲が分かる', () => {
  const ranking = makeRanking();
  const rows = aggregateRanking(
    [entry('user-1', 'MASTER', AP, 2000)], ranking);
  const other = { ...ranking, songTitle: '別の曲' };
  const text = formatMyRank(
    [{ ranking, rows }, { ranking: other, rows: [] }], 'user-1');
  assert.match(text, /「テスト曲」: 1位 41\.08点/);
  assert.match(text, /未投稿: EASY, NORMAL, HARD, EXPERT, APPEND/);
  assert.match(text, /「別の曲」: 未参加/);
});

import {
  EVENT_NAME,
  applyEventCandidates,
  buildEventSongDecoration,
  eventCandidateForPlayer,
  formatSongBoardContent,
} from './logic.js';

test('イベント名は新曲チャレンジで開始通知に使われる', () => {
  assert.equal(EVENT_NAME, '新曲チャレンジ');
  const ranking = makeRanking();
  assert.match(formatSongBoardContent(ranking), /新曲チャレンジ「テスト曲」/);
  const payload = buildBoardPayload([{ ranking, rows: [] }], new Map());
  assert.equal(payload.event_name, EVENT_NAME);
});

test('バー内訳はAPだけAP表記で、それ以外は達成率4桁', () => {
  const ranking = makeRanking();
  // MASTER: FC（99P+1G）→ 達成率100.7475。FC表記は出ない
  const fc = { perfect: 99, great: 1, good: 0, bad: 0, miss: 0 };
  const rows = aggregateRanking([
    entry('u1', 'EASY', AP, 2000),
    entry('u1', 'MASTER', fc, 3000),
  ], ranking);
  const segments = difficultySegments(rows[0], ranking);
  const master = segments.find((seg) => seg.difficulty === 'MASTER');
  assert.equal(master.status, 'fc');
  assert.equal(master.rate, 100.7475);
  const text = formatMyRank([{ ranking, rows }], 'u1');
  assert.match(text, /E:AP/);
  assert.match(text, /M:100\.7475/);
  assert.doesNotMatch(text, /FC(?![×])/);
});

test('イベント候補は対象曲・難易度・判定数一致のときだけ通る', () => {
  const ranking = makeRanking();
  const player = {
    song_title: 'テスト曲', song_difficulty: 'MASTER', ...AP,
  };
  const candidate = eventCandidateForPlayer(player, ranking, 5000);
  assert.equal(candidate.difficulty, 'MASTER');
  assert.ok(Math.abs(candidate.points - difficultyCap(30)) < 1e-9);
  assert.equal(eventCandidateForPlayer(
    { ...player, song_title: '別の曲' }, ranking, 5000), null);
  assert.equal(eventCandidateForPlayer(
    { ...player, song_difficulty: null }, ranking, 5000), null);
  assert.equal(eventCandidateForPlayer(
    { ...player, perfect: 99 }, ranking, 5000), null);
});

test('創作譜面は同じ総ノーツ数のAPでもランキング対象外', () => {
  const ranking = makeRanking();
  const player = {
    song_title: 'テスト曲', song_difficulty: 'MASTER', ...AP,
  };
  // OCR直後のevent候補: マーカー確定・手動customとも除外
  assert.equal(eventCandidateForPlayer(
    { ...player, chart_type: 'custom', custom_chart_confirmed: true },
    ranking, 5000), null);
  assert.equal(eventCandidateForPlayer(
    { ...player, chart_type: 'custom' }, ranking, 5000), null);
  // 手動でofficialへ変えても確定フラグがあれば除外が解けない
  assert.equal(eventCandidateForPlayer(
    { ...player, chart_type: 'official', custom_chart_confirmed: true },
    ranking, 5000), null);
  // 正式集計・再集計（aggregateRanking）でも除外
  const rows = aggregateRanking([
    entry('u1', 'MASTER', AP, 2000,
      { chart_type: 'official', custom_chart_confirmed: true }),
    entry('u2', 'MASTER', AP, 2100, { chart_type: 'custom' }),
    entry('u3', 'MASTER', AP, 2200, { chart_type: 'official' }),
  ], ranking);
  assert.deepEqual(rows.map((r) => r.userId), ['u3']);
});

test('投稿直後の候補を仮反映して順位と自己ベスト更新が分かる', () => {
  const ranking = makeRanking();
  const rows = aggregateRanking([
    entry('u2', 'MASTER', AP, 2000),
    entry('u1', 'EASY', AP, 2500),
  ], ranking);
  const candidate = eventCandidateForPlayer({
    song_title: 'テスト曲', song_difficulty: 'MASTER', ...AP,
  }, ranking, 5000);
  const applied = applyEventCandidates(rows, 'u1', [candidate]);
  assert.deepEqual(applied.improved, ['MASTER']);
  assert.equal(applied.row.rank, 1);
  assert.ok(Math.abs(applied.row.points - 2 * difficultyCap(30)) < 1e-9);
  // 元のrowsは書き換えない（正式集計キャッシュを汚さない）
  assert.ok(Math.abs(rows.find((r) => r.userId === 'u1').points - difficultyCap(30)) < 1e-9);

  const decoration = buildEventSongDecoration(ranking, applied.row, {
    improved: applied.improved, provisional: true, nowMs: 5000,
  });
  assert.equal(decoration.rank, 1);
  assert.equal(decoration.provisional, true);
  assert.deepEqual(decoration.improved, ['MASTER']);
  assert.deepEqual(
    decoration.missing, ['NORMAL', 'HARD', 'EXPERT', 'APPEND']);
  assert.equal(decoration.max_points, 246.48);
});

test('難易度不明でも判定合計が一意なら手入力修正として入る', () => {
  const ranking = makeRanking();
  ranking.difficulties = {
    EASY: { level: 5, totalNotes: 100 },
    MASTER: { level: 31, totalNotes: 200 },
  };
  const counts = { perfect: 200, great: 0, good: 0, bad: 0, miss: 0 };
  const rows = aggregateRanking(
    [entry('u1', null, counts, 2000)], ranking);
  assert.equal(rows.length, 1);
  assert.ok(Math.abs(rows[0].best.MASTER.points - difficultyCap(31)) < 1e-9);
  // 難易度が入っていて合計が合わない場合は救済しない
  const wrong = aggregateRanking(
    [entry('u1', 'EASY', counts, 2000)], ranking);
  assert.equal(wrong.length, 0);
  // 合計が複数難易度に一致する場合は決められない
  ranking.difficulties.APPEND = { level: 32, totalNotes: 200 };
  const ambiguous = aggregateRanking(
    [entry('u1', null, counts, 2000)], ranking);
  assert.equal(ambiguous.length, 0);
});

// ---- 新方式の順序と再計算 ----

function makeRealisticRanking(masterLevel = 30, withAppend = false) {
  const levels = {
    EASY: 5, NORMAL: 12, HARD: 18, EXPERT: 26, MASTER: masterLevel,
  };
  if (withAppend) levels.APPEND = 32;
  const difficulties = {};
  for (const [d, level] of Object.entries(levels)) {
    difficulties[d] = { level, totalNotes: 1000 };
  }
  return {
    guildId: 'g1', channelId: 'c1', songTitle: 'テスト曲',
    startMs: 1000, endMs: 100000, difficulties,
  };
}

const AP1000 = { perfect: 1000, great: 0, good: 0, bad: 0, miss: 0 };
const FC1G = { perfect: 999, great: 1, good: 0, bad: 0, miss: 0 };
const FC100G = { perfect: 900, great: 100, good: 0, bad: 0, miss: 0 };
const CLEAR = { perfect: 900, great: 0, good: 0, bad: 0, miss: 100 };
const FIVE = ['EASY', 'NORMAL', 'HARD', 'EXPERT', 'MASTER'];

test('順序は全AP＞全FC＞MASTER APのみ＞全クリア', () => {
  const ranking = makeRealisticRanking();
  const entries = [];
  FIVE.forEach((d, i) => entries.push(entry('all-ap', d, AP1000, 2000 + i)));
  FIVE.forEach((d, i) => entries.push(entry('all-fc', d, FC1G, 3000 + i)));
  entries.push(entry('master-ap', 'MASTER', AP1000, 4000));
  FIVE.forEach((d, i) => entries.push(entry('all-clear', d, CLEAR, 5000 + i)));
  const rows = aggregateRanking(entries, ranking);
  assert.deepEqual(rows.map((r) => r.userId),
    ['all-ap', 'all-fc', 'master-ap', 'all-clear']);
  // 全APは満点、全FCは満点の95%弱、MASTER APは枠そのもの
  assert.ok(Math.abs(rows[0].points - maxPoints(ranking)) < 1e-9);
  assert.ok(rows[1].points > maxPoints(ranking) * 0.94);
  assert.ok(Math.abs(rows[2].points - difficultyCap(30)) < 1e-9);
  assert.ok(rows[3].points < maxPoints(ranking) * 0.25);
});

test('1グレFCはAPと僅差、100グレFCははっきり下', () => {
  const ranking = makeRealisticRanking();
  const rows = aggregateRanking([
    entry('ap', 'MASTER', AP1000, 2000),
    entry('fc1', 'MASTER', FC1G, 3000),
    entry('fc100', 'MASTER', FC100G, 4000),
  ], ranking);
  const byId = Object.fromEntries(rows.map((r) => [r.userId, r.points]));
  const cap = difficultyCap(30);
  assert.ok(byId.ap - byId.fc1 < cap * 0.06);
  assert.ok(byId.fc1 - byId.fc100 > cap * 0.15);
});

test('自己ベストは点数判定で低達成率FCが高達成率クリアに勝つ', () => {
  const ranking = makeRealisticRanking();
  const highClear = { perfect: 999, great: 0, good: 0, bad: 0, miss: 1 };
  const lowFc = { perfect: 800, great: 200, good: 0, bad: 0, miss: 0 };
  const rows = aggregateRanking([
    entry('u1', 'MASTER', highClear, 2000),
    entry('u1', 'MASTER', lowFc, 3000),
    // 逆順でもFCが残る
    entry('u2', 'MASTER', lowFc, 2000),
    entry('u2', 'MASTER', highClear, 3000),
  ], ranking);
  for (const row of rows) {
    assert.equal(row.best.MASTER.fc, true);
    assert.ok(Math.abs(row.points - difficultyCap(30) * 0.75) < 1e-9);
  }
});

test('レベルが高い曲ほど満点が高く、APPENDの枠も加わる', () => {
  const m30 = makeRealisticRanking(30);
  const m37 = makeRealisticRanking(37);
  assert.ok(maxPoints(m37) > maxPoints(m30));
  assert.ok(Math.abs(
    (maxPoints(m37) - maxPoints(m30))
    - (difficultyCap(37) - difficultyCap(30))) < 1e-9);
  const withAppend = makeRealisticRanking(30, true);
  assert.ok(Math.abs(
    (maxPoints(withAppend) - maxPoints(m30)) - difficultyCap(32)) < 1e-9);
  const segments = difficultySegments(null, withAppend);
  assert.equal(segments.length, 6);
  assert.ok(segments.every((seg) => seg.status === 'missing' && seg.cap > 0));
  // セグメント幅の元になる枠は高難易度ほど大きい
  const caps = segments.map((seg) => seg.cap);
  assert.deepEqual(caps, [...caps].sort((a, b) => a - b));
});

test('既存エントリーは保存済みデータから新方式で再計算される', () => {
  // 旧方式で開催中だった曲のエントリー（判定数だけ保存されている形）
  const ranking = makeRealisticRanking();
  const stored = [
    entry('u1', 'MASTER', AP1000, 2000),
    entry('u1', 'EXPERT', FC1G, 3000),
    entry('u2', 'MASTER', CLEAR, 2500),
  ];
  const rows = aggregateRanking(stored, ranking);
  assert.equal(rows[0].userId, 'u1');
  const expected = difficultyCap(30)
    + difficultyCap(26) * bandRatio(100.97475, false, true);
  assert.ok(Math.abs(rows[0].points - expected) < 1e-6);
  assert.ok(rows[0].points < maxPoints(ranking));
});

import {
  REVIVAL_INTERVAL_MS,
  revivalDueMs,
} from './logic.js';

test('復刻の開始予定は最後の新曲追加+7日、以後は前回復刻+7日', () => {
  const day = 24 * 60 * 60 * 1000;
  assert.equal(revivalDueMs({ lastNewSongMs: 1000 }), 1000 + 7 * day);
  assert.equal(
    revivalDueMs({ lastNewSongMs: 1000, lastRevivalStartMs: 1000 + 7 * day }),
    1000 + 14 * day);
  // 復刻開始後に新曲が来たら基準は新曲追加へ戻る
  assert.equal(
    revivalDueMs({
      lastNewSongMs: 1000 + 8 * day,
      lastRevivalStartMs: 1000 + 7 * day,
    }),
    1000 + 15 * day);
  assert.equal(revivalDueMs({}), null);
  assert.equal(REVIVAL_INTERVAL_MS, 7 * day);
});

function ledgerRow(userId, difficulty, counts, postedMs, overrides = {}) {
  return {
    guild_id: 'g1',
    channel_id: 'old-ch',
    song_title: 'テスト曲',
    user_id: userId,
    difficulty,
    ...counts,
    posted_at: new Date(postedMs).toISOString(),
    entry_key: `img:ledger-${userId}-${difficulty}.png`,
    image_name: `ledger-${userId}-${difficulty}.png`,
    original_message_id: `lm-${userId}-${difficulty}`,
    message_id: `lr-${userId}-${difficulty}`,
    ...overrides,
  };
}

test('復刻は過去ベストが初期順位に入り、期間中投稿で更新される', () => {
  const ranking = { ...makeRanking(), kind: 'revival', startMs: 100000, endMs: 200000 };
  const weak = { perfect: 90, great: 10, good: 0, bad: 0, miss: 0 };
  const ledger = [
    // 何年も前に全APした人（投稿なしで1位）
    ...ALL.map((d, i) => ledgerRow('past-ap', d, AP, 1000 + i)),
    ledgerRow('past-weak', 'MASTER', weak, 2000),
    // 期間開始後の台帳行は通常集計が正なので初期順位へ入れない
    ledgerRow('during', 'MASTER', AP, 100001),
    // 他ギルド・判定合計NGは入らない
    ledgerRow('other-guild', 'MASTER', AP, 3000, { guild_id: 'g2' }),
    ledgerRow('bad-total', 'MASTER', { ...AP, perfect: 99 }, 3000),
  ];
  const entries = [
    // past-weak が期間中にMASTER APへ更新
    entry('past-weak', 'MASTER', AP, 100500),
    // past-ap の悪い記録では下がらない
    entry('past-ap', 'MASTER', weak, 100600),
  ];
  const rows = aggregateRanking(entries, ranking, null, ledger);
  assert.deepEqual(
    rows.map((r) => [r.rank, r.userId]),
    [[1, 'past-ap'], [2, 'past-weak']],
  );
  assert.equal(rows[0].apCount, 6);
  assert.equal(rows[1].best.MASTER.ap, true);
});

test('復刻の同点は過去の達成日時順に並ぶ', () => {
  const ranking = { ...makeRanking(), kind: 'revival', startMs: 100000, endMs: 200000 };
  const ledger = [
    ledgerRow('later', 'MASTER', AP, 5000),
    ledgerRow('earlier', 'MASTER', AP, 3000),
  ];
  const rows = aggregateRanking([], ranking, null, ledger);
  assert.deepEqual(rows.map((r) => r.userId), ['earlier', 'later']);
  assert.equal(rows[0].rank, 1);
  assert.equal(rows[1].rank, 1);
});

test('復刻ボードとカードpayloadに種別と復刻名が付く', () => {
  const ranking = { ...makeRanking(), kind: 'revival' };
  const rows = aggregateRanking(
    [], ranking, null, [ledgerRow('u1', 'MASTER', AP, 500)]);
  const payload = buildBoardPayload(
    [{ ranking, rows }], new Map([['u1', '名前']]), { nowMs: 2000 });
  assert.equal(payload.event_name, '復刻チャレンジ');
  assert.equal(payload.songs[0].kind, 'revival');
  assert.equal(payload.songs[0].participants, 1);
  assert.match(formatSongBoardContent(ranking), /復刻チャレンジ「テスト曲」/);
  assert.match(formatSongBoardContent(ranking), /過去の自己ベスト/);
  const decoration = buildEventSongDecoration(ranking, rows[0], { nowMs: 2000 });
  assert.equal(decoration.kind, 'revival');
  assert.equal(decoration.rank, 1);
});

test('postedDifficultiesは期間内投稿だけを数え、台帳の過去ベストを含めない', () => {
  const ranking = { ...makeRanking(), kind: 'revival', startMs: 100000, endMs: 200000 };
  const ledger = ALL.map((d, i) => ledgerRow('past-ap', d, AP, 1000 + i));
  const entries = [
    entry('past-ap', 'MASTER', AP, 100500),
    entry('new-user', 'EASY', AP, 100600),
    entry('new-user', 'EASY', AP, 100700),
  ];
  const rows = aggregateRanking(entries, ranking, null, ledger);
  const pastAp = rows.find((r) => r.userId === 'past-ap');
  const newUser = rows.find((r) => r.userId === 'new-user');
  // 過去に全難易度APでも、期間内投稿はMASTERだけ
  assert.deepEqual(pastAp.postedDifficulties, ['MASTER']);
  assert.deepEqual(newUser.postedDifficulties, ['EASY']);
});
