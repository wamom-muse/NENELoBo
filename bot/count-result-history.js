/**
 * リザルトチャンネルの過去投稿を遡って、件数だけを調査するスクリプト。
 *
 * 教師データ拡充（過去のリザルト画像の大量取得）を検討するための
 * 事前調査用。画像のダウンロードはせず、メッセージのメタデータ
 * （投稿日時・Botかどうか・添付画像の数とサイズ）だけを集計する。
 * 投稿者名やメッセージ本文は出力しない。
 *
 * 使い方（bot コンテナ内。DISCORD_TOKEN と OCR_ALWAYS_CHANNEL_ID を
 * .env から読む）:
 *   node count-result-history.js [--channel <id>] [--since YYYY-MM-DD|all]
 *                                [--until YYYY-MM-DD] [--max-messages N]
 *                                [--delay-ms N] [--json]
 *
 * 既定では OCR_ALWAYS_CHANNEL_ID の先頭チャンネルを、3年前まで遡る。
 * 履歴の取得には Bot に「チャンネルを見る」「メッセージ履歴を読む」
 * 権限が必要。
 */
import { pathToFileURL } from 'node:url';

const DISCORD_EPOCH_MS = 1420070400000n;
const IMAGE_EXTENSIONS = new Set(['png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp']);

/** タイムスタンプ（ms）から、その時刻付近の Discord snowflake を作る。 */
export function snowflakeFromTimestamp(ms) {
  return ((BigInt(Math.trunc(ms)) - DISCORD_EPOCH_MS) << 22n).toString();
}

/** JST での年月キー（YYYY-MM）。 */
export function monthKeyJst(timestampMs) {
  const d = new Date(timestampMs + 9 * 60 * 60 * 1000);
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, '0');
  return `${y}-${m}`;
}

export function isImageAttachment(attachment) {
  if (!attachment) return false;
  if (typeof attachment.contentType === 'string'
      && attachment.contentType.startsWith('image/')) {
    return true;
  }
  const name = typeof attachment.name === 'string' ? attachment.name : '';
  const ext = name.split('.').pop()?.toLowerCase();
  return IMAGE_EXTENSIONS.has(ext);
}

export function aspectBucket(width, height) {
  if (!width || !height) return 'unknown';
  const ratio = width / height;
  if (ratio >= 1.7) return 'wide'; // 16:9 前後（横画面スクショ）
  if (ratio >= 1.3) return 'landscape';
  if (ratio >= 0.9) return 'square';
  return 'portrait';
}

function emptyBucket() {
  return {
    messages: 0,
    humanMessages: 0,
    botMessages: 0,
    messagesWithImages: 0,
    humanMessagesWithImages: 0,
    imageAttachments: 0,
    humanImageAttachments: 0,
    totalBytes: 0,
    humanTotalBytes: 0,
  };
}

export function createStats() {
  return {
    totals: emptyBucket(),
    byMonth: new Map(),
    contentTypes: new Map(),
    aspectBuckets: { wide: 0, landscape: 0, square: 0, portrait: 0, unknown: 0 },
    humanAspectBuckets: { wide: 0, landscape: 0, square: 0, portrait: 0, unknown: 0 },
    authors: new Set(),
    humanAuthors: new Set(),
    oldestTimestamp: null,
    newestTimestamp: null,
  };
}

/**
 * 正規化済みレコード1件を集計へ加える。
 * record: { timestamp, authorId, authorBot, attachments: [{contentType, name, size, width, height}] }
 */
