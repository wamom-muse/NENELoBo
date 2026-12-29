// ポモドーロ機能の入口。bot.js から initPomodoro(client) で呼ぶ。
//
// - POMODORO_ENABLED=0 で無効化できる。既定は有効。
// - 初期化に失敗しても本体は落とさない（fail-safe）。
import { resolvePomodoroConfig } from './config.js';

export async function initPomodoro(client, env = process.env, deps = {}) {
  const { enabled, reason, config } = resolvePomodoroConfig(env);

  if (!enabled) {
    console.log(`[pomodoro] ポモドーロ機能は無効です（${reason}）`);
    return { enabled: false, reason, config };
  }

  try {
    const { createPomodoroService } = await import('./service.js');
    const service = createPomodoroService(client, config, deps);
    service.start();
    return { enabled: true, config, service };
  } catch (err) {
    console.error('[pomodoro] 初期化に失敗したため無効化します:', err);
    return { enabled: false, reason: 'init-error', error: err, config };
  }
}
