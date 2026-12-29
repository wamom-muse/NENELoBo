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
import { promises as fs } from 'fs';
import {
  ActionRowBuilder,
  AttachmentBuilder,
  ButtonBuilder,
  ButtonStyle,
} from 'discord.js';
import { difficultyLine, resultStats } from './result-embed.js';

const PLAYER_FIELDS = [
  'name',
  'name_image_base64',
  'disconnected',
  'song_title',
  // 難易度はプレイヤーごと。レベルは送らず、描画側がマスターデータで引く
  'song_difficulty',
  'perfect',
  'great',
  'good',
  'bad',
  'miss',
  'score',
  // 創作譜面チェック（画像由来。ランキング除外とdashboard表示用）
  'chart_type',
  'chart_type_reasons',
  'custom_chart_confirmed',
  'custom_chart_suspected',
];

/** OCR API の URL（.../ocr）から描画エンドポイント（.../render-card）を導出する。 */
/**
 * OCR APIキー用ヘッダー。OCR_API_KEY が設定されている場合のみ付ける
 * （python-result-calc 側で認証を有効化した場合に必要。docs/api.md）。
 */
export function ocrApiKeyHeaders(env = process.env) {
  return env.OCR_API_KEY ? { 'X-API-Key': env.OCR_API_KEY } : {};
}

export function renderCardUrl(ocrApiUrl) {
  return String(ocrApiUrl).replace(/\/ocr\/?$/, '/render-card');
}

/** /render-card へ送る payload を組み立てる。type は single / team / medley。
 * event は開催中ランキング対象リザルトのイベント仕様装飾
 * （announcement-ranking が組み立てる。対象外では null で従来通り）。 */
export function buildCardPayload(type, players, rateMode = '100', event = null) {
  return {
    type,
    rate_mode: rateMode === '101' ? '101' : '100',
    ...(event ? { event } : {}),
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
  // 難易度はプレイヤーごと。切断・逆引き不能（null）は表示なし
  const difficulty = player?.disconnected || !player?.song_difficulty
    ? ''
    : `${difficultyLine(player)} `;
  return `${title} ${difficulty}スコア${score} ` +
    `達成率${rate.toFixed(2)}% ` +
    `PERFECT ${counts.perfect} GREAT ${counts.great} GOOD ${counts.good} ` +
    `BAD ${counts.bad} MISS ${counts.miss}`;
}

/** 添付画像の alt text（要約）。Discord の上限 1024 文字に収める。 */
export function cardDescription(type, players, event = null) {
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
  if (event?.songs?.length) {
    const parts = event.songs.map((song) => (
      `${event.name || 'イベント'}開催中「${song.title}」`
      + (song.rank != null ? ` 現在${song.rank}位` : '')
      + ` ${Number(song.points || 0).toFixed(2)}点`
      + (song.provisional ? '（暫定）' : '')
    ));
    text = `${text} / ${parts.join(' / ')}`;
  }
  return text.length > 1024 ? `${text.slice(0, 1023)}…` : text;
}

/**
 * 画像カードを描画して AttachmentBuilder を返す。失敗時は null。
 * ocrApiUrl は既存の OCR_API_URL 設定をそのまま渡す。
 */
export async function fetchResultCard(
  ocrApiUrl, type, players, rateMode = '100', event = null,
) {
  return fetchCardAttachment(
    ocrApiUrl, buildCardPayload(type, players, rateMode, event));
}

/** payload そのままで描画して AttachmentBuilder を返す。失敗時は null。 */
export async function fetchCardAttachment(ocrApiUrl, payload) {
  try {
    const res = await fetch(renderCardUrl(ocrApiUrl), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...ocrApiKeyHeaders() },
      body: JSON.stringify(payload),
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
      description: cardDescription(payload.type, payload.players, payload.event),
    });
  } catch (e) {
    console.error('画像カード描画に失敗:', e);
    return null;
  }
}

/**
 * 最大100%/101%表示の切替ボタン。
 * custom_id は「押したら切り替わる先」の rate_mode を含む。
 */
export function rateToggleButton(rateMode = '100') {
  const next = rateMode === '101' ? '100' : '101';
  return new ActionRowBuilder().addComponents(
    new ButtonBuilder()
      .setCustomId(`result-card-rate:${next}`)
      .setLabel(`最大${next}%で見る`)
      .setStyle(ButtonStyle.Secondary),
  );
}

/** 「プロセカレートへ送信」ボタンの custom_id（sekai-send.js が処理する）。 */
export const SEKAI_SEND_CUSTOM_ID = 'sekai-send';

/**
 * プロセカレートへ送信ボタン。投稿者が SEKAI rec トークン登録済みの
 * ときだけ付ける。送信済み（saved:true）後は無効化して「送信済み」にする。
 */
export function sekaiSendButton(sent = false) {
  return new ButtonBuilder()
    .setCustomId(SEKAI_SEND_CUSTOM_ID)
    .setLabel(sent ? '送信済み' : 'プロセカレートへ送信')
    .setStyle(sent ? ButtonStyle.Secondary : ButtonStyle.Primary)
    .setDisabled(Boolean(sent));
}

