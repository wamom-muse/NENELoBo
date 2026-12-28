import dotenv from 'dotenv';
dotenv.config();  // .envファイルを読み込む
import fetch from 'node-fetch';
import { promises as fs } from 'fs';
import FormData from 'form-data';
import { REST } from '@discordjs/rest';
import {
  Routes,
  EmbedBuilder,
  Client,
  GatewayIntentBits,
  Partials,
  PermissionFlagsBits,
  Colors,
} from 'discord.js';
import {
  RESULT_FORMULA_CONTENT,
  buildSingleResultEmbed,
  buildTeamResultEmbed,
} from './result-embed.js';
import {
  buildCardPayload,
  fetchResultCard,
  handleRateToggleInteraction,
  ocrApiKeyHeaders,
  resultComponents,
  saveCardState,
  sekaiSendButtonRow,
} from './result-card.js';
import {
  dashboardInternalUrl,
  fetchSekaiRegistered,
  handleSekaiSendInteraction,
} from './sekai-send.js';
import {
  RateLimiter,
  WatchStore,
  buildCommands,
  checkBackend,
  decideAutoLeave,
  formatPingLines,
  helpLines,
  intEnv,
  parseIdList,
} from './mini-core.js';
import { WAIT_MESSAGE, inNightlyWindow, maybeShowNightlyWait } from './nightly-wait.js';

// 環境変数から設定を読み込む
const token = process.env.MINI_DISCORD_TOKEN;
const clientId = process.env.MINI_CLIENT_ID;
const adminChannelId = process.env.MINI_ADMIN_CHANNEL_ID; // optional: channel to post admin notifications
const adminUserId = process.env.MINI_ADMIN_USER_ID; // optional: user to DM for admin notifications
const dashboardUrl = process.env.DASHBOARD_URL || 'https://nenelobo.wamom.f5.si';

// OCR APIエンドポイント（既定は botnet 内の内部URL。外から叩く場合は env で上書き）
const OCR_API_URL = process.env.OCR_API_URL || 'http://python-result-calc:53744/ocr';

// 自動OCRチャンネルと自動退出（docs/operations.md の「bot-mini 外部公開」参照）
const watchStore = new WatchStore(
  process.env.MINI_WATCH_STORE_PATH || '/app/data/mini-watch-channels.json',
);
const autoLeaveDays = intEnv(process.env, 'MINI_AUTO_LEAVE_DAYS', 7);
const autoLeaveMs = autoLeaveDays * 24 * 60 * 60 * 1000;
const warnBeforeMs = 24 * 60 * 60 * 1000; // 退出の1日前に予告する
const leaveExemptGuildIds = parseIdList(process.env.MINI_LEAVE_EXEMPT_GUILD_IDS);
// watch 未設定のまま放置されたサーバーも退出するか（0 = しない、既定）。
// 自分のサーバーでメンション運用だけしている場合は免除リスト必須。
const unconfiguredLeaveDays = Number.parseInt(
  process.env.MINI_AUTO_LEAVE_UNCONFIGURED_DAYS || '0', 10,
) || 0;

// レート制限。ユーザーは1回/2分（プロセカの曲自体が2分以上かかるため）。
// watchチャンネルは複数人が同時に遊ぶ想定でギルド単位12回/分も併用する。
const rateIntervalSeconds = intEnv(process.env, 'MINI_RATE_INTERVAL_SECONDS', 120);
const userLimiter = new RateLimiter({
  limit: 1,
  windowMs: rateIntervalSeconds * 1000,
});
const guildLimiter = new RateLimiter({
  limit: intEnv(process.env, 'MINI_WATCH_RATE_LIMIT_PER_MINUTE', 12),
  windowMs: 60 * 1000,
});
// 制限通知の連投防止（key ごとに1分に1回まで）
const lastLimitNoticeAt = new Map();
function shouldNotifyLimit(key, now = Date.now()) {
  const last = lastLimitNoticeAt.get(key) || 0;
  if (now - last < 60 * 1000) return false;
  lastLimitNoticeAt.set(key, now);
  return true;
}

const client = new Client({
  intents: [
    GatewayIntentBits.Guilds,
    GatewayIntentBits.GuildMessages,
    // DMに送られた画像を受けるため。Partials.Channel が無いと
    // 未キャッシュのDMチャンネルへの messageCreate が来ない。
    GatewayIntentBits.DirectMessages,
    // メンション判定と debug 指定の読み取りに必要（Privileged intent。
    // 開発者ポータルで Message Content Intent が有効な前提。従来通り）
    GatewayIntentBits.MessageContent,
  ],
  partials: [Partials.Channel],
});

