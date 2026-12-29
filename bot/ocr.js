import fetch from 'node-fetch';
import { promises as fs } from 'fs';
import FormData from 'form-data';
import sharp from 'sharp';
import { OCR_API_KEY, OCR_API_URL, OCR_CACHE_EPOCH, dashboardUrl, mentionDeveloper, ocrAlwaysChannelIds } from './config.js';
import {
  RESULT_FORMULA_CONTENT,
  buildSingleResultEmbed,
  buildTeamResultEmbed,
  buildMedleyResultEmbed,
} from './result-embed.js';
import {
  buildCardPayload,
  fetchResultCard,
  handleRateToggleInteraction,
  resultComponents,
  saveCardState,
  sekaiSendButtonRow,
} from './result-card.js';
import {
  fetchSekaiRegistered,
  handleSekaiSendInteraction,
} from './sekai-send.js';
import { classifyOCRResults, skippedImagesNote } from './result-classification.js';
import { WAIT_MESSAGE, inNightlyWindow, maybeShowNightlyWait } from './nightly-wait.js';
import { getEventDecorationProvider } from './announcement-ranking/event-hook.js';
import {
  createHashCache,
  labelToPrediction,
  predictionFromSidecar,
  sha256Hex,
  updateDiscordRecord,
} from './hash-cache.js';

/**
 * =============================================================
 * OCR処理の統合ロジック（最適化版）
 * =============================================================
 * 目的: メンション + 画像、ocrAlwaysChannel の2パターンを
 *      統一ロジックで処理し、DRY原則を実現
 * 
 * 処理フロー:
 *  1. 全画像をPromise.allで並列OCR処理
 *  2. 画像ごとの結果で表示形式を判定（result-classification.js）
 *     - 1人結果1枚: 画像カード（スコア・達成率）+ スコア絵文字リアクション
 *     - 1人結果2枚以上: メドレー画像カード（合計 + 曲別）
 *     - 複数人結果を含む: チーム画像カード（順位順。リアクション不要）
 *     リザルトでない画像が混ざっても有効分だけで判定する
 *     描画に失敗したときは従来の Embed 表示にフォールバックする
 * =============================================================
 */

/**
 * 単一の画像からOCR APIを呼び出す
 */
// 教師データ用に保存した画像名を、添付URLから引けるようにしておく
// （返信メッセージの情報を .ocr.json へ後から書き足すため）
const savedImageByUrl = new Map();

// 画像ハッシュキャッシュ（同一画像の再投稿で OCR と重複保存を省く）。
// 索引は教師データと同じディレクトリに永続化する（hash-cache.js）
const hashCaches = new Map();
function getHashCache(labelingDir) {
  if (!hashCaches.has(labelingDir)) {
    const cache = createHashCache({ dir: labelingDir, epoch: OCR_CACHE_EPOCH });
    cache.warmup();
    hashCaches.set(labelingDir, cache);
  }
  return hashCaches.get(labelingDir);
}

// 同一画像の同時投稿を1回の OCR に束ねる（元画像ハッシュ -> Promise）
const inFlightByHash = new Map();

async function readJsonFile(filePath) {
  try {
    return JSON.parse(await fs.readFile(filePath, 'utf8'));
  } catch {
    return null;
  }
}

