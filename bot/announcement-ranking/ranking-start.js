// 新曲・復刻チャレンジの開始判定とランキング記録の作成。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  latestPublishedAt,
  resolveSong,
  revivalSongPool,
} from './master.js';
import {
  rankingKind,
  rankingPeriod,
  revivalDueMs,
} from './logic.js';

const PENDING_SONG_TTL_MS = 14 * 24 * 60 * 60 * 1000;

export function createRankingStart(ctx) {
  const { logger, nowFn, loadSongIndexFn, randomFn, store, ensureLoaded, targetGuildIds } = ctx;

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

  return { startRankingsForSong, resolvePendingSongs, maybeStartRevival };
}
