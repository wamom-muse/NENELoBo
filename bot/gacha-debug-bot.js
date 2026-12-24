// ガチャ機能だけのデバッグ用Bot（docs/gacha-debug.md 参照）。
// 本番Botの他機能は読み込まず、BumpNotice.js の runLinkedBumpGacha を
// 日付ゲートなしで直接呼んで、実プロセカ連動ガチャをそのまま試す。
//
// 本番データを誤って触らないための安全装置として、
// GACHA_DEBUG=1 と BUMP_DATA_DIR の明示設定が無い場合は起動を拒否する。
// docker-compose.gacha-debug.yml 経由で起動するのが前提。

import fs from 'fs';
import path from 'path';
import { Client, Events, GatewayIntentBits } from 'discord.js';
import { runLinkedBumpGacha } from './BumpNotice.js';
import {
  normalizeCatalog,
  isCatalogFresh,
  rankActiveGachas,
  pickRotationEntry,
  normalizeSeasonState,
  formatTopRate,
} from './bump-gacha.js';

const MAX_RUNS = 30;
const DATA_DIR = process.env.BUMP_DATA_DIR;
const CATALOG_PATH = process.env.BUMP_GACHA_CATALOG_PATH || '/app/assets/gacha-catalog.json';
const DEBUG_CHANNEL_ID = process.env.GACHA_DEBUG_CHANNEL_ID || null;

function failStartup(reason) {
  console.error(`❌ ガチャデバッグBotを起動できません: ${reason}`);
  console.error('   docker-compose.gacha-debug.yml 経由で起動してください（docs/gacha-debug.md）。');
  process.exit(1);
}

if (process.env.GACHA_DEBUG !== '1') {
  failStartup('GACHA_DEBUG=1 が設定されていません（本番Botとの取り違え防止）');
}
if (!DATA_DIR) {
  failStartup('BUMP_DATA_DIR が設定されていません（本番の状態ファイルを触らないため明示必須）');
}
if (!process.env.DISCORD_TOKEN) {
  failStartup('DISCORD_TOKEN が設定されていません（.env.gacha-debug にデバッグ用Botのトークンを入れてください）');
}

// BumpNotice.js の bumpGachaCountFile() と同じ命名で状態ファイルを読む。
// （あちらは export していないため、命名規則だけここで合わせる）
function stateFilePath() {
  const jstNow = new Date(new Date().toLocaleString('en-US', { timeZone: 'Asia/Tokyo' }));
  return path.join(DATA_DIR, `bumpGachaCount${jstNow.getFullYear()}.json`);
}

function loadState() {
  try {
    const raw = JSON.parse(fs.readFileSync(stateFilePath(), 'utf-8'));
    return normalizeSeasonState(raw);
  } catch {
    return normalizeSeasonState(null);
  }
}

function loadCatalog() {
  try {
    const raw = JSON.parse(fs.readFileSync(CATALOG_PATH, 'utf-8'));
    return normalizeCatalog(raw);
  } catch {
    return null;
  }
}

const HELP_TEXT = [
  '🧪 ガチャデバッグBot コマンド',
  '`!gacha` … Bump1回分（10連）をシミュレーション',
  `\`!gacha <N>\` … N回連続（上限${MAX_RUNS}回。1回分は1投稿で、カードが1枚ずつ開示されるため約10秒かかる）`,
  '`!gacha list` … 開催中ガチャを優先順位順に表示',
  '`!gacha reset` … デバッグ用状態ファイル（所持・シール・累計）を初期化',
  '`!gacha help` … このヘルプ',
].join('\n');

