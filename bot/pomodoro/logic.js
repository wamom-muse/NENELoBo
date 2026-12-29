// ポモドーロの純粋ロジック（状態遷移・入力検証・権限判定）。
//
// フェーズの並びは「集中 → 休憩」を cycles 回繰り返し、最後の集中の
// 後だけ長休憩を挟んで完了する。既定 25/5/15 分 × 4 サイクルなら
// 集中→休憩→集中→休憩→集中→休憩→集中→長休憩→完了。
//
// セッションはプレーンオブジェクトで、store.js がそのまま JSON 保存する。
// 一時停止は phase を変えず paused=true + remainingMs で表し、
// endsAt は null にする（再起動復元でそのまま止まった状態に戻る）。

export const PHASES = ['work', 'break', 'long_break'];

export const PHASE_LABELS = {
  work: '集中',
  break: '休憩',
  long_break: '長休憩',
};

export const DEFAULT_OPTIONS = {
  workMinutes: 25,
  breakMinutes: 5,
  longBreakMinutes: 15,
  cycles: 4,
  sound: 'cuckoo',
  volumePercent: 15,
  // VCチャンネルステータス表示。null は「ギルド設定に従う」
  // （開始時に service が解決してセッションへ boolean で保持する）。
  channelStatus: null,
};

// 絶対下限は1分（デバッグ用の短時間運転）。ただし一般ユーザーは
// PUBLIC_MINIMUM_MINUTES 未満を使えない（validateStartOptions 参照）。
export const OPTION_LIMITS = {
  workMinutes: { min: 1, max: 180, label: '集中' },
  breakMinutes: { min: 1, max: 60, label: '休憩' },
  longBreakMinutes: { min: 1, max: 120, label: '長休憩' },
  cycles: { min: 1, max: 12, label: 'サイクル数' },
  volumePercent: { min: 5, max: 30, label: '音量%' },
};

export const SOUND_CHOICES = ['cuckoo', 'none'];

// 一般ユーザーの分数下限。これ未満はデバッグ用として
// ManageGuild 保持者とオーナーだけが使える。
export const PUBLIC_MINIMUM_MINUTES = {
  workMinutes: 5,
  breakMinutes: 3,
  longBreakMinutes: 3,
};

// 一般ユーザーのサイクル数上限。免除者は OPTION_LIMITS の12まで。
export const PUBLIC_MAXIMUM_CYCLES = 4;

// 短時間・多サイクル設定の免除判定。actor: { canManageGuild, isOwner }
export function canUseExtendedSettings(actor) {
  return Boolean(actor?.canManageGuild || actor?.isOwner);
}

/**
 * パネルからの開始入力を検証し、既定値を埋めた options を返す。
 * 未指定（null/undefined）は既定値。範囲外・非整数はエラーにする
 * （コマンド定義側の min/max と二重に守る）。
 * allowExtendedSettings が false（一般ユーザー）のときは
 * PUBLIC_MINIMUM_MINUTES 未満と PUBLIC_MAXIMUM_CYCLES 超過を拒否する。
 * 既存セッションの復元はこの検証を通らないので、進行中の
 * 短時間・多サイクルセッションは消えない。
 */
export function validateStartOptions(input = {}, { allowExtendedSettings = false } = {}) {
  const options = { ...DEFAULT_OPTIONS };
  const errors = [];

  for (const [key, { min, max, label }] of Object.entries(OPTION_LIMITS)) {
    const value = input[key];
    if (value == null) continue;
    if (!Number.isInteger(value) || value < min || value > max) {
      errors.push(`${label} は ${min}〜${max} の整数で指定してね`);
      continue;
    }
    const publicMinimum = PUBLIC_MINIMUM_MINUTES[key];
    if (!allowExtendedSettings && publicMinimum != null && value < publicMinimum) {
      errors.push(
        `${label} は一般ユーザーは${publicMinimum}分以上で指定してね` +
          '（短時間設定はサーバー管理権限を持つ人とオーナーのみ）',
      );
      continue;
    }
    if (
      !allowExtendedSettings &&
      key === 'cycles' &&
      value > PUBLIC_MAXIMUM_CYCLES
    ) {
      errors.push(
        `${label} は一般ユーザーは${PUBLIC_MAXIMUM_CYCLES}までで指定してね` +
          '（それ以上はサーバー管理権限を持つ人とオーナーのみ）',
      );
      continue;
    }
    options[key] = value;
  }

  if (input.sound != null) {
    if (!SOUND_CHOICES.includes(input.sound)) {
      errors.push(`音は ${SOUND_CHOICES.join(' / ')} のどちらかで指定してね`);
    } else {
      options.sound = input.sound;
    }
  }

  if (input.channelStatus != null) {
    if (typeof input.channelStatus !== 'boolean') {
      errors.push('ステータス表示は true / false で指定してね');
    } else {
      options.channelStatus = input.channelStatus;
    }
  }

  if (errors.length > 0) return { ok: false, errors };
  return { ok: true, options };
}

