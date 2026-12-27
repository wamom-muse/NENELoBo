// お知らせ連動・新曲チャレンジ機能の入口。bot.js から
// initAnnouncementRanking(client) で呼ぶ。初期化に失敗しても
// 本体は落とさない（fail-safe）。
import { resolveAnnouncementRankingConfig } from './config.js';

export async function initAnnouncementRanking(client, env = process.env, deps = {}) {
  const config = resolveAnnouncementRankingConfig(env);
  try {
    const { createAnnouncementRankingService } = await import('./service.js');
    const service = createAnnouncementRankingService(client, config, deps);
    service.start();
    return { enabled: true, config, service };
  } catch (err) {
    console.error('[announcement-ranking] 初期化に失敗したため無効化します:', err);
    return { enabled: false, reason: 'init-error', error: err, config };
  }
}
