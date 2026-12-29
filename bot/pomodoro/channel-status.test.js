import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_STATUS_TEXTS,
  MANAGE_CHANNELS,
  SET_VOICE_CHANNEL_STATUS,
  createChannelStatusClient,
  missingStatusPermissions,
  renderStatusText,
  resolveGuildSettings,
  statusTextForSession,
  validateConfigInput,
} from './channel-status.js';
import { buildMentions, humanMemberIds } from './logic.js';

const silentLogger = { log() {}, warn() {}, error() {} };

test('設定解決: 既定値・上書き・壊れた値は既定へ', () => {
  assert.deepEqual(resolveGuildSettings(null), {
    channelStatus: true,
    autoDashboard: true,
    texts: { ...DEFAULT_STATUS_TEXTS },
  });
  assert.deepEqual(resolveGuildSettings({}), {
    channelStatus: true,
    autoDashboard: true,
    texts: { ...DEFAULT_STATUS_TEXTS },
  });

  const custom = resolveGuildSettings({
    channelStatus: false,
    texts: { work: '集中！{cycle}/{cycles}', break: 'x'.repeat(101), nope: 'y' },
  });
  assert.equal(custom.channelStatus, false);
  assert.equal(custom.texts.work, '集中！{cycle}/{cycles}');
  assert.equal(custom.texts.break, DEFAULT_STATUS_TEXTS.break, '長すぎは既定');
  assert.equal(custom.texts.long_break, DEFAULT_STATUS_TEXTS.long_break);
  assert.equal('nope' in custom.texts, false);

  const broken = resolveGuildSettings({
    channelStatus: 'yes',
    autoDashboard: 'yes',
    texts: 'nope',
  });
  assert.equal(broken.channelStatus, true);
  assert.equal(broken.autoDashboard, true, '壊れた値は既定ONへ');
  assert.deepEqual(broken.texts, { ...DEFAULT_STATUS_TEXTS });

  assert.equal(
    resolveGuildSettings({ autoDashboard: false }).autoDashboard,
    false,
  );
});

test('config入力検証: 変更なし・文面・既定に戻す・長すぎ', () => {
  const none = validateConfigInput({});
  assert.equal(none.ok, true);
  assert.equal(none.hasChanges, false);

  const changed = validateConfigInput({
    channelStatus: false,
    workText: '  集中 {minutes}分  ',
    breakText: '',
    longBreakText: 'default',
    pausedText: '   ',
  });
  assert.equal(changed.ok, true);
  assert.equal(changed.hasChanges, true);
  assert.equal(changed.changes.channelStatus, false);
  assert.equal(changed.changes.texts.work, '集中 {minutes}分');
  assert.equal(changed.changes.texts.break, null, '空文字は既定に戻す');
  assert.equal(changed.changes.texts.long_break, null, 'defaultは既定に戻す');
  assert.equal(changed.changes.texts.paused, null, '空白のみは既定に戻す');

  const autoOff = validateConfigInput({ autoDashboard: false });
  assert.equal(autoOff.ok, true);
  assert.equal(autoOff.hasChanges, true);
  assert.equal(autoOff.changes.autoDashboard, false);
  assert.equal(validateConfigInput({ autoDashboard: 'off' }).ok, false);

  const tooLong = validateConfigInput({ workText: 'あ'.repeat(101) });
  assert.equal(tooLong.ok, false);
  assert.match(tooLong.errors[0], /100字まで/);
  assert.equal(validateConfigInput({ workText: 'あ'.repeat(100) }).ok, true);
});

test('テンプレート置換とフェーズ別文面', () => {
  const session = {
    phase: 'work',
    cycle: 2,
    cycles: 4,
    workMinutes: 25,
    breakMinutes: 5,
    longBreakMinutes: 15,
    paused: false,
  };
  assert.equal(
    renderStatusText('集中 {cycle}/{cycles} {minutes}分', session),
    '集中 2/4 25分',
  );
  const settings = resolveGuildSettings(null);
  assert.equal(statusTextForSession(session, settings), '🍅 集中中 2/4');
  assert.equal(
    statusTextForSession({ ...session, phase: 'break' }, settings),
    '☕ 休憩中',
  );
  assert.equal(
    statusTextForSession({ ...session, phase: 'long_break' }, settings),
    '🌙 長休憩中',
  );
  assert.equal(
    statusTextForSession({ ...session, paused: true }, settings),
    '⏸ 一時停止中',
  );
  // {minutes} はフェーズごとに変わる
  const custom = resolveGuildSettings({
    texts: { break: '休憩{minutes}分 {cycle}/{cycles}' },
  });
  assert.equal(
    statusTextForSession({ ...session, phase: 'break' }, custom),
    '休憩5分 2/4',
  );
});

