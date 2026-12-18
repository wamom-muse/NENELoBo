import session from 'express-session';

/**
 * better-sqlite3（既存DB）を使ったセッションストア。
 * MemoryStore は再起動で全セッションが消え、メモリリークの警告も出るため置き換える。
 * sessions テーブルは database.js のスキーマで作成される。
 * 旧 toS-Verify-Bot の sessionStore.js の移植（DBを注入する形に変更）。
 */
export class SqliteSessionStore extends session.Store {
  constructor(db) {
    super();
    this.db = db;
    // 期限切れセッションの定期掃除（プロセスを生かし続けないよう unref）
    this.cleanupTimer = setInterval(() => {
      try {
        this.db.deleteExpiredSessions(Date.now());
      } catch (e) {
        console.error('[session] 期限切れセッションの削除に失敗:', e.message);
      }
    }, 60 * 60 * 1000);
    this.cleanupTimer.unref();
  }

  static expiresAt(sess) {
    const cookie = (sess && sess.cookie) || {};
    if (cookie.expires) {
      const t = new Date(cookie.expires).getTime();
      if (Number.isFinite(t)) return t;
    }
    if (typeof cookie.maxAge === 'number') {
      return Date.now() + cookie.maxAge;
    }
    return Date.now() + 30 * 60 * 1000;
  }

  get(sid, callback) {
    try {
      const row = this.db.getSession(sid);
      if (!row) return callback(null, null);
      if (row.expires_at <= Date.now()) {
        this.db.destroySession(sid);
        return callback(null, null);
      }
      return callback(null, JSON.parse(row.data));
    } catch (e) {
      return callback(e);
    }
  }

  set(sid, sess, callback) {
    try {
      this.db.setSession(sid, JSON.stringify(sess), SqliteSessionStore.expiresAt(sess));
      if (callback) callback(null);
    } catch (e) {
      if (callback) callback(e);
    }
  }

  destroy(sid, callback) {
    try {
      this.db.destroySession(sid);
      if (callback) callback(null);
    } catch (e) {
      if (callback) callback(e);
    }
  }

  touch(sid, sess, callback) {
    try {
      this.db.touchSession(sid, SqliteSessionStore.expiresAt(sess));
      if (callback) callback(null);
    } catch (e) {
      if (callback) callback(e);
    }
  }
}
