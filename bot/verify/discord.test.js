import assert from 'node:assert/strict';
import test from 'node:test';
import { runVerifyTimeoutCheck } from './discord.js';

function fakeDb(rows) {
  const remaining = new Map(rows.map((r) => [r.discord_id, r]));
  return {
    remaining,
    getPendingOlderThan: () => [...remaining.values()],
    deleteMember: (id) => remaining.delete(id),
  };
}

function fakeLogger() {
  const lines = [];
  return {
    lines,
    log: (...args) => lines.push(args.join(' ')),
    error: (...args) => lines.push(args.join(' ')),
  };
}

const config = { joinTimeoutHours: 24 };

test('脱退済みユーザーはDBから消えて繰り返し処理されない', async () => {
  const db = fakeDb([{ discord_id: 'gone-1' }, { discord_id: 'gone-2' }]);
  const logger = fakeLogger();
  let grants = 0;
  const actions = {
    getMemberState: async () => (
      { isMember: false, hasVerified: false, hasUnverified: false }),
    grantUnverifiedRole: async () => { grants += 1; },
  };

  await runVerifyTimeoutCheck(config, db, actions, logger);
  assert.equal(db.remaining.size, 0);
  assert.equal(grants, 0);
  assert.ok(logger.lines.every((l) => !l.includes('処理に失敗')));

  // 2回目（5分後の定期チェック）では対象自体が残っていない
  await runVerifyTimeoutCheck(config, db, actions, logger);
  assert.equal(db.remaining.size, 0);
});

test('状態確認後に退出してUnknown Memberになっても片付く', async () => {
  const db = fakeDb([{ discord_id: 'gone-1' }]);
  const logger = fakeLogger();
  const actions = {
    getMemberState: async () => (
      { isMember: true, hasVerified: false, hasUnverified: false }),
    grantUnverifiedRole: async () => {
      const err = new Error('Unknown Member');
      err.code = 10007;
      throw err;
    },
  };

  await runVerifyTimeoutCheck(config, db, actions, logger);
  assert.equal(db.remaining.size, 0);
  assert.ok(logger.lines.every((l) => !l.includes('処理に失敗')));
});

test('認証済みは消え、未認証の在籍者は非認証化されて消える', async () => {
  const db = fakeDb([{ discord_id: 'ok-1' }, { discord_id: 'pending-1' }]);
  const granted = [];
  const actions = {
    getMemberState: async (id) => ({
      isMember: true,
      hasVerified: id === 'ok-1',
      hasUnverified: false,
    }),
    grantUnverifiedRole: async (id) => { granted.push(id); },
  };

  await runVerifyTimeoutCheck(config, db, actions, fakeLogger());
  assert.deepEqual(granted, ['pending-1']);
  assert.equal(db.remaining.size, 0);
});

test('その他のエラーはレコードを残して次回再試行する', async () => {
  const db = fakeDb([{ discord_id: 'pending-1' }]);
  const logger = fakeLogger();
  const actions = {
    getMemberState: async () => { throw new Error('gateway down'); },
    grantUnverifiedRole: async () => {},
  };

  await runVerifyTimeoutCheck(config, db, actions, logger);
  assert.equal(db.remaining.size, 1);
  assert.ok(logger.lines.some((l) => l.includes('処理に失敗')));
});
