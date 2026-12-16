/**
 * リザルト認識結果の Embed 組み立て。
 *
 * 画像カードではなく Embed にするのは、labeling-app でラベルを修正したときに
 * Discord API のメッセージ編集でそのまま書き換えられるようにするため。
 * 同じ書式を labeling-app/discord_edit.py（1人用）と
 * bot-mini/result-embed.js（コピー）でも再現しているので、変更時は揃えること。
 *
 * discord.js の EmbedBuilder ではなくプレーンオブジェクトを返す
 * （reply の embeds にそのまま渡せる）。
 */

// Embed の下（本文）に付ける計算式の注記
export const RESULT_FORMULA_CONTENT =
  '-# スコア: PERFECT 3 / GREAT 2 / GOOD 1 / BAD・MISS 0点 ・ ' +
  '達成率: PERFECT 1.0 / GREAT 0.8 / GOOD 0.5 / BAD 0.2 / MISS 0 の割合（全部PERFECTで最大値）';

const JUDGEMENTS = [
  { key: 'perfect', label: 'PERFECT', points: 3, weight: 1.0, square: '🟦' },
  { key: 'great', label: 'GREAT', points: 2, weight: 0.8, square: '🟪' },
  { key: 'good', label: 'GOOD', points: 1, weight: 0.5, square: '🟩' },
  { key: 'bad', label: 'BAD', points: 0, weight: 0.2, square: '🟨' },
  { key: 'miss', label: 'MISS', points: 0, weight: 0.0, square: '⬜' },
];

const DIFFICULTY_COLORS = {
  EASY: 0x57c785,
  NORMAL: 0x4aa3df,
  HARD: 0xf2994a,
  EXPERT: 0xeb5757,
  MASTER: 0x9b51e0,
  APPEND: 0xf27bb5,
};
const DEFAULT_COLOR = 0x6ecbe8;

function count(player, key) {
  const v = Number(player?.[key]);
  return Number.isFinite(v) && v > 0 ? Math.trunc(v) : 0;
}

export function resultStats(player) {
  const counts = Object.fromEntries(JUDGEMENTS.map(j => [j.key, count(player, j.key)]));
  const total = JUDGEMENTS.reduce((sum, j) => sum + counts[j.key], 0);
  const computedScore = JUDGEMENTS.reduce((sum, j) => sum + counts[j.key] * j.points, 0);
  const score = Number.isFinite(Number(player?.score)) && player?.score !== null && player?.score !== undefined
    ? Math.trunc(Number(player.score))
    : computedScore;
  const rate = total > 0
    ? JUDGEMENTS.reduce((sum, j) => sum + counts[j.key] * j.weight, 0) / total * 100
    : 0;
  return { counts, total, score, maxScore: total * 3, rate };
}

function fmt(n) {
  return Number(n).toLocaleString('en-US');
}

