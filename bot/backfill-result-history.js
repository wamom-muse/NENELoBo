/**
 * リザルトチャンネルの過去投稿から画像を取得し、OCR を回すバッチ。
 *
 * 教師データ拡充の事前調査用。count-result-history.js の件数調査で
 * 規模を確認したうえで使う想定（2026-12-22 調査: 人間の画像
 * 2748枚・3.30GiB・OCR概算2.7〜3.8時間）。
 *
 * 流れ:
 *   1. 履歴を遡り、人間の画像添付の一覧（manifest.json）を作る
 *   2. 画像をダウンロードする（署名付きURLは保存せず、再開時は
 *      メッセージを取り直して新しいURLを得る）
 *   3. result-calc へ低優先度（X-Nenelobo-Source: labeling-app）で
 *      OCR を投げ、予測を画像ごとに保存する
 *   4. 曲名null・難易度null・整合性NGの割合を月別・アスペクト比別・
 *      形式別に集計して表示する
 *
 * 保存形式は labeling-app の教師データと揃える。ファイル名は
 * 投稿日時（UTC）＋メッセージID＋添付IDで、PNG はロスレスWebPに
 * 変換して小さい場合のみWebPで保存する（JPEG/WebPはそのまま。
 * bot 本体の教師データ保存と同じ方式）。予測は画像の隣に
 * <画像名>.ocr.json として置くので、選んだ分をそのまま
 * labeling/images へ移せば教師データとしてラベリングできる。
 * 予測サイドカーの有無がチェックポイントになるので、途中で
 * 止めても同じコマンドの再実行で続きから処理できる。保存先は
 * 既定で /app/data/backfill（labeling-app の教師データとは分ける）。
 *
 * 使い方（bot コンテナ内）:
 *   node backfill-result-history.js [--channel <id>] [--since YYYY-MM-DD|all]
 *     [--until YYYY-MM-DD] [--out-dir DIR] [--limit N] [--concurrency N]
 *     [--collect-only|--download-only|--ocr-only|--report-only]
 *     [--order newest|oldest] [--refresh-manifest] [--delay-ms N] [--json]
 */
import { createHash } from 'node:crypto';
import { promises as fs } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import {
  aspectBucket,
  isImageAttachment,
  monthKeyJst,
  normalizeMessage,
  parseDateJst,
  surveyHistory,
} from './count-result-history.js';

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function entryKey(entry) {
  return `${entry.messageId}-${entry.attachmentId}`;
}

/**
 * 保存ファイル名の基底部分。投稿日時（UTC、bot 本体の命名と同じ
 * ISO 形式）＋メッセージID＋添付IDで、時系列に並び一意になる。
 */
export function imageBaseName(entry) {
  const ts = new Date(entry.timestamp).toISOString().replace(/[:.]/g, '-');
  return `${ts}-${entry.messageId}-${entry.attachmentId}`;
}

export function mimeForExtension(ext) {
  return {
    png: 'image/png',
    jpg: 'image/jpeg',
    webp: 'image/webp',
    gif: 'image/gif',
    bmp: 'image/bmp',
  }[ext] ?? 'image/png';
}

/**
 * 保存用に変換する。bot 本体の教師データ保存と同じ方式で、PNG は
 * ロスレスWebPに変換して小さい場合のみWebPにし、JPEG/WebP等は
 * そのまま返す（ピクセルは変えないのでリプレイ計測の忠実度は
 * 落ちない）。sharp は注入可能（テスト用）。
 */
export async function convertForSave(buffer, entry, sharpFn) {
  const originalExt = extensionFor(entry);
  if (originalExt !== 'png' || !sharpFn) {
    return { data: buffer, ext: originalExt, converted: false };
  }
  try {
    const meta = await sharpFn(buffer).metadata();
    if (meta.format !== 'png' || meta.pages > 1) {
      return { data: buffer, ext: originalExt, converted: false };
    }
    const webp = await sharpFn(buffer)
      .webp({ lossless: true, effort: 6 })
      .toBuffer();
    if (webp.length < buffer.length) {
      return { data: webp, ext: 'webp', converted: true };
    }
  } catch {
    // 変換に失敗したら元画像のまま保存する
  }
  return { data: buffer, ext: originalExt, converted: false };
}

