// お知らせ連動アクションと新曲チャレンジの実行サービス。
//
// - お知らせは announce-fetcher から JSON で取得し、処理済み記録と
//   カーソルで冪等に処理する（再取得しても二重投稿しない）。
// - 連動アクションはサーバーごとの設定で ON/OFF できる。
// - 新曲チャレンジは dashboard 統一エントリを内部APIで参照し、
//   修正・ラベル反映込みで集計する。
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import {
  ActionRowBuilder,
  AttachmentBuilder,
  ButtonBuilder,
  ButtonStyle,
  GuildScheduledEventEntityType,
  GuildScheduledEventPrivacyLevel,
  MessageFlags,
  PermissionsBitField,
} from 'discord.js';
import fetch from 'node-fetch';
import { resetSpoilerRoleAndChannel, setMysekaiChannel } from '../events.js';
import { registerGuildCommandProvider } from '../guild-commands.js';
import { buildAnnouncementCommands } from './commands.js';
import {
  fetchBestLedger,
  fetchRankingEntries,
  syncRankingGuilds,
  syncUserDirectory,
} from './dashboard-client.js';
import {
  clearEventDecorationProvider,
  setEventDecorationProvider,
} from './event-hook.js';
import {
  ACTION_LABELS,
  EVENT_NAME,
  REVIVAL_EVENT_NAME,
  aggregateRanking,
  applyEventCandidates,
  buildEventSongDecoration,
  eventCandidateForPlayer,
  fallbackDisplayName,
  boardDescription,
  boardDisplayRows,
  buildBoardPayload,
  buildMyRankPayload,
  formatSongBoardContent,
  maxPoints,
  formatMyRank,
  formatRankingMessage,
  formatReminderNotice,
  parseBroadcastTitle,
  parseEventTitle,
  parseMysekaiTitle,
  parseSongAnnouncementTitle,
  plainAnnouncementTitle,
  rankingKind,
  rankingPeriod,
  revivalDueMs,
} from './logic.js';
import {
  latestPublishedAt,
  loadSongIndex,
  resolveSong,
  revivalSongPool,
} from './master.js';
import {
  fetchCardAttachment,
  ocrApiKeyHeaders,
  renderCardUrl,
  resultComponents,
  saveCardState,
} from '../result-card.js';
import { AnnouncementRankingStore, canEnableAction } from './store.js';
import {
  TARGETS,
  buildDmSubscribePanel,
  buildNotifyPanel,
  buildSettingsPanel,
} from './ui.js';

const MAX_ACTION_ATTEMPTS = 10;
const PENDING_SONG_TTL_MS = 14 * 24 * 60 * 60 * 1000;
const RANKING_FETCH_INTERVAL_MS = 2 * 60 * 1000;
const REMINDER_BEFORE_MS = 24 * 60 * 60 * 1000;
// ユーザー一覧（メンバー全取得）の同期間隔と失敗時リトライ
const MEMBER_SYNC_INTERVAL_MS = 24 * 60 * 60 * 1000;
const MEMBER_SYNC_RETRY_MS = 60 * 60 * 1000;
// Discord API エラー: Unknown Member（脱退確定）
const UNKNOWN_MEMBER_CODE = 10007;

function announcementPostText(announcement) {
  const title = plainAnnouncementTitle(announcement.title);
  return announcement.browseType === 'external' && announcement.path
    ? `[${title}](${announcement.path})`
    : title;
}

