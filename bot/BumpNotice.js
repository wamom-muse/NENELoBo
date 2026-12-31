import dotenv from 'dotenv';
dotenv.config();

import fs from 'fs';
import path from 'path';
import fetch from 'node-fetch';
import { EmbedBuilder, Events } from 'discord.js';
import { calculateCombinationProbability } from './gacha.js';
import {
  normalizeCatalog,
  isCatalogFresh,
  rankActiveGachas,
  drawTen,
  normalizeSeasonState,
  applyDrawResults,
  ensureSealEntry,
  settleEndedGachas,
  exchangeBirthdaySeals,
  pickRotationEntry,
  rotationKeyOf,
  collectionStats,
  formatCardName,
  formatTopRate,
  BIRTHDAY_CEILING_SEALS,
} from './bump-gacha.js';

// 状態は共有データボリューム（/app/data）に置く。コンテナを再作成しても
// ここが残るので、再起動時はこの状態から監視・通知を復元する。
// BUMP_DATA_DIR はテスト用の差し替え口。
const DATA_DIR = process.env.BUMP_DATA_DIR || '/app/data';
const NEXT_BUMP_FILE = path.join(DATA_DIR, 'Nextbump.json');

function getJstYear(nowMs = Date.now()) {
  return Number(new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Tokyo',
    year: 'numeric',
  }).format(new Date(nowMs)));
}

// 2027年シーズンからは実プロセカ連動ガチャ、2026年以前は現行方式。
export function shouldUseLinkedBumpGacha(nowMs = Date.now()) {
  return getJstYear(nowMs) >= 2027;
}

// ガチャ回数は年ごとにファイルが分かれる。年は起動時ではなく
// 書き込むたびに判定する（年越しで起動しっぱなしでも切り替わる）。
function bumpGachaCountFile(nowMs = Date.now()) {
  return path.join(DATA_DIR, `bumpGachaCount${getJstYear(nowMs)}.json`);
}

// スレッドIDの形式: 'チャンネルID/スレッドID' ではなく、スレッド自体のIDを記述（DiscordからスレッドIDを直接取得）
const THREAD_MAP = {
  weekday: {
    '0': process.env.THREAD_WEEKDAY_0,
    '3': process.env.THREAD_WEEKDAY_3,
    '6': process.env.THREAD_WEEKDAY_6,
    '9': process.env.THREAD_WEEKDAY_9,
    '12': process.env.THREAD_WEEKDAY_12,
    '15': process.env.THREAD_WEEKDAY_15,
    '18': process.env.THREAD_WEEKDAY_18,
    '22': process.env.THREAD_WEEKDAY_22
  },
  holiday: {
    '0': process.env.THREAD_HOLIDAY_0,
    '3': process.env.THREAD_HOLIDAY_3,
    '6': process.env.THREAD_HOLIDAY_6,
    '9': process.env.THREAD_HOLIDAY_9,
    '12': process.env.THREAD_HOLIDAY_12,
    '15': process.env.THREAD_HOLIDAY_15,
    '18': process.env.THREAD_HOLIDAY_18,
    '22': process.env.THREAD_HOLIDAY_22
  }
};

const bumpSuccessMessages = [
  /表示順をアップしたよ/,
  /Bump done/,
  /Bump effectué/,
  /Bump fatto/,
  /Podbito serwer/,
  /Успешно поднято/,
  /갱신했어/,
  /Patlatma tamamlandı/
];

function createEmbed(title, description, color = 'Blue') {
  return new EmbedBuilder()
    .setTitle(title)
    .setDescription(description)
    .setColor(color)
    .setTimestamp();
}

function createErrorEmbed(error, context = '不明') {
  return new EmbedBuilder()
    .setTitle('⚠ エラーが発生しました')
    .setDescription(`**状況**: ${context}\n**内容**:\n\`\`\`${error.message}\`\`\``)
    .setColor('Red');
}

// Helper function to read the JSON data from a file
function readJsonFile(filePath) {
  try {
    const data = fs.readFileSync(filePath, 'utf-8');
    return JSON.parse(data);
  } catch (err) {
    if (err.code !== 'ENOENT') {
      console.error(`❌ JSONファイルの読み込みに失敗しました: ${filePath}`, err);
    }
    return {};  // Return empty object if there's an error (e.g., file doesn't exist)
  }
}

// Helper function to write JSON data to a file.
// ディレクトリが無ければ作り、一時ファイル経由で置き換える。
// 書き込み途中でコンテナが落ちても元の状態ファイルが壊れない。
function writeJsonFile(filePath, data) {
  try {
    fs.mkdirSync(path.dirname(filePath), { recursive: true });
    const tmpPath = `${filePath}.tmp`;
    fs.writeFileSync(tmpPath, JSON.stringify(data, null, 2));
    fs.renameSync(tmpPath, filePath);
    console.log(`✅ JSONファイルに書き込み成功: ${filePath}`);
    return true;
  } catch (error) {
    console.error(`❌ JSONファイルの書き込みに失敗しました: ${filePath}`, error);
    return false;
  }
}

// 次回Bump状態を保存する形に整える。カウントダウンメッセージの
// チャンネルID・メッセージIDまで含めることで、再起動後に
// 新しいメッセージを投稿し直さず同じメッセージの編集を続けられる。
export function buildNextBumpState({ bumpTime, guildId, bumpFromMain = false, countdownChannelId = null, countdownMessageId = null }) {
  return {
    nextBumpTime: bumpTime.toISOString(),
    nextBumpDisplayText: `${bumpTime.toLocaleString('ja-JP', { timeZone: 'Asia/Tokyo' })} にまたBumpできます`,
    guildId: guildId || null,
    bumpFromMain: Boolean(bumpFromMain),
    countdownChannelId,
    countdownMessageId,
    notified: false
  };
}

// 起動時に保存済み状態から何を復元すべきか決める。
// - 'resume-countdown': 次回時刻が未来で未通知 → カウントダウン再開
// - 'notify-now': 停止中に時刻を過ぎて未通知 → 1回だけ通知
// - 'none': 状態なし／通知済み → 何もしない（再起動のたびに
//   @here 通知やチャンネル名変更を繰り返さないための要）
export function decideBumpRestore(state, now = new Date()) {
  const nextBumpTime = state?.nextBumpTime ? new Date(state.nextBumpTime) : null;
  if (!nextBumpTime || Number.isNaN(nextBumpTime.getTime())) return 'none';
  if (state.notified) return 'none';
  return nextBumpTime > now ? 'resume-countdown' : 'notify-now';
}

