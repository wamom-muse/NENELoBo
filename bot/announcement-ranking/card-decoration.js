// イベント風リザルトカード装飾の付け直しと投稿直後の装飾判定。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { resultComponents } from '../result-card.js';
import {
  EVENT_NAME,
  REVIVAL_EVENT_NAME,
  applyEventCandidates,
  buildEventSongDecoration,
  eventCandidateForPlayer,
  maxPoints,
  rankingKind,
  CARD_RENDER_REVISION,
} from './logic.js';

export function createCardDecoration(ctx) {
  const { logger, nowFn, store, rankingRowsCache, cardStateDir, fetchResultCardAttachmentFn, saveCardStateFn, ensureLoaded, fetchChannel } = ctx;
  const resultChannelIdOf = (...args) => ctx.resultChannelIdOf(...args);
  const boardForRanking = (...args) => ctx.boardForRanking(...args);
  const aggregateForRanking = (...args) => ctx.aggregateForRanking(...args);
  const activeRankings = (...args) => ctx.activeRankings(...args);
  const jacketAssetStamp = (...args) => ctx.jacketAssetStamp(...args);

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
      .update(JSON.stringify({
        type: state.type, players, renderRevision: CARD_RENDER_REVISION,
      }))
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
      // 描画リビジョンが古い装飾済みカード（豆腐修正前等）も付け直す
      const staleRender = eligible.length > 0
        && (cardState.event?.songs ?? []).length > 0
        && cardState.event?.render_revision !== CARD_RENDER_REVISION;
      if (recorded?.playersHash === playersHash
          && !staleScoring && !staleRender) continue;
      const existingTitles = (cardState.event?.songs ?? [])
        .map((song) => song?.title).filter(Boolean).sort();
      const eligibleTitles = eligible
        .map(({ ranking }) => ranking.songTitle).sort();
      if (!recorded && !staleScoring && !staleRender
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
          render_revision: CARD_RENDER_REVISION,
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
      render_revision: CARD_RENDER_REVISION,
    };
  }

  return { reconcileResultCards, eventDecorationForResult };
}
