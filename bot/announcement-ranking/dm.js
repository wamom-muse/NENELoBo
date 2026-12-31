// DM購読ボタン（最新投稿だけ）とDM送信キュー。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  ActionRowBuilder,
  ButtonBuilder,
  ButtonStyle,
} from 'discord.js';
import {
  plainAnnouncementTitle,
} from './logic.js';

export function createDm(ctx) {
  const { client, logger, nowFn, store, sleepFn, dmIntervalMs, ensureLoaded, fetchChannel } = ctx;
  let dmQueueInFlight = null;

  // ---- DM購読ボタン（最新投稿だけに付ける） ----

  function dmToggleRow() {
    return new ActionRowBuilder().addComponents(
      new ButtonBuilder()
        .setCustomId('annrank:dm-toggle')
        .setLabel('🔔 DM通知を受け取る / 解除する')
        .setStyle(ButtonStyle.Secondary),
    );
  }

  function dmButtonKey(guildId, channelId) {
    return `${guildId}:${channelId}`;
  }

  /** 旧ボタン投稿からボタンを外す。パネルは投稿ごと削除する。 */
  async function removeDmButton(ref) {
    const channel = await fetchChannel(ref.channelId);
    if (!channel) return true; // チャンネル自体が無ければ完了扱い
    const message = await channel.messages?.fetch?.(ref.messageId)
      .catch(() => null);
    if (!message) return true; // 削除済み
    if (ref.kind === 'panel' && message.delete) {
      await message.delete();
    } else {
      await message.edit({ components: [], allowedMentions: { parse: [] } });
    }
    return true;
  }

  async function cleanupStaleDmButtons() {
    const state = ensureLoaded();
    if (!state.dmButtonStale?.length) return;
    const remaining = [];
    for (const ref of state.dmButtonStale) {
      try {
        await removeDmButton(ref);
      } catch (err) {
        logger.error('[announcement-ranking] 旧購読ボタンの除去に失敗:', err);
        remaining.push(ref);
      }
    }
    state.dmButtonStale = remaining;
    store.save();
  }

  /**
   * ボタン付き投稿を最新として記録し、前回投稿のボタンを外す。
   * 記録は永続化するので再起動後も次回投稿時に外せる。
   */
  async function trackDmButtonMessage(guildId, channelId, message, kind) {
    const state = ensureLoaded();
    state.dmButtonMessages ??= {};
    state.dmButtonStale ??= [];
    const key = dmButtonKey(guildId, channelId);
    const previous = state.dmButtonMessages[key];
    if (previous && previous.messageId !== message.id) {
      state.dmButtonStale.push(previous);
    }
    state.dmButtonMessages[key] = {
      guildId: String(guildId),
      channelId: String(channelId),
      messageId: String(message.id),
      kind,
      updatedAt: new Date(nowFn()).toISOString(),
    };
    store.save();
    await cleanupStaleDmButtons();
  }

  /** DM通知OFF時は最新投稿にもボタンを付けず、旧ボタンも外す。 */
  async function clearDmButton(guildId, channelId) {
    const state = ensureLoaded();
    state.dmButtonMessages ??= {};
    state.dmButtonStale ??= [];
    const key = dmButtonKey(guildId, channelId);
    const previous = state.dmButtonMessages[key];
    if (previous) {
      state.dmButtonStale.push(previous);
      delete state.dmButtonMessages[key];
      store.save();
    }
    await cleanupStaleDmButtons();
  }

  // ---- DM送信キュー ----

  function dmDeliveryKey(announcementId, guildId) {
    return `${announcementId}:${guildId}`;
  }

  function dmContent(delivery) {
    const title = plainAnnouncementTitle(delivery.title);
    const lines = ['🔔 お知らせだよ'];
    lines.push(delivery.browseType === 'external' && delivery.path
      ? `[${title}](${delivery.path})`
      : title);
    if (delivery.eventUrl) {
      lines.push(`📢 Discordイベント: ${delivery.eventUrl}`);
    }
    if (delivery.channelId) {
      lines.push(
        `投稿先: https://discord.com/channels/${delivery.guildId}/${delivery.channelId}`);
    }
    lines.push('通知を止めたいときは下のボタンで解除できるよ。');
    return lines.join('\n');
  }

  function dmUnsubscribeRow(guildId) {
    return new ActionRowBuilder().addComponents(
      new ButtonBuilder()
        .setCustomId(`annrank:dm-unsubscribe:${guildId}`)
        .setLabel('DM通知を解除する')
        .setStyle(ButtonStyle.Secondary),
    );
  }

  function pruneDmDeliveries() {
    const state = ensureLoaded();
    const entries = Object.entries(state.dmDeliveries ?? {});
    const completed = entries
      .filter(([, d]) => d.completedAt)
      .sort((a, b) => String(b[1].completedAt).localeCompare(String(a[1].completedAt)));
    const keep = new Set(completed.slice(0, 500).map(([key]) => key));
    state.dmDeliveries = Object.fromEntries(
      entries.filter(([key, d]) => !d.completedAt || keep.has(key)));
  }

  /**
   * 購読者へのDM送信記録を作ってキューを起動する。
   * 送信自体は非同期で進み、お知らせ処理はブロックしない。
   * 記録が永続化されるため、再起動後は未送信分だけ再開する。
   */
  function queueDmDelivery(guildId, settings, announcement, eventUrl) {
    const state = ensureLoaded();
    state.dmDeliveries ??= {};
    const key = dmDeliveryKey(announcement.id, guildId);
    if (!state.dmDeliveries[key]) {
      const recipients = {};
      for (const userId of store.dmSubscribers(guildId)) {
        recipients[userId] = { status: 'pending', attempts: 0, updatedAt: null };
      }
      state.dmDeliveries[key] = {
        announcementId: announcement.id,
        guildId: String(guildId),
        title: announcement.title,
        browseType: announcement.browseType ?? null,
        path: announcement.path ?? null,
        channelId: settings.announcement.channelId ?? null,
        eventUrl: eventUrl ?? null,
        recipients,
        createdAt: new Date(nowFn()).toISOString(),
        completedAt: Object.keys(recipients).length
          ? null
          : new Date(nowFn()).toISOString(),
      };
      pruneDmDeliveries();
      store.save();
    }
    processDmQueue().catch((err) => {
      logger.error('[announcement-ranking] DM送信キューに失敗:', err);
    });
  }

  function retryAfterMs(err) {
    const raw = err?.rawError?.retry_after ?? err?.data?.retry_after;
    if (Number.isFinite(raw)) return Math.min(60000, Math.max(0, raw * 1000));
    if (Number.isFinite(err?.retryAfter)) {
      return Math.min(60000, Math.max(0, err.retryAfter));
    }
    return dmIntervalMs;
  }

  function isRateLimitError(err) {
    return err?.status === 429 || err?.code === 429
      || err?.rawError?.retry_after != null;
  }

  const PERMANENT_DM_ERROR_CODES = new Set([
    50007, // Cannot send messages to this user（DM閉鎖等）
    10013, // Unknown User
    50001, // Missing Access
    10003, // Unknown Channel
  ]);

  async function sendDmToRecipient(delivery, userId, record) {
    let rateLimitRetries = 0;
    let transientRetries = 0;
    for (;;) {
      // 送信直前に購読状態を見る。解除済みなら送らない
      if (!store.isDmSubscribed(delivery.guildId, userId)) {
        record.status = 'skipped';
        record.updatedAt = new Date(nowFn()).toISOString();
        store.save();
        return;
      }
      try {
        record.attempts += 1;
        const user = client.users?.cache?.get?.(userId)
          ?? await client.users.fetch(userId);
        await user.send({
          content: dmContent(delivery),
          components: [dmUnsubscribeRow(delivery.guildId)],
          allowedMentions: { parse: [] },
        });
        record.status = 'sent';
        record.updatedAt = new Date(nowFn()).toISOString();
        store.save();
        return;
      } catch (err) {
        if (isRateLimitError(err) && rateLimitRetries < 5) {
          rateLimitRetries += 1;
          store.save();
          await sleepFn(retryAfterMs(err));
          continue;
        }
        if (!PERMANENT_DM_ERROR_CODES.has(err?.code)
            && !isRateLimitError(err) && transientRetries < 2) {
          transientRetries += 1;
          store.save();
          await sleepFn(dmIntervalMs * transientRetries);
          continue;
        }
        record.status = 'failed';
        record.errorCode = err?.code ?? err?.status ?? null;
        record.updatedAt = new Date(nowFn()).toISOString();
        store.save();
        logger.error(
          `[announcement-ranking] DM送信に失敗（guild=${delivery.guildId}, user=${userId}）:`,
          err,
        );
        return;
      }
    }
  }

  /** 未送信DMを1人ずつ順番に送る。再起動後の再開もここを通る。 */
  async function processDmQueue() {
    if (dmQueueInFlight) return dmQueueInFlight;
    dmQueueInFlight = (async () => {
      ensureLoaded();
      for (;;) {
        const deliveries = Object.values(store.state.dmDeliveries ?? {})
          .filter((d) => !d.completedAt)
          .sort((a, b) => String(a.createdAt).localeCompare(String(b.createdAt)));
        let progressed = false;
        for (const delivery of deliveries) {
          const pending = Object.entries(delivery.recipients ?? {})
            .filter(([, r]) => r.status === 'pending');
          for (const [userId, record] of pending) {
            progressed = true;
            await sendDmToRecipient(delivery, userId, record);
            const morePending = Object.values(store.state.dmDeliveries ?? {})
              .some((d) => !d.completedAt
                && Object.values(d.recipients ?? {})
                  .some((r) => r.status === 'pending'));
            if (morePending && dmIntervalMs > 0) await sleepFn(dmIntervalMs);
          }
          if (!Object.values(delivery.recipients ?? {})
            .some((r) => r.status === 'pending')) {
            delivery.completedAt = new Date(nowFn()).toISOString();
            pruneDmDeliveries();
            store.save();
          }
        }
        if (!progressed) break;
      }
    })().finally(() => {
      dmQueueInFlight = null;
    });
    return dmQueueInFlight;
  }

  return { dmToggleRow, dmButtonKey, removeDmButton, cleanupStaleDmButtons, trackDmButtonMessage, clearDmButton, queueDmDelivery, processDmQueue };
}