// 安全にチャンネル名を変更するヘルパー
async function safeSetChannelName(channelOrId, client, newName) {
  try {
    let ch = channelOrId;
    if (typeof channelOrId === 'string') {
      ch = await client.channels.fetch(channelOrId).catch(() => null);
    }
    if (!ch) {
      throw new Error('チャンネルが見つかりません');
    }

    if (typeof ch.setName === 'function') {
      await ch.setName(newName);
    } else if (typeof ch.edit === 'function') {
      await ch.edit({ name: newName });
    } else {
      console.warn('⛔ チャンネルは名前変更APIをサポートしていません');
      return;
    }
    console.log(`チャンネル名が「${newName}」に変更されました`);
  } catch (err) {
    console.error(`名前を「${newName}」に変更中にエラーが発生しました:`, err);
  }
}

// File management for bump gacha
export function handleBumpGacha(message) {
  const bumpGachaCount = readJsonFile(bumpGachaCountFile());
  if (!bumpGachaCount.count) bumpGachaCount.count = 0;
  bumpGachaCount.count += 10;  // Increase by 10 per bump

  const results = [];
  // Regular bump gacha draw logic (9 times)
  for (let i = 0; i < 9; i++) {
    const rand = Math.random() * 100;
    if (rand < 88.5) results.push(process.env.EMOJI_STAR2);
    else if (rand < 97) results.push(process.env.EMOJI_STAR3);
    else if (rand < 98.8) results.push(process.env.EMOJI_STAR4);
    else results.push(process.env.EMOJI_STAR4);
  }

  // Last special bump draw logic
  const rand = Math.random() * 100;
  let specialMessage = '';
  if (bumpGachaCount.count % 200 === 0) {
    results.push(process.env.EMOJI_STAR4);  // Pickup Member
    specialMessage = '100% Pickup';
  } else if (bumpGachaCount.count % 100 === 50) {
    if (rand < 98.8) {
      results.push(process.env.EMOJI_STAR4);  // Constant Member
      specialMessage = '98.8% Constant, 1.2% Pickup';
    } else {
      results.push(process.env.EMOJI_STAR4);  // Pickup Member
      specialMessage = '98.8% Constant, 1.2% Pickup';
    }
  } else {
    if (rand < 97) {
      results.push(process.env.EMOJI_STAR3);  // Star3
      specialMessage = '97% Star3, 1.8% Constant, 1.2% Pickup';
    } else if (rand < 98.8) {
      results.push(process.env.EMOJI_STAR4);  // Constant Member
      specialMessage = '97% Star3, 1.8% Constant, 1.2% Pickup';
    } else {
      results.push(process.env.EMOJI_STAR4);  // Pickup Member
      specialMessage = '97% Star3, 1.8% Constant, 1.2% Pickup';
    }
  }

  message.reply(`${specialMessage} - Results: ${results.join(' ')}`);

  // Save updated bump gacha count
  writeJsonFile(bumpGachaCountFile(), bumpGachaCount);
  console.log(`✅ bumpGachaCount.jsonにガチャ回数を書き込みました: ${bumpGachaCount.count}`);
}

// カウントダウンのたび（数秒ごと）に呼ばれるので日付単位でキャッシュする
const holidayCache = new Map();

export async function isHoliday(date = new Date()) {
  const year = date.getFullYear();
  const dateStr = date.toISOString().slice(0, 10);
  const cached = holidayCache.get(dateStr);
  if (cached && cached.retryAt > Date.now()) return cached.result;

  const url = `https://holidays-jp.github.io/api/v1/${year}/date.json`;
  const isWeekend = date.getDay() === 0 || date.getDay() === 6;

  try {
    const res = await fetch(url, { signal: AbortSignal.timeout(5000) });
    const data = await res.json();
    const isNationalHoliday = Object.prototype.hasOwnProperty.call(data, dateStr);
    const result = isNationalHoliday || isWeekend;
    holidayCache.set(dateStr, { result, retryAt: Number.POSITIVE_INFINITY });
    return result;
  } catch (err) {
    console.error('🚨 祝日API取得エラー:', err);
    // API失敗時は週末のみ考慮。失敗結果は10分だけキャッシュして
    // カウントダウンのたびに取得を繰り返さない。
    holidayCache.set(dateStr, { result: isWeekend, retryAt: Date.now() + 10 * 60 * 1000 });
    return isWeekend;
  }
}

function getTimeSlotKey(hour) {
  if (hour >= 0 && hour < 3) return '0';
  else if (hour >= 3 && hour < 6) return '3';
  else if (hour >= 6 && hour < 9) return '6';
  else if (hour >= 9 && hour < 12) return '9';
  else if (hour >= 12 && hour < 15) return '12';
  else if (hour >= 15 && hour < 18) return '15';
  else if (hour >= 18 && hour < 22) return '18';
  else if (hour >= 22 && hour < 24) return '22';
  else {
    console.warn(`⛔ 不正なhour値を検出しました: ${hour}。デフォルトで'18'を使用します。`);
    return '18';
  }
}

// TTS-Bot の BumpServer へ読み上げ通知を送る。
// 宛先は TO_TTS_BOT_IP（名前はIPだが実体はフルURL。compose では
// http://tts-bot:50030/bump が既定で渡る）。BumpServer は
// X-Bump-Secret ヘッダー認証で、シークレット未設定では待ち受け
// 自体しないため、TTS_BUMP_SERVER_SECRET があれば必ず付ける。
// シークレットは NENELoBo の .env 一本で、tts-bot サービス側の
// BUMP_SERVER_SECRET と同じ値が compose 経由で渡る。値はログに出さない。
export async function notifyTtsBump({ message, guildId }, {
  url = process.env.TO_TTS_BOT_IP,
  secret = process.env.TTS_BUMP_SERVER_SECRET,
  fetchImpl = fetch
} = {}) {
  if (!url) return false;
  const resolvedGuildId = guildId || process.env.BUMP_SURVEIL_GUILD;
  if (!resolvedGuildId) console.warn('⚠️ notifyTtsBump: guildId is undefined and no BUMP_SURVEIL_GUILD fallback set');
  const headers = { 'Content-Type': 'application/json' };
  if (secret) headers['X-Bump-Secret'] = secret;
  try {
    const response = await fetchImpl(url, {
      method: 'POST',
      headers,
      body: JSON.stringify({ guild_id: resolvedGuildId, message }),
      signal: AbortSignal.timeout(5000)
    });
    const respText = await response.text().catch(() => '');
    if (response.ok) {
      console.log('✅ TTS BumpServer notified successfully:', respText);
      return true;
    }
    console.error(`❌ TTS BumpServer returned error: ${response.status} - ${respText}`);
    return false;
  } catch (err) {
    console.error('❌ Failed to notify TTS BumpServer:', err.message);
    return false;
  }
}

