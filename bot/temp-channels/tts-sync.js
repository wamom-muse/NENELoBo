// TTS-Bot連携（Bot ID取得・上書き同期・開始/停止通知）。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。

export function createTempChannelTtsSync(ctx) {
  const { fetchChannel, ttsLink, ttsOverwritesSyncedGuilds } = ctx;
  const setupsInGuild = (...args) => ctx.setupsInGuild(...args);
  const tempVoicesForSetup = (...args) => ctx.tempVoicesForSetup(...args);
  const syncPairedTextVisibility = (...args) => ctx.syncPairedTextVisibility(...args);
  const applyVoiceAccess = (...args) => ctx.applyVoiceAccess(...args);

  // TTS連携の通知。失敗しても temp-voice 本体は止めない
  // （tts-link 側でも例外を投げないが、念のためここでも握る）。
  // 既存の管理中部屋（入口VC・一時VC・聞き専テキスト）の権限上書きへ、
  // 現在のTTS親＋子BotのIDを反映する。子を追加した直後でも、開始通知
  // の前にここを通るので新しい子がそのまま入れる。
  async function syncTtsBotOverwrites(guild) {
    for (const [triggerId, setup] of setupsInGuild(guild.id)) {
      // 入口VC自体は上書きを丸ごと組み直さず、TTS Bot分だけ足す
      const trigger = await fetchChannel(guild, triggerId);
      if (trigger) {
        for (const ttsBotId of ctx.ttsBotUserIds) {
          await trigger.permissionOverwrites
            .edit(ttsBotId, {
              ViewChannel: true,
              Connect: true,
              Speak: true,
              Stream: true,
            })
            .catch(() => {});
        }
      }
      for (const [voiceId, record] of tempVoicesForSetup(triggerId)) {
        await applyVoiceAccess(guild, triggerId, setup, voiceId, record);
      }
      await syncPairedTextVisibility(guild, triggerId, setup);
    }
  }

  // TTS Bot ID一覧を自動取得し、変わっていたら（または初回なら）
  // 既存部屋の上書きへ追随させる。取得失敗時はキャッシュ済み一覧で
  // 継続し、本体は壊さない。
  async function refreshTtsBotUserIds(guild, { force = false } = {}) {
    if (typeof ttsLink.refreshBotUserIds !== 'function') return;
    try {
      const result = await ttsLink.refreshBotUserIds({ force });
      if (Array.isArray(result?.ids)) ctx.ttsBotUserIds = [...result.ids];
      if (
        guild &&
        result?.ok &&
        (result.changed || !ttsOverwritesSyncedGuilds.has(guild.id))
      ) {
        await syncTtsBotOverwrites(guild);
        ttsOverwritesSyncedGuilds.add(guild.id);
      }
    } catch (err) {
      console.error('[temp-channels] TTS Bot ID一覧の取得に失敗:', err);
    }
  }

  function notifyTtsStart(guild, voiceChannelId, textChannelId) {
    if (!textChannelId) return;
    // 開始前にID一覧を取り直し、新しい子Botの上書きを済ませてから
    // 開始を通知する（/child add 直後でも間に合うように）。
    (async () => {
      await refreshTtsBotUserIds(guild, { force: true });
      await ttsLink.notifyStart(guild.id, voiceChannelId, textChannelId);
    })().catch((err) =>
      console.error('[temp-channels] TTS開始通知に失敗:', err),
    );
  }

  function notifyTtsStop(guildId, voiceChannelId) {
    Promise.resolve(ttsLink.notifyStop(guildId, voiceChannelId)).catch((err) =>
      console.error('[temp-channels] TTS停止通知に失敗:', err),
    );
  }

  return {
    syncTtsBotOverwrites,
    refreshTtsBotUserIds,
    notifyTtsStart,
    notifyTtsStop,
  };
}