export async function fetchOCRResult(attachmentUrl, options = {}) {
  const { isDebug = false } = options;
  const response = await fetch(attachmentUrl);
  const arrayBuffer = await response.arrayBuffer();
  const buffer = Buffer.from(arrayBuffer);
  const labelingDir = process.env.LABELING_DIR || '/app/data/labeling/images';

  // 保存用変換（PNG はロスレスWebPに変換して小さい場合のみWebP。
  // bot 本体の従来方式。ピクセルは変えないのでリプレイ計測の
  // 忠実度は落ちない）
  let ext = 'png';
  let imageFormat = 'png';
  let data = buffer;
  try {
    const meta = await sharp(buffer).metadata();
    if (meta.format === 'jpeg') {
      ext = 'jpg';
      imageFormat = 'jpeg';
    } else if (meta.format === 'webp') {
      ext = 'webp';
      imageFormat = 'webp';
    } else if (meta.format === 'png' && !(meta.pages > 1)) {
      const webp = await sharp(buffer)
        .webp({ lossless: true, effort: 6 })
        .toBuffer();
      if (webp.length < buffer.length) {
        data = webp;
        ext = 'webp';
      }
    }
  } catch (e) {
    console.error('WebP変換に失敗（元画像のまま保存）:', e);
  }

  const originalHash = sha256Hex(buffer);
  const savedHash = sha256Hex(data);
  const cache = getHashCache(labelingDir);
  let existingImageName = null;

  {
    const entry = await cache.lookup([originalHash, savedHash]);
    if (entry) {
      // 索引だけ残って画像が消えている場合はミスとして扱う
      const imageExists = await fs.access(`${labelingDir}/${entry.imageName}`)
        .then(() => true).catch(() => false);
      if (imageExists) {
        existingImageName = entry.imageName;
        savedImageByUrl.set(attachmentUrl, existingImageName);
        if (!isDebug) {
          // 人間ラベルがあれば世代によらずラベル値を返す
          const label = await readJsonFile(`${labelingDir}/${existingImageName}.json`);
          const labelPrediction = labelToPrediction(label);
          if (labelPrediction) return labelPrediction;
          // 同世代の予測キャッシュがあれば OCR を省く
          if (entry.epoch === OCR_CACHE_EPOCH) {
            const record = await readJsonFile(
              `${labelingDir}/${existingImageName}.ocr.json`,
            );
            const cached = predictionFromSidecar(record);
            if (cached) return cached;
          }
        }
        // 世代が古い・予測が無い・debug の場合は、保存済み画像に
        // 対して OCR だけやり直す（重複保存はしない）
      }
    }
  }
  if (!isDebug) {
    const inFlight = inFlightByHash.get(originalHash);
    if (inFlight) {
      const result = await inFlight;
      if (result.savedImageName) {
        savedImageByUrl.set(attachmentUrl, result.savedImageName);
      }
      return result.ocrJson;
    }
  }

  const leader = (async () => {
    // 教師データ用に投稿画像を保存する（labeling-app で正解ラベルを
    // 付けるため）。保存に失敗しても OCR 処理自体は継続する
    let savedImageName = existingImageName;
    if (!savedImageName) {
      try {
        await fs.mkdir(labelingDir, { recursive: true });
        const ts = new Date().toISOString().replace(/[:.]/g, '-');
        savedImageName = `${ts}-${originalHash.slice(0, 8)}.${ext}`;
        await fs.writeFile(`${labelingDir}/${savedImageName}`, data);
      } catch (e) {
        console.error('教師データ用画像の保存に失敗:', e);
        savedImageName = null;
      }
    }
    if (savedImageName) savedImageByUrl.set(attachmentUrl, savedImageName);

    const form = new FormData();
    form.append('image', buffer, {
      filename: `image.${imageFormat === 'jpeg' ? 'jpg' : imageFormat}`,
      contentType: `image/${imageFormat}`,
    });
    form.append('debug', isDebug ? '1' : '0');

    const ocrRes = await fetch(OCR_API_URL, {
      method: 'POST',
      body: form,
      // 優先キュー用。bot 本体由来は bot-mini / API 経由より優先される
      headers: {
        ...form.getHeaders(),
        'X-Nenelobo-Source': 'bot',
        ...(OCR_API_KEY ? { 'X-API-Key': OCR_API_KEY } : {}),
      }
    });
    if (ocrRes.status === 503 || ocrRes.status === 429) {
      // キュー溢れ・待ち時間超過。教師データに未処理画像を残さない
      // （既存画像の再OCRの場合は消さない）
      if (savedImageName && !existingImageName) {
        await fs.unlink(`${labelingDir}/${savedImageName}`).catch(() => null);
        savedImageByUrl.delete(attachmentUrl);
        savedImageName = null;
      }
      return { ocrJson: { busy: true, results: [] }, savedImageName };
    }
    const ocrJson = await ocrRes.json();

    // 認識結果も画像と並べて保存する（labeling-app で予測として表示し、
    // 人間が確定・修正したラベルと突き合わせて精度を測るため）。
    // 再OCR時は discord / backfill 等の既存付帯情報を引き継ぐ
    if (savedImageName && !isDebug && Array.isArray(ocrJson.results)) {
      try {
        const recordPath = `${labelingDir}/${savedImageName}.ocr.json`;
        const previous = await readJsonFile(recordPath);
        const record = {
          ...(previous ?? {}),
          recognized_at: new Date().toISOString(),
          ...ocrJson,
          sha256_original: originalHash,
          sha256_saved: savedHash,
          ocr_epoch: OCR_CACHE_EPOCH,
        };
        await fs.writeFile(recordPath, JSON.stringify(record, null, 2));
        if (!isDebug) {
          await cache.remember({
            hashes: [
              { hash: originalHash, kind: 'original' },
              { hash: savedHash, kind: 'saved' },
            ],
            imageName: savedImageName,
            recognizedAt: record.recognized_at,
          });
        }
      } catch (e) {
        console.error('認識結果の保存に失敗:', e);
      }
    }
    return { ocrJson, savedImageName };
  })();

  if (!isDebug) inFlightByHash.set(originalHash, leader);
  try {
    const { ocrJson } = await leader;
    return ocrJson;
  } finally {
    if (inFlightByHash.get(originalHash) === leader) {
      inFlightByHash.delete(originalHash);
    }
  }
}

