import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  WAIT_MESSAGE, inNightlyWindow, maybeShowNightlyWait, queueIsWaiting, shouldShowWait,
} from './nightly-wait.js';

// JST 04:00 = UTC 前日 19:00
const inWindow = new Date('2026-12-28T19:00:00Z');
const outWindow = new Date('2026-12-28T03:00:00Z'); // JST 12:00
const waiting = { queue: { running: 2, waiting_high: 1, waiting_low: 0, max_concurrent: 2 } };
const idle = { queue: { running: 0, waiting_high: 0, waiting_low: 0, max_concurrent: 2 } };

test('深夜枠判定は JST 03:00-06:00、env で初回 0時開始にもできる', () => {
  assert.equal(inNightlyWindow(inWindow, {}), true);
  assert.equal(inNightlyWindow(outWindow, {}), false);
  assert.equal(inNightlyWindow(new Date('2026-12-28T15:30:00Z'), {}), false); // JST 00:30
  assert.equal(
    inNightlyWindow(new Date('2026-12-28T15:30:00Z'), { NIGHTLY_MAINTENANCE_START_HOUR: '0' }),
    true,
  );
});

test('待ち判定は waiting>0 か実行枠が埋まっているとき', () => {
  assert.equal(queueIsWaiting(waiting), true);
  assert.equal(queueIsWaiting({ queue: { running: 2, waiting_high: 0, waiting_low: 0, adaptive: { effective_limit: 2 } } }), true);
  assert.equal(queueIsWaiting(idle), false);
  assert.equal(queueIsWaiting(null), false);
});

test('表示は深夜枠中かつ待ちありのときだけ', () => {
  assert.equal(shouldShowWait({ now: inWindow, healthz: waiting, env: {} }), true);
  assert.equal(shouldShowWait({ now: inWindow, healthz: idle, env: {} }), false);
  assert.equal(shouldShowWait({ now: outWindow, healthz: waiting, env: {} }), false);
});

test('maybeShowNightlyWait は条件成立時のみ1回送り、失敗しても投げない', async () => {
  const sent = [];
  const fetchImpl = async () => ({ ok: true, json: async () => waiting });
  assert.equal(await maybeShowNightlyWait({
    ocrApiUrl: 'http://calc:53744/ocr', send: async (m) => sent.push(m),
    fetchImpl, now: inWindow, env: {},
  }), true);
  assert.deepEqual(sent, [WAIT_MESSAGE]);

  assert.equal(await maybeShowNightlyWait({
    ocrApiUrl: 'http://calc:53744/ocr', send: async () => { throw new Error('x'); },
    fetchImpl, now: inWindow, env: {},
  }), false);
  assert.equal(await maybeShowNightlyWait({
    ocrApiUrl: 'http://calc:53744/ocr', send: async (m) => sent.push(m),
    fetchImpl: async () => { throw new Error('down'); }, now: inWindow, env: {},
  }), false);
});