export function extensionFor(entry) {
  const byType = {
    'image/png': 'png',
    'image/jpeg': 'jpg',
    'image/webp': 'webp',
    'image/gif': 'gif',
    'image/bmp': 'bmp',
  };
  if (byType[entry.contentType]) return byType[entry.contentType];
  const ext = (entry.name ?? '').split('.').pop()?.toLowerCase();
  return ['png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp'].includes(ext)
    ? ext.replace('jpeg', 'jpg')
    : 'png';
}

/**
 * 正規化済みレコード群から、人間の画像添付だけを manifest エントリ化する。
 * 添付URL（署名付き・期限あり）は manifest には含めない。
 */
export function entriesFromRecords(records) {
  const entries = [];
  for (const record of records) {
    if (record.authorBot) continue;
    for (const attachment of record.attachments ?? []) {
      if (!isImageAttachment(attachment)) continue;
      entries.push({
        messageId: record.id,
        attachmentId: attachment.id,
        timestamp: record.timestamp,
        authorId: record.authorId,
        name: attachment.name ?? null,
        contentType: attachment.contentType ?? null,
        size: attachment.size ?? 0,
        width: attachment.width ?? null,
        height: attachment.height ?? null,
      });
    }
  }
  // 古い順に処理する（途中停止しても期間の偏りが分かるように）
  entries.sort((a, b) => a.timestamp - b.timestamp);
  return entries;
}

export function classifyPrediction(prediction) {
  const results = prediction?.results;
  if (!Array.isArray(results) || results.length === 0) {
    return {
      noResult: true, titleNull: false, difficultyNull: false,
      errorRow: false, corrected: false, disconnected: false, ok: false,
    };
  }
  const titleNull = results.some((r) => !r.song_title);
  const difficultyNull = results.some((r) => !r.song_difficulty);
  const errorRow = results.some((r) => r.error);
  return {
    noResult: false,
    titleNull,
    difficultyNull,
    errorRow,
    corrected: results.some((r) => r.counts_corrected),
    disconnected: results.some((r) => r.disconnected),
    // 補正が走ったものは整合性は取れているので ok に含め、別途数える
    ok: !titleNull && !difficultyNull && !errorRow,
  };
}

function emptySummaryBucket() {
  return {
    total: 0, ok: 0, noResult: 0, titleNull: 0,
    difficultyNull: 0, errorRow: 0, corrected: 0,
  };
}

function addToSummary(bucket, flags) {
  bucket.total += 1;
  if (flags.ok) bucket.ok += 1;
  if (flags.noResult) bucket.noResult += 1;
  if (flags.titleNull) bucket.titleNull += 1;
  if (flags.difficultyNull) bucket.difficultyNull += 1;
  if (flags.errorRow) bucket.errorRow += 1;
  if (flags.corrected) bucket.corrected += 1;
}

/**
 * manifest エントリと予測（key -> prediction）の対応から集計する。
 * 予測が無いエントリは pending として数え、割合の分母に入れない。
 */
export function summarizePredictions(entries, predictionsByKey) {
  const totals = emptySummaryBucket();
  const byMonth = new Map();
  const byAspect = new Map();
  const byFormat = new Map();
  let pending = 0;
  const bucketFor = (map, key) => {
    if (!map.has(key)) map.set(key, emptySummaryBucket());
    return map.get(key);
  };
  for (const entry of entries) {
    const prediction = predictionsByKey.get(entryKey(entry));
    if (!prediction) {
      pending += 1;
      continue;
    }
    const flags = classifyPrediction(prediction);
    addToSummary(totals, flags);
    addToSummary(bucketFor(byMonth, monthKeyJst(entry.timestamp)), flags);
    addToSummary(bucketFor(byAspect, aspectBucket(entry.width, entry.height)), flags);
    addToSummary(bucketFor(byFormat, entry.contentType ?? '(unknown)'), flags);
  }
  const toRows = (map, keyName) => [...map.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, bucket]) => ({ [keyName]: key, ...bucket }));
  return {
    totals,
    pending,
    byMonth: toRows(byMonth, 'month'),
    byAspect: toRows(byAspect, 'aspect'),
    byFormat: toRows(byFormat, 'contentType'),
  };
}

function pct(part, total) {
  return total === 0 ? '  n/a' : `${((part / total) * 100).toFixed(1)}%`;
}

