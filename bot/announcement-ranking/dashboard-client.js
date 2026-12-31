// dashboard 内部APIとのやり取り。
// 修正・ラベル・card-state の正は dashboard の統一エントリで、
// bot 側では再実装しない。ランキング有効ギルド許可リストと
// ユーザー一覧は逆に bot 側設定・メンバー一覧が正で、
// dashboard へ同期する。
import fetch from 'node-fetch';
import { dashboardInternalUrl, internalSecret } from '../sekai-send.js';

async function postInternal(path, body, deps = {}) {
  const env = deps.env || process.env;
  const secret = internalSecret(env);
  if (!secret) return null;
  const fetchImpl = deps.fetchImpl || fetch;
  try {
    const res = await fetchImpl(`${dashboardInternalUrl(env)}${path}`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Internal-Secret': secret,
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(deps.timeoutMs || 15000),
    });
    if (!res.ok) {
      // 失敗のたびに全スタックを出すとログが埋まるため1行だけ残す
      // （2026-12-31、dashboard詰まりの15秒タイムアウトで12回分）。
      // 再試行は呼び出し側のtickが担うので間隔は変えない。
      console.error(
        `[announcement-ranking] dashboard内部API ${path} が HTTP ${res.status} を返しました`);
      return null;
    }
    return await res.json().catch(() => null);
  } catch (e) {
    console.error(
      `[announcement-ranking] dashboard内部API ${path} への接続に失敗: `
      + `${e?.name || 'Error'}: ${e?.message || e}`);
    return null;
  }
}

/**
 * 設定チャンネル・期間・対象曲の統一エントリ一覧を返す。
 * 失敗時は null（呼び出し側は前回表示を維持して次回再試行する）。
 */
export async function fetchRankingEntries(params, deps = {}) {
  const data = await postInternal('/internal/ranking-entries', {
    guild_id: String(params.guildId),
    channel_id: String(params.channelId),
    song_title: params.songTitle,
    start_at: new Date(params.startMs).toISOString(),
    end_at: new Date(params.endMs).toISOString(),
  }, deps);
  if (!data || !Array.isArray(data.entries)) return null;
  return data.entries;
}

/**
 * 自己ベスト台帳から対象曲の過去ベストを引く（復刻の初期順位用）。
 * 旧リザルトチャンネル分も含めるためチャンネルでは絞らず、
 * ギルド単位で引く。失敗時は null（呼び出し側は期間内集計だけで
 * ボードを出し、次回再試行する）。
 */
export async function fetchBestLedger(params, deps = {}) {
  const data = await postInternal('/internal/best-ledger', {
    guild_id: String(params.guildId),
    // 台帳の song_id は曲名から引いた値で同名曲ではずれ得るため、
    // 曲名だけで引く
    song_title: params.songTitle,
  }, deps);
  if (!data || !Array.isArray(data.rows)) return null;
  return data.rows;
}

/**
 * ランキング有効ギルド一覧を dashboard へ同期する。
 * 自己ベスト台帳はこのギルドのデータだけを持つ。
 * 成功したら true。失敗時は次回 tick で再試行する。
 */
export async function syncRankingGuilds(guilds, deps = {}) {
  const data = await postInternal('/internal/best-ledger/guilds', {
    guilds: guilds.map((g) => ({
      guild_id: String(g.guildId),
      result_channel_id: g.resultChannelId
        ? String(g.resultChannelId) : null,
    })),
  }, deps);
  return data?.ok === true;
}

/**
 * ランキング有効ギルドのメンバー全一覧を dashboard の
 * ユーザー一覧へ同期する。載っていない既存ユーザーは
 * dashboard 側で脱退扱いになるため、部分的な一覧は送らない。
 */
export async function syncUserDirectory(guildId, members, deps = {}) {
  const data = await postInternal('/internal/user-directory/sync', {
    guild_id: String(guildId),
    members: members.map((m) => ({
      user_id: String(m.userId),
      display_name: m.displayName || null,
      username: m.username || null,
    })),
  }, deps);
  return data?.ok === true;
}
