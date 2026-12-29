import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createSession, validateStartOptions } from './logic.js';
import {
  CHECKIN_GRACE_MS,
  advanceAttendance,
  eligibleExpEntries,
  ensureExpState,
  extendCheckinWindowIntoWork,
  isCheckinWindowOpen,
  markCheckinOpportunityPresented,
  openCheckinWindow,
  pauseCheckinWindow,
  recordCheckin,
  requiredCheckins,
  resetAttendanceBaseline,
  resumeCheckinWindow,
  settleAttendance,
  updatePresence,
} from './exp.js';

const MIN = 60 * 1000;
const T0 = 1_700_000_000_000;

function makeSession(optionOverrides = {}) {
  const { options } = validateStartOptions(
    { workMinutes: 25, breakMinutes: 5, longBreakMinutes: 15, cycles: 4, ...optionOverrides },
    { allowExtendedSettings: true },
  );
  const session = createSession({
    guildId: 'g1',
    voiceChannelId: 'v1',
    textChannelId: 't1',
    startedBy: 'u1',
    options,
    now: T0,
  });
  resetAttendanceBaseline(session, ['u1'], T0);
  return session;
}

test('滞在積算: 集中中だけ積み、休憩・一時停止中は積まない', () => {
  const session = makeSession();
  settleAttendance(session, T0 + 10 * MIN);
  assert.equal(session.participants.u1.focusSeconds, 600);

  session.phase = 'break';
  settleAttendance(session, T0 + 15 * MIN);
  assert.equal(session.participants.u1.focusSeconds, 600);

  session.phase = 'work';
  session.paused = true;
  settleAttendance(session, T0 + 30 * MIN);
  assert.equal(session.participants.u1.focusSeconds, 600);

  session.paused = false;
  settleAttendance(session, T0 + 35 * MIN);
  assert.equal(session.participants.u1.focusSeconds, 900);
});

test('滞在積算: 入退室で在室者だけに積む', () => {
  const session = makeSession();
  settleAttendance(session, T0 + 5 * MIN);
  updatePresence(session, 'u2', true);
  settleAttendance(session, T0 + 15 * MIN);
  updatePresence(session, 'u1', false);
  settleAttendance(session, T0 + 25 * MIN);
  assert.equal(session.participants.u1.focusSeconds, 15 * 60);
  assert.equal(session.participants.u2.focusSeconds, 20 * 60);
  assert.deepEqual(session.presentMemberIds, ['u2']);
});

test('滞在積算: 遷移境界ごとに区切り、休憩区間を数えない', () => {
  const session = makeSession();
  // 集中25分→休憩5分→集中開始後10分時点でタイマーが遅れて起きた想定
  advanceAttendance(
    session,
    [
      { from: 'work', to: 'break', cycle: 1, at: T0 + 25 * MIN },
      { from: 'break', to: 'work', cycle: 2, at: T0 + 30 * MIN },
    ],
    T0 + 40 * MIN,
  );
  assert.equal(session.participants.u1.focusSeconds, 35 * 60);
  assert.equal(session.attendanceSettledAt, T0 + 40 * MIN);
});

test('復元: 基準点リセットで停止中の空白を数えない', () => {
  const session = makeSession();
  settleAttendance(session, T0 + 10 * MIN);
  // Botが1時間止まっていた想定で復元
  resetAttendanceBaseline(session, ['u1', 'u2'], T0 + 70 * MIN);
  settleAttendance(session, T0 + 80 * MIN);
  assert.equal(session.participants.u1.focusSeconds, 20 * 60);
  assert.equal(session.participants.u2.focusSeconds, 10 * 60);
});

test('旧セッション: EXP項目が無くても正規化して使える', () => {
  const session = makeSession();
  delete session.participants;
  delete session.presentMemberIds;
  delete session.attendanceSettledAt;
  delete session.checkinOpportunities;
  delete session.checkinWindow;
  delete session.expGranted;
  ensureExpState(session);
  assert.deepEqual(session.participants, {});
  assert.deepEqual(session.presentMemberIds, []);
  assert.equal(session.attendanceSettledAt, null);
  assert.equal(session.checkinOpportunities, 0);
  assert.equal(session.checkinWindow, null);
  // 基準点なしの初回精算は積まずに基準点だけ作る
  session.presentMemberIds = ['u1'];
  assert.equal(settleAttendance(session, T0 + 10 * MIN), 0);
  settleAttendance(session, T0 + 15 * MIN);
  assert.equal(session.participants.u1.focusSeconds, 300);
});

