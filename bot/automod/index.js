// 自動モデレーション（automod）機能の入口。bot.js から
// initAutomod(client) で呼ぶ。
//
// - 第一段階は検知専用（dry-run）。処罰はせずログチャンネルへ流すだけ。
// - AUTOMOD_LOG_CHANNEL_ID 未設定なら無効化して従来通り起動する。
// - 初期化に失敗しても本体は落とさない（fail-safe）。
import { resolveAutomodConfig } from './config.js';

export async function initAutomod(client, env = process.env, deps = {}) {
  const { enabled, reason, config } = resolveAutomodConfig(env);

  if (!enabled) {
    console.log(`[automod] 自動モデレーションは無効です（${reason}）`);
    return { enabled: false, reason, config };
  }

  try {
    const { createAutomodService } = await import('./service.js');
    const service = createAutomodService(client, config, deps);
    service.start();
    return { enabled: true, config, service };
  } catch (err) {
    console.error('[automod] 初期化に失敗したため無効化します:', err);
    return { enabled: false, reason: 'init-error', error: err, config };
  }
}