/**
 * 認識結果の返信メッセージ情報を .ocr.json に記録する。
 * labeling-app でラベルが確定・修正されたとき、そのメッセージを
 * 編集して内容を同期するために使う（team/medley 含む全形式）。
 */
/**
 * ダッシュボードの投稿者帰属・一覧表示に使う付帯情報。
 * 元投稿（リザルト画像を貼ったメッセージ）から取る。
 */
function discordMeta(originalMessage, imageNames = null) {
  const meta = { bot: 'main' };
  if (originalMessage) {
    if (originalMessage.author?.id) meta.author_id = String(originalMessage.author.id);
    if (originalMessage.createdAt) meta.posted_at = originalMessage.createdAt.toISOString();
    if (originalMessage.id) meta.original_message_id = String(originalMessage.id);
    if (originalMessage.guildId) meta.guild_id = String(originalMessage.guildId);
  }
  if (imageNames && imageNames.length) meta.image_names = imageNames;
  return meta;
}

function savedImageNames(attachmentUrls) {
  return (attachmentUrls || [])
    .map(url => savedImageByUrl.get(url))
    .filter(Boolean);
}

async function recordDiscordReply(
  attachmentUrl, replyMsg, originalMessage, format = 'single-card',
  { attachmentIndex = null, medleyPending = false } = {},
) {
  try {
    const savedImageName = savedImageByUrl.get(attachmentUrl);
    if (!savedImageName || !replyMsg) return;
    const labelingDir = process.env.LABELING_DIR || '/app/data/labeling/images';
    const recordPath = `${labelingDir}/${savedImageName}.ocr.json`;
    const record = JSON.parse(await fs.readFile(recordPath, 'utf8'));
    updateDiscordRecord(record, {
      channel_id: replyMsg.channel.id,
      message_id: replyMsg.id,
      // スコア絵文字リアクションは元の投稿に付くので、ラベル修正時に
      // labeling-app がリアクションを同期できるよう元の投稿IDも記録する
      original_message_id: originalMessage ? originalMessage.id : null,
      // ダッシュボードの投稿者帰属・投稿日時・Discordリンク用
      author_id: originalMessage?.author?.id ? String(originalMessage.author.id) : null,
      posted_at: originalMessage?.createdAt ? originalMessage.createdAt.toISOString() : null,
      guild_id: originalMessage?.guildId ? String(originalMessage.guildId) : null,
      format,
      // 元投稿内での添付順。反応しなかったメドレー候補を手入力で
      // 足すときに、元の曲順へ挿入するために使う
      attachment_index: attachmentIndex,
      // 認識できず表示から除いた画像。手入力されたら同じ返信の
      // メドレーへ組み込む対象（labeling-app / dashboard が見る）
      medley_pending: medleyPending || undefined,
      // labeling-app が編集トークンを使い分けるための投稿bot種別
      bot: 'main',
    });
    await fs.writeFile(recordPath, JSON.stringify(record, null, 2));
  } catch (e) {
    console.error('Discordメッセージ情報の記録に失敗:', e);
  }
}

