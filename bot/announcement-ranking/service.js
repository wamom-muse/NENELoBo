// お知らせ連動アクションと新曲ランキングの実行サービス。
//
// - お知らせは announce-fetcher から JSON で取得し、処理済み記録と
//   カーソルで冪等に処理する（再取得しても二重投稿しない）。
// - 連動アクションはサーバーごとの設定で ON/OFF できる。
// - 新曲ランキングは dashboard 統一エントリを内部APIで参照し、
//   修正・ラベル反映込みで集計する。
import { createHash } from 'node:crypto';
import fs from 'node:fs';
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
import { fetchRankingEntries } from './dashboard-client.js';
import {
  ACTION_LABELS,
  aggregateRanking,
  boardDescription,
  buildBoardPayload,
  formatBoardContent,
  formatBoardFallback,
  formatMyRank,
  formatRankingMessage,
  formatReminderNotice,
  formatStartNotice,
  parseBroadcastTitle,
  parseEventTitle,
  parseMysekaiTitle,
  parseSongAnnouncementTitle,
  plainAnnouncementTitle,
  rankingPeriod,
} from './logic.js';
import { loadSongIndex, resolveSong } from './master.js';
import { ocrApiKeyHeaders, renderCardUrl } from '../result-card.js';
import { AnnouncementRankingStore, canEnableAction } from './store.js';
import { TARGETS, buildSettingsPanel } from './ui.js';

const MAX_ACTION_ATTEMPTS = 10;
const PENDING_SONG_TTL_MS = 14 * 24 * 60 * 60 * 1000;
const RANKING_FETCH_INTERVAL_MS = 2 * 60 * 1000;
const REMINDER_BEFORE_MS = 24 * 60 * 60 * 1000;

function mentionText(settings) {
  const mention = settings.announcement.mention;
  if (mention?.type === 'role' && mention.roleId) return `<@&${mention.roleId}>`;
  if (mention?.type === 'none') return '';
  return '@here';
}

function announcementPostText(announcement, settings) {
  const title = plainAnnouncementTitle(announcement.title);
  const body = announcement.browseType === 'external' && announcement.path
    ? `[${title}](${announcement.path})`
    : title;
  const mention = mentionText(settings);
  return mention ? `${body}\n\n${mention}` : body;
}