/** 送信ボタンだけの行（Embed フォールバック表示用）。 */
export function sekaiSendButtonRow(sent = false) {
  return [new ActionRowBuilder().addComponents(sekaiSendButton(sent))];
}

/**
 * リザルトメッセージのボタン行（101%切替＋任意で送信ボタン）。
 * options: { sendButton: 送信ボタンを付けるか, sent: 送信済みか }
 */
export function resultComponents(rateMode = '100', options = {}) {
  const next = rateMode === '101' ? '100' : '101';
  const row = new ActionRowBuilder().addComponents(
    new ButtonBuilder()
      .setCustomId(`result-card-rate:${next}`)
      .setLabel(`最大${next}%で見る`)
      .setStyle(ButtonStyle.Secondary),
  );
  if (options.sendButton) row.addComponents(sekaiSendButton(options.sent));
  return [row];
}

/** custom_id から切替先 rate_mode を取り出す。対象外なら null。 */
export function parseRateToggleCustomId(customId) {
  const m = /^result-card-rate:(100|101)$/.exec(String(customId || ''));
  return m ? m[1] : null;
}

/**
 * カード状態（payload）の保存先。bot / bot-mini / labeling-app は
 * 共有データボリューム /app/data を見るので、メッセージIDをキーに置く。
 */
export function cardStateDir() {
  return process.env.CARD_STATE_DIR || '/app/data/card-states';
}

// ダッシュボードが投稿者帰属・一覧表示に使う付帯情報。
// 切替ボタンでの再保存でも消えないよう引き継ぐ。
// sekai_send_button / sekai_sent は送信ボタンの付け直し用
// （labeling-app のカード再生成でも引き継ぐ）。
const CARD_STATE_META_FIELDS = [
  'author_id',
  'posted_at',
  'original_message_id',
  'guild_id',
  'image_names',
  'sekai_send_button',
  'sekai_sent',
  // 投稿したbot（'main' / 'mini'）。labeling-app の編集トークン選択用
  'bot',
];

/**
 * 旧形式のカード状態に残る song_level を取り除く。
 * レベルは認識・保存を廃止し、描画・表示・送信のときにマスターデータで引く。
 */
function stripSongLevel(payload) {
  if (!payload || !Array.isArray(payload.players)) return payload;
  return {
    ...payload,
    players: payload.players.map((player) => {
      if (!player || !('song_level' in player)) return player;
      const { song_level, ...rest } = player;
      return rest;
    }),
  };
}

export async function saveCardState(messageId, payload, channelId = null, meta = null) {
  try {
    const dir = cardStateDir();
    await fs.mkdir(dir, { recursive: true });
    // channel_id / created_at は掃除スクリプト（cleanup_cards.py）が
    // ボタン除去と経過日数判定に使う。切替時の再保存でも引き継ぐ。
    const existing = (await loadCardState(messageId)) || {};
    const state = stripSongLevel({ ...payload });
    const channel = channelId || existing.channel_id || state.channel_id;
    if (channel) state.channel_id = String(channel);
    for (const field of CARD_STATE_META_FIELDS) {
      const value = meta?.[field] ?? existing[field] ?? state[field];
      if (value !== undefined && value !== null) state[field] = value;
    }
    state.created_at =
      existing.created_at || state.created_at || new Date().toISOString();
    await fs.writeFile(
      `${dir}/${messageId}.json`,
      JSON.stringify(state, null, 2),
    );
  } catch (e) {
    console.error('カード状態の保存に失敗:', e);
  }
}

export async function loadCardState(messageId) {
  try {
    const raw = await fs.readFile(`${cardStateDir()}/${messageId}.json`, 'utf8');
    const payload = JSON.parse(raw);
    // 旧stateの song_level は読み飛ばす（再保存時にファイルからも消える）
    return payload && Array.isArray(payload.players)
      ? stripSongLevel(payload)
      : null;
  } catch {
    return null;
  }
}

/**
 * 切替ボタンの interaction ハンドラ。対象ボタンなら true を返す。
 * 状態を読み、rate_mode を切り替えて再描画し、添付とボタンを差し替える。
 */
export async function handleRateToggleInteraction(interaction, ocrApiUrl) {
  if (!interaction.isButton?.()) return false;
  const nextMode = parseRateToggleCustomId(interaction.customId);
  if (!nextMode) return false;
  const payload = await loadCardState(interaction.message.id);
  if (!payload) {
    await interaction.reply({
      content: 'このカードのデータが見つからないため、表示を切り替えられません。',
      ephemeral: true,
    });
    return true;
  }
  const nextPayload = { ...payload, rate_mode: nextMode };
  const card = await fetchCardAttachment(ocrApiUrl, nextPayload);
  if (!card) {
    await interaction.reply({
      content: 'カードの再描画に失敗しました。しばらくしてから再度お試しください。',
      ephemeral: true,
    });
    return true;
  }
  await interaction.update({
    files: [card],
    attachments: [],
    embeds: [],
    components: resultComponents(nextMode, {
      sendButton: Boolean(payload.sekai_send_button),
      sent: Boolean(payload.sekai_sent),
    }),
  });
  await saveCardState(interaction.message.id, nextPayload);
  return true;
}
