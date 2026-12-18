/**
 * ==============================================================================
 * 📊 期間ランキング・キャッシュデータベース (rankDatabase.js)
 * ==============================================================================
 * 旧 discord-level-bot の rankDatabase.js の移植。better-sqlite3（同期）へ
 * 書き換えたが、スキーマとファイル名（ranking.db）は変えていないので、
 * 本番DBファイルのコピーだけで移行できる。
 * 日間・週間・月間・年間それぞれの基準時点スナップショットを保持する。
 * ==============================================================================
 */
import Database from 'better-sqlite3';
import fs from 'node:fs';
import path from 'node:path';
import { logger } from './logger.js';

const TABLES = ['daily_cache', 'weekly_cache', 'monthly_cache', 'yearly_cache'];

// テーブル名は ranking_config.json 由来でSQLへ直接埋め込むため、
// 既知の4テーブル以外は受け付けない（設定ミスで任意テーブルを触らないため）。
function assertTable(tableName) {
  if (!TABLES.includes(tableName)) {
    throw new Error(`不正なランキングテーブルです: ${tableName}`);
  }
}

export function createRankDatabase(dbPath) {
  fs.mkdirSync(path.dirname(dbPath), { recursive: true });
  const db = new Database(dbPath);
  db.pragma('journal_mode = WAL');
  db.pragma('busy_timeout = 10000');
  db.pragma('synchronous = NORMAL');

  for (const table of TABLES) {
    db.exec(`
      CREATE TABLE IF NOT EXISTS ${table} (
        user_id TEXT PRIMARY KEY,
        last_t_xp INTEGER DEFAULT 0,
        last_v_xp INTEGER DEFAULT 0
      )
    `);
  }
  logger.debug('ranking.db の初期化とテーブル作成が完了しました');

  return {
    // 特定の期間テーブルから全データを取得
    getCache(tableName) {
      assertTable(tableName);
      return db.prepare(`SELECT * FROM ${tableName}`).all();
    },

    // 特定の期間テーブルを最新のXP状態で一括更新（リセット）
    updateCache(tableName, users) {
      assertTable(tableName);
      const insert = db.prepare(
        `INSERT INTO ${tableName} (user_id, last_t_xp, last_v_xp) VALUES (?, ?, ?)`,
      );
      const tx = db.transaction(() => {
        db.prepare(`DELETE FROM ${tableName}`).run();
        for (const user of users) {
          insert.run(user.user_id, user.t_xp, user.v_xp);
        }
      });
      tx();
    },

    close() {
      db.close();
    },
  };
}