async function handleBumpSuccess(message, bumpFromMain, bumpTime, guildId) {
  // ① 次のBump可能時間を計算して保存
  // guildId・notified・カウントダウンメッセージIDまで保存し、
  // 再起動後に同じ状態から復元できるようにする。
  // TTS通知より先に保存する（通知が遅い・落ちても状態が残る）。
  const state = buildNextBumpState({ bumpTime, guildId, bumpFromMain });
  const nextBumpDisplayText = state.nextBumpDisplayText;
  writeJsonFile(NEXT_BUMP_FILE, state);
  console.log(`✅ Nextbump.jsonに次回のBump時間を書き込みました: ${bumpTime.toISOString()}`);

  await notifyTtsBump({ message: 'Bumpされました！', guildId });

  // ② MAIN_BUMP_CHANNEL_ID に通知を送信
  const mainChannel = await message.client.channels.fetch(process.env.MAIN_BUMP_CHANNEL_ID).catch((err) => {
    console.error('❗ MAIN_BUMP_CHANNEL_ID の取得に失敗しました:', err);
    return null;
  });
  if (mainChannel) {
    const countdownEmbed = createEmbed(
      'Bumpされたよ！',
      `${nextBumpDisplayText}\n[ここ](https://discord.com/channels/${guildId}/${process.env.MAIN_BUMP_CHANNEL_ID})でお知らせします\nあと 2時間0分0秒`
    );
    const countdownMessage = await mainChannel.send({ embeds: [countdownEmbed] });

    // 再起動後にこのメッセージの編集を続けられるようIDを保存する
    state.countdownChannelId = countdownMessage.channelId || mainChannel.id;
    state.countdownMessageId = countdownMessage.id;
    writeJsonFile(NEXT_BUMP_FILE, state);

    // ③ カウントダウンを開始
    updateCountdown(countdownMessage, bumpFromMain, bumpTime, guildId, message.client);
  } else {
    console.error('❗ MAIN_BUMP_CHANNEL_ID が見つかりません。');
  }

  // ④ ガチャ。2027年シーズンからは実プロセカ連動、2026年以前は現行方式。
  if (shouldUseLinkedBumpGacha()) {
    await runLinkedBumpGacha(mainChannel);
  } else {
    await runLegacyBumpGacha(mainChannel);
  }
}

// 2026年以前の現行方式（絵文字抽選＋Bump回数による特別枠）。
async function runLegacyBumpGacha(mainChannel) {
  // ④ ガチャ結果を確認
  let specialMessage = '';
  if (!fs.existsSync(bumpGachaCountFile())) {
    writeJsonFile(bumpGachaCountFile(), {
      count: 0,
      star2Total: 0,
      star3Total: 0,
      star4PickupTotal: 0,
      star4ConstantTotal: 0
    });
    specialMessage = 'あけましておめでとうございます！年が変わったのでBumpガチャのカウントをリセットしました。';
  }
  const bumpGachaCount = readJsonFile(bumpGachaCountFile());
  if (!bumpGachaCount.count) bumpGachaCount.count = 0;
  bumpGachaCount.count += 1;
  const currentCount = bumpGachaCount.count;
  if (currentCount % 20 === 0) {
    specialMessage = '星4ピックアップ確定！';
  } else if (currentCount % 10 === 0 && currentCount % 20 !== 0) {
    specialMessage = '星4確定！（恒常98.8%／ピックアップ1.2%）';
  }

  const gachaHeader = `Bumpガチャ${currentCount}回目`;
  writeJsonFile(bumpGachaCountFile(), bumpGachaCount);

  // ⑤ ガチャ抽選
  let star2Count = 0;
  let star3Count = 0;
  let star4ConstantCount = 0;
  let star4PickupCount = 0;
  // ① 通常の9回分を抽選
  for (let i = 0; i < 9; i++) {
    const rand = Math.random() * 100;
    if (rand < 88.5) {
      star2Count++;
    } else if (rand < 97) {
      star3Count++;
    } else {
      star4ConstantCount++;
    }
  }
  // ② 特別枠の処理
  let lastResultType = '';
  if (currentCount % 20 === 0) {
    lastResultType = 'star4Pickup';
  } else if (currentCount % 10 === 0) {
    const rand = Math.random() * 100;
    lastResultType = (rand < 98.8) ? 'star4Constant' : 'star4Pickup';
  } else {
    const rand = Math.random() * 100;
    if (star2Count === 9) {
      // ⭐ 9枚すべて星2 → 星3以上を確定で出す（特別抽選）
      if (rand < 97) {
        lastResultType = 'star3';
      } else if (rand < 98.8) {
        lastResultType = 'star4Constant';
      } else {
        lastResultType = 'star4Pickup';
      }
    } else {
      // ⭐ 通常抽選（星2も含む）
      if (rand < 88.5) {
        lastResultType = 'star2';
      } else if (rand < 97) {
        lastResultType = 'star3';
      } else if (rand < 98.8) {
        lastResultType = 'star4Constant';
      } else {
        lastResultType = 'star4Pickup';
      }
    }
  }
  // カウント追加
  if (lastResultType === 'star2') star2Count++;
  else if (lastResultType === 'star3') star3Count++;
  else if (lastResultType === 'star4Constant') star4ConstantCount++;
  else if (lastResultType === 'star4Pickup') star4PickupCount++;

  // ⑥ 星4の内容を評価
  const constantCount = star4ConstantCount;
  const pickupCount = star4PickupCount;

  // --- ここから確率計算 ---
  // lastDrawType: 'star2'|'star3'|'constant'|'pickup' に変換
  let lastDrawType = '';
  if (lastResultType === 'star2') lastDrawType = 'star2';
  else if (lastResultType === 'star3') lastDrawType = 'star3';
  else if (lastResultType === 'star4Constant') lastDrawType = 'constant';
  else if (lastResultType === 'star4Pickup') lastDrawType = 'pickup';

  const draws = [
    star2Count - (lastDrawType === 'star2' ? 1 : 0),
    star3Count - (lastDrawType === 'star3' ? 1 : 0),
    constantCount - (lastDrawType === 'constant' ? 1 : 0),
    pickupCount - (lastDrawType === 'pickup' ? 1 : 0)
  ];
  const prob = calculateCombinationProbability(draws, lastDrawType);
  const percent = (prob * 100).toFixed(4);
  // --- ここまで確率計算 ---

  // ⑦ ガチャ表示文の構築
  const results = [];
  results.push(...Array(star2Count).fill(process.env.EMOJI_STAR2));
  results.push(...Array(star3Count).fill(process.env.EMOJI_STAR3));
  results.push(...Array(star4ConstantCount).fill(process.env.EMOJI_STAR4));
  results.push(...Array(star4PickupCount).fill(process.env.EMOJI_STAR4));
  const gachaResultDisplayText = results.slice(0, 5).join(' ') + '\n' + results.slice(5).join(' ');

  // 新しい評価メッセージ方式
  const summary = [];
  if (constantCount > 0) summary.push(`恒常が${constantCount}枚出ました。`);
  if (pickupCount > 0) summary.push(`ピックアップが${pickupCount}枚出ました。`);
  summary.push(`🎲 この組み合わせが出る確率は約 ${percent}% です。`);
  const evaluationMessageFinal = summary.join('\n');

  // ガチャ結果を MAIN_BUMP_CHANNEL_ID に送信
  if (mainChannel) {
    if (specialMessage) {
      await mainChannel.send(`${gachaHeader}\n${specialMessage}`);
    } else {
      await mainChannel.send(gachaHeader);
    }
    await mainChannel.send(gachaResultDisplayText);
    if (evaluationMessageFinal) {
      await mainChannel.send(evaluationMessageFinal);
    }
  }

  // ⑧ 累計結果を更新
  bumpGachaCount.star2Total = (bumpGachaCount.star2Total || 0) + star2Count;
  bumpGachaCount.star3Total = (bumpGachaCount.star3Total || 0) + star3Count;
  bumpGachaCount.star4PickupTotal = (bumpGachaCount.star4PickupTotal || 0) + pickupCount;
  bumpGachaCount.star4ConstantTotal = (bumpGachaCount.star4ConstantTotal || 0) + constantCount;

  writeJsonFile(bumpGachaCountFile(), bumpGachaCount);

  // ⑨ 累計結果をDiscordに投稿
  const summaryText =
    `Bumpガチャ累計\n` +
    `> 星2..............${bumpGachaCount.star2Total}枚\n` +
    `> 星3..............${bumpGachaCount.star3Total}枚\n` +
    `> 星4(恒常)...${bumpGachaCount.star4ConstantTotal}枚\n` +
    `> 星4(PU)......${bumpGachaCount.star4PickupTotal}枚`;

  if (mainChannel) {
    await mainChannel.send(summaryText);
  }
}

