// お知らせ連動アクションと新曲チャレンジの実行サービス。
//
// - お知らせは announce-fetcher から JSON で取得し、処理済み記録と
//   カーソルで冪等に処理する（再取得しても二重投稿しない）。
// - 連動アクションはサーバーごとの設定で ON/OFF できる。
// - 新曲チャレンジは dashboard 統一エントリを内部APIで参照し、
//   修正・ラベル反映込みで集計する。
// - 本体は責務別モジュール（dashboard-sync / announcement-actions /
//   dm / announcements / ranking-start / ranking-board /
//   card-decoration / interactions）に分割し、ここは依存の組み立てと
//   配線、起動・停止だけを持つ。
import fs from 'node:fs';
import path from 'node:path';
import fetch from 'node-fetch';
import { registerGuildCommandProvider } from '../guild-commands.js';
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
import { loadSongIndex } from './master.js';
import { fetchCardAttachment, saveCardState } from '../result-card.js';
import { AnnouncementRankingStore } from './store.js';
import { createAnnouncementActions } from './announcement-actions.js';
import { createAnnouncements } from './announcements.js';
import { createCardDecoration } from './card-decoration.js';
import { createDashboardSync } from './dashboard-sync.js';
import { createDm } from './dm.js';
import { createInteractions } from './interactions.js';
import { createRankingBoard } from './ranking-board.js';
import { createRankingStart } from './ranking-start.js';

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
  let tickInFlight = null;
  let interval = null;
  const sleepFn = deps.sleepFn
    || ((ms) => new Promise((resolve) => { setTimeout(resolve, ms); }));
  const dmIntervalMs = Number.isFinite(config.dmIntervalMs)
    ? Math.max(0, config.dmIntervalMs)
    : 1000;
  const rankingLastFetchedAt = new Map();
  const rankingRowsCache = new Map(); // rankingId -> rows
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
  // 新曲チャレンジEXPの付与口（level機能）。未接続なら付与なし。
  const levelService = deps.levelService ?? null;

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

  // 責務別モジュールへ切り出した本体を配線する。共有依存と
  // モジュール間の関数は ctx 経由で受け渡す（pomodoro /
  // temp-channels 分割と同じ作法）。
  const ctx = {
    client,
    config,
    logger,
    nowFn,
    fetchImpl,
    loadSongIndexFn,
    fetchRankingEntriesFn,
    fetchBestLedgerFn,
    randomFn,
    syncRankingGuildsFn,
    syncUserDirectoryFn,
    registerGuildCommandsFn,
    store,
    sleepFn,
    dmIntervalMs,
    rankingRowsCache,
    rankingLastFetchedAt,
    lastKnownNames,
    fetchBoardImageFn,
    cardStateDir,
    fetchResultCardAttachmentFn,
    saveCardStateFn,
    levelService,
    ensureLoaded,
    targetGuildIds,
    fetchChannel,
  };
  Object.assign(ctx, createDashboardSync(ctx));
  Object.assign(ctx, createAnnouncementActions(ctx));
  Object.assign(ctx, createDm(ctx));
  Object.assign(ctx, createAnnouncements(ctx));
  Object.assign(ctx, createRankingStart(ctx));
  Object.assign(ctx, createRankingBoard(ctx));
  Object.assign(ctx, createCardDecoration(ctx));
  Object.assign(ctx, createInteractions(ctx));
  const {
    maybeSyncDashboard,
    resolveDisplayNames,
    handleAnnouncement,
    pollAnnouncements,
    processDmQueue,
    cleanupStaleDmButtons,
    resolvePendingSongs,
    maybeStartRevival,
    refreshRankings,
    reconcileResultCards,
    eventDecorationForResult,
    handleInteraction,
    registerCommandsForGuild,
  } = ctx;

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
