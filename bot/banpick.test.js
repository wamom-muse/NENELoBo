import assert from 'node:assert/strict';
import test from 'node:test';
import {
  SESSION_TTL_MS,
  normalizeParticipants,
  createBanpickSession,
  getActiveSongs,
  getVoteCounts,
  getTotalVotes,
  isSessionExpired,
  expireSession,
  castVote,
  resetVotes,
  closeBanPhase,
  closePickPhase,
  closeCurrentPhase,
  encodeBanpickVoteId,
  encodeBanpickActionId,
  decodeBanpickId,
} from './banpick.js';

function sampleSongs(n = 5) {
  return Array.from({ length: n }, (_, i) => ({
    id: 100 + i,
    title: `テスト曲${i + 1}`,
  }));
}

const T0 = 1_800_000_000_000;

test('normalizeParticipants: 重複・発火者本人・Botを除去し、実人数をplayersより優先する', () => {
  const res = normalizeParticipants(
    'host',
    [
      { id: 'host', bot: false },
      { id: 'bot-1', bot: true },
      { id: 'u2', bot: false },
      { id: 'u3', bot: false },
      { id: 'u2', bot: false },
      null,
    ],
    5,
  );
  assert.deepEqual(res.participantIds, ['u2', 'u3']);
  assert.deepEqual(res.allowedUserIds, ['host', 'u2', 'u3']);
  assert.equal(res.maxVotes, 3);
});

test('normalizeParticipants: 除去後に参加者0人なら参加者指定なし扱いとなりplayersを使う', () => {
  const res = normalizeParticipants(
    'host',
    [
      { id: 'host', bot: false },
      { id: 'bot-1', bot: true },
    ],
    4,
  );
  assert.deepEqual(res.participantIds, []);
  assert.equal(res.allowedUserIds, null);
  assert.equal(res.maxVotes, 4);
});

test('normalizeParticipants: 参加者・playersともに未指定なら無制限・誰でも投票可', () => {
  const res = normalizeParticipants('host', [], null);
  assert.deepEqual(res.participantIds, []);
  assert.equal(res.allowedUserIds, null);
  assert.equal(res.maxVotes, null);
});

test('createBanpickSession: 3曲未満はエラーになる', () => {
  assert.throws(
    () => createBanpickSession({ id: 's1', hostId: 'host', songs: sampleSongs(2), nowMs: T0 }),
    /3曲以上/,
  );
});

test('castVote: 一般参加者は1人1票、別曲への押し直しで移動、同じ曲は増えない', () => {
  let session = createBanpickSession({
    id: 's1',
    hostId: 'host',
    songs: sampleSongs(3),
    nowMs: T0,
  });

  // 初回投票
  let res = castVote(session, 'u1', 1, T0 + 1000);
  assert.equal(res.ok, true);
  assert.equal(res.changed, true);
  session = res.session;
  assert.equal(getVoteCounts(session).get(1), 1);
  assert.equal(getTotalVotes(session), 1);

  // 同じ曲を押し直しても票は増えない
  res = castVote(session, 'u1', 1, T0 + 2000);
  assert.equal(res.ok, true);
  assert.equal(res.changed, false);
  session = res.session;
  assert.equal(getVoteCounts(session).get(1), 1);
  assert.equal(getTotalVotes(session), 1);

  // 別曲へ押し直すと票が移動する
  res = castVote(session, 'u1', 2, T0 + 3000);
  assert.equal(res.ok, true);
  assert.equal(res.changed, true);
  session = res.session;
  assert.equal(getVoteCounts(session).get(1), 0);
  assert.equal(getVoteCounts(session).get(2), 1);
  assert.equal(getTotalVotes(session), 1);
});

test('castVote: 発火者は押すたび+1票（代理投票）', () => {
  let session = createBanpickSession({
    id: 's1',
    hostId: 'host',
    songs: sampleSongs(3),
    nowMs: T0,
  });

  session = castVote(session, 'host', 1, T0 + 1000).session;
  session = castVote(session, 'host', 1, T0 + 2000).session;
  session = castVote(session, 'host', 2, T0 + 3000).session;

  const counts = getVoteCounts(session);
  assert.equal(counts.get(1), 2);
  assert.equal(counts.get(2), 1);
  assert.equal(getTotalVotes(session), 3);
});

