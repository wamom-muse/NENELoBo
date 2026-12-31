// アカウント統合（identity）機能の入口。bot.js から initIdentity(client) で呼ぶ。
//
// level / temp-channels より先に作り、service を deps 経由で両方へ渡す。
// 初期化に失敗しても本体は落とさず、全員「自分自身が代表」の
// no-op 実装へフォールバックする（連携なしの従来動作）。
import { resolveIdentityConfig } from './config.js';
import { createIdentityService, createNoopIdentity } from './service.js';

export { createNoopIdentity };

export function initIdentity(client, env = process.env, deps = {}) {
  const { enabled, config } = resolveIdentityConfig(env);
  if (!enabled) {
    console.log('[identity] アカウント統合機能は無効です（IDENTITY_ENABLED=0）');
    return { enabled: false, reason: 'disabled-by-env', config, service: createNoopIdentity() };
  }
  try {
    const service = createIdentityService(client, config, deps);
    service.start();
    return { enabled: true, config, service };
  } catch (err) {
    console.error('[identity] 初期化に失敗したため無効化します:', err);
    return { enabled: false, reason: 'init-error', error: err, config, service: createNoopIdentity() };
  }
}