export function addRecord(stats, record) {
  const month = monthKeyJst(record.timestamp);
  if (!stats.byMonth.has(month)) stats.byMonth.set(month, emptyBucket());
  const buckets = [stats.totals, stats.byMonth.get(month)];
  const images = (record.attachments ?? []).filter(isImageAttachment);

  for (const bucket of buckets) {
    bucket.messages += 1;
    if (record.authorBot) bucket.botMessages += 1;
    else bucket.humanMessages += 1;
    if (images.length > 0) {
      bucket.messagesWithImages += 1;
      if (!record.authorBot) bucket.humanMessagesWithImages += 1;
    }
    bucket.imageAttachments += images.length;
    if (!record.authorBot) bucket.humanImageAttachments += images.length;
    for (const image of images) {
      const size = typeof image.size === 'number' ? image.size : 0;
      bucket.totalBytes += size;
      if (!record.authorBot) bucket.humanTotalBytes += size;
    }
  }

  for (const image of images) {
    const type = image.contentType ?? '(unknown)';
    stats.contentTypes.set(type, (stats.contentTypes.get(type) ?? 0) + 1);
    const aspect = aspectBucket(image.width, image.height);
    stats.aspectBuckets[aspect] += 1;
    if (!record.authorBot) stats.humanAspectBuckets[aspect] += 1;
  }

  if (record.authorId) {
    stats.authors.add(record.authorId);
    if (!record.authorBot) stats.humanAuthors.add(record.authorId);
  }
  if (stats.oldestTimestamp === null || record.timestamp < stats.oldestTimestamp) {
    stats.oldestTimestamp = record.timestamp;
  }
  if (stats.newestTimestamp === null || record.timestamp > stats.newestTimestamp) {
    stats.newestTimestamp = record.timestamp;
  }
  return stats;
}

/** discord.js の Message を集計用レコードへ正規化する。 */
export function normalizeMessage(message) {
  const attachments = message.attachments
    ? [...message.attachments.values()]
    : [];
  return {
    id: message.id,
    timestamp: message.createdTimestamp,
    authorId: message.author?.id ?? null,
    authorBot: Boolean(message.author?.bot),
    attachments: attachments.map((a) => ({
      id: a.id ?? null,
      url: a.url ?? null,
      contentType: a.contentType ?? null,
      name: a.name ?? null,
      size: a.size ?? 0,
      width: a.width ?? null,
      height: a.height ?? null,
    })),
  };
}