test('castVote: players上限で自動締め切りフラグが立ち、上限到達後は投票を受け付けない', () => {
  let session = createBanpickSession({
    id: 's1',
    hostId: 'host',
    songs: sampleSongs(3),
    requestedPlayers: 2,
    nowMs: T0,
  });

  let res = castVote(session, 'u1', 1, T0 + 1000);
  assert.equal(res.ok, true);
  assert.equal(res.shouldAutoClose, false);
  session = res.session;

  // 票移動は総票数が増えないため上限到達しない
  res = castVote(session, 'u1', 2, T0 + 1500);
  assert.equal(res.ok, true);
  assert.equal(res.shouldAutoClose, false);
  session = res.session;

  // 2票目で上限到達 → 自動締め切り条件を満たす
  res = castVote(session, 'host', 2, T0 + 2000);
  assert.equal(res.ok, true);
  assert.equal(res.shouldAutoClose, true);
  session = res.session;

  // 上限到達後の新規投票は一般参加者・発火者ともに拒否
  assert.equal(castVote(session, 'u2', 3, T0 + 3000).reason, 'limit_reached');
  assert.equal(castVote(session, 'host', 3, T0 + 3000).reason, 'limit_reached');
});

test('castVote: 参加者指定時は指定外ユーザーを拒否する', () => {
  const session = createBanpickSession({
    id: 's1',
    hostId: 'host',
    songs: sampleSongs(3),
    rawParticipants: [{ id: 'u1', bot: false }],
    nowMs: T0,
  });

  assert.equal(castVote(session, 'outsider', 1, T0 + 1000).reason, 'not_allowed');
  assert.equal(castVote(session, 'u1', 1, T0 + 1000).ok, true);
  assert.equal(castVote(session, 'host', 2, T0 + 1000).ok, true);
});

test('resetVotes: 発火者のみ現在フェーズの全票を消せる', () => {
  let session = createBanpickSession({
    id: 's1',
    hostId: 'host',
    songs: sampleSongs(3),
    nowMs: T0,
  });
  session = castVote(session, 'u1', 1, T0 + 1000).session;
  session = castVote(session, 'host', 2, T0 + 2000).session;

  assert.equal(resetVotes(session, 'u1', T0 + 3000).reason, 'host_only');

  const res = resetVotes(session, 'host', T0 + 3000);
  assert.equal(res.ok, true);
  assert.equal(getTotalVotes(res.session), 0);
  assert.equal(getVoteCounts(res.session).get(1), 0);
  assert.equal(getVoteCounts(res.session).get(2), 0);
});

test('closeBanPhase: 最票を除外し、PICKフェーズでは元の番号を維持する', () => {
  let session = createBanpickSession({
    id: 's1',
    hostId: 'host',
    songs: sampleSongs(4),
    nowMs: T0,
  });
  session = castVote(session, 'u1', 2, T0 + 1000).session;
  session = castVote(session, 'u2', 2, T0 + 2000).session;
  session = castVote(session, 'u3', 1, T0 + 3000).session;

  const res = closeBanPhase(session, { nowMs: T0 + 4000 });
  assert.equal(res.ok, true);
  assert.equal(res.bannedSong.number, 2);
  assert.equal(res.session.phase, 'pick');
  assert.equal(getTotalVotes(res.session), 0);
  assert.deepEqual(getActiveSongs(res.session).map(s => s.number), [1, 3, 4]);
  // 除外された曲には投票できない
  assert.equal(castVote(res.session, 'u1', 2, T0 + 5000).reason, 'invalid_song');
});

test('closeBanPhase: 同票はrngで選び、0票なら除外なし', () => {
  // 同票ケース（1番と3番が1票ずつ）
  let tied = createBanpickSession({
    id: 's1',
    hostId: 'host',
    songs: sampleSongs(3),
    nowMs: T0,
  });
  tied = castVote(tied, 'u1', 1, T0 + 1000).session;
  tied = castVote(tied, 'u2', 3, T0 + 2000).session;

  assert.equal(closeBanPhase(tied, { rng: () => 0 }).bannedSong.number, 1);
  assert.equal(closeBanPhase(tied, { rng: () => 0.99 }).bannedSong.number, 3);

  // 0票ケース
  const zero = createBanpickSession({
    id: 's2',
    hostId: 'host',
    songs: sampleSongs(3),
    nowMs: T0,
  });
  const resZero = closeBanPhase(zero, { nowMs: T0 + 1000 });
  assert.equal(resZero.bannedSong, null);
  assert.equal(resZero.session.phase, 'pick');
  assert.deepEqual(getActiveSongs(resZero.session).map(s => s.number), [1, 2, 3]);
});

