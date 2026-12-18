// 一時チャンネル（チケット / 一時VC）機能の入口。bot.js から
// initTempChannels(client) で呼ぶ。
//
// - TEMP_CHANNELS_ENABLED=0 で無効化できる。既定は有効で、実際の
//   設定は Discord 上の管理者コマンド（/ticket panel、/temp-voice setup）
//   で行い、状態ファイルに保存される。
// - 初期化に失敗しても本体は落とさない（fail-safe）。
import { resolveTempChannelsConfig } from './config.js';

export async function initTempChannels(client, env = process.env, deps = {}) {
  const { enabled, reason, config } = resolveTempChannelsConfig(env);

  if (!enabled) {
    console.log(`[temp-channels] 一時チャンネル機能は無効です（${reason}）`);
    return { enabled: false, reason, config };
  }

  try {
    const { createTempChannelsService } = await import('./service.js');
    const service = createTempChannelsService(client, config, deps);
    service.start();
    return { enabled: true, config, service };
  } catch (err) {
    console.error('[temp-channels] 初期化に失敗したため無効化します:', err);
    return { enabled: false, reason: 'init-error', error: err, config };
  }
}