async function handleList(channel) {
  const nowMs = Date.now();
  const catalog = loadCatalog();
  if (!catalog) {
    await channel.send(`⚠️ カタログが読めません（${CATALOG_PATH}）。assetdata-downloader の生成を待ってください。`);
    return;
  }
  if (!isCatalogFresh(catalog, nowMs)) {
    await channel.send('⚠️ カタログが古いため、本番では簡易抽選にフォールバックします。downloaderの更新を待ってください。');
    return;
  }
  const state = loadState();
  const ranked = rankActiveGachas(catalog, nowMs, state.ownedCardIds);
  const nextPick = pickRotationEntry(ranked, state.lastDrawnGachaKey);
  if (ranked.length === 0) {
    await channel.send('開催中の対象ガチャがありません（セレクト・有償確定・○回限定は対象外）。');
    return;
  }
  const fmtDate = (ms) => new Date(ms).toLocaleString('ja-JP', {
    timeZone: 'Asia/Tokyo', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
  const lines = ['🎰 開催中ガチャ（優先順位順、同レベルは順番に引く）'];
  ranked.forEach((r, i) => {
    const selected = r === nextPick ? ' ← 次に引く' : '';
    lines.push(
      `${i + 1}. [${r.categoryLabel}] ${r.gacha.name}`
      + `（未所持PU ${r.unownedPickupCount}/${r.pickupCount}・${formatTopRate(r.gacha)}・${fmtDate(r.gacha.endAt)}まで）${selected}`,
    );
  });
  await channel.send(lines.join('\n'));
}

async function handleReset(channel) {
  let removed = 0;
  try {
    for (const name of fs.readdirSync(DATA_DIR)) {
      if (/^bumpGachaCount\d{4}\.json$/.test(name)) {
        fs.unlinkSync(path.join(DATA_DIR, name));
        removed++;
      }
    }
  } catch (err) {
    if (err.code !== 'ENOENT') throw err;
  }
  await channel.send(`🧹 デバッグ用状態を初期化しました（${removed}ファイル削除）。次回から1回目として始まります。`);
}

async function handleRun(channel, count) {
  for (let i = 0; i < count; i++) {
    await runLinkedBumpGacha(channel);
  }
}

const client = new Client({
  intents: [
    GatewayIntentBits.Guilds,
    GatewayIntentBits.GuildMessages,
    GatewayIntentBits.MessageContent,
  ],
});

client.once(Events.ClientReady, (readyClient) => {
  console.log(`🟢 ガチャデバッグBot起動: ${readyClient.user.tag}`);
  console.log(`   状態ディレクトリ: ${DATA_DIR} / カタログ: ${CATALOG_PATH}`);
  if (DEBUG_CHANNEL_ID) console.log(`   反応するチャンネル: ${DEBUG_CHANNEL_ID} のみ`);
});

client.on(Events.MessageCreate, async (message) => {
  if (message.author.bot) return;
  if (DEBUG_CHANNEL_ID && message.channelId !== DEBUG_CHANNEL_ID) return;
  const parts = message.content.trim().split(/\s+/);
  if (parts[0] !== '!gacha') return;

  const arg = parts[1] ?? '';
  try {
    if (arg === '' ) {
      await handleRun(message.channel, 1);
    } else if (arg === 'list') {
      await handleList(message.channel);
    } else if (arg === 'reset') {
      await handleReset(message.channel);
    } else if (arg === 'help') {
      await message.channel.send(HELP_TEXT);
    } else if (/^\d+$/.test(arg)) {
      const count = Number(arg);
      if (count < 1 || count > MAX_RUNS) {
        await message.channel.send(`回数は1〜${MAX_RUNS}で指定してください。`);
        return;
      }
      await handleRun(message.channel, count);
    } else {
      await message.channel.send(HELP_TEXT);
    }
  } catch (err) {
    console.error('❌ ガチャデバッグコマンドでエラー:', err);
    await message.channel.send(`❌ エラーが発生しました: ${err.message}`).catch(() => {});
  }
});

client.login(process.env.DISCORD_TOKEN).catch((err) => {
  console.error('❌ Discordへのログインに失敗しました。トークンを確認してください:', err.message);
  process.exit(1);
});
