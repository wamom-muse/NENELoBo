import fetch from 'node-fetch';
import { promises as fs } from 'fs';
import FormData from 'form-data';
import sharp from 'sharp';
import { OCR_API_URL, mentionDeveloper, ocrAlwaysChannelIds } from './config.js';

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
 *     - 1人: メッセージ + スコア絵文字リアクション
 *     - 複数人: Embedテーブル表示（リアクション不要）
 *     - メドレー: ステータス更新メッセージ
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
    headers: form.getHeaders()
  });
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
 * 編集して内容を同期するために使う（1人リザルト形式のみ）。
 */
async function recordDiscordReply(attachmentUrl, replyMsg, originalMessage) {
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
      format: 'single',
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
      format: 'failed',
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
 * 1人リザルト用の詳細メッセージと絵文字リアクション
 */
async function sendSinglePlayerResponse(message, player, isDebug = false, ocrResult = null) {
  const reply = [
    `認識結果`,
    `-# ${player.perfect} - ${player.great} - ${player.good} - ${player.bad} - ${player.miss}`,
    `-# 「 ${player.song_title} 」  ${player.song_difficulty}  `,
  ].join('\n');

  const replyMsg = await message.reply(reply);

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

  return replyMsg;
}

/**
 * 複数人リザルト用のEmbed表形式メッセージ
 */
async function sendMultiPlayerResponse(message, players) {
  const fields = ['perfect', 'great', 'good', 'bad', 'miss', 'score'];
  const labels = ['PERFECT(3)', 'GREAT(2)', 'GOOD(1)', 'BAD(0)', 'MISS(0)', 'score'];
  const table = fields.map(() => []);

  players.forEach(player => {
    table[0].push(player.perfect);
    table[1].push(player.great);
    table[2].push(player.good);
    table[3].push(player.bad);
    table[4].push(player.miss);
    table[5].push(player.score);
  });

  let header = '              ' + table[0].map((_, i) => (i + 1).toString().padEnd(4)).join(' ');
  let lines = [header];
  for (let i = 0; i < fields.length; i++) {
    let row = labels[i].padEnd(12) + ': ';
    row += table[i].map(v => String(v).padEnd(4)).join(' ');
    lines.push(row);
  }

  // スコアと精度で順位付け
  const scores = players.map((p, i) => ({
    idx: i + 1,
    score: p.score,
    weight: p.perfect * 1000 + p.great * 10 + p.good * 5 - p.bad * 100 - p.miss * 500
  }));

  scores.sort((a, b) => {
    if (b.score !== a.score) return b.score - a.score;
    return b.weight - a.weight;
  });

  const rankLines = [];
  let currentRank = 1;
  for (let i = 0; i < scores.length; i++) {
    const { idx } = scores[i];
    const player = `Player_${idx}`;
    if (i > 0 && scores[i].score === scores[i - 1].score && scores[i].weight === scores[i - 1].weight) {
      rankLines.push(`## ${currentRank}位    ${player}（同率）`);
    } else {
      currentRank = i + 1;
      const prefix = currentRank === 1 ? '#' : '##';
      rankLines.push(`${prefix} ${currentRank}位    ${player}`);
    }
  }

  const reply = [
    '### 認識結果',
    '```',
    ...lines,
    '```',
    ...rankLines
  ].join('\n');

  return message.reply(reply);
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
 * 形式:
 * - タイトル: @[ユーザー名] の [枚数]曲メドレースコア
 * - サブタイトル: 現在の日本時刻
 * - メイン: 全画像の合計スコアを大きく表示
 * - 詳細: 「n曲目：曲名 難易度 / スコア / 判定内訳」
 */
async function handleMedleyCalculation(message, allPlayers, ocrResults) {
  const jstNow = new Intl.DateTimeFormat('ja-JP', {
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit',
    timeZone: 'Asia/Tokyo'
  }).format(new Date());

  // 各画像ごとにプレイヤー情報を整理
  const playersByImage = [];
  for (let i = 0; i < ocrResults.length; i++) {
    const result = ocrResults[i];
    if (result && result.results && result.results.length > 0) {
      playersByImage.push(result.results[0]); // メドレーは各画像1人のみ
    }
  }

  const totalScore = playersByImage.reduce((sum, p) => sum + (p.score || 0), 0);
  const songCount = playersByImage.length;

  const detailLines = playersByImage.map((player, index) => {
    const trackNum = index + 1;
    return [
      `**${trackNum} ** 曲目「 ** ${player.song_title} ** 」${player.song_difficulty}`,
      `-# スコア ${player.score.toLocaleString()} / ${player.perfect} - ${player.great} - ${player.good} - ${player.bad} - ${player.miss}`
    ].join('\n');
  });

  const medleyMessage = [
    `## <@${message.author.id}> の ${songCount}曲メドレースコア`,
    `-# ${jstNow}`,
    '',
    `### 🎵 合計スコア ［${totalScore.toLocaleString()}］`,
    '',
    ...detailLines
  ].join('\n');

  await message.reply(medleyMessage);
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
      const failText = `<@${mentionDeveloper}> OCR処理に失敗しました。`;
      const failMsg = await message.channel.send(failText);
      // 1枚だけの投稿なら失敗メッセージをその画像に紐付けておく
      // （labeling-app でラベルを直したとき、失敗メッセージを結果表示に書き換えるため）
      if (imageAttachments.length === 1) {
        await recordDiscordFailure(imageAttachments[0].url, failMsg, failText, message);
      }
      console.error('OCR APIレスポンスが無効です:', ocrResults);
      return;
    }

    if (isMedley) {
      // メドレー計算用（複数枚・全て1人）
      await handleMedleyCalculation(message, allPlayers, ocrResults);
    } else if (allPlayers.length === 1) {
      // 1人のみ
      const replyMsg = await sendSinglePlayerResponse(message, allPlayers[0], isDebug, ocrResults[allPlayers[0].imageIndex]);
      const att = imageAttachments[allPlayers[0].imageIndex];
      if (att) await recordDiscordReply(att.url, replyMsg, message);
    } else {
      // 複数人
      await sendMultiPlayerResponse(message, allPlayers);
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

      if (isMedley) {
        // メドレー計算用
        await handleMedleyCalculation(message, null, ocrResults);
      } else {
        // 通常のOCR処理（複数人リザルトやエラーが含まれている）
        const { allPlayers } = aggregateOCRResults(ocrResults);
        
        if (allPlayers.length === 0) {
          await message.react('<:ocr_error_api:1389800393332101311>');
          const failText = `<@${mentionDeveloper}> OCR処理に失敗しました。`;
          const failMsg = await message.channel.send(failText);
          // 1枚だけの投稿なら失敗メッセージをその画像に紐付けておく
          if (imageAttachments.length === 1) {
            await recordDiscordFailure(imageAttachments[0].url, failMsg, failText, message);
          }
          return; 
        }

        if (allPlayers.length === 1) {
          // 1人のみ
          const replyMsg = await sendSinglePlayerResponse(message, allPlayers[0], false, ocrResults[allPlayers[0].imageIndex]);
          const att = imageAttachments[allPlayers[0].imageIndex];
          if (att) await recordDiscordReply(att.url, replyMsg, message);
        } else {
          // 複数人
          await sendMultiPlayerResponse(message, allPlayers);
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