export function finalizeStats(stats, meta = {}) {
  const byMonth = [...stats.byMonth.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([month, bucket]) => ({ month, ...bucket }));
  const contentTypes = [...stats.contentTypes.entries()]
    .sort(([, a], [, b]) => b - a)
    .map(([contentType, count]) => ({ contentType, count }));
  const humanImages = stats.totals.humanImageAttachments;
  return {
    ...meta,
    totals: {
      ...stats.totals,
      uniqueAuthors: stats.authors.size,
      uniqueHumanAuthors: stats.humanAuthors.size,
    },
    byMonth,
    contentTypes,
    aspectBuckets: stats.aspectBuckets,
    humanAspectBuckets: stats.humanAspectBuckets,
    oldestTimestamp: stats.oldestTimestamp,
    newestTimestamp: stats.newestTimestamp,
    estimates: {
      // 人間の投稿した画像だけを対象にした概算。
      downloadGiB: stats.totals.humanTotalBytes / (1024 ** 3),
      // 1枚7〜10秒・同時実行2での OCR 所要時間（時間）。
      ocrHoursLow: (humanImages * 7) / 2 / 3600,
      ocrHoursHigh: (humanImages * 10) / 2 / 3600,
    },
  };
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * 履歴を遡って集計する。
 * fetchPage(beforeId) は新しい順の正規化済みレコード配列を返すこと。
 * sinceMs より古いレコードに当たったら、その手前で止める。
 */
export async function surveyHistory(fetchPage, options = {}) {
  const {
    sinceMs = null,
    untilMs = null,
    maxMessages = Infinity,
    delayMs = 200,
    onProgress = null,
    onRecord = null,
    sleepFn = sleep,
  } = options;
  const stats = createStats();
  let before = untilMs === null ? undefined : snowflakeFromTimestamp(untilMs + 1);
  let scanned = 0;
  let pages = 0;
  let reachedSince = false;

  try {
    while (scanned < maxMessages) {
      const page = await fetchPage(before);
      pages += 1;
      if (!page || page.length === 0) break;
      for (const record of page) {
        if (sinceMs !== null && record.timestamp < sinceMs) {
          reachedSince = true;
          break;
        }
        if (untilMs !== null && record.timestamp > untilMs) continue;
        addRecord(stats, record);
        if (onRecord) onRecord(record);
        scanned += 1;
        if (scanned >= maxMessages) break;
      }
      const oldest = page[page.length - 1];
      before = oldest.id;
      if (onProgress) {
        onProgress({ scanned, pages, oldestTimestamp: oldest.timestamp });
      }
      if (reachedSince || page.length < 100) break;
      if (delayMs > 0) await sleepFn(delayMs);
    }
  } catch (error) {
    error.partialStats = stats;
    error.scanned = scanned;
    throw error;
  }
  return { stats, scanned, pages, reachedSince };
}

export function parseArgs(argv, now = Date.now()) {
  const args = {
    channel: null,
    sinceMs: now - 3 * 365.25 * 24 * 60 * 60 * 1000,
    untilMs: null,
    maxMessages: Infinity,
    delayMs: 200,
    json: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const next = () => {
      i += 1;
      if (i >= argv.length) throw new Error(`${arg} の値がありません`);
      return argv[i];
    };
    if (arg === '--channel') args.channel = next();
    else if (arg === '--since') {
      const value = next();
      args.sinceMs = value === 'all' ? null : parseDateJst(value, '--since');
    } else if (arg === '--until') {
      // その日の終わり（JST）まで含める
      args.untilMs = parseDateJst(next(), '--until') + 24 * 60 * 60 * 1000 - 1;
    } else if (arg === '--max-messages') {
      args.maxMessages = parsePositiveInt(next(), '--max-messages');
    } else if (arg === '--delay-ms') {
      args.delayMs = parsePositiveInt(next(), '--delay-ms', { allowZero: true });
    } else if (arg === '--json') args.json = true;
    else throw new Error(`不明な引数です: ${arg}`);
  }
  return args;
}

export function parseDateJst(value, flag) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) throw new Error(`${flag} は YYYY-MM-DD 形式で指定してください: ${value}`);
  const [, y, m, d] = match;
  return Date.UTC(Number(y), Number(m) - 1, Number(d)) - 9 * 60 * 60 * 1000;
}

function parsePositiveInt(value, flag, { allowZero = false } = {}) {
  const n = Number(value);
  if (!Number.isInteger(n) || n < (allowZero ? 0 : 1)) {
    throw new Error(`${flag} は${allowZero ? '0以上' : '正'}の整数で指定してください: ${value}`);
  }
  return n;
}

function formatGiB(bytes) {
  return `${(bytes / (1024 ** 3)).toFixed(2)} GiB`;
}