/**
 * OCR失敗メッセージの情報を .ocr.json に記録する。
 * labeling-app でラベルが確定・修正されたとき、失敗メッセージを
 * 認識結果の表示に書き換えるために使う。
 * 認識結果ファイルが無い場合（OCR API 呼び出し自体が投げた場合）は新規に作る。
 * 複数枚全滅の場合も全画像へ同じ失敗メッセージを紐付ける
 * （手入力が揃った分から labeling-app がメドレーとして組み立てる）。
 */
async function recordDiscordFailure(
  attachmentUrl, failMsg, originalContent, originalMessage,
  { attachmentIndex = null } = {},
) {
  try {
    const savedImageName = savedImageByUrl.get(attachmentUrl);
    if (!savedImageName || !failMsg) return;
    const labelingDir = process.env.LABELING_DIR || '/app/data/labeling/images';
    const recordPath = `${labelingDir}/${savedImageName}.ocr.json`;
    let record = {};
    try {
      record = JSON.parse(await fs.readFile(recordPath, 'utf8'));
    } catch (e) {
      // 認識結果ファイルが無い場合は {} から始める
    }
    updateDiscordRecord(record, {
      channel_id: failMsg.channel.id,
      message_id: failMsg.id,
      // エラー絵文字リアクションは元の投稿に付く（recordDiscordReply と同じ理由）
      original_message_id: originalMessage ? originalMessage.id : null,
      author_id: originalMessage?.author?.id ? String(originalMessage.author.id) : null,
      posted_at: originalMessage?.createdAt ? originalMessage.createdAt.toISOString() : null,
      guild_id: originalMessage?.guildId ? String(originalMessage.guildId) : null,
      format: 'failed',
      attachment_index: attachmentIndex,
      bot: 'main',
      original_content: originalContent,
    });
    await fs.writeFile(recordPath, JSON.stringify(record, null, 2));
  } catch (e) {
    console.error('Discord失敗メッセージ情報の記録に失敗:', e);
  }
}

/**
 * 複数画像に対して並列OCR処理を実行
 */
async function processMultipleOCR(attachmentUrls, options = {}) {
  const promises = attachmentUrls.map(url => 
    fetchOCRResult(url, options).catch(err => ({
      error: 'API通信エラー',
      details: err.message,
      results: []
    }))
  );
  return Promise.all(promises);
}

/**
 * 1人リザルト用の画像カードと絵文字リアクション。
 * 描画に失敗したら従来の Embed 表示にフォールバックする。
 * 戻り値は { replyMsg, format }（.ocr.json 記録用。画像は single-card、
 * Embed フォールバック時は single-embed で labeling-app 同期対象になる）。
 */
/**
 * 開催中ランキング対象リザルトならイベント仕様カードの装飾を取る。
 * 対象外・未登録・失敗時は null（従来カードのまま）。
 * チーム結果は投稿者の行を特定できないため対象にしない。
 */
async function eventDecoration(message, kind, players) {
  const provider = getEventDecorationProvider();
  if (!provider || !message.guildId) return null;
  try {
    return await provider({
      guildId: String(message.guildId),
      channelId: String(message.channel.id),
      userId: String(message.author.id),
      postedMs: message.createdAt?.getTime?.() ?? Date.now(),
      kind,
      players,
    });
  } catch (e) {
    console.error('イベント仕様カード装飾の取得に失敗:', e);
    return null;
  }
}

