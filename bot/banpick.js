// /songpick の BAN/PICK 投票ロジック。
// Discord には依存しない純粋ロジックとして切り出し、単体テスト可能にしている。

export const BANPICK_PREFIX = 'banpick';
export const MIN_BANPICK_SONGS = 3;
export const DEFAULT_BANPICK_COUNT = 5;
export const SESSION_TTL_MS = 10 * 60 * 1000; // 10分

// 指定された参加者リストから、未指定・Bot・発火者本人・重複を除去する。
// rawParticipants は { id: string, bot?: boolean } の配列を想定。
export function normalizeParticipants(hostId, rawParticipants = [], requestedPlayers = null) {
  const seen = new Set();
  const participantIds = [];

  for (const user of rawParticipants) {
    if (!user || typeof user.id !== 'string' || user.id === '') continue;
    if (user.bot === true) continue;
    if (user.id === hostId) continue;
    if (seen.has(user.id)) continue;
    seen.add(user.id);
    participantIds.push(user.id);
  }

  if (participantIds.length > 0) {
    const allowedUserIds = [hostId, ...participantIds];
    return {
      participantIds,
      allowedUserIds,
      maxVotes: allowedUserIds.length,
    };
  }

  const maxVotes = Number.isInteger(requestedPlayers) && requestedPlayers >= 2
    ? requestedPlayers
    : null;
  return {
    participantIds: [],
    allowedUserIds: null,
    maxVotes,
  };
}

// セッションを生成する。songs は最低3曲（呼び出し側で絞り込み済み）。
export function createBanpickSession({
  id,
  hostId,
  songs,
  rawParticipants = [],
  requestedPlayers = null,
  nowMs = Date.now(),
}) {
  if (!Array.isArray(songs) || songs.length < MIN_BANPICK_SONGS) {
    throw new Error(`BAN/PICKには${MIN_BANPICK_SONGS}曲以上必要です`);
  }

  const { participantIds, allowedUserIds, maxVotes } = normalizeParticipants(
    hostId,
    rawParticipants,
    requestedPlayers,
  );

  return {
    id,
    hostId,
    phase: 'ban', // 'ban' | 'pick' | 'done' | 'expired'
    songs: songs.map((song, index) => ({
      number: index + 1,
      song,
    })),
    participantIds,
    allowedUserIds,
    maxVotes,
    // 現在フェーズの投票状態
    // voterChoices: 一般参加者 (userId -> songNumber)
    // hostVotes: 発火者による代理投票込み票 (songNumber -> 票数)
    voterChoices: new Map(),
    hostVotes: new Map(),
    bannedSong: null,
    pickedSong: null,
    createdAt: nowMs,
    lastActivityAt: nowMs,
  };
}

// 現在フェーズで有効な曲一覧を返す（元の番号を維持）。
export function getActiveSongs(session) {
  if (session.bannedSong == null) return session.songs;
  return session.songs.filter(entry => entry.number !== session.bannedSong.number);
}

// 各曲の現在票数を Map<number, number> で返す。
export function getVoteCounts(session) {
  const counts = new Map();
  for (const entry of getActiveSongs(session)) {
    counts.set(entry.number, 0);
  }
  for (const songNumber of session.voterChoices.values()) {
    if (counts.has(songNumber)) {
      counts.set(songNumber, counts.get(songNumber) + 1);
    }
  }
  for (const [songNumber, count] of session.hostVotes.entries()) {
    if (counts.has(songNumber)) {
      counts.set(songNumber, counts.get(songNumber) + count);
    }
  }
  return counts;
}

// 現在フェーズの総票数を返す。
export function getTotalVotes(session) {
  let total = session.voterChoices.size;
  for (const count of session.hostVotes.values()) {
    total += count;
  }
  return total;
}

// 最後の操作から ttlMs 以上経過しているか判定する。
export function isSessionExpired(session, nowMs = Date.now(), ttlMs = SESSION_TTL_MS) {
  if (session.phase === 'expired') return true;
  if (session.phase === 'done') return false;
  return nowMs - session.lastActivityAt >= ttlMs;
}

// セッションを期限切れ状態にする。
export function expireSession(session, nowMs = Date.now()) {
  return {
    ...session,
    phase: 'expired',
    lastActivityAt: nowMs,
  };
}

