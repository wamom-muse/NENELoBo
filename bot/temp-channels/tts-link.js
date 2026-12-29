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
// - TTS親＋子BotのユーザーIDは内部API（GET /internal/tts/bots）から
//   自動取得してキャッシュする。/child add で子を増やしても、
//   NENELoBo側の設定変更・再起動なしで権限上書きへ追随する。
//   TTS_BOT_USER_IDS は任意のフォールバックで、自動取得と和集合に
//   なる（通常は未設定でよい）。取得失敗時はキャッシュ済み一覧で
//   継続し、本体を壊さない。
// - announce はポモドーロ用の鳩時計再生依頼（POST /internal/tts/announce）。
//   セッションがあるVCでのみ鳴らし、無ければ 409 no_session が返る
//   （自動入室はしない）。音の二重再生を避けるためリトライしない。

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
    // 任意のフォールバックID。通常は内部APIから自動取得するので
    // 未設定でよい。設定があれば自動取得分と和集合になる。
    botUserIds,
  };
}

export function createTtsLink(config, deps = {}) {
  const fetchImpl = deps.fetchImpl ?? globalThis.fetch;
  const log = deps.log ?? console;
  const timeoutMs = deps.timeoutMs ?? 3000;
  const retryDelayMs = deps.retryDelayMs ?? 1000;
  const enabled = Boolean(config?.enabled && config.url && config.secret);
  const botIdsTtlMs = deps.botIdsTtlMs ?? 15000;
  const fallbackBotUserIds = [...(config?.botUserIds ?? [])];
  // 自動取得済みID（フォールバックとの和集合を保持する）
  let cachedBotUserIds = [...fallbackBotUserIds];
  let botIdsFetchedAt = 0;
  let botIdsFetchInFlight = null;
  // 開始通知が成功した (guildId:voiceChannelId) の集合
  const active = new Set();
  const keyOf = (guildId, voiceChannelId) => `${guildId}:${voiceChannelId}`;

  async function post(path, payload, { attempts = 2, quietStatuses = [] } = {}) {
    let lastError = null;
    for (let attempt = 0; attempt < attempts; attempt += 1) {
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
        if (!quietStatuses.includes(body?.status)) {
          log.warn?.(
            `[tts-link] TTS連携 ${path} が ${response.status} (${body?.status ?? 'unknown'}) を返しました`,
          );
        }
        return { ok: false, status: body?.status ?? `http_${response.status}` };
      } catch (err) {
        lastError = err;
      }
    }
    log.error?.(
      `[tts-link] TTS連携 ${path} への通知に失敗:`,
      lastError?.message ?? lastError,
    );
    return { ok: false, status: 'unreachable' };
  }

  // 親＋子BotのID一覧を内部APIから取得してキャッシュを更新する。
  // 戻り値 { ids, changed, ok }。失敗時はキャッシュ済み一覧を返し
  // changed=false（呼び出し側はそのまま継続できる）。
  // TTL内は再取得しない（force で即時取得。開始通知の前など）。
  async function refreshBotUserIds({ force = false } = {}) {
    if (!enabled) return { ids: [...cachedBotUserIds], changed: false, ok: false };
    if (!force && Date.now() - botIdsFetchedAt < botIdsTtlMs) {
      return { ids: [...cachedBotUserIds], changed: false, ok: true };
    }
    if (botIdsFetchInFlight) return botIdsFetchInFlight;
    botIdsFetchInFlight = (async () => {
      try {
        const response = await fetchImpl(`${config.url}/internal/tts/bots`, {
          method: 'GET',
          headers: { 'X-TTS-Internal-Secret': config.secret },
          signal: AbortSignal.timeout(timeoutMs),
        });
        let body = null;
        try {
          body = await response.json();
        } catch {
          /* JSONでない応答は失敗として扱う */
        }
        if (!response.ok || !Array.isArray(body?.bot_user_ids)) {
          log.warn?.(
            `[temp-channels] TTS Bot ID一覧の取得に失敗 (${response.status})。キャッシュ済み一覧で継続します`,
          );
          return { ids: [...cachedBotUserIds], changed: false, ok: false };
        }
        const fetched = body.bot_user_ids
          .map((id) => String(id).trim())
          .filter((id) => /^\d+$/.test(id));
        const merged = [...new Set([...fallbackBotUserIds, ...fetched])];
        const changed =
          merged.length !== cachedBotUserIds.length ||
          merged.some((id) => !cachedBotUserIds.includes(id));
        cachedBotUserIds = merged;
        botIdsFetchedAt = Date.now();
        return { ids: [...cachedBotUserIds], changed, ok: true };
      } catch (err) {
        log.warn?.(
          '[temp-channels] TTS Bot ID一覧の取得に失敗。キャッシュ済み一覧で継続します:',
          err?.message ?? err,
        );
        return { ids: [...cachedBotUserIds], changed: false, ok: false };
      } finally {
        botIdsFetchInFlight = null;
      }
    })();
    return botIdsFetchInFlight;
  }

  return {
    enabled,
    // 現在のキャッシュ済みID一覧（自動取得＋フォールバックの和集合）
    get botUserIds() {
      return [...cachedBotUserIds];
    },
    refreshBotUserIds,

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

    // 鳩時計音の再生を依頼する（ポモドーロ用）。TTS-Bot がそのVCに
    // 入っている（セッションがある）ときだけ鳴り、無ければ
    // { ok:false, status:'no_session' }。自動入室はしない。
    // repeat は 1..4、volume は 0.05..0.30 に丸めて送る。
    // 応答が失われた場合の二重再生を避けるためリトライしない。
    async announce(guildId, voiceChannelId, { repeat = 1, volume = 0.15 } = {}) {
      if (!enabled || !guildId || !voiceChannelId) {
        return { ok: false, status: 'disabled' };
      }
      const clampedRepeat = Math.min(4, Math.max(1, Math.round(repeat) || 1));
      const clampedVolume = Math.min(
        0.3,
        Math.max(0.05, Number.isFinite(volume) ? volume : 0.15),
      );
      return post(
        '/internal/tts/announce',
        {
          guild_id: String(guildId),
          voice_channel_id: String(voiceChannelId),
          sound: 'cuckoo',
          repeat: clampedRepeat,
          volume: clampedVolume,
        },
        // no_session は「TTSがVCにいない」通常状態なので警告ログにしない
        { attempts: 1, quietStatuses: ['no_session'] },
      );
    },
  };
}