function escapeMarkdown(text) {
  return String(text).replace(/([\\`*_~|])/g, '\\$1');
}

// 難易度はプレイヤーごと（マルチでは各自で選べる）。レベルは認識・保存せず、
// カード描画側がマスターデータで引くため、Embed フォールバックでは難易度のみ出す。
export function difficultyLine(player) {
  const difficulty = player?.song_difficulty
    ? String(player.song_difficulty).toUpperCase()
    : null;
  return difficulty || '難易度不明';
}

export function songLine(player) {
  const title = player?.song_title ? escapeMarkdown(player.song_title) : '曲名不明';
  return `**${title}** ・ ${difficultyLine(player)}`;
}

function difficultyColor(player) {
  const difficulty = String(player?.song_difficulty || '').toUpperCase();
  return DIFFICULTY_COLORS[difficulty] ?? DEFAULT_COLOR;
}

// 割合バー（10マス）。0でない判定は最低1マス見せる
function proportionBar(value, total) {
  if (total <= 0 || value <= 0) return '░'.repeat(10);
  const filled = Math.min(10, Math.max(1, Math.round(value / total * 10)));
  return '█'.repeat(filled) + '░'.repeat(10 - filled);
}

// 判定割合の積み上げバー（20マス、最大剰余法で配分）
function stackedBar(counts, total) {
  if (total <= 0) return '⬜'.repeat(20);
  const raw = JUDGEMENTS.map(j => counts[j.key] / total * 20);
  const cells = raw.map(v => Math.floor(v));
  let rest = 20 - cells.reduce((a, b) => a + b, 0);
  const order = raw
    .map((v, i) => ({ i, frac: v - Math.floor(v) }))
    .sort((a, b) => b.frac - a.frac);
  for (const { i } of order) {
    if (rest <= 0) break;
    cells[i] += 1;
    rest -= 1;
  }
  return JUDGEMENTS.map((j, i) => j.square.repeat(cells[i])).join('');
}

const STACKED_LEGEND = JUDGEMENTS.map(j => `${j.square}${j.label}`).join(' ');

function countsLine(counts) {
  return JUDGEMENTS.map(j => counts[j.key]).join(' - ');
}

/**
 * 1人リザルト用 Embed。
 * labeling-app/discord_edit.py の render_single_embed と同じ書式。
 */
export function buildSingleResultEmbed(player) {
  const { counts, total, score, maxScore, rate } = resultStats(player);
  const fields = JUDGEMENTS.map(j => ({
    name: j.label,
    value: `**${fmt(counts[j.key])}**（${total > 0 ? (counts[j.key] / total * 100).toFixed(1) : '0.0'}%）\n${proportionBar(counts[j.key], total)}`,
    inline: true,
  }));
  fields.push(
    { name: 'NOTES', value: `**${fmt(total)}**`, inline: true },
    {
      name: 'SCORE',
      value: `**${fmt(score)}** / ${fmt(maxScore)}\n${maxScore > 0 ? (score / maxScore * 100).toFixed(2) : '0.00'}%`,
      inline: true,
    },
    { name: 'RATE', value: `**${rate.toFixed(2)}%**\n最大 100%`, inline: true },
    { name: '\u200b', value: '\u200b', inline: true },
  );
  return {
    title: 'スコア・達成率',
    description: songLine(player),
    color: difficultyColor(player),
    fields,
  };
}

/**
 * 複数人（チーム）リザルト用 Embed。
 * 順位は従来通りスコア優先、同点は精度の重みで決め、完全同点は同率。
 */
export function buildTeamResultEmbed(players) {
  const entries = players.map((player, i) => {
    const stats = resultStats(player);
    return {
      name: player?.name || `Player_${i + 1}`,
      player,
      ...stats,
      weight: stats.counts.perfect * 1000 + stats.counts.great * 10 +
        stats.counts.good * 5 - stats.counts.bad * 100 - stats.counts.miss * 500,
    };
  });
  const ranked = [...entries].sort((a, b) =>
    b.score - a.score || b.weight - a.weight);

  let currentRank = 1;
  const fields = ranked.map((entry, i) => {
    const tied = i > 0 && entry.score === ranked[i - 1].score &&
      entry.weight === ranked[i - 1].weight;
    if (!tied) currentRank = i + 1;
    // 難易度はプレイヤーごとに各行へ出す。切断・逆引き不能（null）は表示なし。
    const difficulty = entry.player?.disconnected || !entry.player?.song_difficulty
      ? ''
      : `${String(entry.player.song_difficulty).toUpperCase()} ・ `;
    return {
      name: `${currentRank}位 ${entry.name}${tied ? '（同率）' : ''}`,
      value: `${difficulty}**${fmt(entry.score)}** ・ RATE **${entry.rate.toFixed(2)}%**\n` +
        `${countsLine(entry.counts)}\n${stackedBar(entry.counts, entry.total)}`,
      inline: false,
    };
  });

  // 曲名は共通、難易度は各自なので見出しは曲名のみ
  const titles = new Set(players.map(p => p?.song_title ?? ''));
  const title = players[0]?.song_title
    ? escapeMarkdown(players[0].song_title)
    : '曲名不明';
  return {
    title: 'スコア・達成率（チーム）',
    description: titles.size === 1 ? `**${title}**` : '複数曲',
    color: difficultyColor(players.find(p => p?.song_difficulty) || players[0]),
    fields,
    footer: { text: STACKED_LEGEND },
  };
}

/**
 * メドレー（複数曲・各1人）用 Embed。
 * 合計達成率は単純平均ではなく総ノーツ数で加重する。
 */
export function buildMedleyResultEmbed(players) {
  const totalCounts = Object.fromEntries(JUDGEMENTS.map(j => [j.key, 0]));
  for (const player of players) {
    for (const j of JUDGEMENTS) totalCounts[j.key] += count(player, j.key);
  }
  const total = resultStats({ ...totalCounts, score: undefined });
  const fields = players.map((player, i) => {
    const stats = resultStats(player);
    return {
      name: `${i + 1}曲目 ${player?.song_title ? escapeMarkdown(player.song_title) : '曲名不明'}`,
      value: `${difficultyLine(player)} ・ **${fmt(stats.score)}** / ${stats.rate.toFixed(2)}%\n` +
        `${countsLine(stats.counts)}\n${stackedBar(stats.counts, stats.total)}`,
      inline: false,
    };
  });
  return {
    title: `${players.length}曲メドレースコア`,
    description: `合計 **${fmt(total.score)}** ・ RATE **${total.rate.toFixed(2)}%**（総ノーツ加重）`,
    color: DEFAULT_COLOR,
    fields,
    footer: { text: STACKED_LEGEND },
    timestamp: new Date().toISOString(),
  };
}
