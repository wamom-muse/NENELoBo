import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  canOperate,
  canUseExtendedSettings,
  catchUpSession,
  createSession,
  formatRemainingMs,
  isValidSession,
  nextPhaseOf,
  pauseSession,
  resumeSession,
  skipSession,
  soundRepeatForTransition,
  validateStartOptions,
  volumePercentToGain,
} from './logic.js';

const MIN = 60 * 1000;
const T0 = 1_700_000_000_000;

function makeSession(overrides = {}) {
  const { options } = validateStartOptions({
    workMinutes: 25,
    breakMinutes: 5,
    longBreakMinutes: 15,
    cycles: 4,
    ...overrides,
  });
  return createSession({
    guildId: 'g1',
    voiceChannelId: 'v1',
    textChannelId: 't1',
    startedBy: 'u1',
    options,
    now: T0,
  });
}

test('入力検証: 未指定は既定値（25/5/15×4・鳩時計・音量15%）', () => {
  const result = validateStartOptions({});
  assert.equal(result.ok, true);
  assert.deepEqual(result.options, {
    workMinutes: 25,
    breakMinutes: 5,
    longBreakMinutes: 15,
    cycles: 4,
    sound: 'cuckoo',
    volumePercent: 15,
    channelStatus: null, // null = ギルド設定に従う
  });
  assert.equal(validateStartOptions({ channelStatus: false }).options.channelStatus, false);
  assert.equal(validateStartOptions({ channelStatus: 'yes' }).ok, false);
  // null（未指定オプション）も既定値
  assert.equal(validateStartOptions({ workMinutes: null, sound: null }).ok, true);
});

test('入力検証: 一般は集中5分・休憩3分以上、免除者は1分から許可', () => {
  // 一般ユーザー（既定）: 下限未満は拒否、下限ちょうどは許可
  assert.equal(validateStartOptions({ workMinutes: 4 }).ok, false);
  assert.equal(validateStartOptions({ workMinutes: 5 }).ok, true);
  assert.equal(validateStartOptions({ breakMinutes: 2 }).ok, false);
  assert.equal(validateStartOptions({ breakMinutes: 3 }).ok, true);
  assert.equal(validateStartOptions({ longBreakMinutes: 2 }).ok, false);
  assert.equal(validateStartOptions({ longBreakMinutes: 3 }).ok, true);
  const rejected = validateStartOptions({ workMinutes: 1, breakMinutes: 1 });
  assert.equal(rejected.ok, false);
  assert.match(rejected.errors.join('\n'), /一般ユーザーは5分以上/);
  assert.match(rejected.errors.join('\n'), /一般ユーザーは3分以上/);
  // 免除者（ManageGuild / オーナー）は従来通り1分から
  assert.equal(
    validateStartOptions({ workMinutes: 1 }, { allowExtendedSettings: true }).ok,
    true,
  );
  // サイクル数: 一般は4まで、免除者は12まで
  assert.equal(validateStartOptions({ cycles: 4 }).ok, true);
  const rejectedCycles = validateStartOptions({ cycles: 5 });
  assert.equal(rejectedCycles.ok, false);
  assert.match(rejectedCycles.errors.join('\n'), /一般ユーザーは4まで/);
  assert.equal(
    validateStartOptions({ cycles: 12 }, { allowExtendedSettings: true }).ok,
    true,
  );
  assert.equal(canUseExtendedSettings({ canManageGuild: true }), true);
  assert.equal(canUseExtendedSettings({ isOwner: true }), true);
  assert.equal(canUseExtendedSettings({}), false);
  assert.equal(canUseExtendedSettings(null), false);
});

test('入力検証: 上限と範囲外・非整数・不正なsoundを弾く', () => {
  assert.equal(validateStartOptions({ workMinutes: 180 }).ok, true);
  assert.equal(validateStartOptions({ workMinutes: 0 }).ok, false);
  assert.equal(validateStartOptions({ workMinutes: 181 }).ok, false);
  assert.equal(validateStartOptions({ breakMinutes: 61 }).ok, false);
  assert.equal(validateStartOptions({ longBreakMinutes: 121 }).ok, false);
  assert.equal(validateStartOptions({ cycles: 0 }).ok, false);
  assert.equal(validateStartOptions({ cycles: 13 }).ok, false);
  assert.equal(validateStartOptions({ volumePercent: 4 }).ok, false);
  assert.equal(validateStartOptions({ volumePercent: 31 }).ok, false);
  assert.equal(validateStartOptions({ workMinutes: 1.5 }).ok, false);
  assert.equal(validateStartOptions({ sound: 'bell' }).ok, false);
  assert.equal(validateStartOptions({ sound: 'none' }).ok, true);
});

