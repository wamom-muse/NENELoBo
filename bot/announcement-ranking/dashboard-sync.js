// dashboard 同期（台帳の許可リスト・ユーザー一覧）。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。

const MEMBER_SYNC_INTERVAL_MS = 24 * 60 * 60 * 1000;
const MEMBER_SYNC_RETRY_MS = 60 * 60 * 1000;

export function createDashboardSync(ctx) {
  const { client, config, logger, nowFn, syncRankingGuildsFn, syncUserDirectoryFn, store, lastKnownNames, targetGuildIds } = ctx;
  let lastGuildSyncHash = null;
  const memberSyncDueAt = new Map(); // guildId -> ms

  // ---- dashboard 同期（台帳の許可リスト・ユーザー一覧） ----
  // 正は bot 側設定とメンバー一覧。失敗しても bot 本体は止めず、
  // 次回 tick で再試行する。

  function rankingEnabledGuilds() {
    return targetGuildIds()
      .map((guildId) => ({ guildId, settings: store.guildSettings(guildId) }))
      .filter(({ settings }) => settings.ranking.enabled)
      .map(({ guildId, settings }) => ({
        guildId,
        resultChannelId: settings.ranking.resultChannelId ?? null,
      }));
  }

  async function syncDashboardGuilds() {
    const guilds = rankingEnabledGuilds();
    const hash = JSON.stringify(guilds);
    if (hash === lastGuildSyncHash) return true;
    try {
      const ok = await syncRankingGuildsFn(guilds, { env: config.env });
      if (ok) lastGuildSyncHash = hash;
      return ok;
    } catch (err) {
      logger.error(
        '[announcement-ranking] ランキング有効ギルド同期に失敗: '
        + `${err?.name || 'Error'}: ${err?.message || err}`);
      return false;
    }
  }

  async function syncGuildMembers(guildId) {
    const guild = client.guilds.cache.get(guildId)
      ?? await client.guilds.fetch(guildId);
    // 全メンバー取得。失敗・部分取得では同期しない
    // （脱退と誤認して present を一斉に落とさないため）
    const fetched = await guild.members.fetch();
    if (!fetched || typeof fetched.values !== 'function') {
      throw new Error('メンバー一覧を取得できませんでした');
    }
    const members = [...fetched.values()]
      .filter((member) => !member.user?.bot)
      .map((member) => ({
        userId: String(member.id ?? member.user?.id ?? ''),
        displayName: member.displayName || null,
        username: member.user?.username || null,
      }))
      .filter((member) => member.userId);
    if (!members.length) {
      throw new Error('メンバー一覧が空でした');
    }
    for (const member of members) {
      const name = member.displayName || member.username;
      if (name) lastKnownNames.set(`${guildId}:${member.userId}`, name);
    }
    const ok = await syncUserDirectoryFn(
      guildId, members, { env: config.env });
    if (!ok) throw new Error('ユーザー一覧の同期に失敗しました');
    return true;
  }

  async function maybeSyncDashboard() {
    await syncDashboardGuilds();
    const now = nowFn();
    for (const { guildId } of rankingEnabledGuilds()) {
      if (now < (memberSyncDueAt.get(guildId) ?? 0)) continue;
      try {
        await syncGuildMembers(guildId);
        memberSyncDueAt.set(guildId, now + MEMBER_SYNC_INTERVAL_MS);
      } catch (err) {
        logger.error(
          `[announcement-ranking] ユーザー一覧同期に失敗 (${guildId}): `
          + `${err?.name || 'Error'}: ${err?.message || err}`);
        memberSyncDueAt.set(guildId, now + MEMBER_SYNC_RETRY_MS);
      }
    }
  }

  return { rankingEnabledGuilds, syncDashboardGuilds, syncGuildMembers, maybeSyncDashboard };
}
