import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createLevelDatabase } from './database.js';
import { createRankDatabase } from './rankDatabase.js';

function withTempDb(fn) {
  return async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-db-'));
    const db = createLevelDatabase(path.join(dir, 'level_system.db'));
    const rankDb = createRankDatabase(path.join(dir, 'ranking.db'));
    try {
      await fn({ dir, db, rankDb });
    } finally {
      try { db.close(); } catch { /* ignore */ }
      try { rankDb.close(); } catch { /* ignore */ }
      fs.rmSync(dir, { recursive: true, force: true });
    }
  };
}

test('getUser: 無ければ初期値で作成して返す', withTempDb(({ db }) => {
  const user = db.getUser('111');
  assert.deepEqual(user, {
    t_xp: 0,
    t_lvl: 1,
    v_xp: 0,
    v_lvl: 1,
    last_message_at: null,
    user_id: '111',
  });
  // 2回目も同じ
  assert.equal(db.getUser('111').t_xp, 0);
}));

test('bulkUpdateXp: UPSERTで更新し、last_message_at はnullで上書きしない', withTempDb(({ db }) => {
  db.bulkUpdateXp([
    { user_id: '111', t_xp: 100, v_xp: 50, t_lvl: 3, v_lvl: 2, last_message_at: 123456 },
    { user_id: '222', t_xp: 10, v_xp: 0, t_lvl: 1, v_lvl: 1, last_message_at: null },
  ]);
  assert.equal(db.getUser('111').t_xp, 100);
  assert.equal(db.getUser('111').last_message_at, '123456');

  db.bulkUpdateXp([
    { user_id: '111', t_xp: 120, v_xp: 60, t_lvl: 3, v_lvl: 2, last_message_at: null },
  ]);
  const user = db.getUser('111');
  assert.equal(user.t_xp, 120);
  assert.equal(user.last_message_at, '123456');
}));

test('getUserRank / getTopUsers: 部門別の順位と上位取得', withTempDb(({ db }) => {
  db.bulkUpdateXp([
    { user_id: 'a', t_xp: 100, v_xp: 0, t_lvl: 3, v_lvl: 1, last_message_at: null },
    { user_id: 'b', t_xp: 50, v_xp: 200, t_lvl: 2, v_lvl: 4, last_message_at: null },
    { user_id: 'c', t_xp: 0, v_xp: 0, t_lvl: 1, v_lvl: 1, last_message_at: null },
  ]);
  assert.equal(db.getUserRank('a', 't_xp'), 1);
  assert.equal(db.getUserRank('b', 't_xp'), 2);
  assert.equal(db.getUserRank('b', 'total_xp'), 1);
  assert.equal(db.getUserRank('a', 'total_xp'), 2);
  // XP 0 と存在しないユーザーは圏外
  assert.equal(db.getUserRank('c', 't_xp'), '---');
  assert.equal(db.getUserRank('nobody', 't_xp'), '---');

  assert.deepEqual(db.getTopUsers('total_xp', 2).map((u) => u.user_id), ['b', 'a']);
  assert.deepEqual(db.getTopUsers('t_xp').map((u) => u.user_id), ['a', 'b', 'c']);

  assert.throws(() => db.getUserRank('a', 't_xp; DROP TABLE users'), /不正なXPカラム/);
  assert.throws(() => db.getTopUsers('password'), /不正なXPカラム/);
}));

test('getAllUsersXp / getAllUsers / deleteUser', withTempDb(({ db }) => {
  db.bulkUpdateXp([
    { user_id: 'a', t_xp: 10, v_xp: 20, t_lvl: 1, v_lvl: 1, last_message_at: 999 },
  ]);
  assert.deepEqual(db.getAllUsersXp(), [
    { user_id: 'a', t_xp: 10, v_xp: 20, last_message_at: '999' },
  ]);
  assert.equal(db.getAllUsers().length, 1);
  db.deleteUser('a');
  assert.equal(db.getAllUsers().length, 0);
}));

test('backup: バックアップファイルが作られ、古い世代は消える', withTempDb(async ({ dir, db }) => {
  db.getUser('a');
  const backupDir = path.join(dir, 'backup');
  fs.mkdirSync(backupDir, { recursive: true });
  const oldPath = path.join(backupDir, '20000101_000000_level_system.db');
  fs.writeFileSync(oldPath, 'old');
  const oldTime = new Date(Date.now() - 10 * 24 * 60 * 60 * 1000);
  fs.utimesSync(oldPath, oldTime, oldTime);

  const created = await db.backup(backupDir, 4);
  assert.ok(fs.existsSync(created));
  assert.ok(!fs.existsSync(oldPath), 'keepDaysより古いバックアップが削除されること');

  // バックアップから開き直してもデータが読める
  const restored = createLevelDatabase(created);
  try {
    assert.equal(restored.getAllUsers().length, 1);
  } finally {
    restored.close();
  }
}));

test('rankDatabase: スナップショットの更新と取得、不正テーブル拒否', withTempDb(({ rankDb }) => {
  assert.deepEqual(rankDb.getCache('weekly_cache'), []);
  rankDb.updateCache('weekly_cache', [
    { user_id: 'a', t_xp: 100, v_xp: 50 },
    { user_id: 'b', t_xp: 10, v_xp: 0 },
  ]);
  assert.deepEqual(
    rankDb.getCache('weekly_cache').sort((x, y) => x.user_id.localeCompare(y.user_id)),
    [
      { user_id: 'a', last_t_xp: 100, last_v_xp: 50 },
      { user_id: 'b', last_t_xp: 10, last_v_xp: 0 },
    ],
  );
  // 更新は全置換
  rankDb.updateCache('weekly_cache', [{ user_id: 'a', t_xp: 200, v_xp: 60 }]);
  assert.deepEqual(rankDb.getCache('weekly_cache'), [
    { user_id: 'a', last_t_xp: 200, last_v_xp: 60 },
  ]);

  assert.throws(() => rankDb.getCache('users'), /不正なランキングテーブル/);
  assert.throws(() => rankDb.updateCache('weekly_cache; DROP TABLE users', []), /不正なランキングテーブル/);
}));

test('既存DBファイルを開き直してもデータが残る（コピー移行の前提）', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-db-'));
  const dbPath = path.join(dir, 'level_system.db');
  try {
    const first = createLevelDatabase(dbPath);
    first.bulkUpdateXp([
      { user_id: 'a', t_xp: 500, v_xp: 300, t_lvl: 5, v_lvl: 4, last_message_at: 42 },
    ]);
    first.close();

    const second = createLevelDatabase(dbPath);
    try {
      assert.equal(second.getUser('a').t_xp, 500);
      assert.equal(second.getUser('a').v_lvl, 4);
    } finally {
      second.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
