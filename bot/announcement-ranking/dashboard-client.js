// dashboard 内部APIからランキング対象エントリを取得する。
// 修正・ラベル・card-state の正は dashboard の統一エントリで、
// bot 側では再実装しない。
import fetch from 'node-fetch';
import { dashboardInternalUrl, internalSecret } from '../sekai-send.js';

/**
 * 設定チャンネル・期間・対象曲の統一エントリ一覧を返す。
 * 失敗時は null（呼び出し側は前回表示を維持して次回再試行する）。
 */
export async function fetchRankingEntries(params, deps = {}) {
  const env = deps.env || process.env;
  const secret = internalSecret(env);
  if (!secret) return null;
  const fetchImpl = deps.fetchImpl || fetch;
  try {
    const res = await fetchImpl(
      `${dashboardInternalUrl(env)}/internal/ranking-entries`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Internal-Secret': secret,
        },
        body: JSON.stringify({
          guild_id: String(params.guildId),
          channel_id: String(params.channelId),
          song_title: params.songTitle,
          start_at: new Date(params.startMs).toISOString(),
          end_at: new Date(params.endMs).toISOString(),
        }),
        signal: AbortSignal.timeout(deps.timeoutMs || 15000),
      },
    );
    if (!res.ok) return null;
    const data = await res.json().catch(() => null);
    if (!data || !Array.isArray(data.entries)) return null;
    return data.entries;
  } catch (e) {
    console.error('[announcement-ranking] dashboard 内部APIへの接続に失敗:', e);
    return null;
  }
}
