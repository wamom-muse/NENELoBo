/**
 * 「プロセカレートへ送信」ボタン。
 *
 * リザルトメッセージに付くボタンで、ダッシュボードを開かずに
 * SEKAI rec 経由でプロセカレートへ記録を送れるようにする。
 * 送信ロジックと SEKAI rec トークン復号は dashboard 側に集約し、
 * ここは dashboard の内部API（/internal/*）を呼ぶだけにする。
 * 内部APIは共有シークレット必須で、Tunnel 経由の外部からは叩けない。
 *
 * bot-mini/sekai-send.js はこのファイルのコピー（別コンテナのため）。
 * 変更時は両方揃えること。
 */
import { createHmac } from 'crypto';
import {
  ActionRowBuilder,
  AttachmentBuilder,
  ButtonBuilder,
  ButtonStyle,
  StringSelectMenuBuilder,
  StringSelectMenuOptionBuilder,
} from 'discord.js';
import fetch from 'node-fetch';
import {
  SEKAI_SEND_CUSTOM_ID,
  loadCardState,
  resultComponents,
  saveCardState,
  sekaiSendButtonRow,
} from './result-card.js';

// dashboard/app.py の INTERNAL_SECRET_LABEL と共通
const INTERNAL_SECRET_LABEL = 'nenelobo-dashboard-internal-v1';

/**
 * 内部APIの共有シークレット。DASHBOARD_INTERNAL_SECRET があればそれを、
 * 無ければ DASHBOARD_SESSION_SECRET から HMAC で導出する
 * （dashboard 側 derive_internal_secret と同じ）。どちらも無ければ null。
 */
export function internalSecret(env = process.env) {
  const explicit = (env.DASHBOARD_INTERNAL_SECRET || '').trim();
  if (explicit) return explicit;
  const sessionSecret = (env.DASHBOARD_SESSION_SECRET || '').trim();
  if (!sessionSecret) return null;
  return createHmac('sha256', sessionSecret)
    .update(INTERNAL_SECRET_LABEL)
    .digest('hex');
}

export function dashboardInternalUrl(env = process.env) {
  return (env.DASHBOARD_INTERNAL_URL || 'http://dashboard:53751')
    .replace(/\/$/, '');
}

async function internalRequest(path, { method = 'GET', body = null } = {}, deps = {}) {
  const env = deps.env || process.env;
  const secret = internalSecret(env);
  if (!secret) return null;
  const fetchImpl = deps.fetchImpl || fetch;
  try {
    const res = await fetchImpl(`${dashboardInternalUrl(env)}${path}`, {
      method,
      headers: {
        'Content-Type': 'application/json',
        'X-Internal-Secret': secret,
      },
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(deps.timeoutMs || 10000),
    });
    const data = await res.json().catch(() => null);
    if (!data || typeof data !== 'object') return null;
    return data;
  } catch (e) {
    console.error('dashboard 内部APIへの接続に失敗:', e);
    return null;
  }
}

/** 投稿者が SEKAI rec トークン登録済みか（ボタン付与判定。失敗時は false）。 */
export async function fetchSekaiRegistered(userId, deps = {}) {
  const data = await internalRequest(
    `/internal/registered?user_id=${encodeURIComponent(userId)}`,
    {},
    { timeoutMs: 3000, ...deps },
  );
  return Boolean(data?.registered);
}

/** 返信メッセージIDに紐付くエントリ照会。失敗時は null。 */
export async function fetchEntriesByMessage(userId, messageId, deps = {}) {
  return internalRequest('/internal/entries/by-message', {
    method: 'POST',
    body: { user_id: String(userId), message_id: String(messageId) },
  }, deps);
}

/** 送信実行。失敗時は null（結果 dict は dashboard 側 perform_send の戻り値）。 */
export async function postSekaiSend(userId, messageId, entryKey, playerIndex, deps = {}) {
  return internalRequest('/internal/send', {
    method: 'POST',
    body: {
      user_id: String(userId),
      message_id: String(messageId),
      entry_key: entryKey,
      player_index: playerIndex,
    },
  }, { timeoutMs: 30000, ...deps });
}