export function createAnnouncementRankingService(client, config, deps = {}) {
  const logger = deps.logger || console;
  const nowFn = deps.nowFn || (() => Date.now());
  const fetchImpl = deps.fetchImpl || fetch;
  const loadSongIndexFn = deps.loadSongIndexFn
    || (() => loadSongIndex(config.assetsDir));
  const fetchRankingEntriesFn = deps.fetchRankingEntriesFn || fetchRankingEntries;
  const registerGuildCommandsFn = deps.registerGuildCommandsFn
    || registerGuildCommandProvider;
  const store = deps.store
    || new AnnouncementRankingStore(config.dataDir, { env: config.env, logger });

  let started = false;
  let pollInFlight = null;
  let tickInFlight = null;
  let interval = null;
  const rankingLastFetchedAt = new Map();
  const rankingRowsCache = new Map(); // rankingId -> rows
  const fetchBoardImageFn = deps.fetchBoardImageFn || null;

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

  // ---- 連動アクション ----

  async function runAnnouncementPost(guildId, settings, announcement) {
    const channel = await fetchChannel(settings.announcement.channelId);
    if (!channel) throw new Error(`投稿先チャンネルが見つかりません: ${settings.announcement.channelId}`);
    await channel.send({
      content: announcementPostText(announcement, settings),
      allowedMentions: { parse: ['everyone', 'roles'] },
    });
  }

  async function runBroadcast(guildId, settings, announcement, broadcast) {
    const jstYear = new Date(announcement.startAt + 9 * 60 * 60 * 1000)
      .getUTCFullYear();
    const startMs = Date.UTC(
      jstYear, broadcast.month - 1, broadcast.day,
      broadcast.hour - 9, broadcast.minute,
    );
    if (startMs <= nowFn()) return; // 過ぎた放送は作らない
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
        const mention = mentionText(settings);
        await channel.send({
          content: `📢 Discordイベントを作成しました！\n${event.url}`
            + (mention ? `\n\n${mention}` : ''),
          allowedMentions: { parse: ['everyone', 'roles'] },
        });
      }
    }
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
      await run('broadcast', settings.broadcast.enabled && Boolean(broadcast),
        () => runBroadcast(guildId, settings, announcement, broadcast));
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

  function boardKey(guildId, channelId) {
    return `${guildId}:${channelId}`;
  }

  function boardUrl(board) {
    if (!board?.messageId) return null;
    return `https://discord.com/channels/${board.guildId}/${board.channelId}/${board.messageId}`;
  }

  function myRankRow() {
    return new ActionRowBuilder().addComponents(
      new ButtonBuilder()
        .setCustomId('annrank:myrank')
        .setLabel('自分の順位')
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
      if (!settings.ranking.enabled || !settings.ranking.channelId) continue;
      const rankingId = `${guildId}:${pending.announcementId}:${song.id}`;
      if (state.rankings[rankingId]) continue;
      state.rankings[rankingId] = {
        id: rankingId,
        guildId,
        channelId: settings.ranking.channelId,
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

  /** 集計してキャッシュする。dashboard 障害時は null（前回表示を維持）。 */
  async function aggregateForRanking(ranking) {
    const entries = await fetchRankingEntriesFn({
      guildId: ranking.guildId,
      channelId: ranking.channelId,
      songTitle: ranking.songTitle,
      startMs: ranking.startMs,
      endMs: ranking.endMs,
    }, { env: config.env });
    if (!entries) return null;
    const rows = aggregateRanking(entries, ranking, ranking.exclusions);
    rankingRowsCache.set(ranking.id, rows);
    rankingLastFetchedAt.set(ranking.id, nowFn());
    return rows;
  }

  function activeRankings(guildId = null, channelId = null) {
    return Object.values(ensureLoaded().rankings)
      .filter((r) => r.phase !== 'final')
      .filter((r) => !guildId || r.guildId === String(guildId))
      .filter((r) => !channelId || r.channelId === String(channelId))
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
      if (!member && guild?.members?.fetch) {
        member = await guild.members.fetch(userId).catch(() => null);
      }
      const name = member?.displayName || member?.user?.username;
      names.set(userId, name || `参加者${String(userId).slice(-4)}`);
    }
    return names;
  }

  /** ボード画像を python-result-calc で描画する。失敗時は null。 */
  async function fetchBoardImage(payload, description) {
    if (fetchBoardImageFn) return fetchBoardImageFn(payload, description);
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
        name: 'ranking-board.png',
        description,
      });
    } catch (err) {
      logger.error('[announcement-ranking] ボード描画に失敗:', err);
      return null;
    }
  }

  /**
   * ギルド＋チャンネルごとのボード投稿を1つだけ維持する。
   * 内容ハッシュが同じで画像も付いている間は編集しない。
   */
  async function updateBoard(guildId, channelId, items) {
    const state = ensureLoaded();
    const key = boardKey(guildId, channelId);
    const board = state.boards[key] ?? {
      guildId, channelId, messageId: null, lastHash: null, hasImage: false,
    };
    state.boards[key] = board;

    const userIds = [...new Set(items.flatMap(
      ({ rows }) => rows.slice(0, 10).map((row) => row.userId)))];
    const displayNames = await resolveDisplayNames(guildId, userIds);
    const payload = buildBoardPayload(items, displayNames);
    const content = formatBoardContent(items);
    const hash = createHash('sha256')
      .update(JSON.stringify({ payload, content }))
      .digest('hex');

    const channel = await fetchChannel(channelId);
    if (!channel) {
      throw new Error(`ランキング投稿先が見つかりません: ${channelId}`);
    }
    let message = null;
    if (board.messageId) {
      message = await channel.messages?.fetch?.(board.messageId)
        .catch(() => null);
      if (!message) board.messageId = null; // 削除されていたら再投稿する
    }
    if (message && board.lastHash === hash && board.hasImage) {
      return message; // 差分なし。編集スパムを避ける
    }

    const image = await fetchBoardImage(payload, boardDescription(items));
    const body = {
      content: image ? content : formatBoardFallback(items),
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
    board.updatedAt = new Date(nowFn()).toISOString();
    store.save();
    return message;
  }

  function groupByBoard(rankings) {
    const groups = new Map();
    for (const ranking of rankings) {
      const key = boardKey(ranking.guildId, ranking.channelId);
      if (!groups.has(key)) {
        groups.set(key, {
          guildId: ranking.guildId,
          channelId: ranking.channelId,
          rankings: [],
        });
      }
      groups.get(key).rankings.push(ranking);
    }
    return groups;
  }

  async function refreshRankings({ force = false } = {}) {
    const state = ensureLoaded();
    const now = nowFn();
    const rankings = activeRankings();
    const fetched = new Set();
    // ボード集約より前に作られたランキングへジャケットを補完する
    if (rankings.some((r) => !r.jacket)) {
      try {
        const index = await loadSongIndexFn();
        let changed = false;
        for (const ranking of rankings) {
          if (ranking.jacket) continue;
          const song = resolveSong(index, ranking.songTitle);
          if (song?.jacket) {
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

    // 終了した曲は最終結果を1回投稿してからボードから外す
    for (const ranking of rankings) {
      if (now <= ranking.endMs || ranking.finalPostedAt) continue;
      if (!fetched.has(ranking.id)) {
        continue; // 最新集計が取れるまで最終投稿を保留する
      }
      try {
        const channel = await fetchChannel(ranking.channelId);
        if (!channel) throw new Error('投稿先チャンネルが見つかりません');
        const rows = rankingRowsCache.get(ranking.id) ?? [];
        await channel.send({
          content: formatRankingMessage(ranking, rows, 'final'),
          allowedMentions: { parse: [] },
        });
        ranking.finalPostedAt = new Date(now).toISOString();
        ranking.phase = 'final';
        store.save();
      } catch (err) {
        logger.error(
          `[announcement-ranking] 最終結果の投稿に失敗（${ranking.id}）:`, err);
      }
    }

    // ボード集約（開催中が無くなった既存ボードも空状態へ更新する）
    const remaining = activeRankings();
    const groups = groupByBoard(remaining);
    for (const board of Object.values(state.boards)) {
      const key = boardKey(board.guildId, board.channelId);
      if (!groups.has(key) && board.messageId) {
        groups.set(key, {
          guildId: board.guildId, channelId: board.channelId, rankings: [],
        });
      }
    }
    const boardMessages = new Map();
    for (const [key, group] of groups) {
      const items = group.rankings
        .filter((r) => rankingRowsCache.has(r.id))
        .map((r) => ({ ranking: r, rows: rankingRowsCache.get(r.id) }));
      // 集計が一度も成功していない曲だけの場合は、空のボードを
      // 先に作らず次回再試行する（既存ボードがある場合は更新する）
      if (group.rankings.length && !items.length
          && !state.boards[key]?.messageId) {
        continue;
      }
      try {
        const message = await updateBoard(
          group.guildId, group.channelId, items);
        boardMessages.set(key, message);
      } catch (err) {
        logger.error(
          `[announcement-ranking] ボード更新に失敗（${key}）:`, err);
      }
    }

    // 開始通知（同時開始は1投稿へ集約。旧版の曲ごと投稿がある分は済み扱い）
    const startGroups = groupByBoard(remaining.filter(
      (r) => !r.startNoticePostedAt && !r.messageId));
    for (const [key, group] of startGroups) {
      try {
        const channel = await fetchChannel(group.channelId);
        if (!channel) throw new Error('投稿先チャンネルが見つかりません');
        await channel.send({
          content: formatStartNotice(
            group.rankings, boardUrl(state.boards[key])),
          allowedMentions: { parse: [] },
        });
        for (const ranking of group.rankings) {
          ranking.startNoticePostedAt = new Date(now).toISOString();
        }
        store.save();
      } catch (err) {
        logger.error(
          `[announcement-ranking] 開始通知に失敗（${key}）:`, err);
      }
    }

    // リマインド（同期限の複数曲は1投稿へ集約）
    const reminderRankings = remaining.filter((r) => (
      !r.reminderPostedAt
      && now <= r.endMs
      && now >= r.endMs - REMINDER_BEFORE_MS
    ));
    const reminderGroups = new Map();
    for (const ranking of reminderRankings) {
      const key = `${boardKey(ranking.guildId, ranking.channelId)}:${ranking.endMs}`;
      if (!reminderGroups.has(key)) reminderGroups.set(key, []);
      reminderGroups.get(key).push(ranking);
    }
    for (const group of reminderGroups.values()) {
      const first = group[0];
      try {
        const channel = await fetchChannel(first.channelId);
        if (!channel) throw new Error('投稿先チャンネルが見つかりません');
        await channel.send({
          content: formatReminderNotice(
            group,
            boardUrl(state.boards[boardKey(first.guildId, first.channelId)]),
          ),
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

  async function tick() {
    if (tickInFlight) return tickInFlight;
    tickInFlight = (async () => {
      await resolvePendingSongs();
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
      case 'mentionRole':
        settings.announcement.mention = { type: 'role', roleId: id };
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
      case 'rankingChannel':
        settings.ranking.channelId = id;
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
          note = `⚠️ ${check.reason}。先に投稿先を設定してね。`;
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
    } else if (action === 'mention') {
      selectedTarget = 'mentionRole';
      store.updateGuildSettings(guildId, (s) => {
        s.announcement.mention = arg === 'none'
          ? { type: 'none', roleId: null }
          : { type: 'here', roleId: null };
      }, interaction.user.id);
      note = arg === 'none' ? 'メンションなしにしたよ。' : '@here にしたよ。';
    } else {
      return;
    }
    await interaction.update(
      buildSettingsPanel(store.guildSettings(guildId), selectedTarget, note));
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
        ensureLoaded();
        await interaction.deferReply({ flags: [MessageFlags.Ephemeral] });
        let rankings = activeRankings(
          interaction.guildId, interaction.channelId);
        if (!rankings.length) {
          rankings = activeRankings(interaction.guildId);
        }
        const items = [];
        for (const ranking of rankings) {
          let rows = rankingRowsCache.get(ranking.id);
          if (!rows) {
            rows = await aggregateForRanking(ranking).catch(() => null);
          }
          if (rows) items.push({ ranking, rows });
        }
        await interaction.editReply({
          content: formatMyRank(items, interaction.user.id),
          allowedMentions: { parse: [] },
        });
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
      if (!interaction.isChatInputCommand?.()
          || interaction.commandName !== 'announce') {
        return;
      }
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
            ensureLoaded().boards[boardKey(r.guildId, r.channelId)]);
          return `「${r.songTitle}」 ${link ?? '（ボード投稿準備中）'}`;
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
    started = false;
  }

  return {
    start,
    stop,
    handleInteraction,
    handleAnnouncement,
    pollAnnouncements,
    tick,
    store,
  };
}