const rest = new REST({ version: '10' }).setToken(token);

// Notification queue: hold messages until the bot is ready
const _adminNotificationQueue = [];


// グローバルコマンド登録。PUT で丸ごと上書きされるため、
// buildCommands() から外した旧コマンド（report）は一覧からも消える。
// ギルド単位の登録はしていない。
try {
  if (!clientId) throw new Error('MINI_CLIENT_ID is not set');
  await rest.put(Routes.applicationCommands(clientId), { body: buildCommands() });
  console.log('✅ グローバルコマンドを登録しました。');
} catch (err) {
  console.error('グローバルコマンド登録に失敗しました:', err);
  try { sendAdminNotification && sendAdminNotification(`グローバルコマンド登録に失敗しました: ${err && err.message ? err.message : String(err)}`); } catch (e) { console.error('sendAdminNotification failed:', e); }
}

/**
 * Send admin notification to configured channel or user. Will queue if client isn't ready.
 * Uses function declaration so it's hoisted and callable earlier.
 */
async function sendAdminNotification(content, options = {}) {
  const payload = { content };
  if (options.embed) payload.embeds = [options.embed];
  try {
    if (client && client.isReady && client.isReady()) {
      if (adminChannelId) {
        const ch = await client.channels.fetch(adminChannelId).catch(() => null);
        if (ch && ch.send) return ch.send(payload).catch(err => console.error('admin channel send failed:', err));
      }
      if (adminUserId) {
        const u = await client.users.fetch(adminUserId).catch(() => null);
        if (u && u.send) return u.send(payload).catch(err => console.error('admin user send failed:', err));
      }
    }
  } catch (err) {
    console.error('sendAdminNotification immediate attempt failed:', err);
  }
  // fallback: queue for sending later
  _adminNotificationQueue.push(payload);
}

client.once('ready', async () => {
  console.log('Bot is online!');
  await watchStore.load();
  console.log(`watchチャンネル設定: ${watchStore.list().length}サーバー分を読み込みました。`);
  // 起動時＋1時間ごとに自動退出チェック
  sweepAutoLeave().catch(err => console.error('自動退出チェックに失敗:', err));
  const timer = setInterval(() => {
    sweepAutoLeave().catch(err => console.error('自動退出チェックに失敗:', err));
    userLimiter.prune();
    guildLimiter.prune();
  }, 60 * 60 * 1000);
  timer.unref?.();
  // Flush queued admin notifications
  while (_adminNotificationQueue.length > 0) {
    const p = _adminNotificationQueue.shift();
    try {
      if (adminChannelId) {
        const ch = await client.channels.fetch(adminChannelId).catch(() => null);
        if (ch && ch.send) await ch.send(p).catch(err => console.error('flushed send failed:', err));
        continue;
      }
      if (adminUserId) {
        const u = await client.users.fetch(adminUserId).catch(() => null);
        if (u && u.send) await u.send(p).catch(err => console.error('flushed user send failed:', err));
      }
    } catch (err) {
      console.error('Failed flushing admin notification:', err);
    }
  }
});

// ---- 自動退出 ----

// 予告を送ったギルド（メモリ内のみ。再起動で消えるので最大1回だけ再送される）
const warnedGuildIds = new Set();

async function fetchWatchChannel(record) {
  try {
    const ch = await client.channels.fetch(record.channel_id);
    return { channel: ch && ch.send ? ch : null, gone: !ch };
  } catch (err) {
    // 10003 = Unknown Channel（削除済み）。それ以外は一時的な失敗として扱う
    return { channel: null, gone: err?.code === 10003 };
  }
}

