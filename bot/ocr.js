import fetch from 'node-fetch';
import { promises as fs } from 'fs';
import FormData from 'form-data';
import sharp from 'sharp';
import { OCR_API_KEY, OCR_API_URL, dashboardUrl, mentionDeveloper, ocrAlwaysChannelIds } from './config.js';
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

/**
 * =============================================================
 * OCR処理の統合ロジック（最適化版）
 * =============================================================
 * 目的: メンション + 画像、ocrAlwaysChannel の2パターンを
 *      統一ロジックで処理し、DRY原則を実現
 * 
 * 処理フロー:
 *  1. 全画像をPromise.allで並列OCR処理
 *  2. 結果を集約（成功・エラー分離）
 *  3. 総プレイヤー数で表示形式を動的に切り替え
 *     - 1人: 画像カード（スコア・達成率）+ スコア絵文字リアクション
 *     - 複数人: 画像カード（チーム、順位順。リアクション不要）
 *     - メドレー: 画像カード（合計 + 曲別）
 *     描画に失敗したときは従来の Embed 表示にフォールバックする
 * =============================================================
 */

/**
 * 単一の画像からOCR APIを呼び出す
 */
// 教師データ用に保存した画像名を、添付URLから引けるようにしておく
// （返信メッセージの情報を .ocr.json へ後から書き足すため）
const savedImageByUrl = new Map();

async function fetchOCRResult(attachmentUrl, options = {}) {
  const { isDebug = false } = options;
  const response = await fetch(attachmentUrl);
  const arrayBuffer = await response.arrayBuffer();
  const buffer = Buffer.from(arrayBuffer);

  // 教師データ用に投稿画像を保存する（labeling-app で正解ラベルを付けるため）
  // PNG はロスレスWebPに変換して小さい場合のみWebPで保存する
  // （ピクセルは変えないのでリプレイ計測の忠実度は落ちない）。
  // 保存に失敗しても OCR 処理自体は継続する
  let savedImageName = null;
  let imageFormat = 'png';
  try {
    const labelingDir = process.env.LABELING_DIR || '/app/data/labeling/images';
    await fs.mkdir(labelingDir, { recursive: true });
    const ts = new Date().toISOString().replace(/[:.]/g, '-');
    let ext = 'png';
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
    savedImageName = `${ts}.${ext}`;
    await fs.writeFile(`${labelingDir}/${savedImageName}`, data);
    savedImageByUrl.set(attachmentUrl, savedImageName);
  } catch (e) {
    console.error('教師データ用画像の保存に失敗:', e);
  }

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
    if (savedImageName) {
      const labelingDir = process.env.LABELING_DIR || '/app/data/labeling/images';
      await fs.unlink(`${labelingDir}/${savedImageName}`).catch(() => null);
      savedImageByUrl.delete(attachmentUrl);
    }
    return { busy: true, results: [] };
  }
  const ocrJson = await ocrRes.json();

  // 認識結果も画像と並べて保存する（labeling-app で予測として表示し、
  // 人間が確定・修正したラベルと突き合わせて精度を測るため）
  if (savedImageName) {
    try {
      const labelingDir = process.env.LABELING_DIR || '/app/data/labeling/images';
      const record = { recognized_at: new Date().toISOString(), ...ocrJson };
      await fs.writeFile(
        `${labelingDir}/${savedImageName}.ocr.json`,
        JSON.stringify(record, null, 2)
      );
    } catch (e) {
      console.error('認識結果の保存に失敗:', e);
    }
  }
  return ocrJson;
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

async function recordDiscordReply(attachmentUrl, replyMsg, originalMessage, format = 'single-card') {
  try {
    const savedImageName = savedImageByUrl.get(attachmentUrl);
    if (!savedImageName || !replyMsg) return;
    const labelingDir = process.env.LABELING_DIR || '/app/data/labeling/images';
    const recordPath = `${labelingDir}/${savedImageName}.ocr.json`;
    const record = JSON.parse(await fs.readFile(recordPath, 'utf8'));
    record.discord = {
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
      // labeling-app が編集トークンを使い分けるための投稿bot種別
      bot: 'main',
    };
    await fs.writeFile(recordPath, JSON.stringify(record, null, 2));
  } catch (e) {
    console.error('Discordメッセージ情報の記録に失敗:', e);
  }
}