function formatDateJst(timestampMs) {
  if (timestampMs === null || timestampMs === undefined) return '-';
  const d = new Date(timestampMs + 9 * 60 * 60 * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
}

export function formatReport(report) {
  const t = report.totals;
  const lines = [];
  lines.push('== リザルトチャンネル履歴 件数調査 ==');
  if (report.channelName) lines.push(`チャンネル: ${report.channelName} (${report.channelId})`);
  lines.push(`期間: ${formatDateJst(report.oldestTimestamp)} 〜 ${formatDateJst(report.newestTimestamp)}（JST、実際に遡れた範囲）`);
  lines.push(`メッセージ総数: ${t.messages}（人間 ${t.humanMessages} / Bot ${t.botMessages}、投稿者 ${t.uniqueHumanAuthors} 人）`);
  lines.push(`画像付きメッセージ: ${t.messagesWithImages}（人間 ${t.humanMessagesWithImages}）`);
  lines.push(`画像添付: ${t.imageAttachments} 枚（人間 ${t.humanImageAttachments} 枚、${formatGiB(t.humanTotalBytes)}）`);
  lines.push(`概算: ダウンロード ${report.estimates.downloadGiB.toFixed(2)} GiB / OCR ${report.estimates.ocrHoursLow.toFixed(1)}〜${report.estimates.ocrHoursHigh.toFixed(1)} 時間（1枚7〜10秒・同時2、人間の画像のみ）`);
  const aspect = report.humanAspectBuckets;
  lines.push(`アスペクト比（人間の画像）: 横長16:9級 ${aspect.wide} / 横長 ${aspect.landscape} / 正方形級 ${aspect.square} / 縦長 ${aspect.portrait} / 不明 ${aspect.unknown}`);
  if (report.contentTypes.length > 0) {
    lines.push(`形式: ${report.contentTypes.map((c) => `${c.contentType} ${c.count}`).join(' / ')}`);
  }
  lines.push('');
  lines.push('月別（JST）: メッセージ / 人間の画像付き / 人間の画像枚数 / 容量');
  for (const row of report.byMonth) {
    lines.push(`  ${row.month}: ${row.messages} / ${row.humanMessagesWithImages} / ${row.humanImageAttachments} / ${formatGiB(row.humanTotalBytes)}`);
  }
  return lines.join('\n');
}

const USAGE = `使い方: node count-result-history.js [--channel <id>] [--since YYYY-MM-DD|all]
                                     [--until YYYY-MM-DD] [--max-messages N]
                                     [--delay-ms N] [--json]
既定では OCR_ALWAYS_CHANNEL_ID の先頭チャンネルを3年前まで遡り、
画像はダウンロードせず件数・容量・月別内訳だけを集計する。`;

async function main() {
  if (process.argv.includes('--help') || process.argv.includes('-h')) {
    console.log(USAGE);
    return;
  }
  const args = parseArgs(process.argv.slice(2));
  const { Client, GatewayIntentBits } = await import('discord.js');
  const { token, ocrAlwaysChannelIds } = await import('./config.js');
  const channelId = args.channel ?? ocrAlwaysChannelIds[0];
  if (!token) throw new Error('DISCORD_TOKEN が設定されていません');
  if (!channelId) {
    throw new Error('チャンネルが指定されていません（--channel か OCR_ALWAYS_CHANNEL_ID が必要です）');
  }

  const client = new Client({
    intents: [
      GatewayIntentBits.Guilds,
      GatewayIntentBits.GuildMessages,
      GatewayIntentBits.MessageContent,
    ],
  });
  try {
    await client.login(token);
    const channel = await client.channels.fetch(channelId);
    if (!channel?.isTextBased?.() || !channel.messages) {
      throw new Error(`テキストチャンネルではありません: ${channelId}`);
    }
    const fetchPage = async (before) => {
      const messages = await channel.messages.fetch({ limit: 100, before });
      return [...messages.values()]
        .sort((a, b) => b.createdTimestamp - a.createdTimestamp)
        .map(normalizeMessage);
    };
    let lastProgressAt = 0;
    const { stats, scanned, reachedSince } = await surveyHistory(fetchPage, {
      ...args,
      onProgress: ({ scanned: n, oldestTimestamp }) => {
        if (n - lastProgressAt >= 1000) {
          lastProgressAt = n;
          console.error(`... ${n} 件調査済み（${formatDateJst(oldestTimestamp)} まで到達）`);
        }
      },
    });
    const report = finalizeStats(stats, {
      channelId,
      channelName: channel.name ?? null,
      scannedMessages: scanned,
      reachedSince,
    });
    console.log(args.json ? JSON.stringify(report, null, 2) : formatReport(report));
  } finally {
    client.destroy();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((error) => {
    console.error(`エラー: ${error.message}`);
    if (error.partialStats) {
      console.error(`（途中までの集計: ${error.scanned} 件）`);
      console.log(formatReport(finalizeStats(error.partialStats)));
    }
    process.exitCode = 1;
  });
}