async function sweepAutoLeave(now = Date.now()) {
  if (!client.isReady()) return;
  for (const record of watchStore.list()) {
    const guild = client.guilds.cache.get(record.guild_id)
      || await client.guilds.fetch(record.guild_id).catch(() => null);
    if (!guild) {
      // 追放・退出済み。レコードだけ残さない
      await watchStore.remove(record.guild_id);
      warnedGuildIds.delete(record.guild_id);
      continue;
    }
    const decision = decideAutoLeave(record, now, {
      leaveAfterMs: autoLeaveMs,
      warnBeforeMs,
      exemptGuildIds: leaveExemptGuildIds,
    });
    if (decision === 'keep') {
      warnedGuildIds.delete(record.guild_id);
      continue;
    }
    const { channel, gone } = await fetchWatchChannel(record);
    if (gone) {
      // watchチャンネルが消えたら設定を掃除する（サーバーには残る）
      await watchStore.remove(record.guild_id);
      warnedGuildIds.delete(record.guild_id);
      continue;
    }
    if (decision === 'warn') {
      if (channel && !warnedGuildIds.has(record.guild_id)) {
        await channel.send(
          `しばらくリザルト画像の投稿がないため、約1日後にこのサーバーから退出します。` +
          `続けて使う場合は画像を投稿するか、サーバー管理者が \`/watch set\` で再設定してください。`,
        ).catch(err => console.error('退出予告の送信に失敗:', err));
        warnedGuildIds.add(record.guild_id);
      }
      continue;
    }
    // leave
    if (channel) {
      await channel.send(
        `${autoLeaveDays}日間リザルト画像の投稿がなかったため、このサーバーから退出します。` +
        `また使うときは招待し直して \`/watch set\` してください。`,
      ).catch(() => null);
    }
    await guild.leave().catch(err => console.error('自動退出に失敗:', err));
    await watchStore.remove(record.guild_id);
    warnedGuildIds.delete(record.guild_id);
    console.log(`自動退出: guild=${record.guild_id}（${autoLeaveDays}日間OCRなし）`);
  }

  if (unconfiguredLeaveDays > 0) {
    const limitMs = unconfiguredLeaveDays * 24 * 60 * 60 * 1000;
    for (const guild of client.guilds.cache.values()) {
      if (watchStore.get(guild.id)) continue;
      if (leaveExemptGuildIds.has(guild.id)) continue;
      if (!guild.joinedTimestamp || now - guild.joinedTimestamp < limitMs) continue;
      await guild.leave().catch(err => console.error('未設定サーバーからの自動退出に失敗:', err));
      console.log(`自動退出（watch未設定）: guild=${guild.id}`);
    }
  }
}

client.on('guildDelete', async (guild) => {
  warnedGuildIds.delete(guild.id);
  await watchStore.remove(guild.id).catch(() => null);
});

client.on('channelDelete', async (channel) => {
  const record = channel.guildId ? watchStore.get(channel.guildId) : null;
  if (record && record.channel_id === channel.id) {
    warnedGuildIds.delete(channel.guildId);
    await watchStore.remove(channel.guildId).catch(() => null);
    console.log(`watchチャンネル削除のため設定を解除: guild=${channel.guildId}`);
  }
});

// ---- OCR処理の共通経路 ----

const LABELING_DIR = process.env.LABELING_DIR || '/app/data/labeling/images';
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;

async function saveLabelingImage(buffer, contentType) {
  try {
    await fs.mkdir(LABELING_DIR, { recursive: true });
    const ext = contentType === 'image/jpeg' ? 'jpg'
      : contentType === 'image/webp' ? 'webp' : 'png';
    const ts = new Date().toISOString().replace(/[:.]/g, '-');
    const name = `${ts}.${ext}`;
    await fs.writeFile(`${LABELING_DIR}/${name}`, buffer);
    return name;
  } catch (e) {
    console.error('教師データ用画像の保存に失敗:', e);
    return null;
  }
}

async function savePrediction(imageName, result) {
  if (!imageName) return;
  try {
    const record = { recognized_at: new Date().toISOString(), ...result };
    await fs.writeFile(
      `${LABELING_DIR}/${imageName}.ocr.json`,
      JSON.stringify(record, null, 2),
    );
  } catch (e) {
    console.error('認識結果の保存に失敗:', e);
  }
}

function replyChannelId(replyMsg) {
  return replyMsg?.channel?.id || replyMsg?.channelId || null;
}