async function sendSinglePlayerResponse(message, player, isDebug = false, ocrResult = null, attachmentUrl = null, note = '') {
  const event = await eventDecoration(message, 'single', [player]);
  const card = await fetchResultCard(OCR_API_URL, 'single', [player], '100', event);
  // SEKAI rec トークン登録済みの投稿者にだけ送信ボタンを付ける
  const registered = await fetchSekaiRegistered(message.author.id);
  const replyMsg = card
    ? await message.reply({
        ...(note ? { content: note } : {}),
        files: [card],
        components: resultComponents('100', { sendButton: registered }),
      })
    : await message.reply({
        content: note ? `${note}\n${RESULT_FORMULA_CONTENT}` : RESULT_FORMULA_CONTENT,
        embeds: [buildSingleResultEmbed(player)],
        components: registered ? sekaiSendButtonRow() : [],
      });
  const format = card ? 'single-card' : 'single-embed';
  if (card) {
    await saveCardState(
      replyMsg.id,
      buildCardPayload('single', [player], '100', event),
      replyMsg.channel.id,
      { ...discordMeta(message, savedImageNames([attachmentUrl])),
        sekai_send_button: registered },
    );
  }

  // スコア絵文字リアクション
  if (player.score !== undefined) {
    const scoreStr = String(player.score);
    await message.react('<:ocr_score:1389569033874968576>');
    await new Promise(res => setTimeout(res, 500));

    for (let i = 0; i < scoreStr.length; i++) {
      const digit = scoreStr[i];
      const pos = i + 1;
      const emojiId = process.env[`EMOJI_${digit}_${pos}`];
      if (emojiId) {
        await message.react(emojiId);
        await new Promise(res => setTimeout(res, 500));
      }
    }
  }

  // デバッグ画像送信
  if (isDebug && ocrResult) {
    await sendDebugImages(message, ocrResult);
  }

  return { replyMsg, format };
}

/**
 * 複数人（チーム）リザルト用の画像カード。順位付けは描画側
 * （card_render.py、result-embed.js と同じロジック）。
 */
async function sendMultiPlayerResponse(message, players, attachmentUrls = [], note = '') {
  const card = await fetchResultCard(OCR_API_URL, 'team', players);
  const registered = await fetchSekaiRegistered(message.author.id);
  if (card) {
    const replyMsg = await message.reply({
      ...(note ? { content: note } : {}),
      files: [card],
      components: resultComponents('100', { sendButton: registered }),
    });
    await saveCardState(
      replyMsg.id,
      buildCardPayload('team', players),
      replyMsg.channel.id,
      { ...discordMeta(message, savedImageNames(attachmentUrls)),
        sekai_send_button: registered },
    );
    return { replyMsg, format: 'team-card' };
  }
  const replyMsg = await message.reply({
    content: note ? `${note}\n${RESULT_FORMULA_CONTENT}` : RESULT_FORMULA_CONTENT,
    embeds: [buildTeamResultEmbed(players)],
    components: registered ? sekaiSendButtonRow() : [],
  });
  return { replyMsg, format: 'team-embed' };
}

/**
 * デバッグ用画像を送信
 */
async function sendDebugImages(message, ocrResult) {
  if (ocrResult.debug_image_base64) {
    const imageBuffer = Buffer.from(ocrResult.debug_image_base64, 'base64');
    await message.channel.send({
      content: '（デバッグ用）読み取り部分にラベルをつけた画像です:',
      files: [{ attachment: imageBuffer, name: 'labeled_result.png' }]
    });
  }

  if (ocrResult.results && Array.isArray(ocrResult.results)) {
    for (const player of ocrResult.results) {
      if (player.crop_image_base64) {
        const cropBuf = Buffer.from(player.crop_image_base64, 'base64');
        await message.channel.send({
          content: `Player_${player.player} 切り抜き画像`,
          files: [{ attachment: cropBuf, name: `player${player.player}_crop.png` }]
        });
      }

      if (player.simple_preprocess_image_base64 || player.preprocessed_image_base64) {
        const preBuf = Buffer.from(
          player.simple_preprocess_image_base64 || player.preprocessed_image_base64,
          'base64'
        );
        const preLabel = player.simple_preprocess_image_base64 ? '簡易前処理画像' : '前処理後画像';
        await message.channel.send({
          content: `Player_${player.player} ${preLabel}`,
          files: [{ attachment: preBuf, name: `player${player.player}_preprocessed.png` }]
        });
      }

      if (player.preprocess_params) {
        await message.channel.send({
          content: `Player_${player.player} 前処理パラメータ: \n${JSON.stringify(player.preprocess_params, null, 2)}`
        });
      }
    }
  }
}

