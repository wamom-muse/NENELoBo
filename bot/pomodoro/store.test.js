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
