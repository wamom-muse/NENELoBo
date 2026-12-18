// レベル（level）機能の入口。bot.js から initLevel(client) で呼ぶ。
//
// - LEVEL_* が未設定なら無効化して従来通り起動する（移行前デプロイで壊れないため）。
// - 一部だけ設定されていたら不足分を警告して無効化する（fail-safe、本体は落とさない）。
// - 有効化に必要な依存（better-sqlite3 等）は有効時のみ遅延 import する。
//   無効時にネイティブモジュールの読み込み失敗で本体が落ちることを避けるため。
import { resolveLevelConfig } from './config.js';

export async function initLevel(client, env = process.env, deps = {}) {
  const { configured, missing, enabled, config } = resolveLevelConfig(env);

  if (!configured) {
    console.log('[level] LEVEL_* 未設定のためレベル機能は無効です');
    return { enabled: false, reason: 'not-configured', missing };
  }
  if (!enabled) {
    console.warn(
      `[level] 設定が不足しているためレベル機能を無効化します。不足: ${missing.join(', ')}`,
    );
    return { enabled: false, reason: 'missing-config', missing };
  }

  try {
    const { createLevelService } = await import('./service.js');
    const service = createLevelService(client, config, deps);
    service.start();
    console.log(
      `[level] レベル機能を有効化しました（guild ${config.guildId}, data ${config.dataDir}）`,
    );
    return { enabled: true, config, service };
  } catch (e) {
    console.error('[level] 初期化に失敗したため無効化します:', e);
    return { enabled: false, reason: 'init-error', error: e };
  }
}