// ---- custom_id ----
// メイン: sekai-send
// 曲選択: sekai-send-entry:<messageId>（値は entry key）
// 行選択: sekai-send-player:<messageId>:<entry key を encodeURIComponent>
// 確認:   sekai-send-confirm:<messageId>:<playerIndex>:<entry key>
// やめる: sekai-send-cancel
export function parseSendCustomId(customId) {
  const id = String(customId || '');
  if (id === SEKAI_SEND_CUSTOM_ID) return { action: 'open' };
  if (id === 'sekai-send-cancel') return { action: 'cancel' };
  let m = /^sekai-send-entry:(\d+)$/.exec(id);
  if (m) return { action: 'select-entry', messageId: m[1] };
  m = /^sekai-send-player:(\d+):(.+)$/.exec(id);
  if (m) {
    return {
      action: 'select-player',
      messageId: m[1],
      entryKey: decodeURIComponent(m[2]),
    };
  }
  m = /^sekai-send-confirm:(\d+):(\d+):(.+)$/.exec(id);
  if (m) {
    return {
      action: 'confirm',
      messageId: m[1],
      playerIndex: Number(m[2]),
      entryKey: decodeURIComponent(m[3]),
    };
  }
  return null;
}

const COUNT_LABELS = [
  ['perfect', 'PERFECT'],
  ['great', 'GREAT'],
  ['good', 'GOOD'],
  ['bad', 'BAD'],
  ['miss', 'MISS'],
];

/**
 * 行の難易度表示（例: MASTER Lv.32）。難易度はプレイヤーごとで、
 * level は dashboard がマスターデータから引いた表示用値。
 * 切断・逆引き不能（difficulty null）は空文字。
 */
export function playerDifficultyText(player) {
  if (!player?.difficulty) return '';
  const level = player.level !== null && player.level !== undefined &&
    player.level !== ''
    ? ` Lv.${player.level}` : '';
  return `${player.difficulty}${level}`;
}

export function entrySummary(entry, playerIndex = 0) {
  const player = entry.players?.[playerIndex] || {};
  const title = entry.song_title || '曲名不明';
  const counts = COUNT_LABELS
    .map(([key, label]) => `${label} ${player[key] ?? '?'}`)
    .join(' / ');
  return `**${title}** ${playerDifficultyText(player) || '難易度不明'}\n${counts}`;
}

/**
 * 行の表示名。名前OCRは記号名で崩れることがあるため、
 * 「n人目」を必ず併記して行を特定できるようにする。
 */
export function playerLabel(player, index) {
  const base = `${index + 1}人目` + (player?.name ? ` ${player.name}` : '');
  return base + (player?.disconnected ? '（切断）' : '');
}

/**
 * 名前切り抜き画像の添付（1人目から順）。
 * 記号名はOCRテキストより切り抜きの目視が確実なため添付する。
 * 切り抜きが無い行は飛ばす（ファイル名の番号で対応が分かる）。
 */
export function nameCropAttachments(entry) {
  const files = [];
  (entry.players || []).forEach((player, i) => {
    const encoded = player?.name_image_base64;
    if (!encoded) return;
    try {
      const buffer = Buffer.from(encoded, 'base64');
      if (buffer.length) {
        files.push(new AttachmentBuilder(buffer, {
          name: `name-${i + 1}.png`,
          description: `${i + 1}人目の名前`,
        }));
      }
    } catch {
      // 壊れた切り抜きは添付しないだけ（行選択自体は続ける）
    }
  });
  return files;
}

function cancelRow() {
  return new ActionRowBuilder().addComponents(
    new ButtonBuilder()
      .setCustomId('sekai-send-cancel')
      .setLabel('やめる')
      .setStyle(ButtonStyle.Secondary),
  );
}

/** 送信確認画面（ephemeral の本文とボタン）。 */
export function buildConfirmMessage(entry, playerIndex, messageId, dashboardUrl) {
  const player = entry.players?.[playerIndex] || {};
  const lines = ['この内容でプロセカレートへ送信しますか？'];
  if (entry.players.length > 1) {
    lines.push(`あなたの行: ${playerLabel(player, playerIndex)}`);
  }
  lines.push(entrySummary(entry, playerIndex));
  lines.push(`違う場合はダッシュボードで修正してください: ${dashboardUrl}`);
  const row = new ActionRowBuilder().addComponents(
    new ButtonBuilder()
      .setCustomId(
        `sekai-send-confirm:${messageId}:${playerIndex}:` +
        encodeURIComponent(entry.key))
      .setLabel('送信する')
      .setStyle(ButtonStyle.Primary),
    new ButtonBuilder()
      .setCustomId('sekai-send-cancel')
      .setLabel('やめる')
      .setStyle(ButtonStyle.Secondary),
  );
  return { content: lines.join('\n'), components: [row], attachments: [] };
}

