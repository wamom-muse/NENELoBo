// 認証（verify）用 SQLite。旧 toS-Verify-Bot の database.js の移植。
// スキーマは旧 db/schema.sql と同一（members / sessions を同じファイルに持つ）ため、
// 旧 db/data.sqlite をそのままコピーして移行できる。
import Database from 'better-sqlite3';
import fs from 'node:fs';
import path from 'node:path';

const SCHEMA_SQL = `
CREATE TABLE IF NOT EXISTS members (
  discord_id      TEXT PRIMARY KEY,
  guild_id        TEXT NOT NULL,
  username        TEXT,
  joined_at       INTEGER NOT NULL,
  wrong_streak    INTEGER NOT NULL DEFAULT 0,
  cooldown_until  INTEGER NOT NULL DEFAULT 0,
  welcome_message_id TEXT,
  assigned_questions TEXT,
  updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  sid        TEXT PRIMARY KEY,
  data       TEXT NOT NULL,
  expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions (expires_at);
`;

export function createDatabase(dbPath) {
  fs.mkdirSync(path.dirname(dbPath), { recursive: true });
  const db = new Database(dbPath);
  db.pragma('journal_mode = WAL');
  db.exec(SCHEMA_SQL);

  function getMember(discordId) {
    return db.prepare('SELECT * FROM members WHERE discord_id = ?').get(discordId);
  }

  return {
    // 参加時（再参加含む）に呼ぶ。既存レコードがあってもリセットする。
    upsertJoin(discordId, guildId, username, welcomeMessageId = null) {
      const now = Date.now();
      db.prepare(`
        INSERT INTO members (discord_id, guild_id, username, joined_at, wrong_streak, cooldown_until, welcome_message_id, updated_at)
        VALUES (@discordId, @guildId, @username, @now, 0, 0, @welcomeMessageId, @now)
        ON CONFLICT(discord_id) DO UPDATE SET
          guild_id = @guildId,
          username = @username,
          joined_at = @now,
          wrong_streak = 0,
          cooldown_until = 0,
          welcome_message_id = COALESCE(@welcomeMessageId, welcome_message_id),
          updated_at = @now
      `).run({ discordId, guildId, username, welcomeMessageId, now });
    },

    getMember,

    setAssignedQuestions(discordId, questionIds) {
      const jsonStr = questionIds ? JSON.stringify(questionIds) : null;
      db.prepare(`
        UPDATE members
        SET assigned_questions = ?, updated_at = ?
        WHERE discord_id = ?
      `).run(jsonStr, Date.now(), discordId);
    },

    incrementWrongStreak(discordId) {
      db.prepare('UPDATE members SET wrong_streak = wrong_streak + 1, updated_at = ? WHERE discord_id = ?')
        .run(Date.now(), discordId);
      return getMember(discordId).wrong_streak;
    },

    resetWrongStreak(discordId) {
      db.prepare('UPDATE members SET wrong_streak = 0, updated_at = ? WHERE discord_id = ?')
        .run(Date.now(), discordId);
    },

    setCooldown(discordId, untilTimestampMs) {
      db.prepare('UPDATE members SET cooldown_until = ?, updated_at = ? WHERE discord_id = ?')
        .run(untilTimestampMs, Date.now(), discordId);
    },

    getPendingOlderThan(cutoffTimestampMs) {
      return db.prepare('SELECT * FROM members WHERE joined_at < ?')
        .all(cutoffTimestampMs);
    },

    deleteMember(discordId) {
      db.prepare('DELETE FROM members WHERE discord_id = ?').run(discordId);
    },

    // ---- セッションストア用 ----
    getSession(sid) {
      return db.prepare('SELECT data, expires_at FROM sessions WHERE sid = ?').get(sid);
    },

    setSession(sid, data, expiresAt) {
      db.prepare(`
        INSERT INTO sessions (sid, data, expires_at) VALUES (?, ?, ?)
        ON CONFLICT(sid) DO UPDATE SET data = excluded.data, expires_at = excluded.expires_at
      `).run(sid, data, expiresAt);
    },

    destroySession(sid) {
      db.prepare('DELETE FROM sessions WHERE sid = ?').run(sid);
    },

    touchSession(sid, expiresAt) {
      db.prepare('UPDATE sessions SET expires_at = ? WHERE sid = ?').run(expiresAt, sid);
    },

    deleteExpiredSessions(now) {
      db.prepare('DELETE FROM sessions WHERE expires_at <= ?').run(now);
    },

    close() {
      db.close();
    },
  };
}