test('権限ビット判定: 両方必要・Administratorは全許可・不明はnull', () => {
  assert.equal(SET_VOICE_CHANNEL_STATUS, 1n << 48n);
  assert.deepEqual(
    missingStatusPermissions(SET_VOICE_CHANNEL_STATUS | MANAGE_CHANNELS),
    [],
  );
  assert.deepEqual(
    missingStatusPermissions(1n << 3n), // Administrator
    [],
  );
  const onlyStatus = missingStatusPermissions(SET_VOICE_CHANNEL_STATUS);
  assert.deepEqual(onlyStatus.map((p) => p.code), ['MANAGE_CHANNELS']);
  const none = missingStatusPermissions(0n);
  assert.deepEqual(none.map((p) => p.code), [
    'SET_VOICE_CHANNEL_STATUS',
    'MANAGE_CHANNELS',
  ]);
  // PermissionsBitField 形・文字列・数値も受ける
  assert.deepEqual(
    missingStatusPermissions({
      bitfield: SET_VOICE_CHANNEL_STATUS | MANAGE_CHANNELS,
    }),
    [],
  );
  assert.equal(missingStatusPermissions(null), null);
  assert.equal(missingStatusPermissions(undefined), null);
  assert.equal(missingStatusPermissions({}), null);
});

test('REST呼び出し形状: 設定・クリア(null)・失敗でも投げない', async () => {
  const calls = [];
  const client = createChannelStatusClient(null, {
    logger: silentLogger,
    restPut: async (route, options) => {
      calls.push({ route, body: options.body });
      return {};
    },
  });
  assert.deepEqual(await client.set('v1', '🍅 集中中 1/4'), {
    ok: true,
    status: 'set',
  });
  assert.deepEqual(await client.set('v1', null), { ok: true, status: 'cleared' });
  assert.deepEqual(calls, [
    { route: '/channels/v1/voice-status', body: { status: '🍅 集中中 1/4' } },
    { route: '/channels/v1/voice-status', body: { status: null } },
  ]);

  const failing = createChannelStatusClient(null, {
    logger: silentLogger,
    restPut: async () => {
      throw new Error('Missing Permissions');
    },
  });
  const result = await failing.set('v1', 'x');
  assert.equal(result.ok, false);
  assert.equal(result.status, 'api_error');

  // client.rest.put 経由でも同じルートを叩く
  const viaClient = [];
  const fromClient = createChannelStatusClient(
    { rest: { put: async (route, options) => viaClient.push({ route, options }) } },
    { logger: silentLogger },
  );
  await fromClient.set('v9', 'y');
  assert.equal(viaClient[0].route, '/channels/v9/voice-status');
  assert.deepEqual(viaClient[0].options.body, { status: 'y' });
});

test('参加者メンション: Bot除外・空VCは開始者・上限とほかN人', () => {
  const members = new Map([
    ['u1', { id: 'u1', user: { id: 'u1', bot: false } }],
    ['u2', { id: 'u2', user: { id: 'u2', bot: false } }],
    ['bot1', { id: 'bot1', user: { id: 'bot1', bot: true } }],
    ['bot2', { id: 'bot2', bot: true }],
  ]);
  assert.deepEqual(humanMemberIds(members), ['u1', 'u2']);
  assert.deepEqual(humanMemberIds([]), []);
  assert.deepEqual(humanMemberIds(null), []);
  assert.deepEqual(
    humanMemberIds([{ id: 'u1' }, { id: 'u1' }, null, { user: { id: 'u3' } }]),
    ['u1', 'u3'],
  );

  assert.deepEqual(buildMentions(['u1', 'u2'], 'u9'), {
    text: '<@u1> <@u2>',
    userIds: ['u1', 'u2'],
  });
  assert.deepEqual(buildMentions([], 'u9'), {
    text: '<@u9>',
    userIds: ['u9'],
  });

  const many = Array.from({ length: 25 }, (_, i) => `u${i + 1}`);
  const capped = buildMentions(many, 'u1');
  assert.equal(capped.userIds.length, 20);
  assert.match(capped.text, /ほか5人$/);
  assert.equal(capped.text.includes('<@u21>'), false);
});