/**
 * メドレー計算（1人リザルト複数枚）。
 *
 * 合計スコア・合計達成率（総ノーツ加重）と曲別の画像カードを返す。
 * 投稿者へのメンションは画像内では通知にならないため本文に置く。
 * players は画像順の1人結果、attachmentUrls は対応する有効画像のみ。
 */
async function handleMedleyCalculation(message, players, attachmentUrls = [], note = '') {
  const event = await eventDecoration(message, 'medley', players);
  const card = await fetchResultCard(OCR_API_URL, 'medley', players, '100', event);
  const registered = await fetchSekaiRegistered(message.author.id);
  const heading = `<@${message.author.id}> の ${players.length}曲メドレースコア`
    + (note ? `\n${note}` : '');
  if (card) {
    const replyMsg = await message.reply({
      content: heading,
      files: [card],
      components: resultComponents('100', { sendButton: registered }),
    });
    await saveCardState(
      replyMsg.id,
      buildCardPayload('medley', players, '100', event),
      replyMsg.channel.id,
      { ...discordMeta(message, savedImageNames(attachmentUrls)),
        sekai_send_button: registered },
    );
    return { replyMsg, format: 'medley-card' };
  }
  const replyMsg = await message.reply({
    content: `${heading}\n${RESULT_FORMULA_CONTENT}`,
    embeds: [buildMedleyResultEmbed(players)],
    components: registered ? sekaiSendButtonRow() : [],
  });
  return { replyMsg, format: 'medley-embed' };
}

/**
 * 統合OCR処理ハンドラ（メンション + ocrAlwaysChannel両対応）。
 * 表示形式は経路によらず classifyOCRResults で判定する:
 * 1人結果2枚以上ならメドレー、複数人結果を含めばチーム、
 * リザルトでない画像が混ざっても有効分だけで判定する。
 */
async function handleOCRProcessing(message, imageAttachments, options = {}) {
  const { isDebug = false } = options;

  if (imageAttachments.length === 0) return;

  try {
    // 深夜メンテ枠でキュー待ちが見えたら保険の「ちょっと待ってね」を先に出す。
    // 通常処理は止めず、結果はこのあと通常通り返す。
    await maybeShowNightlyWait({
      ocrApiUrl: OCR_API_URL,
      headers: OCR_API_KEY ? { 'X-API-Key': OCR_API_KEY } : {},
      send: (text) => message.reply(text),
    });
    const ocrResults = await processMultipleOCR(
      imageAttachments.map(att => att.url),
      { isDebug }
    );

    const {
      kind, players, validImageIndexes, skippedImageIndexes,
      skippedCount, errors,
    } = classifyOCRResults(ocrResults);
    if (errors.length > 0) {
      console.warn('OCR処理中のエラー:', errors);
    }

    if (kind === 'failed') {
      await message.react('<:ocr_error_api:1389800393332101311>');
      const failText = ocrResults.some(r => r && r.busy)
        ? (inNightlyWindow()
          ? `${WAIT_MESSAGE}（混雑のため未処理だよ。少し待ってからもう一度送ってね）`
          : 'いまOCRが混雑しています。少し待ってからもう一度送ってください。')
        : `<@${mentionDeveloper}> OCR処理に失敗しました。`;
      const failMsg = await message.channel.send(failText);
      // 全画像へ失敗メッセージを紐付けておく（labeling-app で
      // 手入力された分から結果表示へ書き換え、ランキング集計の
      // 投稿記録としても使うため。混雑で画像を消した分は記録されない）
      for (const [index, att] of imageAttachments.entries()) {
        await recordDiscordFailure(
          att.url, failMsg, failText, message,
          { attachmentIndex: index });
      }
      console.error('OCR APIレスポンスが無効です:', ocrResults);
      return;
    }

    // カード状態の image_names は表示中の有効画像だけにする。
    // ただし返信の紐付けは除いた画像にも付ける。手入力修正された
    // ときに同じ投稿のメドレーへ組み込み、ランキング集計でも
    // 投稿チャンネル・日時・投稿者を辿れるようにするため。
    const validAttachments = validImageIndexes.map(i => imageAttachments[i]);
    const validUrls = validAttachments.map(att => att.url);
    const note = skippedImagesNote(skippedCount);
    const recordSkippedAsMedley = async (replyMsg, format) => {
      for (const index of skippedImageIndexes) {
        const att = imageAttachments[index];
        if (!att) continue;
        await recordDiscordReply(att.url, replyMsg, message, format, {
          attachmentIndex: index,
          medleyPending: true,
        });
      }
    };

    if (kind === 'medley') {
      const { replyMsg, format } = await handleMedleyCalculation(message, players, validUrls, note);
      for (const index of validImageIndexes) {
        await recordDiscordReply(
          imageAttachments[index].url, replyMsg, message, format,
          { attachmentIndex: index });
      }
      await recordSkippedAsMedley(replyMsg, format);
    } else if (kind === 'single') {
      const att = imageAttachments[players[0].imageIndex];
      const { replyMsg, format } = await sendSinglePlayerResponse(
        message, players[0], isDebug, ocrResults[players[0].imageIndex], att?.url, note);
      if (att) {
        await recordDiscordReply(att.url, replyMsg, message, format, {
          attachmentIndex: players[0].imageIndex,
        });
      }
      // 反応したのが1枚だけでも、除いた画像が手入力されれば
      // 2曲メドレーとして組み立てる（単独表示のままにしない）
      await recordSkippedAsMedley(
        replyMsg, format === 'single-card' ? 'medley-card' : 'medley-embed');
    } else {
      const { replyMsg, format } = await sendMultiPlayerResponse(message, players, validUrls, note);
      for (const index of validImageIndexes) {
        await recordDiscordReply(
          imageAttachments[index].url, replyMsg, message, format,
          { attachmentIndex: index });
      }
      // チーム表示に除いた画像は混ぜない（手入力でチームカードを
      // 上書きしないため。マルチはランキング対象外でもある）
    }

  } catch (err) {
    await message.reply('OCR処理中にエラーが発生しました。管理者にご連絡ください。');
    await message.channel.send(`<@${mentionDeveloper}>`);
    console.error('OCR処理の予期しないエラー:', err);
  }
}

