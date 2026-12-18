/**
 * ==============================================================================
 * 📂 データベースアクセスレイヤー (database.js)
 * ==============================================================================
 * 旧 discord-level-bot の database.js の移植。sqlite3/sqlite（非同期）から
 * better-sqlite3（同期）へ書き換えたが、スキーマとファイル名
 * （level_system.db）は変えていないので、本番DBファイルのコピーだけで移行できる。
 *
 * - WAL モード、busy_timeout、synchronous=NORMAL は旧実装と同じ。
 * - 同期APIのため旧実装の SQLITE_BUSY リトライ（runWithRetry）は不要になった。
 *   busy_timeout の範囲で SQLite 側が待つ。
 * - オンラインバックアップは better-sqlite3 の db.backup() を使う。
 * ==============================================================================
 */
import Database from 'better-sqlite3';
import fs from 'node:fs';
import path from 'node:path';
import { logger } from './logger.js';

const SCHEMA_SQL = `
CREATE TABLE IF NOT EXISTS users (
  user_id TEXT PRIMARY KEY,
  t_xp INTEGER DEFAULT 0,
  t_lvl INTEGER DEFAULT 1,
  v_xp INTEGER DEFAULT 0,
  v_lvl INTEGER DEFAULT 1,
  last_message_at TEXT
)
`;

// 順位・上位取得で許可するカラム（SQLへ直接埋め込むためホワイトリストで固定する）
const XP_COLUMNS = new Set(['t_xp', 'v_xp', 'total_xp']);

function assertXpColumn(column) {
  if (!XP_COLUMNS.has(column)) {
    throw new Error(`不正なXPカラムです: ${column}`);
  }
}

export function createLevelDatabase(dbPath) {
  fs.mkdirSync(path.dirname(dbPath), { recursive: true });
  const db = new Database(dbPath);
  db.pragma('journal_mode = WAL');
  db.pragma('busy_timeout = 10000');
  db.pragma('synchronous = NORMAL');
  db.exec(SCHEMA_SQL);
  logger.debug('データベースが正常に初期化されました');

  const bulkUpdateStmt = db.prepare(`
    INSERT INTO users (user_id, t_xp, v_xp, t_lvl, v_lvl, last_message_at)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT(user_id) DO UPDATE SET
      t_xp = excluded.t_xp,
      v_xp = excluded.v_xp,
      t_lvl = excluded.t_lvl,
      v_lvl = excluded.v_lvl,
      last_message_at = CASE WHEN excluded.last_message_at IS NOT NULL THEN excluded.last_message_at ELSE users.last_message_at END
  `);
  const bulkUpdateTx = db.transaction((updates) => {
    for (const u of updates) {
      bulkUpdateStmt.run(
        u.user_id,
        u.t_xp,
        u.v_xp,
        u.t_lvl,
        u.v_lvl,
        u.last_message_at != null ? String(u.last_message_at) : null,
      );
    }
  });

  return {
    // ユーザーデータを取得する（存在しない場合は自動的に作成する）
    getUser(userId) {
      let res = db
        .prepare('SELECT t_xp, t_lvl, v_xp, v_lvl, last_message_at FROM users WHERE user_id = ?')
        .get(userId);

      if (!res) {
        db.prepare('INSERT OR IGNORE INTO users (user_id) VALUES (?)').run(userId);
        res = db
          .prepare('SELECT t_xp, t_lvl, v_xp, v_lvl, last_message_at FROM users WHERE user_id = ?')
          .get(userId) || { t_xp: 0, t_lvl: 1, v_xp: 0, v_lvl: 1, last_message_at: null };
      }

      return {
        t_xp: res.t_xp,
        t_lvl: res.t_lvl,
        v_xp: res.v_xp,
        v_lvl: res.v_lvl,
        last_message_at: res.last_message_at || null,
        user_id: userId,
      };
    },

    createUser(userId) {
      db.prepare('INSERT INTO users (user_id) VALUES (?)').run(userId);
    },

    bulkUpdateXp(updates) {
      if (updates.length === 0) return;
      bulkUpdateTx(updates);
    },

    getUserRank(userId, column) {
      assertXpColumn(column);
      const expr = column === 'total_xp' ? '(t_xp + v_xp)' : column;
      const user = db
        .prepare(`SELECT ${expr} as xp FROM users WHERE user_id = ?`)
        .get(userId);

      // ユーザーが存在しない、またはXPが0の場合は「圏外」とする
      if (!user || user.xp === 0) {
        return '---';
      }

      const res = db
        .prepare(
          `SELECT COUNT(*) + 1 as rank FROM users WHERE ${expr} > (SELECT ${expr} FROM users WHERE user_id = ?)`,
        )
        .get(userId);
      return res ? res.rank : '---';
    },

    getTopUsers(column, limit = 5) {
      assertXpColumn(column);
      if (column === 'total_xp') {
        return db
          .prepare(
            'SELECT user_id, t_xp, v_xp, (t_xp + v_xp) as total_xp FROM users ORDER BY total_xp DESC LIMIT ?',
          )
          .all(limit);
      }
      return db
        .prepare(`SELECT user_id, t_xp, v_xp FROM users ORDER BY ${column} DESC LIMIT ?`)
        .all(limit);
    },

    // ランキング集計用に全ユーザーの最新XPデータを取得する
    getAllUsersXp() {
      return db.prepare('SELECT user_id, t_xp, v_xp, last_message_at FROM users').all();
    },

    getAllUsers() {
      return db.prepare('SELECT * FROM users').all();
    },

    deleteUser(userId) {
      db.prepare('DELETE FROM users WHERE user_id = ?').run(userId);
      logger.info(`🗑️ データベースからユーザー ${userId} のデータを完全に削除したよ。`);
    },

    /**
     * データベースを指定の場所にバックアップし、世代管理を行う
     * @param {string} backupDir バックアップ先のディレクトリ
     * @param {number} keepDays 保存する日数
     */
    async backup(backupDir, keepDays = 4) {
      fs.mkdirSync(backupDir, { recursive: true });

      try {
        db.pragma('wal_checkpoint(PASSIVE)');
      } catch (err) {
        logger.warn(
          'チェックポイントの実行に失敗したけど、バックアップは続行するね:',
          err.message,
        );
      }

      const timestamp = new Date()
        .toISOString()
        .replace(/T/, '_')
        .replace(/:/g, '')
        .replace(/\..+/, '')
        .replace(/-/g, '');
      const targetPath = path.join(backupDir, `${timestamp}_level_system.db`);

      await db.backup(targetPath);

      // 世代管理（keepDays以上前のファイルを削除）
      const now = Date.now();
      for (const file of fs.readdirSync(backupDir)) {
        if (!file.endsWith('.db')) continue;
        const filePath = path.join(backupDir, file);
        const stats = fs.statSync(filePath);
        if (now - stats.mtime.getTime() > keepDays * 24 * 60 * 60 * 1000) {
          fs.unlinkSync(filePath);
        }
      }

      return targetPath;
    },

    close() {
      db.close();
      logger.info('🔒 データベース接続が閉じられました。');
    },
  };
}