test('音量変換: %→0.05..0.30', () => {
  assert.equal(volumePercentToGain(5), 0.05);
  assert.equal(volumePercentToGain(15), 0.15);
  assert.equal(volumePercentToGain(30), 0.3);
  assert.equal(volumePercentToGain(100), 0.3);
  assert.equal(volumePercentToGain(0), 0.05);
});

test('状態遷移: work→break→…→long_break→完了（4サイクル）', () => {
  const session = makeSession();
  const seen = [`${session.phase}${session.cycle}`];
  let now = T0;
  for (let i = 0; i < 20; i += 1) {
    now = session.endsAt;
    const { done, transitions } = catchUpSession(session, now);
    assert.equal(transitions.length, 1);
    if (done) {
      seen.push('done');
      break;
    }
    seen.push(`${session.phase}${session.cycle}`);
  }
  assert.deepEqual(seen, [
    'work1', 'break1', 'work2', 'break2',
    'work3', 'break3', 'work4', 'long_break4', 'done',
  ]);
});

test('状態遷移: endsAtは予定時刻基準で進む（発火遅れでずれ込まない）', () => {
  const session = makeSession();
  // 集中終了の10秒後にタイマーが起きても、休憩の終了は予定通り
  const { transitions } = catchUpSession(session, T0 + 25 * MIN + 10 * 1000);
  assert.deepEqual(transitions, [
    { from: 'work', to: 'break', cycle: 1, at: T0 + 25 * MIN },
  ]);
  assert.equal(session.endsAt, T0 + 30 * MIN);
});

test('状態遷移: 期限前は進まない', () => {
  const session = makeSession();
  const { done, transitions } = catchUpSession(session, T0 + 24 * MIN);
  assert.equal(done, false);
  assert.equal(transitions.length, 0);
  assert.equal(session.phase, 'work');
});

test('pause/resume: 残りを保持し、再開でendsAtを張り直す', () => {
  const session = makeSession();
  assert.equal(pauseSession(session, T0 + 10 * MIN), true);
  assert.equal(session.paused, true);
  assert.equal(session.remainingMs, 15 * MIN);
  assert.equal(session.endsAt, null);
  // 二重pauseは無効
  assert.equal(pauseSession(session, T0 + 11 * MIN), false);
  // 一時停止中は時間が進んでもフェーズは変わらない
  const { transitions } = catchUpSession(session, T0 + 999 * MIN);
  assert.equal(transitions.length, 0);

  assert.equal(resumeSession(session, T0 + 100 * MIN), true);
  assert.equal(session.paused, false);
  assert.equal(session.endsAt, T0 + 115 * MIN);
  assert.equal(resumeSession(session, T0 + 101 * MIN), false);
});

test('skip: 次フェーズへ即進み、一時停止中でも通常進行で始まる', () => {
  const session = makeSession();
  pauseSession(session, T0 + 10 * MIN);
  const result = skipSession(session, T0 + 20 * MIN);
  assert.deepEqual(result, { done: false, from: 'work', to: 'break', cycle: 1 });
  assert.equal(session.paused, false);
  assert.equal(session.endsAt, T0 + 25 * MIN);

  // 最終フェーズ（長休憩）のskipは完了
  const last = makeSession({ cycles: 1 });
  assert.equal(skipSession(last, T0).to, 'long_break');
  assert.deepEqual(skipSession(last, T0), {
    done: true, from: 'long_break', to: null, cycle: 1,
  });
});

test('復元catch-up: 期限超過1フェーズ', () => {
  const session = makeSession();
  // 集中25分+休憩2分経過した時点で復元
  const { done, transitions } = catchUpSession(session, T0 + 27 * MIN);
  assert.equal(done, false);
  assert.equal(transitions.length, 1);
  assert.equal(session.phase, 'break');
  assert.equal(session.endsAt, T0 + 30 * MIN);
});

