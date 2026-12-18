// 認証（verify）機能の入口。bot.js から initVerify(client) で呼ぶ。
//
// - VERIFY_* が未設定なら無効化して従来通り起動する（移行前デプロイで壊れないため）。
// - 一部だけ設定されていたら不足分を警告して無効化する（fail-safe、本体は落とさない）。
// - 有効化に必要な依存（express / better-sqlite3 等）は有効時のみ遅延 import する。
//   無効時にネイティブモジュールの読み込み失敗で本体が落ちることを避けるため。
import { resolveVerifyConfig } from './config.js';

export async function initVerify(client, env = process.env) {
  const { configured, missing, enabled, config } = resolveVerifyConfig(env);

  if (!configured) {
    console.log('[verify] VERIFY_* 未設定のため認証機能は無効です');
    return { enabled: false, reason: 'not-configured', missing };
  }
  if (!enabled) {
    console.warn(
      `[verify] 設定が不足しているため認証機能を無効化します。不足: ${missing.join(', ')}`,
    );
    return { enabled: false, reason: 'missing-config', missing };
  }

  try {
    const [{ createDatabase }, { createVerifyActions, registerVerifyEvents }, { createServer }] =
      await Promise.all([
        import('./database.js'),
        import('./discord.js'),
        import('./server.js'),
      ]);

    const db = createDatabase(config.dbPath);
    const actions = createVerifyActions(client, config, db);
    const app = createServer(actions, config, db);

    const server = await new Promise((resolve, reject) => {
      const srv = app.listen(config.port, () => resolve(srv));
      srv.once('error', reject);
    });

    // Web が立ってからイベント登録する（起動失敗時に参加イベントだけ処理しないため）
    const events = registerVerifyEvents(client, config, db, actions);

    console.log(
      `[verify] 認証機能を有効化しました（port ${config.port}, base ${config.baseUrl}）`,
    );
    return { enabled: true, config, db, server, events };
  } catch (e) {
    console.error('[verify] 認証機能の初期化に失敗したため無効化します:', e);
    return { enabled: false, reason: 'init-error', error: e };
  }
}
