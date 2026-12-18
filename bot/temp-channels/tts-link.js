// TTS-Bot 内部APIへの通知クライアント（temp-voice 自動読み上げ連携）。
//
// 一時VCに人が入ったら対応する聞き専テキストの読み上げ開始を、
// 全員抜けたら停止を TTS 親botへ通知する。セッション・テキスト監視・
// 子Botのリースは TTS 側が持ち、こちらは入口の通知だけ。
//
// - TTS_INTERNAL_API_URL / TTS_INTERNAL_API_SECRET のどちらかでも
//   未設定なら完全無効（従来動作のまま）。
// - 通知失敗で temp-voice 本体を壊さない。例外は投げずログのみ。
//   リトライは1回だけ（冪等なAPIなので再送しても二重開始しない）。
// - 同じVCへの開始通知は成功済みなら再送しない（参加のたびに
//   叩かない）。失敗した場合は次の参加で再試行できる。
// - シークレットはログに出さない。

export function resolveTtsLinkConfig(env = process.env) {
  const url = (env.TTS_INTERNAL_API_URL || '').trim().replace(/\/+$/, '');
  const secret = (env.TTS_INTERNAL_API_SECRET || '').trim();
  const botUserIds = String(env.TTS_BOT_USER_IDS || '')
    .split(',')
    .map((id) => id.trim())
    .filter(Boolean);
  return {
    enabled: Boolean(url && secret),
    url,
    secret,
    // 一時VC・聞き専テキストの権限上書きに含める TTS 親＋子BotのID。
    // 連携の有効/無効とは独立に、設定があれば上書きへ反映する。
    botUserIds,
  };
}

export function createTtsLink(config, deps = {}) {
  const fetchImpl = deps.fetchImpl ?? globalThis.fetch;
  const log = deps.log ?? console;
  const timeoutMs = deps.timeoutMs ?? 3000;
  const retryDelayMs = deps.retryDelayMs ?? 1000;
  const enabled = Boolean(config?.enabled && config.url && config.secret);
  // 開始通知が成功した (guildId:voiceChannelId) の集合
  const active = new Set();
  const keyOf = (guildId, voiceChannelId) => `${guildId}:${voiceChannelId}`;

  async function post(path, payload) {
    let lastError = null;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      if (attempt > 0 && retryDelayMs > 0) {
        await new Promise((resolve) => setTimeout(resolve, retryDelayMs));
      }
      try {
        const response = await fetchImpl(`${config.url}${path}`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-TTS-Internal-Secret': config.secret,
          },
          body: JSON.stringify(payload),
          signal: AbortSignal.timeout(timeoutMs),
        });
        let body = null;
        try {
          body = await response.json();
        } catch {
          /* JSONでない応答は status だけ見る */
        }
        if (response.ok) return { ok: true, status: body?.status ?? 'ok' };
        // conflict（手動セッションあり）や no_free_child は再送しても
        // 変わらないので、リトライせず結果として返す。
        log.warn?.(
          `[temp-channels] TTS連携 ${path} が ${response.status} (${body?.status ?? 'unknown'}) を返しました`,
        );
        return { ok: false, status: body?.status ?? `http_${response.status}` };
      } catch (err) {
        lastError = err;
      }
    }
    log.error?.(
      `[temp-channels] TTS連携 ${path} への通知に失敗（読み上げは開始されません）:`,
      lastError?.message ?? lastError,
    );
    return { ok: false, status: 'unreachable' };
  }

  return {
    enabled,
    botUserIds: config?.botUserIds ?? [],

    // 聞き専テキストの読み上げ開始を通知する。成功済みなら何もしない。
    async notifyStart(guildId, voiceChannelId, textChannelId) {
      if (!enabled || !guildId || !voiceChannelId || !textChannelId) {
        return { ok: false, status: 'disabled' };
      }
      const key = keyOf(guildId, voiceChannelId);
      if (active.has(key)) return { ok: true, status: 'already_notified' };
      const result = await post('/internal/tts/start', {
        guild_id: String(guildId),
        voice_channel_id: String(voiceChannelId),
        text_channel_id: String(textChannelId),
      });
      // conflict のときは手動セッションが読み上げ中なので、以後も
      // 開始通知を繰り返さない。no_free_child / unreachable は
      // 次の参加で再試行できるよう active に入れない。
      if (result.ok || result.status === 'conflict') active.add(key);
      return result;
    },

    // 停止を通知する。API側は冪等で、手動セッションは切らない。
    async notifyStop(guildId, voiceChannelId) {
      if (!enabled || !guildId || !voiceChannelId) {
        return { ok: false, status: 'disabled' };
      }
      active.delete(keyOf(guildId, voiceChannelId));
      return post('/internal/tts/stop', {
        guild_id: String(guildId),
        voice_channel_id: String(voiceChannelId),
      });
    },
  };
}