// 音量%（5..30）→ TTS内部APIの volume（0.05..0.30）
export function volumePercentToGain(volumePercent) {
  const value = Number.isFinite(volumePercent) ? volumePercent : 15;
  const clamped = Math.min(30, Math.max(5, value));
  return Math.round(clamped) / 100;
}

export function sessionKey(guildId, voiceChannelId) {
  return `${guildId}:${voiceChannelId}`;
}

export function phaseDurationMs(session, phase = session.phase) {
  const minutes = {
    work: session.workMinutes,
    break: session.breakMinutes,
    long_break: session.longBreakMinutes,
  }[phase];
  return minutes * 60 * 1000;
}

export function createSession({
  guildId,
  voiceChannelId,
  textChannelId,
  startedBy,
  options,
  now,
}) {
  return {
    guildId: String(guildId),
    voiceChannelId: String(voiceChannelId),
    textChannelId: String(textChannelId),
    messageId: null,
    startedBy: String(startedBy),
    phase: 'work',
    cycle: 1,
    cycles: options.cycles,
    workMinutes: options.workMinutes,
    breakMinutes: options.breakMinutes,
    longBreakMinutes: options.longBreakMinutes,
    sound: options.sound,
    volumePercent: options.volumePercent,
    // ステータス表示の有効/無効（開始時に解決済みの boolean）。
    // channelStatusExplicit は開始時に明示指定されたか
    // （ギルド設定変更の即時反映は明示なしのセッションだけに効く）。
    channelStatus: options.channelStatus ?? true,
    channelStatusExplicit: Boolean(options.channelStatusExplicit),
    // 自分が最後に設定したステータス文面（クリア・再適用の判定用）
    lastStatusText: null,
    // ステータス設定失敗のテキスト警告を出したか（連投防止）
    statusWarned: false,
    // メンション付きフェーズ通知のメッセージID一覧。
    // 相対タイムスタンプ入りの通知が「○分前」のまま溜まらないよう、
    // 新しい通知を投稿したら前回分を削除し、置き換え削除に失敗した分も
    // ここに残して終了時（完了・stop）に全件削除を試みる。
    notificationMessageIds: [],
    // 完遂EXPの資格判定用（exp.js）。参加者ごとの集中滞在秒と
    // チェックイン済みサイクル、現在の在室者、滞在精算の基準点、
    // 提示したチェックイン機会数と現在の受付窓。
    participants: {},
    presentMemberIds: [],
    attendanceSettledAt: now,
    checkinOpportunities: 0,
    checkinWindow: null,
    expGranted: false,
    paused: false,
    endsAt: now + options.workMinutes * 60 * 1000,
    remainingMs: null,
    createdAt: now,
    updatedAt: now,
  };
}

/**
 * 現在フェーズの次。完了なら null。
 * work(cycle<n) → break(cycle) → work(cycle+1)
 * work(cycle=n) → long_break(cycle) → 完了
 */
export function nextPhaseOf(session) {
  if (session.phase === 'work') {
    return session.cycle >= session.cycles
      ? { phase: 'long_break', cycle: session.cycle }
      : { phase: 'break', cycle: session.cycle };
  }
  if (session.phase === 'break') {
    return { phase: 'work', cycle: session.cycle + 1 };
  }
  return null; // long_break の次は完了
}

// 鳩時計の回数。開始=1 / 集中終了=2 / 休憩終了=1 / 全完了=3。
export const START_SOUND_REPEAT = 1;

export function soundRepeatForTransition(fromPhase, toPhase) {
  if (toPhase == null) return 3; // 全サイクル完了
  if (fromPhase === 'work') return 2; // 集中終了 → 休憩/長休憩
  return 1; // 休憩/長休憩終了 → 集中
}

export function pauseSession(session, now) {
  if (session.paused) return false;
  session.remainingMs = Math.max(0, session.endsAt - now);
  session.endsAt = null;
  session.paused = true;
  session.updatedAt = now;
  return true;
}

export function resumeSession(session, now) {
  if (!session.paused) return false;
  session.endsAt = now + Math.max(0, session.remainingMs ?? 0);
  session.remainingMs = null;
  session.paused = false;
  session.updatedAt = now;
  return true;
}

/**
 * 現在フェーズを飛ばして次へ進める（skip）。
 * 一時停止中でも次フェーズは通常進行で始まる。
 * 戻り値 { done, from, to, cycle }。done のとき session は変更しない
 * （呼び出し側が削除する）。
 */
export function skipSession(session, now) {
  const from = session.phase;
  const next = nextPhaseOf(session);
  if (!next) return { done: true, from, to: null, cycle: session.cycle };
  session.phase = next.phase;
  session.cycle = next.cycle;
  session.paused = false;
  session.remainingMs = null;
  session.endsAt = now + phaseDurationMs(session, next.phase);
  session.updatedAt = now;
  return { done: false, from, to: next.phase, cycle: next.cycle };
}