function buildEntrySelectMessage(entries, messageId) {
  const menu = new StringSelectMenuBuilder()
    .setCustomId(`sekai-send-entry:${messageId}`)
    .setPlaceholder('送信する曲を選んでください')
    .addOptions(entries.slice(0, 25).map((entry, i) => {
      const player = entry.players?.[0] || {};
      const counts = COUNT_LABELS
        .map(([key, label]) => `${label} ${player[key] ?? '?'}`)
        .join(' ');
      const option = new StringSelectMenuOptionBuilder()
        .setLabel(
          `${i + 1}. ${entry.song_title || '曲名不明'} ` +
          `${player.difficulty || ''}`.slice(0, 100))
        .setValue(entry.key)
        .setDescription(
          (entry.locked ? '送信済み・' : '') + counts.slice(0, 100));
      return option;
    }));
  return {
    content: 'メドレーは曲ごとに分けて送信します。送信する曲を選んでください。',
    components: [new ActionRowBuilder().addComponents(menu), cancelRow()],
  };
}

function buildPlayerSelectMessage(entry, messageId) {
  const menu = new StringSelectMenuBuilder()
    .setCustomId(
      `sekai-send-player:${messageId}:${encodeURIComponent(entry.key)}`)
    .setPlaceholder('あなたはどれですか？')
    .addOptions(entry.players.slice(0, 25).map((player, i) => {
      const counts = COUNT_LABELS
        .map(([key, label]) => `${label} ${player[key] ?? '?'}`)
        .join(' ');
      // 難易度は各自で選べるため、行の説明にその人の難易度を出す
      const difficulty = playerDifficultyText(player);
      return new StringSelectMenuOptionBuilder()
        .setLabel(playerLabel(player, i).slice(0, 100))
        .setValue(String(i))
        .setDescription(
          ((difficulty ? `${difficulty} ・ ` : '') + counts).slice(0, 100));
    }));
  const files = nameCropAttachments(entry);
  return {
    // 曲名は共通、難易度は各自なので見出しは曲名のみ
    content: `あなたはどれですか？\n**${entry.song_title || '曲名不明'}**` +
      (files.length
        ? '\n名前の切り抜き画像を添付しました（ファイル名の番号＝何人目か）。'
        : ''),
    components: [new ActionRowBuilder().addComponents(menu), cancelRow()],
    ...(files.length ? { files } : {}),
  };
}

/**
 * 元メッセージの送信ボタンを「送信済み」で無効化し、カード状態にも記録する。
 * カード状態が無い（Embed フォールバック）場合は送信ボタンだけの行にする。
 */
async function disableOriginalButton(interaction, messageId) {
  try {
    const state = await loadCardState(messageId);
    if (state) {
      await saveCardState(messageId, state, null, {
        sekai_send_button: true,
        sekai_sent: true,
      });
    }
    const message = await interaction.channel?.messages
      ?.fetch(messageId).catch(() => null);
    if (!message) return;
    const components = state
      ? resultComponents(state.rate_mode || '100', {
        sendButton: true,
        sent: true,
      })
      : sekaiSendButtonRow(true);
    await message.edit({ components });
  } catch (e) {
    console.error('送信済みボタンへの差し替えに失敗:', e);
  }
}

/** エントリ1件分の次の画面（行選択 or 確認 or 案内）を返す。 */
function nextStepMessage(entry, messageId, dashboardUrl) {
  if (entry.locked) {
    return { content: 'この記録は送信済みです。', components: [] };
  }
  if (!entry.complete) {
    return {
      content: '認識結果に不足があるため、そのままでは送信できません。' +
        `ダッシュボードで修正してください: ${dashboardUrl}`,
      components: [],
    };
  }
  if (entry.players.length > 1) {
    return buildPlayerSelectMessage(entry, messageId);
  }
  return buildConfirmMessage(entry, 0, messageId, dashboardUrl);
}