export function formatSummaryReport(summary, meta = {}) {
  const t = summary.totals;
  const lines = [];
  lines.push('== 過去リザルト OCR 集計 ==');
  if (meta.channelName) lines.push(`チャンネル: ${meta.channelName} (${meta.channelId})`);
  lines.push(`対象 ${t.total + summary.pending} 枚 / OCR済み ${t.total} 枚 / 未処理 ${summary.pending} 枚`);
  lines.push(`整合性OK（曲名・難易度あり）: ${t.ok} (${pct(t.ok, t.total)})`);
  lines.push(`曲名null: ${t.titleNull} (${pct(t.titleNull, t.total)}) / 難易度null: ${t.difficultyNull} (${pct(t.difficultyNull, t.total)})`);
  lines.push(`結果なし: ${t.noResult} (${pct(t.noResult, t.total)}) / エラー行: ${t.errorRow} / 判定数補正あり: ${t.corrected}`);
  const section = (title, rows, keyName) => {
    if (rows.length === 0) return;
    lines.push('');
    lines.push(`${title}: 枚数 / OK率 / 曲名null率 / 難易度null率`);
    for (const row of rows) {
      lines.push(`  ${row[keyName]}: ${row.total} / ${pct(row.ok, row.total)} / ${pct(row.titleNull, row.total)} / ${pct(row.difficultyNull, row.total)}`);
    }
  };
  section('月別（JST）', summary.byMonth, 'month');
  section('アスペクト比別', summary.byAspect, 'aspect');
  section('形式別', summary.byFormat, 'contentType');
  return lines.join('\n');
}

/**
 * result-calc へ画像を投げて予測を得る。
 * 429/503（キュー溢れ・待ち時間超過）は retry_after を尊重して再試行する。
 */
export async function ocrImage(buffer, entry, options = {}) {
  const {
    url,
    apiKey = null,
    fetchFn = fetch,
    sleepFn = sleep,
    retries = 5,
    timeoutMs = 180_000,
  } = options;
  let lastError = null;
  for (let attempt = 0; attempt <= retries; attempt += 1) {
    const form = new FormData();
    form.append(
      'image',
      new Blob([buffer], { type: entry.contentType ?? 'image/png' }),
      `image.${extensionFor(entry)}`,
    );
    form.append('debug', '0');
    let response;
    try {
      response = await fetchFn(url, {
        method: 'POST',
        body: form,
        headers: {
          // bot 本体より後回しの低優先度で回す
          'X-Nenelobo-Source': 'labeling-app',
          ...(apiKey ? { 'X-API-Key': apiKey } : {}),
        },
        signal: AbortSignal.timeout(timeoutMs),
      });
    } catch (error) {
      lastError = error;
      if (attempt < retries) await sleepFn(5_000 * (attempt + 1));
      continue;
    }
    if (response.status === 429 || response.status === 503) {
      const body = await response.json().catch(() => ({}));
      const retryAfterSec = Number(body.retry_after)
        || Number(response.headers?.get?.('retry-after'))
        || 30;
      lastError = new Error(`OCR busy (HTTP ${response.status})`);
      if (attempt < retries) {
        await sleepFn(Math.min(retryAfterSec, 120) * 1000 + 1000);
      }
      continue;
    }
    if (!response.ok) {
      const text = await response.text().catch(() => '');
      throw new Error(`OCR HTTP ${response.status}: ${text.slice(0, 200)}`);
    }
    return response.json();
  }
  throw lastError ?? new Error('OCR failed');
}

export async function downloadImage(url, options = {}) {
  const { fetchFn = fetch, timeoutMs = 60_000 } = options;
  const response = await fetchFn(url, { signal: AbortSignal.timeout(timeoutMs) });
  if (!response.ok) throw new Error(`download HTTP ${response.status}`);
  return Buffer.from(await response.arrayBuffer());
}

export function sortEntries(entries, order = 'newest') {
  const sorted = [...entries];
  sorted.sort((a, b) => (order === 'oldest'
    ? a.timestamp - b.timestamp
    : b.timestamp - a.timestamp));
  return sorted;
}

/**
 * entries を worker で並行処理する。worker の失敗は集めて続行する。
 * limit は「この実行で処理する件数」の上限（試し実行用）。
 */