async function recordDiscordReply(imageName, replyMsg, originalMessage, format) {
  if (!imageName || !replyMsg) return;
  try {
    const recordPath = `${LABELING_DIR}/${imageName}.ocr.json`;
    let record = {};
    try {
      record = JSON.parse(await fs.readFile(recordPath, 'utf8'));
    } catch (e) { /* 認識結果ファイルが無い場合は新規に作る */ }
    record.discord = {
      channel_id: replyChannelId(replyMsg),
      message_id: replyMsg.id,
      original_message_id: originalMessage ? originalMessage.id : null,
      author_id: originalMessage?.author?.id ? String(originalMessage.author.id) : null,
      posted_at: originalMessage?.createdAt ? originalMessage.createdAt.toISOString() : null,
      guild_id: originalMessage?.guildId ? String(originalMessage.guildId) : null,
      format,
      // labeling-app が編集トークンを使い分けるための投稿bot種別
      bot: 'mini',
    };
    await fs.writeFile(recordPath, JSON.stringify(record, null, 2));
  } catch (e) {
    console.error('Discordメッセージ情報の記録に失敗:', e);
  }
}

function discordMeta(originalMessage, imageName) {
  const meta = { bot: 'mini' };
  if (originalMessage?.author?.id) meta.author_id = String(originalMessage.author.id);
  if (originalMessage?.createdAt) meta.posted_at = originalMessage.createdAt.toISOString();
  if (originalMessage?.id) meta.original_message_id = String(originalMessage.id);
  if (originalMessage?.guildId) meta.guild_id = String(originalMessage.guildId);
  if (imageName) meta.image_names = [imageName];
  return meta;
}

function isImageAttachment(attachment) {
  if (attachment?.contentType?.startsWith('image')) return true;
  return /\.(png|jpe?g|webp)$/i.test(attachment?.name || '');
}

/**
 * 画像1枚をOCRして結果を返信する共通処理。
 * 経路（メンション／DM／watchチャンネル／calc／コンテキストメニュー）の
 * 違いは sendReply / sendFollowup の注入で吸収する。
 *
 * 戻り値: 'ok'（OCR実行済み）/ 'busy'（混雑で未実行）/ 'error'
 */
