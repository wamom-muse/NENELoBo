// ランキング集計とボード投稿の更新（リマインダー・最終結果含む）。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import {
  ActionRowBuilder,
  AttachmentBuilder,
  ButtonBuilder,
  ButtonStyle,
} from 'discord.js';
import { resolveSong } from './master.js';
import {
  ocrApiKeyHeaders,
  renderCardUrl,
} from '../result-card.js';
import {
  aggregateRanking,
  fallbackDisplayName,
  boardDescription,
  boardDisplayRows,
  buildBoardPayload,
  formatSongBoardContent,
  formatRankingMessage,
  formatReminderNotice,
  formatNewSongXpNotice,
  rankingKind,
  CARD_RENDER_REVISION,
} from './logic.js';

const RANKING_FETCH_INTERVAL_MS = 2 * 60 * 1000;
const REMINDER_BEFORE_MS = 24 * 60 * 60 * 1000;
// Discord API エラー: Unknown Member（脱退確定）
const UNKNOWN_MEMBER_CODE = 10007;

export function createRankingBoard(ctx) {
  const { client, config, logger, nowFn, fetchImpl, loadSongIndexFn, fetchRankingEntriesFn, fetchBestLedgerFn, store, rankingRowsCache, rankingLastFetchedAt, lastKnownNames, fetchBoardImageFn, levelService, ensureLoaded, fetchChannel } = ctx;
  const reconcileResultCards = (...args) => ctx.reconcileResultCards(...args);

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
    // 新曲チャレンジEXP: 集計で対象と確認できた期間内投稿へ付与する。
    // 付与記録側で二重付与を防ぐため、再集計のたびに呼んでよい。
    // 終了済み（phase='final'）ランキングはここへ来ないので、
    // 過去分への遡及付与はしない。開催中分は反映後の集計から付く。
    if (levelService?.grantNewSongXp) {
      try {
        await levelService.grantNewSongXp({
          guildId: ranking.guildId,
          rankingId: ranking.id,
          difficulties: Object.keys(ranking.difficulties ?? {}),
          entries: rows
            .filter((row) => row.postedDifficulties?.length)
            .map((row) => ({
              userId: row.userId,
              postedDifficulties: row.postedDifficulties,
            })),
        });
      } catch (err) {
        logger.error(
          '[announcement-ranking] 新曲チャレンジEXP付与に失敗: '
          + `${err?.name || 'Error'}: ${err?.message || err}`);
      }
    }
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
        renderRevision: CARD_RENDER_REVISION,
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

  /**
   * 終了時に1回だけ、EXP獲得者をボードチャンネルへまとめて知らせる。
   * 獲得者がいない（金額0で付与なし含む）場合は投稿しない。
   * 投稿済みフラグは ranking 側へ永続化し、再実行・再起動で
   * 二重投稿しない。送信に失敗したら例外を投げて次回再試行する。
   */
  async function postNewSongXpNotice(ranking) {
    if (ranking.xpNoticePostedAt) return;
    const summary = levelService?.newSongXpSummary
      ? levelService.newSongXpSummary({
        guildId: ranking.guildId,
        rankingId: ranking.id,
      })
      : [];
    const chunks = formatNewSongXpNotice(ranking, summary);
    if (chunks.length) {
      const channel = await fetchChannel(boardChannelIdOf(ranking));
      if (!channel) {
        throw new Error(
          `ボードチャンネルが見つかりません: ${boardChannelIdOf(ranking)}`);
      }
      for (const chunk of chunks) {
        await channel.send({
          content: chunk.content,
          allowedMentions: { users: chunk.userIds },
        });
      }
    }
    ranking.xpNoticePostedAt = new Date(nowFn()).toISOString();
    store.save();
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
        // 最終ボードの直後にEXP獲得をまとめて知らせる。
        // 失敗したら finalPostedAt を立てず、次回集計で再試行する
        // （ボードは内容ハッシュが同じなら編集されない）。
        await postNewSongXpNotice(ranking);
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

  return { resultChannelIdOf, boardChannelIdOf, boardForRanking, boardUrl, myRankRow, aggregateForRanking, activeRankings, resolveDisplayNames, fetchBoardImage, jacketAssetStamp, updateBoard, postNewSongXpNotice, refreshRankings };
}