/**
 * OCR失敗メッセージの情報を .ocr.json に記録する。
 * labeling-app でラベルが確定・修正されたとき、失敗メッセージを
 * 認識結果の表示に書き換えるために使う（1枚投稿のときだけ紐付ける。
 * 複数枚では1つの失敗メッセージをどの画像の結果で書き換えるか決められないため）。
 * 認識結果ファイルが無い場合（OCR API 呼び出し自体が投げた場合）は新規に作る。
 */
async function recordDiscordFailure(attachmentUrl, failMsg, originalContent, originalMessage) {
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
    record.discord = {
      channel_id: failMsg.channel.id,
      message_id: failMsg.id,
      // エラー絵文字リアクションは元の投稿に付く（recordDiscordReply と同じ理由）
      original_message_id: originalMessage ? originalMessage.id : null,
      author_id: originalMessage?.author?.id ? String(originalMessage.author.id) : null,
      posted_at: originalMessage?.createdAt ? originalMessage.createdAt.toISOString() : null,
      guild_id: originalMessage?.guildId ? String(originalMessage.guildId) : null,
      format: 'failed',
      bot: 'main',
      original_content: originalContent,
    };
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
 * 全OCR結果を集約して、プレイヤー情報を統合
 * 戻り値: { allPlayers: [{ imageIndex, playerIndex, ...playerData }], errors: [...] }
 */
function aggregateOCRResults(ocrResults) {
  const allPlayers = [];
  const errors = [];

  ocrResults.forEach((result, imageIndex) => {
    if (!result || !result.results) {
      errors.push({ imageIndex, type: 'no_results', message: 'APIレスポンスが無効です' });
      return;
    }

    result.results.forEach((player, playerIndex) => {
      if (player.error) {
        errors.push({ imageIndex, playerIndex, type: 'player_error', message: player.error });
      } else {
        allPlayers.push({ imageIndex, playerIndex, ...player });
      }
    });
  });

  return { allPlayers, errors };
}

/**
 * 1人リザルト用の画像カードと絵文字リアクション。
 * 描画に失敗したら従来の Embed 表示にフォールバックする。
 * 戻り値は { replyMsg, format }（.ocr.json 記録用。画像は single-card、
 * Embed フォールバック時は single-embed で labeling-app 同期対象になる）。
 */
async function sendSinglePlayerResponse(message, player, isDebug = false, ocrResult = null, attachmentUrl = null) {
  const card = await fetchResultCard(OCR_API_URL, 'single', [player]);
  // SEKAI rec トークン登録済みの投稿者にだけ送信ボタンを付ける
  const registered = await fetchSekaiRegistered(message.author.id);
  const replyMsg = card
    ? await message.reply({
        files: [card],
        components: resultComponents('100', { sendButton: registered }),
      })
    : await message.reply({
        content: RESULT_FORMULA_CONTENT,
        embeds: [buildSingleResultEmbed(player)],
        components: registered ? sekaiSendButtonRow() : [],
      });
  const format = card ? 'single-card' : 'single-embed';
  if (card) {
    await saveCardState(
      replyMsg.id,
      buildCardPayload('single', [player]),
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
async function sendMultiPlayerResponse(message, players, attachmentUrls = []) {
  const card = await fetchResultCard(OCR_API_URL, 'team', players);
  const registered = await fetchSekaiRegistered(message.author.id);
  if (card) {
    const replyMsg = await message.reply({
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
    content: RESULT_FORMULA_CONTENT,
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
 * ocrAlwaysChannel用：メドレー計算（複数枚・全て1人リザルト）
 *
 * 合計スコア・合計達成率（総ノーツ加重）と曲別の画像カードを返す。
 * 投稿者へのメンションは画像内では通知にならないため本文に置く。
 */
async function handleMedleyCalculation(message, allPlayers, ocrResults, attachmentUrls = []) {
  // 各画像ごとにプレイヤー情報を整理
  const playersByImage = [];
  for (let i = 0; i < ocrResults.length; i++) {
    const result = ocrResults[i];
    if (result && result.results && result.results.length > 0) {
      playersByImage.push(result.results[0]); // メドレーは各画像1人のみ
    }
  }

  const card = await fetchResultCard(OCR_API_URL, 'medley', playersByImage);
  const registered = await fetchSekaiRegistered(message.author.id);
  if (card) {
    const replyMsg = await message.reply({
      content: `<@${message.author.id}> の ${playersByImage.length}曲メドレースコア`,
      files: [card],
      components: resultComponents('100', { sendButton: registered }),
    });
    await saveCardState(
      replyMsg.id,
      buildCardPayload('medley', playersByImage),
      replyMsg.channel.id,
      { ...discordMeta(message, savedImageNames(attachmentUrls)),
        sekai_send_button: registered },
    );
    return { replyMsg, format: 'medley-card' };
  }
  const replyMsg = await message.reply({
    content: `<@${message.author.id}> の ${playersByImage.length}曲メドレースコア\n${RESULT_FORMULA_CONTENT}`,
    embeds: [buildMedleyResultEmbed(playersByImage)],
    components: registered ? sekaiSendButtonRow() : [],
  });
  return { replyMsg, format: 'medley-embed' };
}

/**
 * 統合OCR処理ハンドラ（メンション + ocrAlwaysChannel両対応）
 */
async function handleOCRProcessing(message, imageAttachments, options = {}) {
  const { isDebug = false, isMedley = false } = options;

  if (imageAttachments.length === 0) return;

  try {
    // ステップ1: 全画像を並列OCR処理
    const ocrResults = await processMultipleOCR(
      imageAttachments.map(att => att.url),
      { isDebug }
    );

    // ステップ2: 結果を集約
    const { allPlayers, errors } = aggregateOCRResults(ocrResults);

    // エラーログ
    if (errors.length > 0 && !isMedley) {
      console.warn('OCR処理中のエラー:', errors);
    }

    // ステップ3: プレイヤー数に応じた処理分岐
    if (allPlayers.length === 0) {
      // 全て失敗
      await message.react('<:ocr_error_api:1389800393332101311>');
      const failText = ocrResults.some(r => r && r.busy)
        ? 'いまOCRが混雑しています。少し待ってからもう一度送ってください。'
        : `<@${mentionDeveloper}> OCR処理に失敗しました。`;
      const failMsg = await message.channel.send(failText);
      // 1枚だけの投稿なら失敗メッセージをその画像に紐付けておく
      // （labeling-app でラベルを直したとき、失敗メッセージを結果表示に書き換えるため）
      if (imageAttachments.length === 1) {
        await recordDiscordFailure(imageAttachments[0].url, failMsg, failText, message);
      }
      console.error('OCR APIレスポンスが無効です:', ocrResults);
      return;
    }

    const attachmentUrls = imageAttachments.map(att => att.url);
    if (isMedley) {
      // メドレー計算用（複数枚・全て1人）
      const { replyMsg, format } = await handleMedleyCalculation(message, allPlayers, ocrResults, attachmentUrls);
      for (const att of imageAttachments) {
        await recordDiscordReply(att.url, replyMsg, message, format);
      }
    } else if (allPlayers.length === 1) {
      // 1人のみ
      const att = imageAttachments[allPlayers[0].imageIndex];
      const { replyMsg, format } = await sendSinglePlayerResponse(message, allPlayers[0], isDebug, ocrResults[allPlayers[0].imageIndex], att?.url);
      if (att) await recordDiscordReply(att.url, replyMsg, message, format);
    } else {
      // 複数人
      const { replyMsg, format } = await sendMultiPlayerResponse(message, allPlayers, attachmentUrls);
      for (const att of imageAttachments) {
        await recordDiscordReply(att.url, replyMsg, message, format);
      }
    }

  } catch (err) {
    await message.reply('OCR処理中にエラーが発生しました。管理者にご連絡ください。');
    await message.channel.send(`<@${mentionDeveloper}>`);
    console.error('OCR処理の予期しないエラー:', err);
  }
}

/**
 * メンション + 画像の処理
 */
export function registerMentionOCRHandler(client) {
client.on('messageCreate', async (message) => {
  if (message.author.bot) return;
  if (message.mentions.has(client.user, { ignoreEveryone: true }) && message.attachments.size > 0) {
    const isDebug = message.content.toLowerCase().includes('debug');
    const imageAttachments = [...message.attachments.values()].filter(
      att => att.contentType && att.contentType.startsWith('image')
    );

    if (imageAttachments.length > 0) {
      await handleOCRProcessing(message, imageAttachments, { isDebug });
    }
  }
});
}

/**
 * ocrAlwaysChannel の処理（メドレー計算含む）
 */
export function registerOCRAlwaysHandler(client) {
client.on('messageCreate', async (message) => {
  if (message.author.bot) return;
  if (ocrAlwaysChannelIds.includes(message.channel.id) && message.attachments.size > 0) {
    const imageAttachments = [...message.attachments.values()].filter(
      att => att.contentType && att.contentType.startsWith('image')
    );

    if (imageAttachments.length === 0) return;

    try {
      // 全てのOCR処理を実行
      const ocrResults = await processMultipleOCR(
        imageAttachments.map(att => att.url),
        { isDebug: false }
      );

      // メドレー判定：複数枚かつ各画像が「ちょうど1人」のリザルトか
      const isMedley = 
        imageAttachments.length >= 2 &&
        ocrResults.every(result => 
          result && result.results && result.results.length === 1 && !result.results[0].error
        );

      const attachmentUrls = imageAttachments.map(att => att.url);
      if (isMedley) {
        // メドレー計算用
        const { replyMsg, format } = await handleMedleyCalculation(message, null, ocrResults, attachmentUrls);
        for (const att of imageAttachments) {
          await recordDiscordReply(att.url, replyMsg, message, format);
        }
      } else {
        // 通常のOCR処理（複数人リザルトやエラーが含まれている）
        const { allPlayers } = aggregateOCRResults(ocrResults);
        
        if (allPlayers.length === 0) {
          await message.react('<:ocr_error_api:1389800393332101311>');
          const failText = ocrResults.some(r => r && r.busy)
            ? 'いまOCRが混雑しています。少し待ってからもう一度送ってください。'
            : `<@${mentionDeveloper}> OCR処理に失敗しました。`;
          const failMsg = await message.channel.send(failText);
          // 1枚だけの投稿なら失敗メッセージをその画像に紐付けておく
          if (imageAttachments.length === 1) {
            await recordDiscordFailure(imageAttachments[0].url, failMsg, failText, message);
          }
          return; 
        }

        if (allPlayers.length === 1) {
          // 1人のみ
          const att = imageAttachments[allPlayers[0].imageIndex];
          const { replyMsg, format } = await sendSinglePlayerResponse(message, allPlayers[0], false, ocrResults[allPlayers[0].imageIndex], att?.url);
          if (att) await recordDiscordReply(att.url, replyMsg, message, format);
        } else {
          // 複数人
          const { replyMsg, format } = await sendMultiPlayerResponse(message, allPlayers, attachmentUrls);
          for (const att of imageAttachments) {
            await recordDiscordReply(att.url, replyMsg, message, format);
          }
        }
      }

    } catch (err) {
      await message.reply('OCRが起動していない可能性があります。しばらくしてから再度お試しください。');
      await message.channel.send(`<@${mentionDeveloper}>`);
      console.error(err);
    }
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