async function processImageAttachment({
  attachment,
  originalMessage,
  ownerId,
  sendReply,
  sendFollowup,
  isDebug = false,
}) {
  const followup = sendFollowup || sendReply;
  let savedImageName = null;
  try {
    // 深夜メンテ枠でキュー待ちが見えたら保険表示（全経路共通）。
    // interaction 経路では editReply が先に使われ、結果は followUp で返る。
    await maybeShowNightlyWait({
      ocrApiUrl: OCR_API_URL,
      headers: ocrApiKeyHeaders(),
      send: (text) => sendReply(text),
    });
    const ac = new AbortController();
    const dlTimeout = setTimeout(() => ac.abort(), 15000);
    const response = await fetch(attachment.url, { signal: ac.signal });
    clearTimeout(dlTimeout);
    if (!response || !response.ok) {
      throw new Error(`attachment download failed status=${response ? response.status : 'no response'}`);
    }
    const buffer = Buffer.from(await response.arrayBuffer());
    savedImageName = await saveLabelingImage(buffer, attachment.contentType);

    const form = new FormData();
    form.append('image', buffer, { filename: 'image.png', contentType: 'image/png' });
    form.append('debug', isDebug ? '1' : '0');

    const ocrAc = new AbortController();
    const ocrTimeout = setTimeout(() => ocrAc.abort(), 120000);
    const ocrRes = await fetch(OCR_API_URL, {
      method: 'POST',
      body: form,
      // 優先キュー用。bot 本体（高優先）より後回しにされる
      headers: {
        ...form.getHeaders(),
        'X-Nenelobo-Source': 'bot-mini',
        ...ocrApiKeyHeaders(),
      },
      signal: ocrAc.signal,
    });
    clearTimeout(ocrTimeout);

    if (ocrRes.status === 503 || ocrRes.status === 429) {
      // キュー溢れ・待ち時間超過。教師データに未処理画像を残さない
      if (savedImageName) {
        await fs.unlink(`${LABELING_DIR}/${savedImageName}`).catch(() => null);
      }
      await sendReply(inNightlyWindow()
        ? `${WAIT_MESSAGE}（混雑のため未処理だよ。少し待ってからもう一度送ってね）`
        : 'いまOCRが混雑しています。少し待ってからもう一度送ってください。');
      return 'busy';
    }

    const contentType = ocrRes.headers?.get ? ocrRes.headers.get('content-type') : '';
    const text = await ocrRes.text();
    let result = null;
    try { result = JSON.parse(text); } catch (err) {
      const short = text.length > 1000 ? text.slice(0, 1000) + '...[truncated]' : text;
      const msg = `OCR API returned invalid JSON. status=${ocrRes.status} content-type=${contentType} body=${short}`;
      console.error(msg, err);
      await sendReply('OCR APIの応答が予期しない形式でした。管理者に通知しました。');
      await sendAdminNotification(msg);
      return 'error';
    }

    await savePrediction(savedImageName, result);
    if (result && result.results && result.results.length > 0) {
      const okPlayers = result.results.filter(player => !player.error);
      if (okPlayers.length >= 2) {
        const card = await fetchResultCard(OCR_API_URL, 'team', okPlayers);
        const registered = await fetchSekaiRegistered(ownerId);
        if (card) {
          const replyMsg = await sendReply({
            files: [card],
            components: resultComponents('100', { sendButton: registered }),
          });
          await saveCardState(replyMsg.id, buildCardPayload('team', okPlayers), replyChannelId(replyMsg),
            { ...discordMeta(originalMessage, savedImageName), sekai_send_button: registered });
          await recordDiscordReply(savedImageName, replyMsg, originalMessage, 'team-card');
        } else {
          const replyMsg = await sendReply({
            content: RESULT_FORMULA_CONTENT,
            embeds: [buildTeamResultEmbed(okPlayers)],
            components: registered ? sekaiSendButtonRow() : [],
          });
          await recordDiscordReply(savedImageName, replyMsg, originalMessage, 'team-embed');
        }
      } else if (okPlayers.length === 1) {
        const card = await fetchResultCard(OCR_API_URL, 'single', okPlayers);
        const registered = await fetchSekaiRegistered(ownerId);
        if (card) {
          const replyMsg = await sendReply({
            files: [card],
            components: resultComponents('100', { sendButton: registered }),
          });
          await saveCardState(replyMsg.id, buildCardPayload('single', okPlayers), replyChannelId(replyMsg),
            { ...discordMeta(originalMessage, savedImageName), sekai_send_button: registered });
          await recordDiscordReply(savedImageName, replyMsg, originalMessage, 'single-card');
        } else {
          const replyMsg = await sendReply({
            content: RESULT_FORMULA_CONTENT,
            embeds: [buildSingleResultEmbed(okPlayers[0])],
            components: registered ? sekaiSendButtonRow() : [],
          });
          await recordDiscordReply(savedImageName, replyMsg, originalMessage, 'single-embed');
        }
      } else {
        const reply = result.results.map(player =>
          `Player_${player.player}: 認識失敗 (${player.error})`
        ).join('\n\n');
        const replyMsg = await sendReply(reply);
        await recordDiscordReply(savedImageName, replyMsg, originalMessage, 'failed');
      }
    } else {
      const errMsg = 'APIレスポンスにエラーが発生しました。resultsが無い、または空配列でした。';
      console.error(errMsg, result);
      await sendReply(`${errMsg} 管理者に通知しました。`);
      await sendAdminNotification(`${errMsg} raw=${JSON.stringify(result).slice(0, 1000)}`);
      return 'error';
    }

    if (isDebug && result.debug_image_base64) {
      const imageBuffer = Buffer.from(result.debug_image_base64, 'base64');
      await followup({ content: '（デバッグ用）読み取り部分にラベルをつけた画像です:', files: [{ attachment: imageBuffer, name: 'labeled_result.png' }] });
    }
    if (isDebug && result.results && Array.isArray(result.results)) {
      for (const player of result.results) {
        if (player.crop_image_base64) {
          const cropBuf = Buffer.from(player.crop_image_base64, 'base64');
          await followup({ content: `Player_${player.player} 切り抜き画像`, files: [{ attachment: cropBuf, name: `player${player.player}_crop.png` }] });
        }
        if (player.simple_preprocess_image_base64 || player.preprocessed_image_base64) {
          const preBuf = Buffer.from(
            player.simple_preprocess_image_base64 || player.preprocessed_image_base64,
            'base64'
          );
          const preLabel = player.simple_preprocess_image_base64 ? '簡易前処理画像' : '前処理後画像';
          await followup({
            content: `Player_${player.player} ${preLabel}`,
            files: [{ attachment: preBuf, name: `player${player.player}_preprocessed.png` }]
          });
        }
        if (player.preprocess_params) {
          await followup({ content: `Player_${player.player} 前処理パラメータ: \n${JSON.stringify(player.preprocess_params, null, 2)}` });
        }
      }
    }
    return 'ok';
  } catch (err) {
    console.error('OCR処理中に例外が発生しました:', err);
    try { await sendReply('OCR処理中にエラーが発生しました。管理者に通知しました。'); } catch (e) { console.error('reply failed:', e); }
    await sendAdminNotification(`OCR処理中の例外: ${err && err.stack ? err.stack : String(err)}`);
    return 'error';
  }
}