test('チェックイン: 受付・二重押下・VC外・期限切れ・別サイクル', () => {
  const session = makeSession();
  // 窓が無い
  assert.deepEqual(
    recordCheckin(session, 'u1', T0, { cycle: 1, inVoiceChannel: true }),
    { ok: false, reason: 'no-window' },
  );

  openCheckinWindow(session, { cycle: 1, phase: 'break', endsAt: T0 + 5 * MIN });
  // 機会はボタン提示成功時にだけ数える
  assert.equal(session.checkinOpportunities, 0);
  assert.equal(markCheckinOpportunityPresented(session), true);
  assert.equal(markCheckinOpportunityPresented(session), false);
  assert.equal(session.checkinOpportunities, 1);

  assert.deepEqual(
    recordCheckin(session, 'u2', T0 + MIN, { cycle: 1, inVoiceChannel: false }),
    { ok: false, reason: 'not-in-voice' },
  );
  assert.deepEqual(
    recordCheckin(session, 'u1', T0 + MIN, { cycle: 2, inVoiceChannel: true }),
    { ok: false, reason: 'wrong-cycle' },
  );
  assert.deepEqual(
    recordCheckin(session, 'u1', T0 + MIN, { cycle: 1, inVoiceChannel: true }),
    { ok: true, reason: 'recorded' },
  );
  assert.deepEqual(
    recordCheckin(session, 'u1', T0 + 2 * MIN, { cycle: 1, inVoiceChannel: true }),
    { ok: false, reason: 'already' },
  );
  assert.deepEqual(session.participants.u1.checkins, [1]);

  // 期限切れ
  assert.equal(isCheckinWindowOpen(session, T0 + 6 * MIN), false);
  assert.equal(session.checkinWindow, null);
  openCheckinWindow(session, { cycle: 2, phase: 'break', endsAt: T0 + 5 * MIN });
  assert.deepEqual(
    recordCheckin(session, 'u1', T0 + 6 * MIN, { cycle: 2, inVoiceChannel: true }),
    { ok: false, reason: 'expired' },
  );
});

test('チェックイン窓: 次の集中へ猶予分だけ引き継ぎ、フェーズ終了で頭打ち', () => {
  const session = makeSession();
  openCheckinWindow(session, { cycle: 1, phase: 'break', endsAt: T0 + 5 * MIN });
  // 集中25分: 猶予5分まで
  extendCheckinWindowIntoWork(session, T0 + 5 * MIN, T0 + 30 * MIN);
  assert.equal(session.checkinWindow.endsAt, T0 + 5 * MIN + CHECKIN_GRACE_MS);
  // 集中3分（デバッグ）: フェーズ終了まで
  openCheckinWindow(session, { cycle: 2, phase: 'break', endsAt: T0 + 5 * MIN });
  extendCheckinWindowIntoWork(session, T0 + 5 * MIN, T0 + 8 * MIN);
  assert.equal(session.checkinWindow.endsAt, T0 + 8 * MIN);
});

test('チェックイン窓: 一時停止で凍結し、再開で張り直す', () => {
  const session = makeSession();
  openCheckinWindow(session, { cycle: 1, phase: 'break', endsAt: T0 + 5 * MIN });
  pauseCheckinWindow(session, T0 + 2 * MIN);
  // 停止中は期限を過ぎても開いている
  assert.equal(isCheckinWindowOpen(session, T0 + 60 * MIN), true);
  assert.equal(
    recordCheckin(session, 'u1', T0 + 60 * MIN, {
      cycle: 1,
      inVoiceChannel: true,
    }).ok,
    true,
  );
  resumeCheckinWindow(session, T0 + 60 * MIN, T0 + 63 * MIN);
  assert.equal(session.checkinWindow.endsAt, T0 + 63 * MIN);
  assert.equal(session.checkinWindow.pausedRemainingMs, undefined);
});

test('資格判定: 滞在50%境界とチェックイン半分境界（切り上げ）', () => {
  const session = makeSession(); // 集中25分×4 = 6000秒、半分は3000秒
  session.checkinOpportunities = 4; // 必要2回
  assert.equal(requiredCheckins(session), 2);
  session.participants = {
    just: { focusSeconds: 3000, checkins: [1, 2] },
    shortStay: { focusSeconds: 2999, checkins: [1, 2, 3, 4] },
    fewCheckins: { focusSeconds: 6000, checkins: [1] },
    full: { focusSeconds: 6000, checkins: [1, 2, 3] },
  };
  const entries = eligibleExpEntries(session);
  assert.deepEqual(
    entries.map((entry) => entry.userId),
    ['full', 'just'],
  );
});

test('資格判定: 機会が奇数なら切り上げ、機会0なら滞在だけで判定', () => {
  const session = makeSession();
  session.checkinOpportunities = 3;
  assert.equal(requiredCheckins(session), 2);
  session.participants = {
    one: { focusSeconds: 6000, checkins: [1] },
    two: { focusSeconds: 6000, checkins: [1, 2] },
  };
  assert.deepEqual(
    eligibleExpEntries(session).map((entry) => entry.userId),
    ['two'],
  );

  session.checkinOpportunities = 0;
  assert.equal(requiredCheckins(session), 0);
  assert.deepEqual(
    eligibleExpEntries(session).map((entry) => entry.userId),
    ['one', 'two'],
  );
});