export async function processEntries(entries, worker, options = {}) {
  const { concurrency = 2, limit = Infinity, onProgress = null } = options;
  const queue = entries.slice(0, limit);
  const errors = [];
  let done = 0;
  let index = 0;
  async function runWorker() {
    while (index < queue.length) {
      const entry = queue[index];
      index += 1;
      try {
        await worker(entry);
      } catch (error) {
        errors.push({ key: entryKey(entry), message: error.message });
      }
      done += 1;
      if (onProgress) onProgress({ done, total: queue.length, errors: errors.length });
    }
  }
  const workers = Array.from(
    { length: Math.max(1, Math.min(concurrency, queue.length || 1)) },
    () => runWorker(),
  );
  await Promise.all(workers);
  return { processed: done, errors };
}

export function parseBackfillArgs(argv, now = Date.now()) {
  const args = {
    channel: null,
    sinceMs: now - 3 * 365.25 * 24 * 60 * 60 * 1000,
    untilMs: null,
    outDir: process.env.BACKFILL_DIR || '/app/data/backfill',
    limit: Infinity,
    concurrency: 2,
    delayMs: 200,
    mode: 'all',
    order: 'newest',
    refreshManifest: false,
    json: false,
  };
  const modes = {
    '--collect-only': 'collect',
    '--download-only': 'download',
    '--ocr-only': 'ocr',
    '--report-only': 'report',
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
      args.untilMs = parseDateJst(next(), '--until') + 24 * 60 * 60 * 1000 - 1;
    } else if (arg === '--out-dir') args.outDir = next();
    else if (arg === '--limit') args.limit = parsePositiveInt(next(), '--limit');
    else if (arg === '--concurrency') args.concurrency = parsePositiveInt(next(), '--concurrency');
    else if (arg === '--delay-ms') args.delayMs = parsePositiveInt(next(), '--delay-ms', { allowZero: true });
    else if (arg === '--order') {
      const value = next();
      if (value !== 'newest' && value !== 'oldest') {
        throw new Error(`--order は newest か oldest で指定してください: ${value}`);
      }
      args.order = value;
    }
    else if (arg === '--refresh-manifest') args.refreshManifest = true;
    else if (arg === '--json') args.json = true;
    else if (modes[arg]) args.mode = modes[arg];
    else throw new Error(`不明な引数です: ${arg}`);
  }
  return args;
}

function parsePositiveInt(value, flag, { allowZero = false } = {}) {
  const n = Number(value);
  if (!Number.isInteger(n) || n < (allowZero ? 0 : 1)) {
    throw new Error(`${flag} は${allowZero ? '0以上' : '正'}の整数で指定してください: ${value}`);
  }
  return n;
}

async function writeFileAtomic(filePath, data) {
  const tmp = `${filePath}.tmp-${process.pid}`;
  await fs.writeFile(tmp, data);
  await fs.rename(tmp, filePath);
}

async function exists(filePath) {
  try {
    const stat = await fs.stat(filePath);
    return stat.size > 0;
  } catch {
    return false;
  }
}

async function loadManifest(outDir) {
  try {
    const text = await fs.readFile(path.join(outDir, 'manifest.json'), 'utf8');
    return JSON.parse(text);
  } catch {
    return null;
  }
}

async function listSavedImages(imagesDir) {
  // 基底名 -> ファイル名。拡張子は変換結果で変わるため前方一致で引く
  const saved = new Map();
  try {
    for (const name of await fs.readdir(imagesDir)) {
      if (name.endsWith('.ocr.json') || name.endsWith('.json')) continue;
      const base = name.replace(/\.[^.]+$/, '');
      saved.set(base, name);
    }
  } catch {
    // ディレクトリが無い場合は空
  }
  return saved;
}

async function loadPredictions(imagesDir, entries) {
  const saved = await listSavedImages(imagesDir);
  const predictions = new Map();
  for (const entry of entries) {
    const imageName = saved.get(imageBaseName(entry));
    if (!imageName) continue;
    try {
      const record = JSON.parse(
        await fs.readFile(path.join(imagesDir, `${imageName}.ocr.json`), 'utf8'),
      );
      if (Array.isArray(record.results)) {
        predictions.set(entryKey(entry), record);
      }
    } catch {
      // 未処理
    }
  }
  return predictions;
}