function imageAttachmentsOf(message) {
  return [...message.attachments.values()].filter(
    att => att.contentType && att.contentType.startsWith('image')
  );
}

/**
 * メンション + 画像の処理。
 * ocrAlwaysChannel 内の投稿は自動処理側で受けるので二重に処理しない。
 */
export function registerMentionOCRHandler(client) {
client.on('messageCreate', async (message) => {
  if (message.author.bot) return;
  if (ocrAlwaysChannelIds.includes(message.channel.id)) return;
  if (message.mentions.has(client.user, { ignoreEveryone: true }) && message.attachments.size > 0) {
    const isDebug = message.content.toLowerCase().includes('debug');
    const imageAttachments = imageAttachmentsOf(message);

    if (imageAttachments.length > 0) {
      await handleOCRProcessing(message, imageAttachments, { isDebug });
    }
  }
});
}

/**
 * ocrAlwaysChannel の処理（メドレー判定含む、メンション経路と共通）
 */
export function registerOCRAlwaysHandler(client) {
client.on('messageCreate', async (message) => {
  if (message.author.bot) return;
  if (ocrAlwaysChannelIds.includes(message.channel.id) && message.attachments.size > 0) {
    const imageAttachments = imageAttachmentsOf(message);
    if (imageAttachments.length === 0) return;
    const isDebug = message.content.toLowerCase().includes('debug');
    await handleOCRProcessing(message, imageAttachments, { isDebug });
  }
});
}

/**
 * 最大100%/101%表示の切替ボタン処理。
 */
export function registerRateToggleHandler(client) {
  client.on('interactionCreate', async (interaction) => {
    try {
      await handleRateToggleInteraction(interaction, OCR_API_URL);
    } catch (e) {
      console.error('表示切替ボタンの処理に失敗:', e);
    }
  });
}

/**
 * 「プロセカレートへ送信」ボタン処理。
 */
export function registerSekaiSendHandler(client) {
  client.on('interactionCreate', async (interaction) => {
    try {
      await handleSekaiSendInteraction(interaction, { dashboardUrl });
    } catch (e) {
      console.error('送信ボタンの処理に失敗:', e);
    }
  });
}