// 投票を反映する。
// 戻り値: { ok, reason?, session, changed?, shouldAutoClose? }
export function castVote(session, userId, songNumber, nowMs = Date.now()) {
  if (session.phase !== 'ban' && session.phase !== 'pick') {
    return { ok: false, reason: 'closed', session };
  }

  if (session.allowedUserIds && !session.allowedUserIds.includes(userId)) {
    return { ok: false, reason: 'not_allowed', session };
  }

  const active = getActiveSongs(session);
  if (!active.some(entry => entry.number === songNumber)) {
    return { ok: false, reason: 'invalid_song', session };
  }

  const currentTotal = getTotalVotes(session);

  // 発火者は押すたび +1 票（代理投票用）
  if (userId === session.hostId) {
    if (session.maxVotes != null && currentTotal >= session.maxVotes) {
      return { ok: false, reason: 'limit_reached', session };
    }
    const nextHostVotes = new Map(session.hostVotes);
    nextHostVotes.set(songNumber, (nextHostVotes.get(songNumber) ?? 0) + 1);
    const nextSession = {
      ...session,
      hostVotes: nextHostVotes,
      lastActivityAt: nowMs,
    };
    const nextTotal = currentTotal + 1;
    return {
      ok: true,
      changed: true,
      session: nextSession,
      shouldAutoClose: session.maxVotes != null && nextTotal >= session.maxVotes,
    };
  }

  // 一般参加者は1人1票、別曲への押し直しで票移動、同じ曲なら増えない
  const prevChoice = session.voterChoices.get(userId);
  if (prevChoice === songNumber) {
    return {
      ok: true,
      changed: false,
      session: { ...session, lastActivityAt: nowMs },
      shouldAutoClose: false,
    };
  }

  const isNewVote = prevChoice === undefined;
  if (isNewVote && session.maxVotes != null && currentTotal >= session.maxVotes) {
    return { ok: false, reason: 'limit_reached', session };
  }

  const nextVoterChoices = new Map(session.voterChoices);
  nextVoterChoices.set(userId, songNumber);
  const nextSession = {
    ...session,
    voterChoices: nextVoterChoices,
    lastActivityAt: nowMs,
  };
  const nextTotal = isNewVote ? currentTotal + 1 : currentTotal;
  return {
    ok: true,
    changed: true,
    session: nextSession,
    shouldAutoClose: session.maxVotes != null && nextTotal >= session.maxVotes,
  };
}

// 現在フェーズの全票をリセットする（発火者専用）。
export function resetVotes(session, userId, nowMs = Date.now()) {
  if (session.phase !== 'ban' && session.phase !== 'pick') {
    return { ok: false, reason: 'closed', session };
  }
  if (userId !== session.hostId) {
    return { ok: false, reason: 'host_only', session };
  }
  return {
    ok: true,
    session: {
      ...session,
      voterChoices: new Map(),
      hostVotes: new Map(),
      lastActivityAt: nowMs,
    },
  };
}

// 同票の中からランダムに1つ選ぶ。
function pickRandom(items, rng = Math.random) {
  if (items.length === 1) return items[0];
  const index = Math.floor(rng() * items.length);
  return items[index];
}

// BANフェーズを締め切り、PICKフェーズへ遷移する。
// 最票の1曲を除外（同票はランダム、0票なら除外なし）。
export function closeBanPhase(session, { rng = Math.random, nowMs = Date.now() } = {}) {
  if (session.phase !== 'ban') {
    return { ok: false, reason: 'invalid_phase', session };
  }
  const active = getActiveSongs(session);
  const counts = getVoteCounts(session);
  let maxCount = 0;
  for (const count of counts.values()) {
    if (count > maxCount) maxCount = count;
  }

  let bannedSong = null;
  if (maxCount > 0) {
    const top = active.filter(entry => counts.get(entry.number) === maxCount);
    bannedSong = pickRandom(top, rng);
  }

  return {
    ok: true,
    bannedSong,
    session: {
      ...session,
      phase: 'pick',
      bannedSong,
      voterChoices: new Map(),
      hostVotes: new Map(),
      lastActivityAt: nowMs,
    },
  };
}

// PICKフェーズを締め切り、決定曲を確定して終了する。
// 最票の1曲を決定（同票はランダム、0票なら残りからランダム）。
export function closePickPhase(session, { rng = Math.random, nowMs = Date.now() } = {}) {
  if (session.phase !== 'pick') {
    return { ok: false, reason: 'invalid_phase', session };
  }
  const active = getActiveSongs(session);
  const counts = getVoteCounts(session);
  let maxCount = 0;
  for (const count of counts.values()) {
    if (count > maxCount) maxCount = count;
  }

  const pool = maxCount > 0
    ? active.filter(entry => counts.get(entry.number) === maxCount)
    : active;
  const pickedSong = pickRandom(pool, rng);

  return {
    ok: true,
    pickedSong,
    session: {
      ...session,
      phase: 'done',
      pickedSong,
      lastActivityAt: nowMs,
    },
  };
}

// 現在フェーズを締め切る（手動締め切り時は発火者チェックあり）。
export function closeCurrentPhase(
  session,
  { userId = null, auto = false, rng = Math.random, nowMs = Date.now() } = {},
) {
  if (!auto && userId !== session.hostId) {
    return { ok: false, reason: 'host_only', session };
  }
  if (session.phase === 'ban') {
    return closeBanPhase(session, { rng, nowMs });
  }
  if (session.phase === 'pick') {
    return closePickPhase(session, { rng, nowMs });
  }
  return { ok: false, reason: 'closed', session };
}

// --- ボタン customId のエンコード・デコード ---

export function encodeBanpickVoteId(sessionId, songNumber) {
  return `${BANPICK_PREFIX}|${sessionId}|v|${songNumber}`;
}

export function encodeBanpickActionId(sessionId, action) {
  return `${BANPICK_PREFIX}|${sessionId}|${action}`;
}

export function decodeBanpickId(customId) {
  const parts = String(customId).split('|');
  if (parts[0] !== BANPICK_PREFIX || parts.length < 3) return null;
  const sessionId = parts[1];
  if (!sessionId) return null;
  const action = parts[2];

  if (action === 'v' && parts.length === 4) {
    const songNumber = Number.parseInt(parts[3], 10);
    if (!Number.isInteger(songNumber) || songNumber < 1) return null;
    return { sessionId, action: 'vote', songNumber };
  }
  if ((action === 'reset' || action === 'close') && parts.length === 3) {
    return { sessionId, action };
  }
  return null;
}