/**
 * 送信ボタン系 interaction のハンドラ。対象なら true を返す。
 * options: { dashboardUrl, fetchImpl, env }（テスト用に差し替え可能）
 */
export async function handleSekaiSendInteraction(interaction, options = {}) {
  const parsed = parseSendCustomId(interaction.customId);
  if (!parsed) return false;
  if (!interaction.isButton?.() && !interaction.isStringSelectMenu?.()) {
    return false;
  }
  const dashboardUrl = options.dashboardUrl ||
    process.env.DASHBOARD_URL || 'https://nenelobo.wamom.f5.si';
  const userId = String(interaction.user.id);

  if (parsed.action === 'cancel') {
    await interaction.update(
      { content: 'やめました。', components: [], attachments: [] });
    return true;
  }

  const messageId = parsed.action === 'open'
    ? String(interaction.message.id)
    : parsed.messageId;

  if (parsed.action === 'open') {
    await interaction.deferReply({ ephemeral: true });
  } else {
    await interaction.deferUpdate();
  }
  const reply = (payload) => interaction.editReply(payload);

  if (parsed.action === 'confirm') {
    const result = await postSekaiSend(
      userId, messageId, parsed.entryKey, parsed.playerIndex, options);
    if (!result) {
      await reply({
        content: '連携サーバーに接続できませんでした。' +
          `ダッシュボードからも送信できます: ${dashboardUrl}`,
        components: [],
      });
      return true;
    }
    let content = result.message || '送信処理が終わりました。';
    if (!result.ok) {
      content += `\nダッシュボードで確認・修正できます: ${dashboardUrl}`;
    }
    await reply({ content, components: [] });
    if (result.locked) {
      // メドレーは全曲送信済みになったときだけボタンを無効化する
      const data = await fetchEntriesByMessage(userId, messageId, options);
      const entries = data?.entries || [];
      if (entries.length && entries.every((e) => e.locked)) {
        await disableOriginalButton(interaction, messageId);
      }
    }
    return true;
  }

  const data = await fetchEntriesByMessage(userId, messageId, options);
  if (!data) {
    await reply({
      content: '連携サーバーに接続できませんでした。' +
        `ダッシュボードからも送信できます: ${dashboardUrl}`,
      components: [],
    });
    return true;
  }
  if (data.author_id && data.author_id !== userId) {
    await reply({ content: '投稿者本人のみ送信できます。', components: [] });
    return true;
  }
  const entries = data.entries || [];
  if (!entries.length) {
    await reply({
      content: 'このリザルトが見つかりません。投稿から30日を過ぎているか、' +
        `記録が無い可能性があります。ダッシュボード: ${dashboardUrl}`,
      components: [],
    });
    return true;
  }
  if (!data.has_token) {
    await reply({
      content: 'SEKAI rec の APIキーが未登録です。' +
        `ダッシュボードで登録してください: ${dashboardUrl}`,
      components: [],
    });
    return true;
  }
  if (entries.every((e) => e.locked)) {
    await reply({ content: 'この記録は送信済みです。', components: [] });
    await disableOriginalButton(interaction, messageId);
    return true;
  }

  if (parsed.action === 'select-entry') {
    const entry = entries.find((e) => e.key === interaction.values?.[0]);
    if (!entry) {
      await reply({ content: '選択した曲が見つかりません。', components: [] });
      return true;
    }
    await reply(nextStepMessage(entry, messageId, dashboardUrl));
    return true;
  }
  if (parsed.action === 'select-player') {
    const entry = entries.find((e) => e.key === parsed.entryKey);
    const playerIndex = Number(interaction.values?.[0]);
    if (!entry || !(playerIndex >= 0 && playerIndex < entry.players.length)) {
      await reply({ content: '選択が不正です。', components: [] });
      return true;
    }
    if (entry.locked) {
      await reply({ content: 'この記録は送信済みです。', components: [] });
      return true;
    }
    await reply(buildConfirmMessage(entry, playerIndex, messageId, dashboardUrl));
    return true;
  }

  // open: ソロ／マルチは1エントリ、メドレーは曲ごとの複数エントリ
  if (entries.length > 1) {
    await reply(buildEntrySelectMessage(entries, messageId));
  } else {
    await reply(nextStepMessage(entries[0], messageId, dashboardUrl));
  }
  return true;
}