// --- 2027年シーズン: 実プロセカ連動Bumpガチャ ---

const GACHA_CATALOG_PATH = process.env.BUMP_GACHA_CATALOG_PATH || '/app/assets/gacha-catalog.json';
let catalogCache = { mtimeMs: null, catalog: null };

// カタログは mtime が変わったときだけ読み直す。読めなければ null
// （呼び出し側は絵文字抽選へフォールバックし、Bump通知は止めない）。
function loadGachaCatalog() {
  try {
    const stat = fs.statSync(GACHA_CATALOG_PATH);
    if (catalogCache.mtimeMs === stat.mtimeMs) return catalogCache.catalog;
    const raw = JSON.parse(fs.readFileSync(GACHA_CATALOG_PATH, 'utf-8'));
    catalogCache = { mtimeMs: stat.mtimeMs, catalog: normalizeCatalog(raw) };
    return catalogCache.catalog;
  } catch (err) {
    if (err.code !== 'ENOENT') {
      console.error('❌ ガチャカタログの読み込みに失敗しました:', err);
    }
    catalogCache = { mtimeMs: null, catalog: null };
    return null;
  }
}

function emojiForRarity(rarity) {
  switch (rarity) {
    case 'rarity_1': return process.env.EMOJI_STAR1 || '☆';
    case 'rarity_2': return process.env.EMOJI_STAR2 || '★2';
    case 'rarity_3': return process.env.EMOJI_STAR3 || '★3';
    // バースデーは星4絵文字が登録されていればそちらで出す。
    case 'rarity_birthday': return process.env.EMOJI_STAR4 || process.env.EMOJI_BIRTHDAY || '🎂';
    default: return process.env.EMOJI_STAR4 || '★4';
  }
}

// 想いのカケラ・純結晶・ガチャシール・ガチャシール券の絵文字（任意設定）。
// 未設定なら従来のテキスト表記にフォールバックする。
function fragmentLabel() {
  return process.env.EMOJI_FRAGMENT ? `${process.env.EMOJI_FRAGMENT}想いのカケラ` : '想いのカケラ';
}

function crystalLabel() {
  return process.env.EMOJI_CRYSTAL ? `${process.env.EMOJI_CRYSTAL}純結晶` : '純結晶';
}

// シールの表記（シール残高行用）。絵文字があれば絵文字、無ければ「シール」。
// バースデーは専用シール、限定は限定ガチャシール、恒常はガチャシール。
function sealLabel(entry) {
  if (entry.kind === 'birthday') return process.env.EMOJI_SEAL_BIRTHDAY || 'シール';
  if (entry.ticketType === 'limited') return process.env.EMOJI_SEAL_LIMITED || 'シール';
  return process.env.EMOJI_SEAL_NORMAL || 'シール';
}

// 券の短い表記（シール残高行・累計行用）。絵文字があれば絵文字、無ければ色名。
function ticketShortLabel(ticketType) {
  if (ticketType === 'limited') return process.env.EMOJI_TICKET_LIMITED || 'ピンク';
  return process.env.EMOJI_TICKET_NORMAL || '緑';
}

// 券の長い表記（精算行用）。絵文字があれば絵文字＋名前、無ければ名前のみ。
function ticketLongLabel(ticketType) {
  const name = ticketType === 'limited' ? '限定ガチャシール券' : 'ガチャシール券';
  const emoji = ticketType === 'limited'
    ? process.env.EMOJI_TICKET_LIMITED
    : process.env.EMOJI_TICKET_NORMAL;
  return emoji ? `${emoji}${name}` : name;
}

