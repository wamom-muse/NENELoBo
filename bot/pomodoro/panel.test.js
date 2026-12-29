import { test } from 'node:test';
import assert from 'node:assert/strict';
import { buildPomodoroCommands } from './commands.js';
import {
  DEFAULT_PANEL_PREFS,
  decodeDashboardCustomId,
  decodePanelCustomId,
  encodeDashboardCustomId,
  encodeDashboardModalCustomId,
  encodePanelCustomId,
  encodePanelModalCustomId,
  normalizePanelPrefs,
  panelButtonStates,
  panelStateOf,
  parseCustomStartInput,
  prefsToStartInput,
  toggleSoundPref,
  toggleStatusPref,
} from './panel.js';

test('コマンド定義: 単一コマンドでサブコマンド・オプションなし', () => {
  const commands = buildPomodoroCommands();
  assert.equal(commands.length, 1);
  const [command] = commands;
  assert.equal(command.name, 'pomodoro');
  assert.equal(command.dm_permission, false);
  assert.ok(!command.options || command.options.length === 0);
});

test('ボタン有効/無効マトリクス: 状態別', () => {
  assert.deepEqual(panelButtonStates('none'), {
    start: true,
    custom: true,
    pause: false,
    resume: false,
    skip: false,
    stop: false,
    refresh: true,
    config: true,
    'toggle-sound': true,
    'toggle-status': true,
  });
  assert.deepEqual(panelButtonStates('running'), {
    start: false,
    custom: false,
    pause: true,
    resume: false,
    skip: true,
    stop: true,
    refresh: true,
    config: true,
    'toggle-sound': false,
    'toggle-status': false,
  });
  assert.deepEqual(panelButtonStates('paused'), {
    start: false,
    custom: false,
    pause: false,
    resume: true,
    skip: true,
    stop: true,
    refresh: true,
    config: true,
    'toggle-sound': false,
    'toggle-status': false,
  });
  const noVoice = panelButtonStates('no-voice');
  assert.equal(noVoice.start, false);
  assert.equal(noVoice.custom, false);
  assert.equal(noVoice.config, true);
  assert.equal(noVoice.refresh, true);
});

test('panelStateOf: VC外・なし・実行中・一時停止中', () => {
  assert.equal(panelStateOf(null, null), 'no-voice');
  assert.equal(panelStateOf({ paused: false }, null), 'no-voice');
  assert.equal(panelStateOf(null, 'v1'), 'none');
  assert.equal(panelStateOf({ paused: false }, 'v1'), 'running');
  assert.equal(panelStateOf({ paused: true }, 'v1'), 'paused');
});

test('トグル状態のエンコード/デコード', () => {
  const prefs = { sound: 'none', statusMode: 'off' };
  assert.deepEqual(decodePanelCustomId(encodePanelCustomId('start', prefs)), {
    action: 'start',
    prefs,
  });
  assert.deepEqual(
    decodePanelCustomId(encodePanelModalCustomId('custom', prefs)),
    { action: 'custom', prefs },
  );
  // セッションEmbedのボタンとは名前空間が違う
  assert.equal(decodePanelCustomId('pomodoro:pause:v1'), null);
  assert.equal(decodePanelCustomId('pomodoro-panel:start'), null);
  assert.equal(decodePanelCustomId(null), null);
  // 壊れた値は既定へ落とす
  assert.deepEqual(normalizePanelPrefs({ sound: 'x', statusMode: 'y' }), {
    ...DEFAULT_PANEL_PREFS,
  });
  assert.deepEqual(
    decodePanelCustomId('pomodoro-panel:start:xxx:yyy').prefs,
    { ...DEFAULT_PANEL_PREFS },
  );
});

test('トグル遷移と開始オプション変換', () => {
  let prefs = { ...DEFAULT_PANEL_PREFS };
  prefs = toggleSoundPref(prefs);
  assert.equal(prefs.sound, 'none');
  prefs = toggleSoundPref(prefs);
  assert.equal(prefs.sound, 'cuckoo');

  assert.equal(prefs.statusMode, 'guild');
  prefs = toggleStatusPref(prefs);
  assert.equal(prefs.statusMode, 'on');
  prefs = toggleStatusPref(prefs);
  assert.equal(prefs.statusMode, 'off');
  prefs = toggleStatusPref(prefs);
  assert.equal(prefs.statusMode, 'guild');

  assert.deepEqual(prefsToStartInput({ sound: 'cuckoo', statusMode: 'guild' }), {
    sound: 'cuckoo',
    channelStatus: null,
  });
  assert.deepEqual(prefsToStartInput({ sound: 'none', statusMode: 'on' }), {
    sound: 'none',
    channelStatus: true,
  });
  assert.deepEqual(prefsToStartInput({ sound: 'none', statusMode: 'off' }), {
    sound: 'none',
    channelStatus: false,
  });
});

test('カスタム開始モーダルのパース: 数値・空欄・非整数', () => {
  const ok = parseCustomStartInput({
    work: '50',
    break: ' 10 ',
    long_break: '',
    cycles: '2',
    volume: null,
  });
  assert.equal(ok.ok, true);
  assert.deepEqual(ok.input, {
    workMinutes: 50,
    breakMinutes: 10,
    cycles: 2,
  });

  const bad = parseCustomStartInput({ work: 'abc', cycles: '1.5' });
  assert.equal(bad.ok, false);
  assert.equal(bad.input, null);
  assert.equal(bad.errors.length, 2);
  assert.match(bad.errors[0], /整数/);

  // 負数はパースは通して範囲検証（validateStartOptions）に任せる
  const negative = parseCustomStartInput({ work: '-5' });
  assert.equal(negative.ok, true);
  assert.equal(negative.input.workMinutes, -5);
});

test('ダッシュボードcustomIdのエンコード/デコード', () => {
  const prefs = { sound: 'none', statusMode: 'on' };
  assert.deepEqual(
    decodeDashboardCustomId(encodeDashboardCustomId('dismiss', 'v9', prefs)),
    { action: 'dismiss', voiceChannelId: 'v9', prefs },
  );
  assert.deepEqual(
    decodeDashboardCustomId(encodeDashboardModalCustomId('v9', prefs)),
    { action: 'custom', voiceChannelId: 'v9', prefs },
  );
  // パネル・セッションEmbedとは名前空間が違う
  assert.equal(decodeDashboardCustomId('pomodoro-panel:start:cuckoo:guild'), null);
  assert.equal(decodeDashboardCustomId('pomodoro:pause:v9'), null);
  assert.equal(decodeDashboardCustomId('pomodoro-dash:pause:v9:cuckoo:guild'), null);
  assert.equal(decodeDashboardCustomId(null), null);
  // 壊れたトグル値は既定へ落とす
  assert.deepEqual(
    decodeDashboardCustomId('pomodoro-dash:start:v9:xxx:yyy').prefs,
    { ...DEFAULT_PANEL_PREFS },
  );
});