test('復元catch-up: 複数フェーズ超過でも現在あるべきフェーズに着地', () => {
  const session = makeSession();
  // 25+5+25+5=60分でwork3開始。そこから10分経過時点で復元
  const { done, transitions } = catchUpSession(session, T0 + 70 * MIN);
  assert.equal(done, false);
  assert.equal(transitions.length, 4);
  assert.equal(session.phase, 'work');
  assert.equal(session.cycle, 3);
  assert.equal(session.endsAt, T0 + 85 * MIN);
});

test('復元catch-up: 全サイクル完了済み', () => {
  const session = makeSession({ cycles: 2 });
  // work25+break5+work25+long15=70分で完了
  const { done, transitions } = catchUpSession(session, T0 + 500 * MIN);
  assert.equal(done, true);
  assert.equal(transitions[transitions.length - 1].to, null);
});

test('復元catch-up: 一時停止中はそのまま', () => {
  const session = makeSession();
  pauseSession(session, T0 + 10 * MIN);
  const { done, transitions } = catchUpSession(session, T0 + 5000 * MIN);
  assert.equal(done, false);
  assert.equal(transitions.length, 0);
  assert.equal(session.remainingMs, 15 * MIN);
});

test('nextPhaseOf: 最終サイクルの集中後は長休憩、その後は完了', () => {
  const session = makeSession({ cycles: 1 });
  assert.deepEqual(nextPhaseOf(session), { phase: 'long_break', cycle: 1 });
  session.phase = 'long_break';
  assert.equal(nextPhaseOf(session), null);
});

test('鳩時計の回数: 集中終了=2、休憩終了=1、完了=3', () => {
  assert.equal(soundRepeatForTransition('work', 'break'), 2);
  assert.equal(soundRepeatForTransition('work', 'long_break'), 2);
  assert.equal(soundRepeatForTransition('break', 'work'), 1);
  assert.equal(soundRepeatForTransition('long_break', null), 3);
});

test('権限判定: 操作はVC内メンバー、stopは開始者・管理者も可', () => {
  const session = makeSession();
  const inVc = { userId: 'u2', voiceChannelId: 'v1', isAdmin: false };
  const otherVc = { userId: 'u2', voiceChannelId: 'v9', isAdmin: false };
  const starterOut = { userId: 'u1', voiceChannelId: null, isAdmin: false };
  const adminOut = { userId: 'u9', voiceChannelId: null, isAdmin: true };
  const strangerOut = { userId: 'u2', voiceChannelId: null, isAdmin: false };

  for (const action of ['pause', 'resume', 'skip', 'status']) {
    assert.equal(canOperate(session, inVc, action), true, action);
    assert.equal(canOperate(session, otherVc, action), false, action);
    assert.equal(canOperate(session, starterOut, action), false, action);
    assert.equal(canOperate(session, adminOut, action), false, action);
  }
  assert.equal(canOperate(session, inVc, 'stop'), true);
  assert.equal(canOperate(session, starterOut, 'stop'), true);
  assert.equal(canOperate(session, adminOut, 'stop'), true);
  assert.equal(canOperate(session, strangerOut, 'stop'), false);
  assert.equal(canOperate(session, otherVc, 'stop'), false);
});

test('isValidSession: 壊れたエントリを弾く', () => {
  const session = makeSession();
  assert.equal(isValidSession(session), true);
  assert.equal(isValidSession(null), false);
  assert.equal(isValidSession({ ...session, phase: 'nope' }), false);
  assert.equal(isValidSession({ ...session, endsAt: null }), false);
  assert.equal(isValidSession({ ...session, cycle: 99 }), false);
  const paused = makeSession();
  pauseSession(paused, T0);
  assert.equal(isValidSession(paused), true);
});

test('formatRemainingMs', () => {
  assert.equal(formatRemainingMs(0), '0:00');
  assert.equal(formatRemainingMs(61 * 1000), '1:01');
  assert.equal(formatRemainingMs(90 * MIN), '1:30:00');
});
