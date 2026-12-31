// お知らせ取得と1件ごとの冪等処理（連動アクションの振り分け）。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import { resetSpoilerRoleAndChannel, setMysekaiChannel } from '../events.js';
import {
  ACTION_LABELS,
  parseBroadcastTitle,
  parseEventTitle,
  parseMysekaiTitle,
  parseSongAnnouncementTitle,
} from './logic.js';

const MAX_ACTION_ATTEMPTS = 10;

export function createAnnouncements(ctx) {
  const { client, config, logger, nowFn, fetchImpl, store, ensureLoaded, targetGuildIds } = ctx;
  const runAnnouncementPost = (...args) => ctx.runAnnouncementPost(...args);
  const runBroadcast = (...args) => ctx.runBroadcast(...args);
  const queueDmDelivery = (...args) => ctx.queueDmDelivery(...args);
  let pollInFlight = null;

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

  return { queuePendingSong, handleAnnouncement, fetchAnnouncements, pollAnnouncements };
}
