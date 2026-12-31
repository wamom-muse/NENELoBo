// ガチャ結果の表示演出。Bumpガチャ（BumpNotice.js）と /gacha コマンド
// （commands.js）で共有する。
// - カード絵文字の行は見出し記法（# ）で大きく表示する。
// - 開示演出は伏せ絵文字（❓）の状態から編集で1枚ずつ開示する。
//   編集間隔はDiscordのレートリミットに配慮して既定950ms/枚。
// - 編集に失敗しても最終形が必ず届くよう、失敗時は最終内容を送り直す。

export const REVEAL_INTERVAL_MS = 950;

// 絵文字を5枚ずつの大きい行にする。revealedCount 枚目より後ろは
// 伏せ絵文字（env EMOJI_MASKED、既定❓）で隠す。
export function bigEmojiRows(emojis, revealedCount = emojis.length) {
  const masked = process.env.EMOJI_MASKED || '❓';
  const cells = emojis.map((emoji, i) => (i < revealedCount ? emoji : masked));
  const rows = [];
  for (let i = 0; i < cells.length; i += 5) {
    rows.push(`# ${cells.slice(i, i + 5).join(' ')}`);
  }
  return rows;
}

// 1投稿にまとめて送り、カード絵文字を左上から1枚ずつ編集で開示する。
// send は本文を受け取って edit(content) できるメッセージを返す関数
// （通常チャンネル送信でも interaction reply でもよい）。
// resend は開示に失敗したとき最終形を送り直す関数（既定は send と同じ）。
export async function sendWithReveal({
  send,
  resend = send,
  headerLines = [],
  emojis,
  restLines = [],
  revealIntervalMs = REVEAL_INTERVAL_MS,
  sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
}) {
  const finalContent = [
    ...headerLines,
    ...bigEmojiRows(emojis),
    ...restLines,
  ].join('\n');

  if (!(revealIntervalMs > 0) || emojis.length === 0) {
    return send(finalContent);
  }

  let message;
  try {
    message = await send([...headerLines, ...bigEmojiRows(emojis, 0)].join('\n'));
    for (let revealed = 1; revealed <= emojis.length; revealed++) {
      await sleep(revealIntervalMs);
      const content = revealed === emojis.length
        ? finalContent
        : [...headerLines, ...bigEmojiRows(emojis, revealed)].join('\n');
      await message.edit(content);
    }
    return message;
  } catch (err) {
    console.error('❌ ガチャ結果の開示編集に失敗したため、最終形を送り直します:', err);
    return resend(finalContent);
  }
}