const USAGE = `使い方: node backfill-result-history.js [--channel <id>] [--since YYYY-MM-DD|all]
  [--until YYYY-MM-DD] [--out-dir DIR] [--limit N] [--concurrency N]
  [--collect-only|--download-only|--ocr-only|--report-only]
  [--order newest|oldest] [--refresh-manifest] [--delay-ms N] [--json]
過去のリザルト画像を取得して低優先度OCRを回し、失敗割合を集計する。
予測サイドカーの有無がチェックポイントで、再実行で続きから処理できる。`;

async function main() {
  if (process.argv.includes('--help') || process.argv.includes('-h')) {
    console.log(USAGE);
    return;
  }
  const args = parseBackfillArgs(process.argv.slice(2));
  const imagesDir = path.join(args.outDir, 'images');
  await fs.mkdir(imagesDir, { recursive: true });

  const needsDiscord = args.mode === 'all' || args.mode === 'collect'
    || args.mode === 'download';
  let client = null;
  let channel = null;
  let config = null;
  const freshUrls = new Map();

  try {
    if (needsDiscord) {
      const { Client, GatewayIntentBits } = await import('discord.js');
      config = await import('./config.js');
      const channelId = args.channel ?? config.ocrAlwaysChannelIds[0];
      if (!config.token) throw new Error('DISCORD_TOKEN が設定されていません');
      if (!channelId) {
        throw new Error('チャンネルが指定されていません（--channel か OCR_ALWAYS_CHANNEL_ID が必要です）');
      }
      args.channel = channelId;
      client = new Client({
        intents: [
          GatewayIntentBits.Guilds,
          GatewayIntentBits.GuildMessages,
          GatewayIntentBits.MessageContent,
        ],
      });
      await client.login(config.token);
      channel = await client.channels.fetch(channelId);
      if (!channel?.isTextBased?.() || !channel.messages) {
        throw new Error(`テキストチャンネルではありません: ${channelId}`);
      }
    } else {
      config = await import('./config.js');
    }

    // 1. manifest の用意
    let manifest = args.refreshManifest ? null : await loadManifest(args.outDir);
    if (!manifest) {
      if (!needsDiscord) {
        throw new Error('manifest.json がありません。先に通常実行（取得）してください');
      }
      const records = [];
      const fetchPage = async (before) => {
        const messages = await channel.messages.fetch({ limit: 100, before });
        return [...messages.values()]
          .sort((a, b) => b.createdTimestamp - a.createdTimestamp)
          .map(normalizeMessage);
      };
      let lastProgressAt = 0;
      await surveyHistory(fetchPage, {
        sinceMs: args.sinceMs,
        untilMs: args.untilMs,
        delayMs: args.delayMs,
        onRecord: (record) => {
          records.push(record);
          for (const attachment of record.attachments ?? []) {
            if (attachment.id && attachment.url) {
              freshUrls.set(`${record.id}-${attachment.id}`, attachment.url);
            }
          }
        },
        onProgress: ({ scanned }) => {
          if (scanned - lastProgressAt >= 1000) {
            lastProgressAt = scanned;
            console.error(`... 履歴 ${scanned} 件調査済み`);
          }
        },
      });
      manifest = {
        createdAt: new Date().toISOString(),
        channelId: args.channel,
        channelName: channel.name ?? null,
        sinceMs: args.sinceMs,
        untilMs: args.untilMs,
        entries: entriesFromRecords(records),
      };
      await writeFileAtomic(
        path.join(args.outDir, 'manifest.json'),
        JSON.stringify(manifest, null, 2),
      );
      console.error(`manifest 作成: 人間の画像 ${manifest.entries.length} 枚`);
    } else {
      console.error(`既存 manifest を使用: 人間の画像 ${manifest.entries.length} 枚（${manifest.createdAt} 作成）`);
    }
    if (args.mode === 'collect') return;

    const entries = manifest.entries;
    const savedImages = await listSavedImages(imagesDir);
    const sidecarPathFor = (imageName) => path.join(imagesDir, `${imageName}.ocr.json`);

    // 2. ダウンロード＋OCR（未処理分だけ）
    if (args.mode !== 'report') {
      const sharpFn = args.mode === 'ocr'
        ? null
        : (await import('sharp')).default;
      const pending = [];
      for (const entry of entries) {
        const imageName = savedImages.get(imageBaseName(entry));
        if (args.mode === 'download') {
          if (!imageName) pending.push(entry);
        } else if (!imageName || !(await exists(sidecarPathFor(imageName)))) {
          pending.push(entry);
        }
      }
      const orderedPending = sortEntries(pending, args.order);
      console.error(`未処理 ${pending.length} 枚 / 全 ${entries.length} 枚（${args.order === 'newest' ? '新しい順' : '古い順'}）`);
      const startedAt = Date.now();
      let lastProgressAt = 0;
      const { processed, errors } = await processEntries(orderedPending, async (entry) => {
        let imageName = savedImages.get(imageBaseName(entry));
        let buffer = null;
        let originalSha256 = null;
        if (imageName) {
          buffer = await fs.readFile(path.join(imagesDir, imageName));
        } else {
          if (args.mode === 'ocr') {
            throw new Error('画像が未ダウンロードです（通常実行で取得してください）');
          }
          let url = freshUrls.get(entryKey(entry));
          if (!url) {
            const message = await channel.messages.fetch(entry.messageId);
            const attachment = message.attachments.get(entry.attachmentId);
            if (!attachment) throw new Error('添付が見つかりません（削除済み？）');
            url = attachment.url;
          }
          const original = await downloadImage(url);
          originalSha256 = createHash('sha256').update(original).digest('hex');
          const converted = await convertForSave(original, entry, sharpFn);
          imageName = `${imageBaseName(entry)}.${converted.ext}`;
          await writeFileAtomic(path.join(imagesDir, imageName), converted.data);
          savedImages.set(imageBaseName(entry), imageName);
          // OCR は元の画像に対して行う（bot 本体と同じ）
          buffer = original;
        }
        if (args.mode === 'download') return;
        const savedExt = imageName.split('.').pop();
        const prediction = await ocrImage(buffer, {
          ...entry,
          contentType: originalSha256
            ? entry.contentType
            : mimeForExtension(savedExt),
        }, {
          url: config.OCR_API_URL,
          apiKey: config.OCR_API_KEY,
        });
        // labeling-app の予測サイドカー形式（recognized_at + 予測本体）。
        // 由来情報は backfill フィールドに寄せ、選んだ分をそのまま
        // labeling/images へ移して教師データにできるようにする
        const record = {
          recognized_at: new Date().toISOString(),
          ...prediction,
          backfill: {
            channelId: manifest.channelId,
            messageId: entry.messageId,
            attachmentId: entry.attachmentId,
            authorId: entry.authorId,
            postedAt: new Date(entry.timestamp).toISOString(),
            originalContentType: entry.contentType,
            sha256Original: originalSha256,
            sha256Saved: createHash('sha256')
              .update(await fs.readFile(path.join(imagesDir, imageName)))
              .digest('hex'),
          },
        };
        await writeFileAtomic(
          sidecarPathFor(imageName), JSON.stringify(record, null, 2),
        );
      }, {
        concurrency: args.concurrency,
        limit: args.limit,
        onProgress: ({ done, total, errors: errorCount }) => {
          if (done - lastProgressAt >= 50 || done === total) {
            lastProgressAt = done;
            const elapsedSec = (Date.now() - startedAt) / 1000;
            const etaSec = done > 0 ? (elapsedSec / done) * (total - done) : 0;
            console.error(
              `... ${done}/${total} 件処理済み（失敗 ${errorCount}、残り約 ${Math.ceil(etaSec / 60)} 分）`,
            );
          }
        },
      });
      console.error(`この実行で ${processed} 件処理、失敗 ${errors.length} 件`);
      for (const error of errors.slice(0, 20)) {
        console.error(`  失敗 ${error.key}: ${error.message}`);
      }
      if (errors.length > 20) console.error(`  ...他 ${errors.length - 20} 件`);
    }

    // 3. 集計レポート
    const predictions = await loadPredictions(imagesDir, entries);
    const summary = summarizePredictions(entries, predictions);
    const meta = { channelId: manifest.channelId, channelName: manifest.channelName };
    console.log(args.json
      ? JSON.stringify({ ...meta, ...summary }, null, 2)
      : formatSummaryReport(summary, meta));
  } finally {
    if (client) client.destroy();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((error) => {
    console.error(`エラー: ${error.message}`);
    process.exitCode = 1;
  });
}