test('closePickPhase: 同票はrngで決定し、0票なら残りからランダム決定する', () => {
  let session = createBanpickSession({
    id: 's1',
    hostId: 'host',
    songs: sampleSongs(4),
    nowMs: T0,
  });
  // 2番をBAN → 残りは 1, 3, 4
  session = castVote(session, 'u1', 2, T0 + 1000).session;
  session = closeBanPhase(session, { nowMs: T0 + 2000 }).session;

  // 0票ケース: 残り [1, 3, 4] からランダム
  const zeroFirst = closePickPhase(session, { rng: () => 0 });
  assert.equal(zeroFirst.pickedSong.number, 1);
  assert.equal(zeroFirst.session.phase, 'done');
  const zeroLast = closePickPhase(session, { rng: () => 0.99 });
  assert.equal(zeroLast.pickedSong.number, 4);

  // 同票ケース（1番と4番が1票ずつ）
  let tied = castVote(session, 'u1', 1, T0 + 3000).session;
  tied = castVote(tied, 'u2', 4, T0 + 4000).session;
  assert.equal(closePickPhase(tied, { rng: () => 0 }).pickedSong.number, 1);
  assert.equal(closePickPhase(tied, { rng: () => 0.99 }).pickedSong.number, 4);
});

test('closeCurrentPhase: 手動締め切りは発火者のみ可能', () => {
  const session = createBanpickSession({
    id: 's1',
    hostId: 'host',
    songs: sampleSongs(3),
    nowMs: T0,
  });
  assert.equal(closeCurrentPhase(session, { userId: 'u1', auto: false }).reason, 'host_only');
  assert.equal(closeCurrentPhase(session, { userId: 'host', auto: false }).ok, true);
});

test('isSessionExpired: 最後の操作から10分で期限切れになる', () => {
  let session = createBanpickSession({
    id: 's1',
    hostId: 'host',
    songs: sampleSongs(3),
    nowMs: T0,
  });
  assert.equal(isSessionExpired(session, T0 + SESSION_TTL_MS - 1), false);
  assert.equal(isSessionExpired(session, T0 + SESSION_TTL_MS), true);

  // 途中で操作があればそこから10分延長される
  session = castVote(session, 'u1', 1, T0 + 5 * 60 * 1000).session;
  assert.equal(isSessionExpired(session, T0 + SESSION_TTL_MS), false);
  assert.equal(isSessionExpired(session, T0 + 15 * 60 * 1000), true);

  // expired状態は常にtrue
  assert.equal(isSessionExpired(expireSession(session, T0 + 1000), T0 + 1000), true);
});

test('banpick customId: エンコード・デコードの往復と不正値の拒否', () => {
  const voteId = encodeBanpickVoteId('abc123def456', 7);
  assert.ok(voteId.length <= 100);
  assert.deepEqual(decodeBanpickId(voteId), {
    sessionId: 'abc123def456',
    action: 'vote',
    songNumber: 7,
  });

  const resetId = encodeBanpickActionId('abc123def456', 'reset');
  assert.deepEqual(decodeBanpickId(resetId), {
    sessionId: 'abc123def456',
    action: 'reset',
  });

  const closeId = encodeBanpickActionId('abc123def456', 'close');
  assert.deepEqual(decodeBanpickId(closeId), {
    sessionId: 'abc123def456',
    action: 'close',
  });

  assert.equal(decodeBanpickId('songpick|master||||||1|u1'), null);
  assert.equal(decodeBanpickId('banpick||v|1'), null);
  assert.equal(decodeBanpickId('banpick|abc|v|0'), null);
  assert.equal(decodeBanpickId('banpick|abc|unknown'), null);
});
