/**
 * リザルト認識結果の画像カード取得。
 *
 * python-result-calc の POST /render-card に payload を投げて PNG を受け取り、
 * discord.js の AttachmentBuilder にして返す。描画に失敗したら null を返し、
 * 呼び出し側が従来の Embed 表示にフォールバックする。
 *
 * bot-mini/result-card.js はこのファイルのコピー（別コンテナのため）。
 * 変更時は両方揃えること。
 */
import fetch from 'node-fetch';
import { AttachmentBuilder } from 'discord.js';
import { difficultyLine, resultStats } from './result-embed.js';

const PLAYER_FIELDS = [
  'name',
  'song_title',
  'song_difficulty',
  'song_level',
  'perfect',
  'great',
  'good',
  'bad',
  'miss',
  'score',
];

/** OCR API の URL（.../ocr）から描画エンドポイント（.../render-card）を導出する。 */
export function renderCardUrl(ocrApiUrl) {
  return String(ocrApiUrl).replace(/\/ocr\/?$/, '/render-card');
}

/** /render-card へ送る payload を組み立てる。type は single / team / medley。 */
export function buildCardPayload(type, players) {
  return {
    type,
    players: players.map((player, i) => {
      const picked = {};
      for (const field of PLAYER_FIELDS) {
        if (player?.[field] !== undefined) picked[field] = player[field];
      }
      if (type === 'team' && !picked.name) picked.name = `Player_${i + 1}`;
      return picked;
    }),
  };
}

function playerSummary(player) {
  const { counts, score, rate } = resultStats(player);
  const title = player?.song_title || '曲名不明';
  return `${title} ${difficultyLine(player)} スコア${score} ` +
    `達成率${rate.toFixed(2)}% ` +
    `PERFECT ${counts.perfect} GREAT ${counts.great} GOOD ${counts.good} ` +
    `BAD ${counts.bad} MISS ${counts.miss}`;
}

/** 添付画像の alt text（要約）。Discord の上限 1024 文字に収める。 */
export function cardDescription(type, players) {
  let text;
  if (type === 'single') {
    text = `スコア・達成率: ${playerSummary(players[0])}`;
  } else if (type === 'team') {
    text = 'スコア・達成率（チーム）: ' +
      players.map((p, i) => `Player_${i + 1} ${playerSummary(p)}`).join(' / ');
  } else {
    text = `${players.length}曲メドレースコア: ` +
      players.map((p, i) => `${i + 1}曲目 ${playerSummary(p)}`).join(' / ');
  }
  return text.length > 1024 ? `${text.slice(0, 1023)}…` : text;
}

/**
 * 画像カードを描画して AttachmentBuilder を返す。失敗時は null。
 * ocrApiUrl は既存の OCR_API_URL 設定をそのまま渡す。
 */
export async function fetchResultCard(ocrApiUrl, type, players) {
  try {
    const res = await fetch(renderCardUrl(ocrApiUrl), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(buildCardPayload(type, players)),
      signal: AbortSignal.timeout(15000),
    });
    if (!res.ok) {
      console.error(`画像カード描画に失敗: HTTP ${res.status}`);
      return null;
    }
    const buffer = Buffer.from(await res.arrayBuffer());
    if (buffer.length === 0) return null;
    return new AttachmentBuilder(buffer, {
      name: 'result-card.png',
      description: cardDescription(type, players),
    });
  } catch (e) {
    console.error('画像カード描画に失敗:', e);
    return null;
  }
}