export function createAnnouncementRankingService(client, config, deps = {}) {
  const logger = deps.logger || console;
  const nowFn = deps.nowFn || (() => Date.now());
  const fetchImpl = deps.fetchImpl || fetch;
  const loadSongIndexFn = deps.loadSongIndexFn
    || (() => loadSongIndex(config.assetsDir));
  const fetchRankingEntriesFn = deps.fetchRankingEntriesFn || fetchRankingEntries;
  const fetchBestLedgerFn = deps.fetchBestLedgerFn || fetchBestLedger;
  const randomFn = deps.randomFn || Math.random;
  const syncRankingGuildsFn = deps.syncRankingGuildsFn || syncRankingGuilds;
  const syncUserDirectoryFn = deps.syncUserDirectoryFn || syncUserDirectory;
  const registerGuildCommandsFn = deps.registerGuildCommandsFn
    || registerGuildCommandProvider;
  const store = deps.store
    || new AnnouncementRankingStore(config.dataDir, { env: config.env, logger });

  let started = false;
  let pollInFlight = null;
  let tickInFlight = null;
  let interval = null;
  const sleepFn = deps.sleepFn
    || ((ms) => new Promise((resolve) => { setTimeout(resolve, ms); }));
  const dmIntervalMs = Number.isFinite(config.dmIntervalMs)
    ? Math.max(0, config.dmIntervalMs)
    : 1000;
  let dmQueueInFlight = null;
  const rankingLastFetchedAt = new Map();
  const rankingRowsCache = new Map(); // rankingId -> rows
  // dashboard 同期の状態。許可リストは内容が変わったときだけ送り、
  // メンバー一覧はギルドごとに次回同期時刻を持つ
  let lastGuildSyncHash = null;
  const memberSyncDueAt = new Map(); // guildId -> ms
  // 一時的な取得失敗時に使う前回表示名（guildId:userId -> name）
  const lastKnownNames = new Map();
  const fetchBoardImageFn = deps.fetchBoardImageFn || null;
  // リザルトカード状態（bot / labeling-app 共有）。手入力修正で
  // 対象曲になったカードへイベント装飾を付け直すために読む
  const cardStateDir = deps.cardStateDir || config.cardStateDir
    || config.env?.CARD_STATE_DIR
    || path.join(path.dirname(config.dataDir), 'card-states');
  const fetchResultCardAttachmentFn = deps.fetchResultCardAttachmentFn
    || ((payload) => fetchCardAttachment(config.ocrApiUrl, payload));
  const saveCardStateFn = deps.saveCardStateFn || saveCardState;

  function initialCursorMs() {
    const now = nowFn();
    try {
      const raw = fs.readFileSync(config.lastCheckPath, 'utf8').trim();
      const seconds = Number.parseInt(raw, 10);
      if (Number.isFinite(seconds) && seconds > 0) {
        // 旧方式の既読時刻から引き継ぐ。ただし古すぎる場合は
        // 過去のお知らせを一斉実行しないよう48時間で打ち切る。
        return Math.min(now, Math.max(seconds * 1000, now - 48 * 60 * 60 * 1000));
      }
    } catch {
      /* last_check が無ければ今から */
    }
    return now;
  }

  function ensureLoaded() {
    if (!store.loaded) store.load({ initialCursorMs: initialCursorMs() });
    return store.state;
  }

  function targetGuildIds() {
    const ids = new Set(Object.keys(ensureLoaded().guilds));
    for (const guildId of client.guilds?.cache?.keys?.() ?? []) {
      ids.add(String(guildId));
    }
    const filtered = [...ids].filter(
      (id) => !config.guildIds.length || config.guildIds.includes(id));
    return filtered;
  }

  async function fetchChannel(channelId) {
    if (!channelId) return null;
    return client.channels.cache.get(channelId)
      ?? await client.channels.fetch(channelId).catch(() => null);
  }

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

  // ---- 連動アクション ----

  async function runAnnouncementPost(guildId, settings, announcement) {
    const channel = await fetchChannel(settings.announcement.channelId);
    if (!channel) throw new Error(`投稿先チャンネルが見つかりません: ${settings.announcement.channelId}`);
    const dmEnabled = settings.dm?.enabled !== false;
    const message = await channel.send({
      content: announcementPostText(announcement),
      components: dmEnabled ? [dmToggleRow()] : [],
      allowedMentions: { parse: [] },
    });
    if (dmEnabled) {
      await trackDmButtonMessage(
        guildId, settings.announcement.channelId, message, 'announcement');
    } else {
      await clearDmButton(guildId, settings.announcement.channelId);
    }
  }

  async function runBroadcast(guildId, settings, announcement, broadcast) {
    const jstYear = new Date(announcement.startAt + 9 * 60 * 60 * 1000)
      .getUTCFullYear();
    let startMs = Date.UTC(
      jstYear, broadcast.month - 1, broadcast.day,
      broadcast.hour - 9, broadcast.minute,
    );
    // 年末に翌年1月の放送が告知されると同年計算では約1年前になる。
    // お知らせ時刻より大きく過去なら翌年の放送として扱う
    if (startMs < announcement.startAt - 30 * 24 * 60 * 60 * 1000) {
      startMs = Date.UTC(
        jstYear + 1, broadcast.month - 1, broadcast.day,
        broadcast.hour - 9, broadcast.minute,
      );
    }
    if (startMs <= nowFn()) return null; // 過ぎた放送は作らない
    const guild = await client.guilds.fetch(guildId);
    // 作成後の投稿失敗で再試行してもイベントを重複作成しない
    const existing = await guild.scheduledEvents.fetch()
      .then((events) => [...events.values()].find((e) =>
        e.name === broadcast.name
        && e.scheduledStartTimestamp === startMs))
      .catch(() => null);
    const event = existing ?? await guild.scheduledEvents.create({
      name: broadcast.name,
      scheduledStartTime: new Date(startMs).toISOString(),
      scheduledEndTime: new Date(startMs + 60 * 60 * 1000).toISOString(),
      privacyLevel: GuildScheduledEventPrivacyLevel.GuildOnly,
      entityType: GuildScheduledEventEntityType.Voice,
      channel: settings.broadcast.voiceChannelId,
      description: '「プロセカ放送局」の生配信イベントです。',
    });
    if (settings.announcement.enabled && settings.announcement.channelId) {
      const channel = await fetchChannel(settings.announcement.channelId);
      if (channel) {
        const dmEnabled = settings.dm?.enabled !== false;
        const message = await channel.send({
          content: `📢 Discordイベントを作成しました！\n${event.url}`,
          components: dmEnabled ? [dmToggleRow()] : [],
          allowedMentions: { parse: [] },
        });
        if (dmEnabled) {
          await trackDmButtonMessage(
            guildId, settings.announcement.channelId, message, 'broadcast');
        } else {
          await clearDmButton(guildId, settings.announcement.channelId);
        }
      }
    }
    return event.url ?? null;
  }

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


  function queuePendingSong(announcement, songTitle) {
    const state = ensureLoaded();
    if (state.pendingSongs.some((p) => p.announcementId === announcement.id)) {
      return;
    }
    state.pendingSongs.push({
      announcementId: announcement.id,
      songTitle,
      announcedAtMs: announcement.startAt,
      createdAt: new Date(nowFn()).toISOString(),
    });
    store.save();
  }

  /**
   * お知らせ1件を全ギルド分処理する。完了したら true。
   * アクション単位で完了を記録するため、途中で失敗しても
   * 再試行時に完了済みアクションは繰り返さない。
   */
  async function handleAnnouncement(announcement) {
    const state = ensureLoaded();
    const record = state.processed[announcement.id] ?? {
      title: announcement.title,
      startAt: announcement.startAt,
      actions: {},
      attempts: {},
      completedAt: null,
    };
    state.processed[announcement.id] = record;
    if (record.completedAt) return true;

    const songTitle = parseSongAnnouncementTitle(announcement.title);
    const broadcast = parseBroadcastTitle(announcement.title);
    const eventName = parseEventTitle(announcement.title);
    const mysekaiName = parseMysekaiTitle(announcement.title);
    let allDone = true;

    for (const guildId of targetGuildIds()) {
      const settings = store.guildSettings(guildId);
      record.actions[guildId] ??= {};
      record.attempts[guildId] ??= {};
      const done = record.actions[guildId];

      const run = async (action, relevant, fn) => {
        if (done[action]) return;
        if (!relevant) {
          done[action] = new Date(nowFn()).toISOString();
          store.save();
          return;
        }
        try {
          await fn();
          done[action] = new Date(nowFn()).toISOString();
          store.save();
        } catch (err) {
          record.attempts[guildId][action] =
            (record.attempts[guildId][action] ?? 0) + 1;
          logger.error(
            `[announcement-ranking] ${ACTION_LABELS[action]}に失敗`
            + `（guild=${guildId}, announcement=${announcement.id},`
            + ` 試行${record.attempts[guildId][action]}回目）:`,
            err,
          );
          if (record.attempts[guildId][action] >= MAX_ACTION_ATTEMPTS) {
            // 宛先削除などで永久に失敗するアクションで
            // 後続のお知らせを止め続けない
            done[action] = `failed:${new Date(nowFn()).toISOString()}`;
          } else {
            allDone = false;
          }
          store.save();
        }
      };

      await run('announcement', settings.announcement.enabled,
        () => runAnnouncementPost(guildId, settings, announcement));
      record.broadcastEventUrls ??= {};
      await run('broadcast', settings.broadcast.enabled && Boolean(broadcast),
        async () => {
          record.broadcastEventUrls[guildId] = await runBroadcast(
            guildId, settings, announcement, broadcast);
        });
      // DMは放送局イベントURLを含められるよう、放送局アクションの
      // 完了を待ってからキューへ入れる（失敗時は次回再試行で送る）
      if (settings.dm?.enabled && broadcast && settings.broadcast.enabled
          && !done.broadcast) {
        allDone = false;
      } else {
        await run('dm', settings.dm?.enabled !== false,
          async () => queueDmDelivery(
            guildId, settings, announcement,
            record.broadcastEventUrls[guildId] ?? null));
      }
      await run('spoiler', settings.spoiler.enabled && Boolean(eventName),
        () => resetSpoilerRoleAndChannel(client, eventName, {
          guildId,
          channelId: settings.spoiler.channelId,
          roleId: settings.spoiler.roleId,
          noticeChannelId: settings.spoiler.noticeChannelId,
        }));
      await run('mysekai', settings.mysekai.enabled && Boolean(mysekaiName),
        () => setMysekaiChannel(client, mysekaiName, {
          guildId,
          channelId: settings.mysekai.channelId,
        }));
      await run('ranking', settings.ranking.enabled && Boolean(songTitle),
        async () => queuePendingSong(announcement, songTitle));
    }

    if (allDone) {
      record.completedAt = new Date(nowFn()).toISOString();
      if (typeof state.cursorMs !== 'number'
          || announcement.startAt > state.cursorMs) {
        state.cursorMs = announcement.startAt;
      }
      pruneProcessed();
      store.save();
    }
    return allDone;
  }

  function pruneProcessed() {
    const state = ensureLoaded();
    const entries = Object.entries(state.processed)
      .sort((a, b) => (b[1].startAt ?? 0) - (a[1].startAt ?? 0));
    // 直近500件だけ残す（カーソルより古い分は再取得されない）
    state.processed = Object.fromEntries(entries.slice(0, 500));
  }

  async function fetchAnnouncements() {
    const state = ensureLoaded();
    const url = new URL(config.announcementApi);
    // カーソルと同時刻に後から現れたお知らせを取りこぼさないよう
    // 1秒戻して取得し、処理済みIDで重複を弾く
    url.searchParams.set(
      'since', String(Math.max(0, (state.cursorMs ?? nowFn()) - 1000)));
    url.searchParams.set('limit', '50');
    const res = await fetchImpl(url.toString(), {
      signal: AbortSignal.timeout(15000),
    });
    if (!res.ok) throw new Error(`announce-fetcher HTTP ${res.status}`);
    const data = await res.json();
    if (!data || !Array.isArray(data.announcements)) {
      throw new Error('announce-fetcher の応答形式が不正です');
    }
    return data.announcements
      .filter((a) => a && a.id && a.title && Number.isFinite(a.startAt))
      .sort((a, b) => a.startAt - b.startAt);
  }

  async function pollAnnouncements() {
    if (pollInFlight) return pollInFlight;
    pollInFlight = (async () => {
      const announcements = await fetchAnnouncements();
      for (const announcement of announcements) {
        const done = await handleAnnouncement(announcement);
        if (!done) break; // 順序を守り、次回ポーリングで再試行
      }
      return announcements.length;
    })().finally(() => {
      pollInFlight = null;
    });
    return pollInFlight;
  }

  // ---- ランキング ----

  /**
   * 曲ごとのボード状態。state.boards は rankingId をキーにする。
   * 旧集約ボード（`${guildId}:${channelId}` キー）が残っている場合は、
   * 最初に更新する曲のボードとして引き継ぎ、投稿を増やさない。
   */
  /** エントリー対象リザルトのチャンネル（開始時点の設定で固定）。 */
  function resultChannelIdOf(ranking) {
    return ranking.resultChannelId ?? ranking.channelId ?? null;
  }

  /**
   * ボード投稿先チャンネル。設定変更に追従するので、開催中に
   * ボードチャンネルを変えると次の更新で新しいチャンネルへ移る。
   */
  function boardChannelIdOf(ranking) {
    const settings = store.guildSettings(ranking.guildId);
    return settings.ranking.boardChannelId
      ?? ranking.boardChannelId
      ?? ranking.channelId
      ?? null;
  }

  function boardForRanking(ranking) {
    const state = ensureLoaded();
    const boardChannelId = boardChannelIdOf(ranking);
    let board = state.boards[ranking.id];
    if (!board) {
      const legacyKey = `${ranking.guildId}:${boardChannelId}`;
      const legacy = state.boards[legacyKey];
      if (legacy && !legacy.rankingId
          && String(legacy.channelId) === String(boardChannelId)) {
        board = { ...legacy, rankingId: ranking.id, lastHash: null };
        delete state.boards[legacyKey];
      } else {
        board = {
          rankingId: ranking.id,
          guildId: ranking.guildId,
          channelId: boardChannelId,
          messageId: null,
          lastHash: null,
          hasImage: false,
        };
      }
      state.boards[ranking.id] = board;
    }
    board.rankingId = ranking.id;
    board.guildId = ranking.guildId;
    if (String(board.channelId) !== String(boardChannelId)) {
      // ボードチャンネルが変わった。旧投稿はそのまま残し、
      // 新しいチャンネルへ投稿し直してIDを更新する
      board.channelId = boardChannelId;
      board.messageId = null;
      board.lastHash = null;
      board.hasImage = false;
    }
    return board;
  }

  function boardUrl(board) {
    if (!board?.messageId) return null;
    return `https://discord.com/channels/${board.guildId}/${board.channelId}/${board.messageId}`;
  }

  function myRankRow() {
    return new ActionRowBuilder().addComponents(
      new ButtonBuilder()
        .setCustomId('annrank:myrank')
        .setLabel('あなたの順位')
        .setStyle(ButtonStyle.Secondary),
    );
  }

  async function startRankingsForSong(pending, song) {
    const state = ensureLoaded();
    const publishedAtMs = song.publishedAt ?? pending.announcedAtMs;
    const period = rankingPeriod(publishedAtMs);
    if (!period) return;
    if (nowFn() > period.endMs) return; // 期間終了後に遅れて開始しない

    for (const guildId of targetGuildIds()) {
      const settings = store.guildSettings(guildId);
      if (!settings.ranking.enabled
          || !settings.ranking.resultChannelId
          || !settings.ranking.boardChannelId) continue;
      const rankingId = `${guildId}:${pending.announcementId}:${song.id}`;
      if (state.rankings[rankingId]) continue;
      state.rankings[rankingId] = {
        id: rankingId,
        guildId,
        resultChannelId: settings.ranking.resultChannelId,
        boardChannelId: settings.ranking.boardChannelId,
        kind: 'new',
        announcementId: pending.announcementId,
        songId: song.id,
        songTitle: song.title,
        jacket: song.jacket ?? null,
        difficulties: song.difficulties,
        startMs: period.startMs,
        endMs: period.endMs,
        // 旧版の曲ごと投稿ID。ボード移行後は開始通知済み判定にだけ使う
        messageId: null,
        phase: 'active',
        startNoticePostedAt: null,
        reminderPostedAt: null,
        finalPostedAt: null,
        exclusions: { keys: [], messageIds: [] },
        createdAt: new Date(nowFn()).toISOString(),
      };
      store.save();
    }
  }

  async function resolvePendingSongs() {
    const state = ensureLoaded();
    if (!state.pendingSongs.length) return;
    const index = await loadSongIndexFn();
    const remaining = [];
    for (const pending of state.pendingSongs) {
      if (nowFn() - pending.announcedAtMs > PENDING_SONG_TTL_MS) {
        logger.warn(
          `[announcement-ranking] 楽曲を解決できないまま期限切れ: ${pending.songTitle}`,
        );
        continue;
      }
      const song = resolveSong(index, pending.songTitle);
      if (!song) {
        remaining.push(pending); // マスター更新待ち。次回再試行
        continue;
      }
      await startRankingsForSong(pending, song);
    }
    state.pendingSongs = remaining;
    store.save();
  }

  /**
   * 復刻チャレンジの開始判定。
   * 最後の新曲追加はマスターデータの publishedAt 最大値（公開済み
   * のみ）を正とし、既存の新曲ランキング開始時刻でも補う。
   * 予定時刻（slotMs）をランキングIDへ含めて永続化するため、
   * 再起動・長期停止後でも同じ枠を二重開始しない。長期停止で
   * 予定を大きく過ぎていた場合は、終わった期間を作らず
   * 検知時刻から開始する（追いつきで複数回分は作らない）。
   * ピック結果はランキング記録として保存され、引き直さない。
   */
  async function maybeStartRevival() {
    const state = ensureLoaded();
    const now = nowFn();
    const guilds = targetGuildIds()
      .map((guildId) => ({ guildId, settings: store.guildSettings(guildId) }))
      .filter(({ settings }) => settings.ranking.enabled
        && settings.revival?.enabled
        && settings.ranking.resultChannelId
        && settings.ranking.boardChannelId);
    if (!guilds.length) return;
    let index;
    try {
      index = await loadSongIndexFn();
    } catch (err) {
      logger.error(
        '[announcement-ranking] 復刻判定のマスター読み込みに失敗: '
        + `${err?.name || 'Error'}: ${err?.message || err}`);
      return;
    }
    const masterLatestMs = latestPublishedAt(index, now);
    for (const { guildId, settings } of guilds) {
      const rankings = Object.values(state.rankings)
        .filter((r) => r.guildId === guildId);
      const lastNewRankingMs = rankings
        .filter((r) => rankingKind(r) === 'new')
        .reduce((max, r) => Math.max(max, r.startMs ?? 0), 0) || null;
      const lastNewSongMs = Math.max(
        masterLatestMs ?? 0, lastNewRankingMs ?? 0) || null;
      const lastRevivalStartMs = rankings
        .filter((r) => rankingKind(r) === 'revival')
        .reduce((max, r) => Math.max(max, r.startMs ?? 0), 0) || null;
      const dueMs = revivalDueMs({ lastNewSongMs, lastRevivalStartMs });
      if (dueMs == null || now < dueMs) continue;
      // 同じ予定枠の復刻が既にあれば二重開始しない
      if (rankings.some(
        (r) => rankingKind(r) === 'revival' && r.slotMs === dueMs)) {
        continue;
      }
      const pool = revivalSongPool(index, now);
      if (!pool.length) {
        logger.warn(
          '[announcement-ranking] 復刻ピック母集団が空のため開始を保留します');
        continue;
      }
      const song = pool[Math.min(
        pool.length - 1, Math.floor(randomFn() * pool.length))];
      const startMs = now - dueMs > 24 * 60 * 60 * 1000 ? now : dueMs;
      const period = rankingPeriod(startMs);
      if (!period) continue;
      const rankingId = `${guildId}:revival:${dueMs}:${song.id}`;
      if (state.rankings[rankingId]) continue;
      state.rankings[rankingId] = {
        id: rankingId,
        kind: 'revival',
        slotMs: dueMs,
        guildId,
        resultChannelId: settings.ranking.resultChannelId,
        boardChannelId: settings.ranking.boardChannelId,
        announcementId: null,
        songId: song.id,
        songTitle: song.title,
        jacket: song.jacket ?? null,
        difficulties: song.difficulties,
        startMs: period.startMs,
        endMs: period.endMs,
        messageId: null,
        phase: 'active',
        startNoticePostedAt: null,
        reminderPostedAt: null,
        finalPostedAt: null,
        exclusions: { keys: [], messageIds: [] },
        createdAt: new Date(now).toISOString(),
      };
      store.save();
      logger.info?.(
        `[announcement-ranking] 復刻チャレンジ開始: 「${song.title}」`
        + `（母集団${pool.length}曲）`);
    }
  }

  /** 集計してキャッシュする。dashboard 障害時は null（前回表示を維持）。 */
  async function aggregateForRanking(ranking) {
    const entries = await fetchRankingEntriesFn({
      guildId: ranking.guildId,
      channelId: resultChannelIdOf(ranking),
      songTitle: ranking.songTitle,
      startMs: ranking.startMs,
      endMs: ranking.endMs,
    }, { env: config.env });
    if (!entries) return null;
    let ledgerRows = null;
    if (rankingKind(ranking) === 'revival') {
      try {
        ledgerRows = await fetchBestLedgerFn({
          guildId: ranking.guildId,
          songTitle: ranking.songTitle,
        }, { env: config.env });
      } catch (err) {
        logger.error(
          '[announcement-ranking] 台帳取得に失敗: '
          + `${err?.name || 'Error'}: ${err?.message || err}`);
      }
      if (!ledgerRows) {
        // 台帳が引けなくても期間内集計だけでボードは出す
        logger.error(
          `[announcement-ranking] 台帳を取得できないため過去ベストなしで集計します（${ranking.id}）`);
        ledgerRows = [];
      }
    }
    const rows = aggregateRanking(
      entries, ranking, ranking.exclusions, ledgerRows);
    rankingRowsCache.set(ranking.id, rows);
    rankingLastFetchedAt.set(ranking.id, nowFn());
    return rows;
  }

  function activeRankings(guildId = null, channelId = null) {
    return Object.values(ensureLoaded().rankings)
      .filter((r) => r.phase !== 'final')
      .filter((r) => !guildId || r.guildId === String(guildId))
      .filter((r) => !channelId
        || resultChannelIdOf(r) === String(channelId))
      .sort((a, b) => a.endMs - b.endMs);
  }

  async function resolveDisplayNames(guildId, userIds) {
    const names = new Map();
    let guild = null;
    try {
      guild = client.guilds.cache.get(guildId)
        ?? await client.guilds.fetch(guildId);
    } catch {
      guild = null;
    }
    for (const userId of userIds) {
      let member = guild?.members?.cache?.get?.(userId) ?? null;
      let departed = false;
      if (!member && guild?.members?.fetch) {
        member = await guild.members.fetch(userId).catch((err) => {
          // Unknown Member は脱退確定。それ以外は一時的な
          // 取得失敗として前回表示名を使う
          if (err?.code === UNKNOWN_MEMBER_CODE) departed = true;
          return null;
        });
      }
      const name = member?.displayName || member?.user?.username;
      const key = `${guildId}:${userId}`;
      if (name) {
        lastKnownNames.set(key, name);
        names.set(userId, name);
      } else if (departed) {
        lastKnownNames.delete(key);
        names.set(userId, fallbackDisplayName(userId));
      } else {
        names.set(
          userId, lastKnownNames.get(key) || fallbackDisplayName(userId));
      }
    }
    return names;
  }

  /** ボード画像を python-result-calc で描画する。失敗時は null。 */
  async function fetchBoardImage(payload, description, name = 'ranking-board.png') {
    if (fetchBoardImageFn) return fetchBoardImageFn(payload, description, name);
    try {
      const res = await fetchImpl(renderCardUrl(config.ocrApiUrl), {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...ocrApiKeyHeaders(config.env),
        },
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(15000),
      });
      if (!res.ok) {
        logger.error(`[announcement-ranking] ボード描画に失敗: HTTP ${res.status}`);
        return null;
      }
      const buffer = Buffer.from(await res.arrayBuffer());
      if (!buffer.length) return null;
      return new AttachmentBuilder(buffer, {
        name,
        description: String(description ?? '').slice(0, 1024),
      });
    } catch (err) {
      logger.error('[announcement-ranking] ボード描画に失敗:', err);
      return null;
    }
  }

  /**
   * ジャケット資産ファイルの状態。マスターデータに曲が載った直後は
   * ジャケット画像の同期が遅れることがあり、その間に描いたボードは
   * ジャケット枠なしになる。資産が届いたら内容が同じでも再描画
   * できるよう、存在・サイズ・更新時刻をボードの差分判定へ含める。
   * bot と python-result-calc は同じ assets ボリュームを見る。
   */
  function jacketAssetStamp(ranking) {
    const bundle = ranking.jacket;
    if (!bundle || !/^[A-Za-z0-9_-]+$/.test(bundle)) return null;
    try {
      const stat = fs.statSync(
        path.join(config.assetsDir, 'jackets', `${bundle}.png`));
      return `${stat.size}:${Math.round(stat.mtimeMs)}`;
    } catch {
      return 'missing';
    }
  }

  /**
   * 曲ごとに独立したボード投稿を1つだけ維持する（1曲1ボード）。
   * 内容ハッシュが同じで画像も付いている間は編集しない。
   * phase='final' では同じ投稿を最終結果表示へ更新する。
   */
  async function updateBoard(ranking, rows, phase = 'active') {
    const board = boardForRanking(ranking);
    const items = [{ ranking, rows }];
    const { large, small } = boardDisplayRows(rows);
    const displayNames = await resolveDisplayNames(
      ranking.guildId,
      [...large, ...small].map((row) => row.userId));
    const payload = buildBoardPayload(
      items, displayNames, { phase, nowMs: nowFn() });
    const content = formatSongBoardContent(ranking, phase);
    const hash = createHash('sha256')
      .update(JSON.stringify({
        payload, content, phase, jacket: jacketAssetStamp(ranking),
      }))
      .digest('hex');

    const channel = await fetchChannel(board.channelId);
    if (!channel) {
      throw new Error(`ボードチャンネルが見つかりません: ${board.channelId}`);
    }
    let message = null;
    if (board.messageId) {
      message = await channel.messages?.fetch?.(board.messageId)
        .catch(() => null);
      if (!message) board.messageId = null; // 削除されていたら再投稿する
    }
    if (message && board.lastHash === hash && board.hasImage
        && !board.jacketRecheckPending) {
      return message; // 差分なし。編集スパムを避ける
    }

    const image = await fetchBoardImage(
      payload, boardDescription(items),
      phase === 'final' ? 'ranking-final.png' : 'ranking-board.png');
    const body = {
      content: image
        ? content
        : formatRankingMessage(ranking, rows, phase),
      files: image ? [image] : [],
      attachments: [],
      components: [myRankRow()],
      allowedMentions: { parse: [] },
    };
    if (message) {
      await message.edit(body);
    } else {
      message = await channel.send(body);
      board.messageId = message.id;
    }
    board.lastHash = hash;
    board.hasImage = Boolean(image);
    // 画像で描き直せたらジャケット再確認は済んだものとする。
    // 資産がまだ無ければ次の対象リザルト投稿でまた予約される。
    if (image) board.jacketRecheckPending = false;
    board.phase = phase;
    board.updatedAt = new Date(nowFn()).toISOString();
    if (phase === 'active' && !ranking.startNoticePostedAt) {
      // ボード投稿自体が開始通知を兼ねる
      ranking.startNoticePostedAt = new Date(nowFn()).toISOString();
    }
    store.save();
    return message;
  }

  async function refreshRankings({ force = false } = {}) {
    const state = ensureLoaded();
    const now = nowFn();
    const rankings = activeRankings();
    const fetched = new Set();
    // ジャケット名をマスターデータへ追従させる（開始時点で未確定
    // だった分や、資産名が後から変わった分を補完する）
    if (rankings.length) {
      try {
        const index = await loadSongIndexFn();
        let changed = false;
        for (const ranking of rankings) {
          const song = resolveSong(index, ranking.songTitle);
          if (song?.jacket && song.jacket !== ranking.jacket
              && (song.id === ranking.songId || !ranking.jacket)) {
            ranking.jacket = song.jacket;
            changed = true;
          }
        }
        if (changed) store.save();
      } catch {
        /* ジャケット無しでもボードは描ける */
      }
    }

    for (const ranking of rankings) {
      const finalDue = now > ranking.endMs;
      const reminderDue = !finalDue && !ranking.reminderPostedAt
        && now >= ranking.endMs - REMINDER_BEFORE_MS;
      const lastFetched = rankingLastFetchedAt.get(ranking.id) ?? 0;
      const due = force || finalDue || reminderDue
        || !rankingRowsCache.has(ranking.id)
        || now - lastFetched >= RANKING_FETCH_INTERVAL_MS;
      if (!due) continue;
      try {
        const rows = await aggregateForRanking(ranking);
        if (rows) fetched.add(ranking.id);
      } catch (err) {
        logger.error(
          `[announcement-ranking] ランキング集計に失敗（${ranking.id}）:`, err);
      }
    }

    // 手入力修正で対象／対象外になったカードの装飾を付け直す
    try {
      await reconcileResultCards(rankings);
    } catch (err) {
      logger.error('[announcement-ranking] カード装飾の付け直しに失敗:', err);
    }

    // 終了した曲は、その曲のボード投稿を最終結果表示へ更新する
    for (const ranking of rankings) {
      if (now <= ranking.endMs || ranking.finalPostedAt) continue;
      if (!fetched.has(ranking.id)) {
        continue; // 最新集計が取れるまで最終更新を保留する
      }
      try {
        const rows = rankingRowsCache.get(ranking.id) ?? [];
        await updateBoard(ranking, rows, 'final');
        ranking.finalPostedAt = new Date(now).toISOString();
        ranking.phase = 'final';
        store.save();
      } catch (err) {
        logger.error(
          `[announcement-ranking] 最終結果への更新に失敗（${ranking.id}）:`, err);
      }
    }

    // 開催中の曲は、曲ごとに独立したボード投稿を編集更新する。
    // ボード投稿自体が開始通知を兼ねるため、別途開始通知は出さない。
    const remaining = activeRankings();
    for (const ranking of remaining) {
      if (!rankingRowsCache.has(ranking.id)) {
        continue; // 集計が一度も成功していない曲は次回再試行する
      }
      try {
        await updateBoard(
          ranking, rankingRowsCache.get(ranking.id), 'active');
      } catch (err) {
        logger.error(
          `[announcement-ranking] ボード更新に失敗（${ranking.id}）:`, err);
      }
    }

    // リマインドは同期限・同ボードチャンネルの複数曲を1投稿へ集約し、
    // 各曲のボードへリンクする（ボード投稿は増やさない）
    const reminderRankings = remaining.filter((r) => (
      !r.reminderPostedAt
      && now <= r.endMs
      && now >= r.endMs - REMINDER_BEFORE_MS
    ));
    const reminderGroups = new Map();
    for (const ranking of reminderRankings) {
      const key = `${ranking.guildId}:${boardChannelIdOf(ranking)}:${ranking.endMs}`;
      if (!reminderGroups.has(key)) reminderGroups.set(key, []);
      reminderGroups.get(key).push(ranking);
    }
    for (const group of reminderGroups.values()) {
      const first = group[0];
      try {
        const channel = await fetchChannel(boardChannelIdOf(first));
        if (!channel) throw new Error('ボードチャンネルが見つかりません');
        await channel.send({
          content: formatReminderNotice(group.map((ranking) => ({
            ranking,
            boardUrl: boardUrl(state.boards[ranking.id]),
          }))),
          allowedMentions: { parse: [] },
        });
        for (const ranking of group) {
          ranking.reminderPostedAt = new Date(now).toISOString();
          if (ranking.phase === 'active') ranking.phase = 'reminded';
        }
        store.save();
      } catch (err) {
        logger.error('[announcement-ranking] リマインドに失敗:', err);
      }
    }
  }

  function cardPlayersHash(state) {
    const players = (state.players ?? []).map((player) => ({
      song_title: player?.song_title ?? null,
      song_difficulty: player?.song_difficulty ?? null,
      perfect: player?.perfect ?? null,
      great: player?.great ?? null,
      good: player?.good ?? null,
      bad: player?.bad ?? null,
      miss: player?.miss ?? null,
      disconnected: Boolean(player?.disconnected),
      chart_type: player?.chart_type ?? null,
      custom_chart_confirmed: Boolean(player?.custom_chart_confirmed),
    }));
    return createHash('sha256')
      .update(JSON.stringify({ type: state.type, players }))
      .digest('hex');
  }

  function snowflakeMs(id) {
    try {
      const value = BigInt(id);
      if (value <= 0n) return null;
      return Number(value >> 22n) + 1420070400000;
    } catch {
      return null;
    }
  }

  /**
   * 手入力修正で対象曲になった（／対象外になった）リザルトカードへ
   * イベント装飾を付け直す／外す。
   *
   * 投稿直後は曲名不明で装飾が付かず、後から dashboard /
   * labeling で修正されるケースや、メドレーで反応しなかった画像が
   * 手入力で組み込まれるケースを拾う。カード状態（共有ボリューム）
   * を開催中ランキングのリザルトチャンネル分だけ走査し、内容
   * ハッシュが前回判定から変わったものだけ再判定する。順位の
   * 変動だけでは編集しない（正式順位はボードが正）。
   */
  async function reconcileResultCards(rankings) {
    const state = ensureLoaded();
    state.cardDecorations ??= {};
    const targets = rankings.filter((ranking) => {
      const settings = store.guildSettings(ranking.guildId);
      return settings.ranking.enabled && resultChannelIdOf(ranking);
    });
    if (!targets.length) return;
    const minStart = Math.min(...targets.map((r) => r.startMs));
    const maxEnd = Math.max(...targets.map((r) => r.endMs));
    let names;
    try {
      names = fs.readdirSync(cardStateDir);
    } catch {
      return; // カード状態が無い環境では何もしない
    }
    let changed = false;
    const record = (messageId, playersHash) => {
      state.cardDecorations[messageId] = {
        playersHash,
        updatedAt: new Date(nowFn()).toISOString(),
      };
      changed = true;
    };
    // 古い判定記録を掃除する（カード状態自体の掃除は別担当）
    for (const messageId of Object.keys(state.cardDecorations)) {
      const ms = snowflakeMs(messageId);
      if (ms != null && ms < nowFn() - 40 * 24 * 60 * 60 * 1000) {
        delete state.cardDecorations[messageId];
        changed = true;
      }
    }

    for (const name of names) {
      if (!/^\d+\.json$/.test(name)) continue;
      const messageId = name.slice(0, -'.json'.length);
      const messageMs = snowflakeMs(messageId);
      if (messageMs == null
          || messageMs < minStart - 2 * 24 * 60 * 60 * 1000
          || messageMs > maxEnd + 2 * 24 * 60 * 60 * 1000) continue;
      let cardState;
      try {
        cardState = JSON.parse(
          fs.readFileSync(path.join(cardStateDir, name), 'utf8'));
      } catch {
        continue;
      }
      if (!cardState || cardState.bot === 'mini') continue;
      if (!['single', 'medley'].includes(cardState.type)) continue;
      if (!Array.isArray(cardState.players) || !cardState.players.length) {
        continue;
      }
      const guildId = String(cardState.guild_id ?? '');
      const channelId = String(cardState.channel_id ?? '');
      const userId = String(cardState.author_id ?? '');
      if (!guildId || !channelId || !userId) continue;
      const postedMs = Date.parse(cardState.posted_at ?? '')
        || messageMs;
      const eligible = [];
      for (const ranking of targets) {
        if (ranking.guildId !== guildId) continue;
        if (String(resultChannelIdOf(ranking)) !== channelId) continue;
        if (postedMs < ranking.startMs || postedMs > ranking.endMs) {
          continue;
        }
        const candidates = cardState.players
          .map((player) => eventCandidateForPlayer(
            player, ranking, postedMs))
          .filter(Boolean);
        if (candidates.length) eligible.push({ ranking, candidates });
      }
      const playersHash = cardPlayersHash(cardState);
      const recorded = state.cardDecorations[messageId];
      // 点数方式の切り替え前（旧満点）で装飾されたカードは、
      // 内容が変わっていなくても新方式の点数で付け直す
      const staleScoring = eligible.some(({ ranking }) => {
        const existing = (cardState.event?.songs ?? [])
          .find((song) => song?.title === ranking.songTitle);
        return existing
          && (Math.abs(Number(existing.max_points ?? 0)
            - maxPoints(ranking)) > 0.01
            || (existing.kind ?? 'new') !== rankingKind(ranking));
      });
      if (recorded?.playersHash === playersHash && !staleScoring) continue;
      const existingTitles = (cardState.event?.songs ?? [])
        .map((song) => song?.title).filter(Boolean).sort();
      const eligibleTitles = eligible
        .map(({ ranking }) => ranking.songTitle).sort();
      if (!recorded && !staleScoring
          && JSON.stringify(existingTitles)
            === JSON.stringify(eligibleTitles)) {
        // 投稿時点で正しく装飾済み（順位は投稿時点の暫定値のまま）
        record(messageId, playersHash);
        continue;
      }

      // 装飾を組み立て直す。集計が取れない曲があれば次回へ回す
      const songs = [];
      let aggregateMissing = false;
      for (const { ranking, candidates } of eligible) {
        let rows = rankingRowsCache.get(ranking.id) ?? null;
        if (!rows) {
          try {
            rows = await aggregateForRanking(ranking);
          } catch (err) {
            logger.error(
              `[announcement-ranking] カード装飾集計に失敗（${ranking.id}）:`,
              err);
          }
        }
        if (!rows) {
          aggregateMissing = true;
          break;
        }
        const applied = applyEventCandidates(rows, userId, candidates);
        songs.push(buildEventSongDecoration(ranking, applied.row, {
          improved: applied.improved,
          provisional: false,
          nowMs: nowFn(),
        }));
      }
      if (aggregateMissing) continue;
      const event = songs.length
        ? {
          name: songs.every((song) => song.kind === 'revival')
            ? REVIVAL_EVENT_NAME : EVENT_NAME,
          songs,
        }
        : null;
      const payload = {
        type: cardState.type,
        rate_mode: cardState.rate_mode === '101' ? '101' : '100',
        players: cardState.players,
        ...(cardState.image_names
          ? { image_names: cardState.image_names } : {}),
        ...(event ? { event } : {}),
      };
      try {
        const attachment = await fetchResultCardAttachmentFn(payload);
        if (!attachment) continue; // 描画失敗。次回再試行
        const channel = await fetchChannel(channelId);
        const message = channel
          ? await channel.messages?.fetch?.(messageId).catch(() => null)
          : null;
        if (!message) {
          record(messageId, playersHash); // 削除済み。再試行しない
          continue;
        }
        await message.edit({
          content: message.content ?? '',
          files: [attachment],
          attachments: [],
          components: resultComponents(payload.rate_mode, {
            sendButton: Boolean(cardState.sekai_send_button),
            sent: Boolean(cardState.sekai_sent),
          }),
          allowedMentions: { parse: [] },
        });
        await saveCardStateFn(messageId, payload, channelId, {
          author_id: cardState.author_id,
          posted_at: cardState.posted_at,
          original_message_id: cardState.original_message_id,
          guild_id: cardState.guild_id,
          image_names: cardState.image_names,
          sekai_send_button: cardState.sekai_send_button,
          sekai_sent: cardState.sekai_sent,
          bot: cardState.bot,
        });
        record(messageId, playersHash);
      } catch (err) {
        logger.error(
          `[announcement-ranking] カード装飾の付け直しに失敗（${messageId}）:`,
          err);
      }
    }
    if (changed) store.save();
  }

  /**
   * リザルト投稿直後のイベント仕様カード装飾。
   * 開催中ランキングの対象曲でエントリー対象になる結果
   * （ソロ／メドレー内ソロ／対戦、リザルトチャンネル、
   * 曲・難易度特定、判定数一致）のときだけ装飾 payload を返す。
   * 順位は dashboard 集計へ今回の候補を仮反映した暫定値で、
   * 正式集計はボード更新周期で dashboard 統一エントリから行う。
   * 集計が取れない場合はキャッシュ＋候補で出し、provisional を付ける。
   */
  async function eventDecorationForResult({
    guildId, channelId, userId, postedMs, kind, players,
  } = {}) {
    if (!guildId || !channelId || !userId) return null;
    if (!['single', 'medley'].includes(kind)) return null;
    if (!Array.isArray(players) || !players.length) return null;
    const settings = store.guildSettings(String(guildId));
    if (!settings.ranking.enabled) return null;
    if (String(settings.ranking.resultChannelId) !== String(channelId)) {
      return null;
    }
    const posted = Number(postedMs) || nowFn();
    const songs = [];
    for (const ranking of activeRankings(String(guildId), String(channelId))) {
      if (posted < ranking.startMs || posted > ranking.endMs) continue;
      const candidates = players
        .map((player) => eventCandidateForPlayer(player, ranking, posted))
        .filter(Boolean);
      if (!candidates.length) continue;
      // 対象曲のリザルト投稿がボード更新のきっかけになる。
      // ジャケット資産がまだ確認できていない間は、順位内容が
      // 変わらなくても次の更新で描き直して資産の到着を拾う
      // （描画側が資産を読めた時点でジャケット付きに切り替わる）。
      const stamp = jacketAssetStamp(ranking);
      if (stamp === null || stamp === 'missing') {
        const board = boardForRanking(ranking);
        if (!board.jacketRecheckPending) {
          board.jacketRecheckPending = true;
          store.save();
        }
      }
      let rows = null;
      let provisional = false;
      try {
        rows = await aggregateForRanking(ranking);
      } catch (err) {
        logger.error(
          `[announcement-ranking] イベントカード集計に失敗（${ranking.id}）:`,
          err);
      }
      if (!rows) {
        rows = rankingRowsCache.get(ranking.id) ?? [];
        provisional = true;
      }
      const applied = applyEventCandidates(rows, String(userId), candidates);
      songs.push(buildEventSongDecoration(ranking, applied.row, {
        improved: applied.improved,
        provisional,
        nowMs: nowFn(),
      }));
    }
    if (!songs.length) return null;
    return {
      name: songs.every((song) => song.kind === 'revival')
        ? REVIVAL_EVENT_NAME : EVENT_NAME,
      songs,
    };
  }

  async function tick() {
    if (tickInFlight) return tickInFlight;
    tickInFlight = (async () => {
      // 台帳の許可リスト・ユーザー一覧同期（失敗しても止めない）。
      // 起動直後の tick で初回同期が走り、設定変更も次回 tick
      // （最大1分）で追随する
      await maybeSyncDashboard().catch((err) => {
        logger.error(
          '[announcement-ranking] dashboard 同期に失敗: '
          + `${err?.name || 'Error'}: ${err?.message || err}`);
      });
      await resolvePendingSongs();
      await maybeStartRevival();
      await refreshRankings();
    })().finally(() => {
      tickInFlight = null;
    });
    return tickInFlight;
  }

  // ---- 設定UI / コマンド ----

  function isAdmin(interaction) {
    return Boolean(interaction.member?.permissions
      ?.has(PermissionsBitField.Flags.Administrator));
  }

  function setDestination(settings, target, id) {
    switch (target) {
      case 'announcementChannel':
        settings.announcement.channelId = id;
        break;
      case 'broadcastVoice':
        settings.broadcast.voiceChannelId = id;
        break;
      case 'spoilerChannel':
        settings.spoiler.channelId = id;
        break;
      case 'spoilerRole':
        settings.spoiler.roleId = id;
        break;
      case 'spoilerNoticeChannel':
        settings.spoiler.noticeChannelId = id;
        break;
      case 'mysekaiChannel':
        settings.mysekai.channelId = id;
        break;
      case 'rankingResultChannel':
        settings.ranking.resultChannelId = id;
        break;
      case 'rankingBoardChannel':
        settings.ranking.boardChannelId = id;
        break;
      default:
        break;
    }
  }

  async function replyEphemeral(interaction, content) {
    const payload = { content, flags: [MessageFlags.Ephemeral] };
    if (interaction.deferred || interaction.replied) {
      await interaction.followUp(payload);
    } else {
      await interaction.reply(payload);
    }
  }

  async function handleSettingsComponent(interaction) {
    const guildId = String(interaction.guildId);
    const [, action, arg] = interaction.customId.split(':');
    let selectedTarget = null;
    let note = null;

    if (action === 'toggle') {
      const key = interaction.values?.[0];
      const settings = store.guildSettings(guildId);
      if (!settings[key]) return;
      if (!settings[key].enabled) {
        const check = canEnableAction(settings, key);
        if (!check.ok) {
          note = `⚠️ ${check.reason}。先にチャンネルを設定してね。`;
          await interaction.update(buildSettingsPanel(settings, null, note));
          return;
        }
      }
      store.updateGuildSettings(guildId, (s) => {
        s[key].enabled = !s[key].enabled;
      }, interaction.user.id);
      note = `${ACTION_LABELS[key]}を${store.guildSettings(guildId)[key].enabled ? 'ON' : 'OFF'}にしたよ。`;
    } else if (action === 'target') {
      selectedTarget = interaction.values?.[0] ?? null;
      if (!TARGETS[selectedTarget]) selectedTarget = null;
    } else if (action === 'channel' || action === 'role') {
      selectedTarget = arg;
      const id = interaction.values?.[0] ?? null;
      if (id && TARGETS[selectedTarget]) {
        store.updateGuildSettings(guildId, (s) => {
          setDestination(s, selectedTarget, String(id));
        }, interaction.user.id);
        note = `${TARGETS[selectedTarget].label}を設定したよ。`;
      }
    } else if (action === 'dm-panel') {
      const result = await postDmSubscribePanel(guildId);
      note = result.ok
        ? 'DM購読パネルをお知らせチャンネルへ投稿したよ。'
        : `⚠️ ${result.reason}`;
    } else {
      return;
    }
    await interaction.update(
      buildSettingsPanel(store.guildSettings(guildId), selectedTarget, note));
    // ランキングON/OFFやリザルトチャンネル変更を台帳許可リストへ
    // 即時反映する（失敗しても次回 tick で再試行）
    maybeSyncDashboard().catch((err) => {
      logger.error(
        '[announcement-ranking] dashboard 同期に失敗: '
        + `${err?.name || 'Error'}: ${err?.message || err}`);
    });
  }

  /**
   * DM購読パネルをお知らせチャンネルへ投稿する。
   * ボタン付き投稿は常に最新1つだけになるよう、旧ボタンは
   * trackDmButtonMessage 経由で外れる（旧パネルは削除される）。
   * お知らせ投稿OFFでもパネルと /notify の導線は使える。
   */
  async function postDmSubscribePanel(guildId) {
    const settings = store.guildSettings(guildId);
    const channelId = settings.announcement.channelId;
    if (!channelId) {
      return { ok: false, reason: 'お知らせ投稿先チャンネルが未設定だよ。/notify でも購読できるよ。' };
    }
    const channel = await fetchChannel(channelId);
    if (!channel) {
      return { ok: false, reason: 'お知らせ投稿先チャンネルが見つからないよ。' };
    }
    const message = await channel.send(buildDmSubscribePanel());
    await trackDmButtonMessage(guildId, channelId, message, 'panel');
    return { ok: true, message };
  }

  async function handleDmToggle(interaction) {
    if (!interaction.guildId) {
      await replyEphemeral(interaction, 'サーバー内で操作してね。');
      return;
    }
    ensureLoaded();
    const guildId = String(interaction.guildId);
    const enabled = !store.isDmSubscribed(guildId, interaction.user.id);
    store.setDmSubscription(guildId, interaction.user.id, enabled);
    await replyEphemeral(
      interaction,
      enabled
        ? '🔔 お知らせDM通知をONにしたよ。次のお知らせからDMで送るね。'
        : '🔕 お知らせDM通知をOFFにしたよ。',
    );
  }

  async function handleDmSet(interaction, enabled) {
    if (!interaction.guildId) {
      await replyEphemeral(interaction, 'サーバー内で操作してね。');
      return;
    }
    ensureLoaded();
    store.setDmSubscription(
      String(interaction.guildId), interaction.user.id, enabled);
    await interaction.update(buildNotifyPanel(enabled));
  }

  async function handleDmUnsubscribe(interaction, guildId) {
    ensureLoaded();
    store.setDmSubscription(guildId, interaction.user.id, false);
    await replyEphemeral(
      interaction,
      '🔕 お知らせDM通知を解除したよ。また受け取りたくなったら /notify でONにしてね。',
    );
  }


  async function handleExclude(interaction, exclude) {
    const guildId = String(interaction.guildId);
    const messageId = String(interaction.options.getString('message_id') ?? '')
      .trim();
    if (!/^\d+$/.test(messageId)) {
      await replyEphemeral(interaction, 'メッセージIDは数字で指定してね。');
      return;
    }
    const state = ensureLoaded();
    const rankings = Object.values(state.rankings)
      .filter((r) => r.guildId === guildId && r.phase !== 'final');
    if (!rankings.length) {
      await replyEphemeral(interaction, '開催中のランキングがないよ。');
      return;
    }
    for (const ranking of rankings) {
      const ids = ranking.exclusions.messageIds;
      if (exclude && !ids.includes(messageId)) ids.push(messageId);
      if (!exclude) {
        ranking.exclusions.messageIds = ids.filter((id) => id !== messageId);
      }
    }
    store.save();
    await refreshRankings({ force: true }).catch((err) => {
      logger.error('[announcement-ranking] 除外後の更新に失敗:', err);
    });
    await replyEphemeral(
      interaction,
      exclude
        ? `メッセージ ${messageId} を開催中ランキングから除外したよ。`
        : `メッセージ ${messageId} の除外を解除したよ。`,
    );
  }

  async function handleInteraction(interaction) {
    try {
      const isComponent = interaction.isStringSelectMenu?.()
        || interaction.isChannelSelectMenu?.()
        || interaction.isRoleSelectMenu?.()
        || interaction.isButton?.();
      if (isComponent && interaction.customId === 'annrank:myrank') {
        if (!interaction.guildId) return;
        const state = ensureLoaded();
        await interaction.deferReply({ flags: [MessageFlags.Ephemeral] });
        // 押されたボード投稿から、その曲のランキングを特定する
        const messageId = interaction.message?.id
          ? String(interaction.message.id) : null;
        const board = Object.values(state.boards).find(
          (b) => b.messageId && String(b.messageId) === messageId);
        let ranking = board?.rankingId
          ? state.rankings[board.rankingId] : null;
        if (!ranking || ranking.guildId !== String(interaction.guildId)) {
          // 旧集約ボード等で特定できない場合は、このチャンネルの
          // 開催中ランキングが1曲だけならそれを使う
          const active = activeRankings(
            interaction.guildId, interaction.channelId);
          ranking = active.length === 1 ? active[0] : null;
        }
        if (!ranking) {
          await interaction.editReply({
            content: 'このボードの曲を特定できなかったよ。'
              + 'ボードが更新されてからもう一度押してね。',
            allowedMentions: { parse: [] },
          });
          return;
        }
        let rows = rankingRowsCache.get(ranking.id);
        if (!rows) {
          rows = await aggregateForRanking(ranking).catch(() => null);
        }
        const items = rows ? [{ ranking, rows }] : [];
        const text = formatMyRank(items, interaction.user.id);
        let image = null;
        if (items.length) {
          const displayName = interaction.member?.displayName
            || interaction.user.username
            || 'あなた';
          const payload = buildMyRankPayload(
            items, interaction.user.id, displayName, { nowMs: nowFn() });
          image = await fetchBoardImage(
            payload, text, 'ranking-my-rank.png');
        }
        await interaction.editReply({
          content: image ? '🎵 あなたの順位だよ。' : text,
          files: image ? [image] : [],
          allowedMentions: { parse: [] },
        });
        return;
      }
      if (isComponent && interaction.customId === 'annrank:dm-toggle') {
        await handleDmToggle(interaction);
        return;
      }
      if (isComponent && interaction.customId === 'annrank:dm-on') {
        await handleDmSet(interaction, true);
        return;
      }
      if (isComponent && interaction.customId === 'annrank:dm-off') {
        await handleDmSet(interaction, false);
        return;
      }
      if (isComponent
          && interaction.customId?.startsWith('annrank:dm-unsubscribe:')) {
        await handleDmUnsubscribe(
          interaction, interaction.customId.split(':')[2]);
        return;
      }
      if (isComponent && interaction.customId?.startsWith('annrank:')) {
        if (!interaction.guildId || !isAdmin(interaction)) {
          await replyEphemeral(interaction, 'この操作は管理者のみだよ。');
          return;
        }
        ensureLoaded();
        await handleSettingsComponent(interaction);
        return;
      }
      if (!interaction.isChatInputCommand?.()) return;
      if (interaction.commandName === 'notify') {
        if (!interaction.guildId) {
          await replyEphemeral(interaction, 'サーバー内で操作してね。');
          return;
        }
        ensureLoaded();
        await interaction.reply({
          ...buildNotifyPanel(store.isDmSubscribed(
            String(interaction.guildId), interaction.user.id)),
          flags: [MessageFlags.Ephemeral],
        });
        return;
      }
      if (interaction.commandName !== 'announce') return;
      if (!interaction.guildId || !isAdmin(interaction)) {
        await replyEphemeral(interaction, 'このコマンドは管理者のみだよ。');
        return;
      }
      ensureLoaded();
      const subcommand = interaction.options.getSubcommand(false);
      if (subcommand === 'settings') {
        await interaction.reply({
          ...buildSettingsPanel(store.guildSettings(String(interaction.guildId))),
          flags: [MessageFlags.Ephemeral],
        });
      } else if (subcommand === 'notify-panel') {
        const result = await postDmSubscribePanel(String(interaction.guildId));
        await replyEphemeral(
          interaction,
          result.ok
            ? 'DM購読パネルをお知らせチャンネルへ投稿したよ。'
            : `⚠️ ${result.reason}`,
        );
      } else if (subcommand === 'ranking') {
        const guildId = String(interaction.guildId);
        const active = Object.values(ensureLoaded().rankings)
          .filter((r) => r.guildId === guildId && r.phase !== 'final');
        if (!active.length) {
          await replyEphemeral(interaction, '開催中のランキングはないよ。');
          return;
        }
        const lines = active.map((r) => {
          const link = boardUrl(
            ensureLoaded().boards[r.id]);
          return `${rankingKind(r) === 'revival' ? '復刻' : '新曲'}「${r.songTitle}」 ${link ?? '（ボード投稿準備中）'}`;
        });
        await replyEphemeral(interaction, lines.join('\n'));
      } else if (subcommand === 'exclude') {
        await handleExclude(interaction, true);
      } else if (subcommand === 'include') {
        await handleExclude(interaction, false);
      }
    } catch (err) {
      logger.error('[announcement-ranking] インタラクション処理に失敗:', err);
      await replyEphemeral(interaction, '処理に失敗したよ。ログを確認してね。')
        .catch(() => {});
    }
  }

  async function registerCommandsForGuild(guildId) {
    if (!config.token || !config.clientId) return;
    if (config.guildIds.length && !config.guildIds.includes(String(guildId))) {
      return;
    }
    await registerGuildCommandsFn({
      clientId: config.clientId,
      token: config.token,
      guildId: String(guildId),
      providerId: 'announcement-ranking',
      commands: buildAnnouncementCommands(),
    });
  }

  function start() {
    if (started) return;
    started = true;
    ensureLoaded();
    setEventDecorationProvider(eventDecorationForResult);
    client.on('interactionCreate', handleInteraction);
    client.on('guildCreate', (guild) => {
      registerCommandsForGuild(guild.id).catch((err) => {
        logger.error('[announcement-ranking] コマンド登録に失敗:', err);
      });
    });
    const onReady = () => {
      for (const guildId of client.guilds.cache.keys()) {
        registerCommandsForGuild(guildId).catch((err) => {
          logger.error('[announcement-ranking] コマンド登録に失敗:', err);
        });
      }
      pollAnnouncements().catch((err) => {
        logger.error('[announcement-ranking] お知らせ取得に失敗:', err);
      });
      tick().catch((err) => {
        logger.error('[announcement-ranking] ランキング更新に失敗:', err);
      });
      // 再起動前に残ったDM送信と旧ボタン除去を再開する
      processDmQueue().catch((err) => {
        logger.error('[announcement-ranking] DM送信キューに失敗:', err);
      });
      cleanupStaleDmButtons().catch((err) => {
        logger.error('[announcement-ranking] 旧購読ボタンの除去に失敗:', err);
      });
    };
    if (client.isReady?.()) {
      onReady();
    } else {
      client.once('clientReady', onReady);
    }
    interval = setInterval(() => {
      const minutes = new Date(nowFn()).getMinutes();
      const shouldFetch = minutes === 0 || minutes === 1
        || minutes === 30 || minutes === 31 || minutes % 5 === 0;
      if (shouldFetch) {
        pollAnnouncements().catch((err) => {
          logger.error('[announcement-ranking] お知らせ取得に失敗:', err);
        });
      }
      tick().catch((err) => {
        logger.error('[announcement-ranking] ランキング更新に失敗:', err);
      });
    }, 60 * 1000);
    interval.unref?.();
  }

  function stop() {
    if (interval) clearInterval(interval);
    interval = null;
    client.off?.('interactionCreate', handleInteraction);
    clearEventDecorationProvider(eventDecorationForResult);
    started = false;
  }

  return {
    start,
    stop,
    handleInteraction,
    handleAnnouncement,
    pollAnnouncements,
    processDmQueue,
    eventDecorationForResult,
    reconcileResultCards,
    tick,
    // テスト・運用確認用
    maybeSyncDashboard,
    resolveDisplayNames,
    store,
  };
}
