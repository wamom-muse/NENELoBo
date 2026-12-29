import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { PomodoroStore } from './store.js';

function tempDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'pomodoro-store-'));
}

test('store: 保存して読み戻せる（複数セッション）', () => {
  const dir = tempDir();
  const store = new PomodoroStore(dir);
  store.load();
  store.state.sessions['g1:v1'] = { guildId: 'g1', voiceChannelId: 'v1' };
  store.state.sessions['g1:v2'] = { guildId: 'g1', voiceChannelId: 'v2' };
  store.save();

  const reloaded = new PomodoroStore(dir);
  reloaded.load();
  assert.deepEqual(Object.keys(reloaded.state.sessions).sort(), ['g1:v1', 'g1:v2']);
  // 一時ファイルが残っていない（rename済み）
  assert.deepEqual(fs.readdirSync(dir), ['state.json']);
});

test('store: ファイルが無ければ空から始める', () => {
  const store = new PomodoroStore(tempDir());
  store.load();
  assert.deepEqual(store.state.sessions, {});
});

test('store: 壊れたファイルは退避して初期化する', () => {
  const dir = tempDir();
  fs.writeFileSync(path.join(dir, 'state.json'), '{broken json');
  const store = new PomodoroStore(dir);
  store.load();
  assert.deepEqual(store.state.sessions, {});
  const files = fs.readdirSync(dir);
  assert.equal(files.length, 1);
  assert.match(files[0], /^state\.json\.broken-\d+$/);
  // 退避後も保存できる
  store.save();
  assert.ok(fs.existsSync(path.join(dir, 'state.json')));
});

test('store: sessionsが壊れた形でも空に直す', () => {
  const dir = tempDir();
  fs.writeFileSync(
    path.join(dir, 'state.json'),
    JSON.stringify({ version: 1, sessions: 'nope' }),
  );
  const store = new PomodoroStore(dir);
  store.load();
  assert.deepEqual(store.state.sessions, {});
});

test('store: settings保存・旧state（settings無し）後方互換・壊れたsettings', () => {
  const dir = tempDir();
  const store = new PomodoroStore(dir);
  store.load();
  store.state.settings.g1 = {
    channelStatus: false,
    texts: { work: '集中！' },
  };
  store.save();
  const reloaded = new PomodoroStore(dir);
  reloaded.load();
  assert.deepEqual(reloaded.state.settings.g1, {
    channelStatus: false,
    texts: { work: '集中！' },
  });

  // settings の無い旧state
  const oldDir = tempDir();
  fs.writeFileSync(
    path.join(oldDir, 'state.json'),
    JSON.stringify({ version: 1, sessions: {} }),
  );
  const old = new PomodoroStore(oldDir);
  old.load();
  assert.deepEqual(old.state.settings, {});

  // settings が壊れた形
  const brokenDir = tempDir();
  fs.writeFileSync(
    path.join(brokenDir, 'state.json'),
    JSON.stringify({ version: 1, sessions: {}, settings: 'nope' }),
  );
  const broken = new PomodoroStore(brokenDir);
  broken.load();
  assert.deepEqual(broken.state.settings, {});
});

test('store: dashboards保存・旧state（dashboards無し）後方互換・壊れたdashboards', () => {
  const dir = tempDir();
  const store = new PomodoroStore(dir);
  store.load();
  store.state.dashboards['g1:v1'] = {
    guildId: 'g1',
    voiceChannelId: 'v1',
    textChannelId: 't1',
    messageId: 'm1',
    suppressed: false,
    prefs: { sound: 'cuckoo', statusMode: 'guild' },
  };
  store.save();
  const reloaded = new PomodoroStore(dir);
  reloaded.load();
  assert.equal(reloaded.state.dashboards['g1:v1'].messageId, 'm1');

  const oldDir = tempDir();
  fs.writeFileSync(
    path.join(oldDir, 'state.json'),
    JSON.stringify({ version: 1, sessions: {}, settings: {} }),
  );
  const old = new PomodoroStore(oldDir);
  old.load();
  assert.deepEqual(old.state.dashboards, {});

  const brokenDir = tempDir();
  fs.writeFileSync(
    path.join(brokenDir, 'state.json'),
    JSON.stringify({ version: 1, sessions: {}, dashboards: 'nope' }),
  );
  const broken = new PomodoroStore(brokenDir);
  broken.load();
  assert.deepEqual(broken.state.dashboards, {});
});