/**
 * レート制限チェック。超えていたら通知（連投防止付き）して null。
 * 通ったら { refund } を返し、混雑・エラーで処理されなかった場合は
 * refund() で今回のカウントを取り消す（2分ロックされないように）。
 * notify は文字列を受け取る送信関数。
 */
async function checkRateLimit({ invokerId, guildId = null, watch = false, notify }) {
  const userCheck = userLimiter.check(`user:${invokerId}`);
  if (!userCheck.ok) {
    if (shouldNotifyLimit(`user:${invokerId}`)) {
      await notify(`短時間に送りすぎです。あと約${Math.ceil(userCheck.retryAfterMs / 1000)}秒待ってから送ってください。`).catch(() => null);
    }
    return null;
  }
  let guildCheck = null;
  if (watch && guildId) {
    guildCheck = guildLimiter.check(`guild:${guildId}`);
    if (!guildCheck.ok) {
      // ギルド側で弾かれた分はユーザー側も消費しない
      userLimiter.refund(`user:${invokerId}`, userCheck.at);
      if (shouldNotifyLimit(`guild:${guildId}`)) {
        await notify(`このサーバーの自動計算が混み合っています。あと約${Math.ceil(guildCheck.retryAfterMs / 1000)}秒待ってください。`).catch(() => null);
      }
      return null;
    }
  }
  let refunded = false;
  return {
    refund() {
      if (refunded) return;
      refunded = true;
      userLimiter.refund(`user:${invokerId}`, userCheck.at);
      if (guildCheck) guildLimiter.refund(`guild:${guildId}`, guildCheck.at);
    },
  };
}

/** メッセージ経路（メンション／DM／watch）の画像処理。 */
async function processMessageImages(message, { watch = false } = {}) {
  const attachments = [...message.attachments.values()].filter(isImageAttachment);
  if (attachments.length === 0) return;
  const isDebug = message.content?.toLowerCase().includes('debug') || false;
  let processed = false;
  for (const attachment of attachments) {
    if (attachment.size > MAX_IMAGE_BYTES) {
      await message.reply('画像が大きすぎます（10MBまで）。').catch(() => null);
      continue;
    }
    const permit = await checkRateLimit({
      invokerId: message.author.id,
      guildId: message.guildId,
      watch,
      notify: (text) => message.reply(text),
    });
    if (!permit) break;
    const status = await processImageAttachment({
      attachment,
      originalMessage: message,
      ownerId: message.author.id,
      sendReply: (payload) => message.reply(payload),
      sendFollowup: (payload) => message.channel.send(payload),
      isDebug,
    });
    // 混雑・エラーで処理されなかった分はレート制限を消費しない
    // （認識失敗はOCR自体が回っているので数える）
    if (status !== 'ok') permit.refund();
    if (status === 'ok') processed = true;
  }
  if (watch && processed) {
    warnedGuildIds.delete(message.guildId);
    await watchStore.touch(message.guildId, message.channel.id);
  }
}

// メッセージ受信: watchチャンネル > DM > メンション の順で判定する
client.on('messageCreate', async (message) => {
  try {
    if (message.author.bot) return;
    if (message.guildId) {
      const record = watchStore.get(message.guildId);
      if (record && record.channel_id === message.channel.id) {
        await processMessageImages(message, { watch: true });
        return;
      }
      if (message.mentions.has(client.user) && message.attachments.size > 0) {
        await processMessageImages(message);
      }
      return;
    }
    // DM
    if ([...message.attachments.values()].some(isImageAttachment)) {
      await processMessageImages(message);
    } else if (message.content || message.attachments.size > 0) {
      if (shouldNotifyLimit(`dm-help:${message.author.id}`)) {
        await message.reply(
          'リザルト画面の画像を送ると、スコアと達成率を計算します。\n' +
          helpLines(dashboardUrl, rateIntervalSeconds).slice(3).join('\n'),
        ).catch(() => null);
      }
    }
  } catch (err) {
    console.error('messageCreate handler failed:', err);
    await sendAdminNotification(`message handler error: ${err && err.stack ? err.stack : String(err)}`);
  }
});