// 終了日時を JST の M/D HH:mm 形式にする（ヘッダーの分類行用）。
function formatEndAtJst(endAtMs) {
  const parts = new Intl.DateTimeFormat('ja-JP', {
    timeZone: 'Asia/Tokyo',
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(new Date(endAtMs));
  const get = (type) => parts.find((p) => p.type === type)?.value ?? '';
  return `${get('month')}/${get('day')} ${get('hour')}:${get('minute')}`;
}

function formatSettlementLines(events) {
  const lines = [];
  for (const event of events) {
    const parts = [];
    for (const card of event.exchanged) {
      parts.push(`天井交換 ${formatCardName(card)}`);
    }
    for (const ticketType of ['normal', 'limited']) {
      const used = event.ticketsUsed[ticketType];
      if (used > 0) parts.push(`${ticketLongLabel(ticketType)}${used}枚使用`);
    }
    if (event.ticketsGained > 0) {
      parts.push(`${ticketLongLabel(event.ticketType)}+${event.ticketsGained}枚`);
    }
    if (event.fragmentsGained > 0) parts.push(`${fragmentLabel()}+${event.fragmentsGained}`);
    if (parts.length > 0) {
      lines.push(event.immediate
        ? `🎂 「${event.gachaName}」: ${parts.join(' / ')}`
        : `🧾 精算「${event.gachaName}」: ${parts.join(' / ')}`);
    }
  }
  return lines;
}

// 1投稿にまとめて送り、カード絵文字を左上から1枚ずつ編集で開示する。
// 編集間隔はDiscordのレートリミットに配慮して既定950ms/枚。
// 編集に失敗しても最終形が必ず届くよう、失敗時は最終内容を送り直す。
async function sendWithReveal(mainChannel, { headerLines, emojis, restLines, revealIntervalMs, sleep }) {
  const maskedRows = (revealedCount) => {
    const masked = process.env.EMOJI_MASKED || '❓';
    const cells = emojis.map((emoji, i) => (i < revealedCount ? emoji : masked));
    // カード絵文字の行は見出し記法で大きく表示する。
    return [`# ${cells.slice(0, 5).join(' ')}`, `# ${cells.slice(5).join(' ')}`];
  };
  const finalContent = [
    ...headerLines,
    ...maskedRows(emojis.length),
    ...restLines,
  ].join('\n');

  if (!mainChannel) return null;
  if (!(revealIntervalMs > 0) || emojis.length === 0) {
    return mainChannel.send(finalContent);
  }

  let message;
  try {
    message = await mainChannel.send([...headerLines, ...maskedRows(0)].join('\n'));
    for (let revealed = 1; revealed <= emojis.length; revealed++) {
      await sleep(revealIntervalMs);
      const content = revealed === emojis.length
        ? finalContent
        : [...headerLines, ...maskedRows(revealed)].join('\n');
      await message.edit(content);
    }
    return message;
  } catch (err) {
    console.error('❌ ガチャ結果の開示編集に失敗したため、最終形を送り直します:', err);
    return mainChannel.send(finalContent);
  }
}

export async function runLinkedBumpGacha(mainChannel, {
  nowMs = Date.now(),
  random = Math.random,
  revealIntervalMs = 950,
  sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
} = {}) {
  const filePath = bumpGachaCountFile(nowMs);
  const isNewYearFile = !fs.existsSync(filePath);
  const state = normalizeSeasonState(readJsonFile(filePath));
  state.count += 1;
  const currentCount = state.count;

  const catalog = loadGachaCatalog();
  const catalogUsable = catalog && isCatalogFresh(catalog, nowMs);

  // 終了したガチャのシール精算を先に行う（カタログが無くても
  // 状態のスナップショットだけで精算できる）。
  const settlementLines = formatSettlementLines(
    settleEndedGachas(state, nowMs, catalogUsable ? catalog : null),
  );
  // バースデーはシール100枚到達時点で即時交換する。抽選前に交換して
  // おくことで、最新メンバーを取った回からメモリーズへ切り替われる。
  const birthdayExchangeLines = formatSettlementLines(
    exchangeBirthdaySeals(state, catalogUsable ? catalog : null),
  );

  const headerLines = [`Bumpガチャ${currentCount}回目`];
  if (isNewYearFile) {
    headerLines.push('あけましておめでとうございます！年が変わったのでBumpガチャのカウントをリセットしました。');
    headerLines.push('今年から実際のプロセカのガチャと連動します。');
  }

  // 選択ガチャの分類行。未所持PU数は抽選前の所持状態で数える。
  // 同レベルが複数ある場合は前回の次を引くローテーション。
  const ranked = catalogUsable ? rankActiveGachas(catalog, nowMs, state.ownedCardIds) : [];
  const selected = pickRotationEntry(ranked, state.lastDrawnGachaKey);
  const gacha = selected?.gacha ?? null;
  if (selected) {
    headerLines.push(
      `-# [${selected.categoryLabel}] ${gacha.name}`
      + `（未所持PU ${selected.unownedPickupCount}/${selected.pickupCount}`
      + `・${formatTopRate(gacha)}・${formatEndAtJst(gacha.endAt)}まで）`,
    );
  }
  headerLines.push(...settlementLines, ...birthdayExchangeLines);

  const entry = gacha ? ensureSealEntry(state, gacha, catalog) : null;
  const draw = gacha
    ? drawTen({ catalog, gacha, bonusPoints: entry.bonusPoints, random })
    : null;

  const detailLines = [];
  let emojis = [];
  if (gacha && draw) {
    entry.bonusPoints = draw.bonusPoints;
    entry.seals += 10;
    state.lastDrawnGachaKey = rotationKeyOf(selected);
    const { fragmentsGained, crystalsGained } = applyDrawResults(state, draw.results);
    // 抽選でシール100枚に到達したバースデーはその場で天井交換する
    // （最新版100連到達→最新メンバー交換→次回メモリーズ、の流れ）。
    const postDrawExchangeLines = entry.kind === 'birthday'
      ? formatSettlementLines(exchangeBirthdaySeals(state, catalog))
      : [];

    emojis = draw.results.map((card) => emojiForRarity(card.rarity));
    for (const card of draw.results) {
      if (card.rarity === 'rarity_4' || card.rarity === 'rarity_birthday' || card.isNew) {
        const marks = [card.isPickup ? 'PU' : null, card.isNew ? 'NEW' : null]
          .filter(Boolean).join('・');
        detailLines.push(`${formatCardName(card)}${marks ? `（${marks}）` : ''}`);
      }
    }
    for (const event of draw.bonusEvents) {
      detailLines.push(event.kind === 'pickup'
        ? '🎁 ガチャボーナス100P到達！ピックアップ確定'
        : '🎁 ガチャボーナス50P到達！星4確定');
    }
    detailLines.push(...postDrawExchangeLines);
    // バースデーは天井100枚で券が使えないため、券表示は出さない。
    detailLines.push(entry.kind === 'birthday'
      ? `🎟 「${gacha.name}」${sealLabel(entry)} ${entry.seals}/${BIRTHDAY_CEILING_SEALS}`
      : `🎟 「${gacha.name}」${sealLabel(entry)} ${entry.seals}/300`
        + `（券 ${ticketShortLabel(entry.ticketType)}${state.tickets[entry.ticketType]}）`);
    if (draw.bonusEligible) {
      detailLines.push(`ガチャボーナス ${entry.bonusPoints}/100P`);
    }
    const gains = [];
    if (fragmentsGained > 0) gains.push(`${fragmentLabel()}+${fragmentsGained}`);
    if (crystalsGained > 0) gains.push(`${crystalLabel()}+${crystalsGained}`);
    if (gains.length > 0) detailLines.push(`被り変換: ${gains.join(' / ')}`);
  } else {
    // フォールバック: 現行の絵文字抽選（シール付与なし）。
    console.warn('⚠️ ガチャカタログが使えないため簡易抽選にフォールバックします');
    let star2Count = 0;
    let star3Count = 0;
    let star4Count = 0;
    for (let i = 0; i < 9; i++) {
      const rand = random() * 100;
      if (rand < 88.5) star2Count++;
      else if (rand < 97) star3Count++;
      else star4Count++;
    }
    const rand = random() * 100;
    if (star2Count === 9) {
      if (rand < 97) star3Count++;
      else star4Count++;
    } else if (rand < 88.5) star2Count++;
    else if (rand < 97) star3Count++;
    else star4Count++;
    state.star2Total += star2Count;
    state.star3Total += star3Count;
    state.star4Total += star4Count;
    state.star4ConstantTotal += star4Count;
    emojis = [
      ...Array(star2Count).fill(emojiForRarity('rarity_2')),
      ...Array(star3Count).fill(emojiForRarity('rarity_3')),
      ...Array(star4Count).fill(emojiForRarity('rarity_4')),
    ];
    detailLines.push('（カタログ取得できないため簡易抽選。シールは付きません）');
  }

  writeJsonFile(filePath, state);

  // 累計は小さく表示する（> -# ）。星1は0枚なら行を出さない
  // （これまでガチャに星1は登場していないが、今後あり得るため）。
  const summaryLines = ['Bumpガチャ累計'];
  if (state.star1Total > 0) {
    summaryLines.push(`> -# 星1.................${state.star1Total}枚`);
  }
  summaryLines.push(
    `> -# 星2.................${state.star2Total}枚`,
    `> -# 星3.................${state.star3Total}枚`,
    `> -# 星4.................${state.star4Total}枚（PU ${state.star4PickupTotal}枚）`,
  );
  summaryLines.push(`> -# バースデー...${state.birthdayTotal}枚`);
  if (catalogUsable) {
    const stats = collectionStats(state, catalog, nowMs);
    const fmt = (c) => `${c.owned}/${c.denominator}（${c.rate.toFixed(1)}%）`;
    summaryLines.push(
      `> -# 収集率 全体..............${fmt(stats.total)}`,
      `> -# 収集率 星4................${fmt(stats.star4)}`,
      `> -# 収集率 恒常星4........${fmt(stats.normalStar4)}`,
      `> -# 収集率 限定星4........${fmt(stats.limitedStar4)}`,
      `> -# 収集率 バースデー...${fmt(stats.birthday)}`,
    );
  }
  summaryLines.push(
    `> -# ${fragmentLabel()}...${state.fragments}個`,
    `> -# ${crystalLabel()}...${state.crystals}個`,
    `> -# ${ticketShortLabel('normal')}...${state.tickets.normal}枚`,
    `> -# ${ticketShortLabel('limited')}...${state.tickets.limited}枚`,
  );

  const restLines = [...detailLines, ...summaryLines];
  if (gacha && draw) {
    // 連動時は1投稿＋編集で1枚ずつ開示する。
    return sendWithReveal(mainChannel, {
      headerLines, emojis, restLines, revealIntervalMs, sleep,
    });
  }
  // フォールバックは開示演出なしで1投稿にまとめる。
  if (mainChannel) {
    const rows = [`# ${emojis.slice(0, 5).join(' ')}`, `# ${emojis.slice(5).join(' ')}`];
    return mainChannel.send([...headerLines, ...rows, ...restLines].join('\n'));
  }
  return null;
}

let bumpHandlerRegistered = false;

export function setupBumpNoticeHandler(client) {
  if (bumpHandlerRegistered) {
    console.log('🟢 BumpNotice handler は登録済みのため再登録しません');
    return;
  }
  bumpHandlerRegistered = true;
  client.on(Events.MessageCreate, async (message) => {
    const allowedGuildId = process.env.BUMP_SURVEIL_GUILD;
    if (allowedGuildId && message.guildId !== allowedGuildId) return;
    if (message.author.id === '302050872383242240') {
      console.log('📥 Disboard メッセージ検知:', message.embeds[0]?.description || '[内容なし]');
    }

    try {
      const embed = message.embeds?.[0];
      const description = embed?.description;

      if (!description) return;

      // Bump 成功時
      if (
        message.author.id === '302050872383242240' &&
        bumpSuccessMessages.some((regex) => regex.test(description))
      ) {
        console.log('✅ DisboardのBump成功メッセージを検知しました');

        const initialChannelId = process.env.MAIN_BUMP_CHANNEL_ID;
        const bumpFromMain = message.channel.id === initialChannelId;
        const bumpTime = new Date(Date.now() + 2 * 60 * 60 * 1000);
        const guildId = message.guildId;

          try {
            await safeSetChannelName(message.channel, message.client, '🕹｜command');
            console.log('チャンネル名が「🕹｜command」に変更されました！');
          } catch (error) {
            console.error('名前を「🕹｜command」に変更中にエラーが発生しました:', error);
          }

        await handleBumpSuccess(message, bumpFromMain, bumpTime, guildId);

        return;
      }

      // Bump 失敗時
      // NOTE: 現在このメッセージはエフェメラルのためBotからは見えない。
      // ただし将来的にDisboardが仕様変更した場合に備えて残しておく。
      if (description.includes('上げられるようになるまで')) {
        try {
          const minutesMatch = description.match(/と(.+?)分/);
          const remainingMinutes = minutesMatch?.[1]?.trim();

          if (remainingMinutes) {
            await message.channel.send({
              embeds: [
                createEmbed(
                  'Bumpに失敗したようです...',
                  `${remainingMinutes}分後に再度実行できます。`
                )
              ]
            });
            console.log('⚠️ Bump cooldown detected and notification sent.');
          } else {
            throw new Error('残り時間の抽出に失敗しました');
          }
        } catch (error) {
          await message.channel.send({
            embeds: [createErrorEmbed(error, 'Bump失敗時の時間解析')]
          });
        }
      }
    } catch (error) {
      try {
        await message.channel.send({
          embeds: [createErrorEmbed(error, '全体の処理')]
        });
      } catch (fallbackError) {
        console.error('Discordでのエラー通知に失敗:', fallbackError);
        console.error('元のエラー:', error);
      }
    }
  });
  console.log('🟢 BumpNotice handler が有効になりました (messageCreate を監視中)');
  // 保存済み状態からの復元は setupNextBumpOnStartup に一本化する。
  // ここでも復元すると、通知済みでも再通知したり、ダミーメッセージ
  // 向けと実メッセージ向けの2つのタイマーが並走したりする。
}

// 起動時に保存済みの次回Bump状態を復元する。再起動しても
// 監視・通知がリセットされないよう、判断は decideBumpRestore に寄せる。
export async function setupNextBumpOnStartup(client, { isHolidayImpl = isHoliday } = {}) {
  const state = readJsonFile(NEXT_BUMP_FILE);
  const action = decideBumpRestore(state);

  if (action === 'none') {
    console.log(state?.nextBumpTime
      ? `🟢 Bump状態は通知済みのため復元しません（次回 ${state.nextBumpTime}）`
      : '🟢 Bump状態が無いため復元しません');
    return;
  }

  const nextBumpTime = new Date(state.nextBumpTime);
  const guildId = state.guildId || process.env.BUMP_SURVEIL_GUILD;

  if (action === 'notify-now') {
    // 停止中にBump可能時刻を過ぎていた。未通知なので1回だけ通知する。
    console.log(`🟢 Bump可能時刻を停止中に過ぎていたため通知します（${state.nextBumpTime}）`);
    await sendNextBumpNotification(client, nextBumpTime, process.env.MAIN_BUMP_CHANNEL_ID, guildId, { isHolidayImpl });
    await deleteSavedCountdownMessage(client, state);
    return;
  }

  // resume-countdown: 既存のカウントダウンメッセージがあれば
  // それを引き継いで編集を続け、無ければ新規投稿してIDを保存する。
  // 再起動のたびに新しいメッセージが増えることはない。
  try {
    const channelId = state.countdownChannelId || process.env.MAIN_BUMP_CHANNEL_ID;
    const mainChannel = await client.channels.fetch(channelId);
    if (!mainChannel) {
      console.error('❗ カウントダウンチャンネルが見つかりません:', channelId);
      return;
    }

    let countdownMessage = null;
    if (state.countdownMessageId && typeof mainChannel.messages?.fetch === 'function') {
      countdownMessage = await mainChannel.messages.fetch(state.countdownMessageId).catch(() => null);
    }
    if (!countdownMessage) {
      const delay = nextBumpTime.getTime() - Date.now();
      const countdownEmbed = createEmbed(
        '次のBump時間',
        `${nextBumpTime.toLocaleString('ja-JP', { timeZone: 'Asia/Tokyo' })} にまたBumpできます\n[ここ](https://discord.com/channels/${guildId}/${process.env.MAIN_BUMP_CHANNEL_ID})でお知らせします\nあと ${Math.floor(delay / 3600000)}時間${Math.floor((delay % 3600000) / 60000)}分`
      );
      countdownMessage = await mainChannel.send({ embeds: [countdownEmbed] });
      state.countdownChannelId = countdownMessage.channelId || mainChannel.id;
      state.countdownMessageId = countdownMessage.id;
      writeJsonFile(NEXT_BUMP_FILE, state);
    }

    console.log(`🟢 Bumpカウントダウンを復元しました（次回 ${state.nextBumpTime}）`);
    updateCountdown(countdownMessage, Boolean(state.bumpFromMain), nextBumpTime, guildId, client, { isHolidayImpl });
  } catch (err) {
    console.error('❗ Bumpカウントダウンの復元に失敗しました:', err);
  }
}

async function deleteSavedCountdownMessage(client, state) {
  if (!state?.countdownMessageId) return;
  try {
    const channelId = state.countdownChannelId || process.env.MAIN_BUMP_CHANNEL_ID;
    const channel = await client.channels.fetch(channelId);
    const message = await channel?.messages?.fetch(state.countdownMessageId).catch(() => null);
    if (message && typeof message.delete === 'function') {
      await message.delete();
    }
  } catch (err) {
    console.warn('⚠️ カウントダウンメッセージの削除に失敗しました:', err);
  }
}

// カウントダウンのタイマーは常に1本だけにする。再開・再登録で
// 前のタイマーを止めずに増やすと、通知や編集が二重に走る。
let countdownTimer = null;
let countdownGeneration = 0;

export function stopBumpCountdown() {
  countdownGeneration += 1;
  if (countdownTimer) {
    clearTimeout(countdownTimer);
    countdownTimer = null;
  }
}

// カウントダウン更新処理を分離
function updateCountdown(countdownMessage, bumpFromMain, bumpTime, guildId, client, { isHolidayImpl = isHoliday } = {}) {
  stopBumpCountdown();
  const generation = countdownGeneration;
  let lastDisplayed = '';

  function getNextDelay(secondsLeft) {
    let interval = 1;
    if (secondsLeft > 7140) interval = 2;
    else if (secondsLeft > 3600) interval = 5;
    else if (secondsLeft > 60) interval = 5;
    else interval = 2;
    return 1000 * (secondsLeft % interval || interval);
  }

  async function countdown() {
    if (generation !== countdownGeneration) return; // 新しいタイマーに置き換わった

    const remaining = Math.max(0, bumpTime.getTime() - Date.now());
    const secondsLeft = Math.floor(remaining / 1000);

    if (!countdownMessage || !countdownMessage.editable) {
      console.warn('⚠️ メッセージが編集できないため、カウントダウンを中止します。');
      return;
    }

    // 状態が新しいBumpに置き換わっていたら、このタイマーは役目を終える
    const state = readJsonFile(NEXT_BUMP_FILE);
    if (state.nextBumpTime && state.nextBumpTime !== bumpTime.toISOString()) {
      console.log('🟢 Bump状態が更新されたため旧カウントダウンを終了します');
      return;
    }

    if (remaining <= 0) {
      if (!state.notified) {
        const nbGuildId = state.guildId || guildId || process.env.BUMP_SURVEIL_GUILD;
        await sendNextBumpNotification(client, bumpTime, process.env.MAIN_BUMP_CHANNEL_ID, nbGuildId, { isHolidayImpl });
      }
      try {
        if (typeof countdownMessage.delete === 'function') {
          await countdownMessage.delete();
        }
      } catch (err) {
        console.warn('⚠️ カウントダウンメッセージの削除に失敗しました:', err);
      }
      return;
    }

    let displayText = '';
    const h = Math.floor(secondsLeft / 3600);
    const m = Math.floor((secondsLeft % 3600) / 60);
    const s = secondsLeft % 60;

    if (secondsLeft > 3600) {
      displayText = `${h}時間${m}分${s}秒`;
    } else if (secondsLeft > 60) {
      displayText = `${m}分${s}秒`;
    } else {
      displayText = `${s}秒`;
    }

    const nextBump = bumpTime.toLocaleString('ja-JP', { timeZone: 'Asia/Tokyo' });

    const jstDateForLink = new Date(bumpTime.toLocaleString('en-US', { timeZone: 'Asia/Tokyo' }));
    const bumpHourForLink = jstDateForLink.getHours();
    const bumpDayForLink = jstDateForLink.getDay();
    const isHolidayModeForLink = bumpDayForLink === 0 || bumpDayForLink === 6 || await isHolidayImpl(jstDateForLink);
    const timeKeyForLink = getTimeSlotKey(bumpHourForLink);
    const targetIdForLink = (isHolidayModeForLink ? THREAD_MAP.holiday : THREAD_MAP.weekday)[timeKeyForLink];

    const fullText = `${nextBump} にまたBumpできます\n[ここ](https://discord.com/channels/${guildId}/${targetIdForLink})でお知らせします\nあと ${displayText}`;

    if (fullText !== lastDisplayed) {
      try {
        await countdownMessage.edit({
          embeds: [createEmbed(
            bumpFromMain ? 'Bumpありがとう！' : 'Bumpされたよ！',
            fullText
          )]
        });
        lastDisplayed = fullText;
      } catch (err) {
        console.error('⏱ メッセージ更新失敗:', err);
      }
    }

    if (generation !== countdownGeneration) return;
    countdownTimer = setTimeout(countdown, getNextDelay(secondsLeft));
    countdownTimer.unref?.();
  }

  countdown();
}

export async function handleNextBumpCommand(interaction, client) {
  try {
    const nextBumpData = readJsonFile(NEXT_BUMP_FILE);
    if (!nextBumpData.nextBumpTime) {
      await interaction.reply({
        content: '次のBump時間の情報が見つかりません。',
        ephemeral: true
      });
      return;
    }

    const nextBumpTime = new Date(nextBumpData.nextBumpTime);
    const now = new Date();

    if (nextBumpTime <= now) {
      await interaction.reply({
        content: 'Bumpできます！`/bump`コマンドを使用してください。',
        ephemeral: true
      });
      return;
    }

    const diffMs = nextBumpTime - now;
    const diffSeconds = Math.floor(diffMs / 1000);
    const hours = Math.floor(diffSeconds / 3600);
    const minutes = Math.floor((diffSeconds % 3600) / 60);
    const seconds = diffSeconds % 60;

    const timeLeft = [];
    if (hours > 0) timeLeft.push(`${hours}時間`);
    if (minutes > 0) timeLeft.push(`${minutes}分`);
    if (seconds > 0) timeLeft.push(`${seconds}秒`);
    const timeLeftStr = timeLeft.join('');

    const jstDate = new Date(nextBumpTime.toLocaleString('en-US', { timeZone: 'Asia/Tokyo' }));
    const bumpHour = jstDate.getHours();
    const bumpDay = jstDate.getDay();
    const isHolidayMode = bumpDay === 0 || bumpDay === 6 || await isHoliday(jstDate);
    const timeKey = getTimeSlotKey(bumpHour);
    const targetId = (isHolidayMode ? THREAD_MAP.holiday : THREAD_MAP.weekday)[timeKey];

    const embedMessage = createEmbed(
      '次のBump時間',
      `${nextBumpTime.toLocaleString('ja-JP', { timeZone: 'Asia/Tokyo' })} にBump可能です。\nあと ${timeLeftStr} 待ってください。\n[ここ](https://discord.com/channels/${process.env.BUMP_SURVEIL_GUILD}/${targetId})でお知らせします。`
    );

    // 投稿先をprocess.env.BUMP_SURVEIL_GUILDのメインチャンネルに変更
    const guild = await client.guilds.fetch(process.env.BUMP_SURVEIL_GUILD);
    const mainChannel = await guild.channels.fetch(process.env.MAIN_BUMP_CHANNEL_ID);
    if (mainChannel) {
      await mainChannel.send({ embeds: [embedMessage] });
    } else {
      console.error('❗ メインチャンネルが見つかりません。');
    }

    await interaction.reply({
      content: '次のBump時間をメインチャンネルに投稿しました。',
      ephemeral: true
    });
  } catch (error) {
    await interaction.reply({
      embeds: [createErrorEmbed(error, '/nextbump コマンド実行時のエラー')],
      ephemeral: true
    });
  }
}

// 同じ次回時刻への通知が並行して走らないようにするガード
let notifyingBumpTime = null;

// Function to handle the reminder notification based on nextBumpTime.
// 通知済み（notified）の状態や、より新しいBumpに置き換わった
// 状態では何もしない。再起動やタイマーの二重起動で @here や
// チャンネル名変更が繰り返されないための要。
export async function sendNextBumpNotification(client, bumpTime, channel, guildId, { isHolidayImpl = isHoliday } = {}) {
  const bumpTimeIso = bumpTime.toISOString();
  const state = readJsonFile(NEXT_BUMP_FILE);
  if (state.nextBumpTime && state.nextBumpTime !== bumpTimeIso) {
    console.log(`🟢 Bump状態が更新済みのため旧通知を送りません（旧 ${bumpTimeIso} / 現在 ${state.nextBumpTime}）`);
    return false;
  }
  if (state.notified) {
    console.log(`🟢 Bump通知は送信済みのため再送しません（${bumpTimeIso}）`);
    return false;
  }
  if (notifyingBumpTime === bumpTimeIso) {
    console.log(`🟢 Bump通知は送信中のため重ねて送りません（${bumpTimeIso}）`);
    return false;
  }
  notifyingBumpTime = bumpTimeIso;

  try {
    const jstDate = new Date(bumpTime.toLocaleString('en-US', { timeZone: 'Asia/Tokyo' }));
    const bumpHour = jstDate.getHours();
    const bumpDay = jstDate.getDay();
    const isHolidayMode = bumpDay === 0 || bumpDay === 6 || await isHolidayImpl(jstDate);
    const timeKey = getTimeSlotKey(bumpHour);
    const targetId = (isHolidayMode ? THREAD_MAP.holiday : THREAD_MAP.weekday)[timeKey];

    if (!targetId) {
      console.error(`❗ Bump通知先スレッドが未設定です（${isHolidayMode ? 'holiday' : 'weekday'} ${timeKey}時台）。通知済みにはしません。`);
      return false;
    }

    const targetChannel = await client.channels.fetch(targetId);
    await targetChannel.send({
      content: '@here',
      embeds: [createEmbed('Bumpできます！', '`/bump` でサーバーの掲載順を上にできます。')]
    });

    // 通知済みフラグを更新（他の状態フィールドは保持する）。
    // TTS通知より先に保存し、途中で再起動しても再通知しない。
    const nextBumpData = readJsonFile(NEXT_BUMP_FILE);
    if (nextBumpData.nextBumpTime === bumpTimeIso) {
      nextBumpData.notified = true;
      writeJsonFile(NEXT_BUMP_FILE, nextBumpData);
    }

    await notifyTtsBump({ message: 'Bumpできます！', guildId });

    // メインチャンネル（または渡されたチャンネル）名を変更し案内を目立たせる。
    // 通知が実際に送れたときだけ行う。
    try {
      await safeSetChannelName(channel, client, '🕹｜「/bump」をお願いします！');
    } catch (err) {
      console.error('名前変更処理でエラーが発生しました:', err);
    }
    return true;
  } catch (err) {
    console.error('❗ Bumpリマインダー送信失敗（スレッド送信時）:', err);
    return false;
  } finally {
    if (notifyingBumpTime === bumpTimeIso) notifyingBumpTime = null;
  }
}