/**
 * 期限（endsAt）を過ぎていた分だけフェーズを進める。
 * タイマー発火と再起動復元の両方で使う。endsAt は元の予定時刻に
 * 次フェーズの長さを足して進めるので、停止が長くても「今あるべき
 * フェーズ」に着地する。通知・音は呼び出し側が1回だけ出す。
 * 戻り値 { done, transitions: [{from,to,cycle,at}] }
 * at は遷移境界の予定時刻（滞在精算の区切り用）。
 * done のとき session は完了直前フェーズのまま（呼び出し側が削除）。
 */
export function catchUpSession(session, now) {
  const transitions = [];
  if (session.paused || session.endsAt == null) {
    return { done: false, transitions };
  }
  // フェーズ数は最大でも cycles*2 なので無限ループにはならないが、
  // 壊れた状態ファイル対策に上限を置く。
  for (let guard = 0; guard < 100 && session.endsAt <= now; guard += 1) {
    const from = session.phase;
    const at = session.endsAt;
    const next = nextPhaseOf(session);
    if (!next) {
      transitions.push({ from, to: null, cycle: session.cycle, at });
      return { done: true, transitions };
    }
    transitions.push({ from, to: next.phase, cycle: next.cycle, at });
    session.phase = next.phase;
    session.cycle = next.cycle;
    session.endsAt += phaseDurationMs(session, next.phase);
    session.updatedAt = now;
  }
  return { done: false, transitions };
}

/**
 * 操作可否。pause/resume/skip/status は同じVCのメンバーだけ。
 * stop は開始者・管理者・VC内メンバー。
 * actor: { userId, voiceChannelId, isAdmin }
 */
export function canOperate(session, actor, action) {
  if (!session || !actor?.userId) return false;
  const inVoiceChannel =
    actor.voiceChannelId != null &&
    String(actor.voiceChannelId) === String(session.voiceChannelId);
  if (action === 'stop') {
    return (
      inVoiceChannel ||
      String(actor.userId) === String(session.startedBy) ||
      Boolean(actor.isAdmin)
    );
  }
  return inVoiceChannel;
}

// 状態ファイルから復元してよい形か（壊れたエントリを落とすため）
export function isValidSession(session) {
  if (!session || typeof session !== 'object') return false;
  if (!session.guildId || !session.voiceChannelId || !session.textChannelId) {
    return false;
  }
  if (!session.startedBy || !PHASES.includes(session.phase)) return false;
  const numeric = [
    'cycle',
    'cycles',
    'workMinutes',
    'breakMinutes',
    'longBreakMinutes',
    'volumePercent',
  ];
  if (!numeric.every((key) => Number.isFinite(session[key]) && session[key] > 0)) {
    return false;
  }
  if (session.cycle > session.cycles) return false;
  if (!SOUND_CHOICES.includes(session.sound)) return false;
  // channelStatus は後付け項目。無い旧セッションは既定ONとして復元する。
  if (
    session.channelStatus !== undefined &&
    typeof session.channelStatus !== 'boolean'
  ) {
    return false;
  }
  if (session.paused) return Number.isFinite(session.remainingMs);
  return Number.isFinite(session.endsAt);
}

// 一時停止中の残り表示（<t:R> が使えないため）
export function formatRemainingMs(ms) {
  const totalSeconds = Math.max(0, Math.ceil(ms / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const mm = hours > 0 ? String(minutes).padStart(2, '0') : String(minutes);
  const ss = String(seconds).padStart(2, '0');
  return hours > 0 ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}

// ---- フェーズ通知のメンション ----

// 全員メンションの上限。超過分はメンションせず「ほかN人」と表記する。
export const MENTION_LIMIT = 20;

/**
 * VCメンバー一覧から人間メンバーのIDだけを取り出す（Bot除外・重複除去）。
 * members は配列 / Map / discord.js Collection（values() を持つもの）。
 * メンバーの形は { id, bot } でも { user: { id, bot } } でもよい。
 */
export function humanMemberIds(members) {
  let list = [];
  if (Array.isArray(members)) list = members;
  else if (members && typeof members.values === 'function') {
    list = [...members.values()];
  }
  const ids = [];
  for (const member of list) {
    if (!member) continue;
    const isBot = member.user?.bot ?? member.bot ?? false;
    if (isBot) continue;
    const id = member.user?.id ?? member.id;
    if (id == null) continue;
    const idText = String(id);
    if (!ids.includes(idText)) ids.push(idText);
  }
  return ids;
}

/**
 * フェーズ通知のメンション組み立て。
 * VCにいる人間全員をメンションし、誰もいなければ開始者のみ。
 * 上限超過分はメンションせず「ほかN人」表記にする。
 * 戻り値 { text, userIds }（userIds は allowedMentions 用）。
 */
export function buildMentions(memberIds, startedBy, limit = MENTION_LIMIT) {
  const unique = [...new Set((memberIds ?? []).map(String))];
  const targets = unique.length > 0 ? unique : [String(startedBy)];
  const mentioned = targets.slice(0, limit);
  const overflow = targets.length - mentioned.length;
  let text = mentioned.map((id) => `<@${id}>`).join(' ');
  if (overflow > 0) text += ` ほか${overflow}人`;
  return { text, userIds: mentioned };
}