// ---- スラッシュコマンド／コンテキストメニュー ----

async function handlePing(interaction) {
  await interaction.deferReply();
  const healthzUrl = OCR_API_URL.replace(/\/ocr\/?$/, '/healthz');
  const backends = await Promise.all([
    checkBackend('リザルト計算（OCR）', healthzUrl, {
      fetchImpl: fetch,
      headers: ocrApiKeyHeaders(),
    }),
    checkBackend('ダッシュボード', `${dashboardInternalUrl()}/healthz`, { fetchImpl: fetch }),
  ]);
  const lines = formatPingLines({ gatewayMs: client.ws.ping, backends });
  // 従来のカスタムメッセージ（ping_message.txt）があれば先頭に添える
  try {
    const rawText = await fs.readFile('/app/data/ping_message.txt', 'utf-8');
    const custom = rawText.replace(/\$\{ping\}/g, `${Math.round(client.ws.ping)}`).trim();
    if (custom) lines.unshift(custom, '');
  } catch { /* ファイルが無ければ通常表示だけ */ }
  const embed = new EmbedBuilder()
    .setColor(Colors.Blue)
    .setTitle('📶 Ping 結果')
    .setDescription(lines.join('\n'))
    .setTimestamp();
  await interaction.editReply({ embeds: [embed] });
}

async function handleWatch(interaction) {
  const sub = interaction.options.getSubcommand();
  if (sub === 'status') {
    const record = watchStore.get(interaction.guildId);
    if (!record) {
      await interaction.reply({
        content: '自動計算チャンネルは未設定です。`/watch set` で設定できます。',
        ephemeral: true,
      });
      return;
    }
    const last = record.last_ocr_at ? new Date(record.last_ocr_at) : null;
    const exempt = leaveExemptGuildIds.has(interaction.guildId);
    const lines = [
      `自動計算チャンネル: <#${record.channel_id}>`,
      `最後にOCRした日時: ${last ? last.toLocaleString('ja-JP', { timeZone: 'Asia/Tokyo' }) : '不明'}`,
      exempt
        ? 'このサーバーは自動退出の対象外です。'
        : `${autoLeaveDays}日間OCRがなければ自動退出します。`,
    ];
    await interaction.reply({ content: lines.join('\n'), ephemeral: true });
    return;
  }
  // set / remove は管理権限必須（default_member_permissions でも絞っている）
  if (!interaction.memberPermissions?.has(PermissionFlagsBits.ManageGuild)) {
    await interaction.reply({
      content: 'このコマンドはサーバー管理権限を持つ人だけが使えます。',
      ephemeral: true,
    });
    return;
  }
  if (sub === 'remove') {
    const existed = await watchStore.remove(interaction.guildId);
    warnedGuildIds.delete(interaction.guildId);
    await interaction.reply({
      content: existed
        ? '自動計算チャンネルの設定を解除しました。'
        : '自動計算チャンネルは設定されていませんでした。',
      ephemeral: true,
    });
    return;
  }
  // set
  const channel = interaction.options.getChannel('channel') || interaction.channel;
  if (!channel || (channel.guildId && channel.guildId !== interaction.guildId)) {
    await interaction.reply({
      content: 'このサーバーのテキストチャンネルを指定してください。',
      ephemeral: true,
    });
    return;
  }
  const previous = watchStore.get(interaction.guildId);
  await watchStore.set(interaction.guildId, channel.id);
  warnedGuildIds.delete(interaction.guildId);
  const replaced = previous && previous.channel_id !== channel.id
    ? `（<#${previous.channel_id}> から変更）`
    : '';
  await interaction.reply({
    content:
      `<#${channel.id}> を自動計算チャンネルに設定しました${replaced}。\n` +
      'このチャンネルに投稿された画像はすべてリザルト計算します。' +
      `${autoLeaveDays}日間OCRがなければ自動退出します（解除は \`/watch remove\`）。`,
    ephemeral: true,
  });
}

/** calc／コンテキストメニュー共通。attachments は画像添付の配列。 */
async function handleCalcInteraction(interaction, attachments, originalMessage) {
  const images = attachments.filter(isImageAttachment);
  if (images.length === 0) {
    await interaction.reply({
      content: '画像が見つかりませんでした。リザルト画面のスクリーンショットを指定してください。',
      ephemeral: true,
    });
    return;
  }
  const tooBig = images.find((a) => a.size > MAX_IMAGE_BYTES);
  if (tooBig) {
    await interaction.reply({ content: '画像が大きすぎます（10MBまで）。', ephemeral: true });
    return;
  }
  await interaction.deferReply();
  let firstReply = true;
  const sendReply = async (payload) => {
    if (firstReply) {
      firstReply = false;
      return interaction.editReply(payload);
    }
    return interaction.followUp(payload);
  };
  for (const attachment of images) {
    const permit = await checkRateLimit({
      invokerId: interaction.user.id,
      notify: (text) => sendReply(text),
    });
    if (!permit) break;
    const status = await processImageAttachment({
      attachment,
      originalMessage,
      ownerId: originalMessage?.author?.id || interaction.user.id,
      sendReply,
      sendFollowup: (payload) => interaction.followUp(payload),
    });
    if (status !== 'ok') permit.refund();
  }
}

client.on('interactionCreate', async interaction => {
  try {
    if (await handleRateToggleInteraction(interaction, OCR_API_URL)) return;
    if (await handleSekaiSendInteraction(interaction, { dashboardUrl })) return;
    if (interaction.isMessageContextMenuCommand?.()
        && interaction.commandName === 'リザルトを計算') {
      const target = interaction.targetMessage;
      await handleCalcInteraction(
        interaction,
        [...target.attachments.values()],
        target,
      );
      return;
    }
    if (!interaction.isChatInputCommand()) return;
    switch (interaction.commandName) {
      case 'calc': {
        const attachment = interaction.options.getAttachment('image', true);
        // 元投稿は無いので、帰属情報だけ合成する
        const pseudoMessage = {
          id: null,
          author: { id: interaction.user.id },
          createdAt: new Date(),
          guildId: interaction.guildId,
        };
        await handleCalcInteraction(interaction, [attachment], pseudoMessage);
        break;
      }
      case 'watch':
        await handleWatch(interaction);
        break;
      case 'dashboard':
        await interaction.reply({
          content: `リザルトの確認・修正とSEKAI recへの送信はこちらからどうぞ。\n${dashboardUrl}`,
          ephemeral: true,
        });
        break;
      case 'ping':
        await handlePing(interaction);
        break;
      case 'help': {
        const embed = new EmbedBuilder()
          .setColor(Colors.Blue)
          .setDescription(helpLines(dashboardUrl, rateIntervalSeconds).join('\n'));
        await interaction.reply({ embeds: [embed], ephemeral: true });
        break;
      }
      default:
        break;
    }
  } catch (err) {
    console.error('interactionCreate handler failed:', err);
    try { await sendAdminNotification(`interaction handler error: ${err && err.message ? err.message : String(err)}`); } catch (e) { console.error('notify failed:', e); }
    try {
      if (interaction.deferred || interaction.replied) {
        await interaction.followUp({ content: '処理中にエラーが発生しました。', ephemeral: true });
      } else if (interaction.isRepliable?.()) {
        await interaction.reply({ content: '処理中にエラーが発生しました。', ephemeral: true });
      }
    } catch { /* 返信できない場合は諦める */ }
  }
});

// Botトークンでログイン
process.on('unhandledRejection', async (reason, promise) => {
  console.error('Unhandled Rejection at:', promise, 'reason:', reason);
  try { await sendAdminNotification(`UnhandledRejection: ${reason && reason.stack ? reason.stack : String(reason)}`); } catch (e) { console.error('notify failed:', e); }
});

process.on('uncaughtException', async (err) => {
  console.error('Uncaught Exception:', err);
  try { await sendAdminNotification(`UncaughtException: ${err && err.stack ? err.stack : String(err)}`); } catch (e) { console.error('notify failed:', e); }
});

if (!token) {
  console.error('MINI_DISCORD_TOKEN is not set. Bot will not login.');
  sendAdminNotification && sendAdminNotification('MINI_DISCORD_TOKEN is not set; bot failed to start.');
} else {
  client.login(token).catch(async (err) => {
    console.error('client.login failed:', err);
    await sendAdminNotification(`Bot login failed: ${err && err.message ? err.message : String(err)}`);
  });
}
