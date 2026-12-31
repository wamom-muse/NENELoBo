// /gacha コマンドの開催中ガチャ選択・抽選・表示。
// Bumpガチャ連動（bump-gacha.js）のカタログと抽選を共有するが、
// こちらは個人シミュレーションで、シール・天井・所持状態には触れない。
// ガチャボーナスもコマンド実行内でのみ引き継ぐ。
import {
  isCatalogFresh,
  rankActiveGachas,
  drawTen,
  drawOne,
  formatCardName,
  formatTopRate,
  rarityLabel,
} from './bump-gacha.js';
import { emojiForRarity, formatEndAtJst } from './gacha-catalog.js';
import { bigEmojiRows } from './gacha-reveal.js';
import {
  performSimpleGachaDraw,
  performGacha10,
  performGacha100,
  calculateCombinationProbability,
} from './gacha.js';

const SIMULATION_NOTE = '-# シミュレーションだよ。シールや所持状態には影響しないよ。';

// オートコンプリート候補のラベル。Discordの上限100字に収める。
export function gachaChoiceLabel(entry) {
  const suffix = `（${formatEndAtJst(entry.gacha.endAt)}まで）`;
  const prefix = `[${entry.categoryLabel}] `;
  const maxNameLength = 100 - prefix.length - suffix.length;
  const name = entry.gacha.name.length > maxNameLength
    ? `${entry.gacha.name.slice(0, Math.max(0, maxNameLength - 1))}…`
    : entry.gacha.name;
  return `${prefix}${name}${suffix}`;
}

// 開催中の対象ガチャを優先順位順に候補化する。query は部分一致フィルタ。
export function buildGachaChoices(catalog, nowMs, query = '') {
  if (!catalog || !isCatalogFresh(catalog, nowMs)) return [];
  const q = String(query ?? '').trim().toLowerCase();
  return rankActiveGachas(catalog, nowMs, [])
    .map((entry) => ({ name: gachaChoiceLabel(entry), value: String(entry.gacha.id), entry }))
    .filter(({ name, entry }) => !q
      || name.toLowerCase().includes(q)
      || entry.gacha.name.toLowerCase().includes(q))
    .slice(0, 25)
    .map(({ name, value }) => ({ name, value }));
}

// 引くガチャを決める。未指定なら優先順位トップ（Bump側と同じ選択、
// ローテーション状態は使わない）。決められない場合は reason を返す。
export function resolveGachaEntry(catalog, nowMs, requestedId) {
  if (!catalog || !isCatalogFresh(catalog, nowMs)) {
    return { entry: null, reason: 'catalog-unusable' };
  }
  const ranked = rankActiveGachas(catalog, nowMs, []);
  if (ranked.length === 0) return { entry: null, reason: 'no-active' };
  if (requestedId == null || requestedId === '') {
    return { entry: ranked[0], reason: null };
  }
  const entry = ranked.find((e) => String(e.gacha.id) === String(requestedId));
  if (!entry) return { entry: null, reason: 'not-active' };
  return { entry, reason: null };
}

const FALLBACK_NOTES = {
  'catalog-unusable': '（開催中ガチャのカタログが使えないため、固定配分の簡易ガチャで引いたよ）',
  'no-active': '（開催中の対象ガチャが無いため、固定配分の簡易ガチャで引いたよ）',
  'not-active': '（指定されたガチャは開催中じゃないため、固定配分の簡易ガチャで引いたよ）',
  'draw-failed': '（このガチャは排出構成が読めないため、固定配分の簡易ガチャで引いたよ）',
};

// 10連1チャンク分の表示材料。絵文字行は見出し記法で大きくし、
// 10連の開示演出（commands.js）でも同じ材料を使えるよう分けて返す。
function chunkParts(cards, bonusEvents = []) {
  const emojis = cards.map((card) => emojiForRarity(card.rarity));
  const detailLines = [];
  for (const card of cards) {
    if (card.rarity === 'rarity_4' || card.rarity === 'rarity_birthday') {
      detailLines.push(`${formatCardName(card)}${card.isPickup ? '（PU）' : ''}`);
    }
  }
  for (const event of bonusEvents) {
    detailLines.push(event.kind === 'pickup'
      ? '🎁 ガチャボーナス100P到達！ピックアップ確定'
      : '🎁 ガチャボーナス50P到達！星4確定');
  }
  return {
    emojis,
    detailLines,
    text: [...bigEmojiRows(emojis), ...detailLines].join('\n'),
  };
}

function linkedSummary(allCards, { bonusEligible, bonusPoints, pulls }) {
  const counts = new Map();
  let pickupCount = 0;
  for (const card of allCards) {
    counts.set(card.rarity, (counts.get(card.rarity) ?? 0) + 1);
    if (card.isPickup) pickupCount++;
  }
  const order = ['rarity_1', 'rarity_2', 'rarity_3', 'rarity_4', 'rarity_birthday'];
  const parts = order
    .filter((rarity) => counts.has(rarity))
    .map((rarity) => `${rarityLabel(rarity)}×${counts.get(rarity)}`);
  const lines = [`内訳: ${parts.join(' ')}（PU ${pickupCount}枚）`];
  if (bonusEligible && pulls >= 10) {
    lines.push(`ガチャボーナス ${bonusPoints}/100P（このコマンド内だけ引き継ぐよ）`);
  }
  lines.push(SIMULATION_NOTE);
  return lines;
}

function runLinked({ catalog, entry, pulls, random }) {
  const { gacha } = entry;
  const chunks = [];
  const allCards = [];
  let bonusPoints = 0;
  let bonusEligible = false;

  let reveal = null;
  if (pulls === 1) {
    const card = drawOne({ catalog, gacha, random });
    if (!card) return null;
    chunks.push(chunkParts([card]).text);
    allCards.push(card);
  } else {
    const tens = pulls / 10;
    for (let i = 0; i < tens; i++) {
      const draw = drawTen({ catalog, gacha, bonusPoints, random });
      if (!draw) return null;
      bonusPoints = draw.bonusPoints;
      bonusEligible = draw.bonusEligible;
      const parts = chunkParts(draw.results, draw.bonusEvents);
      chunks.push(parts.text);
      allCards.push(...draw.results);
      // 10連だけ1枚ずつ開示する材料を渡す（100連は編集が多すぎるため無し）。
      if (pulls === 10) {
        reveal = { emojis: parts.emojis, restLines: parts.detailLines };
      }
    }
  }

  return {
    mode: 'linked',
    entry,
    headerLines: [
      `🎰 [${entry.categoryLabel}] ${gacha.name}`,
      `-# ${formatTopRate(gacha)}・${formatEndAtJst(gacha.endAt)}まで`,
    ],
    chunkTexts: chunks,
    reveal,
    summaryLines: linkedSummary(allCards, { bonusEligible, bonusPoints, pulls }),
  };
}

function runFallback({ pulls, reason }) {
  const note = FALLBACK_NOTES[reason] ?? FALLBACK_NOTES['catalog-unusable'];
  const headerLines = [`🎰 簡易ガチャ${pulls}連`, `-# ${note}`];
  if (pulls === 100) {
    const { results, star2, star3, star4Constant, star4Pickup } = performGacha100();
    return {
      mode: 'fallback',
      reason,
      headerLines,
      chunkTexts: results.map((chunk) => bigEmojiRows(chunk).join('\n')),
      reveal: null,
      summaryLines: [
        `> 星2..............${star2}枚`,
        `> 星3..............${star3}枚`,
        `> 星4(恒常)...${star4Constant}枚`,
        `> 星4(PU)......${star4Pickup}枚`,
      ],
    };
  }
  if (pulls === 10) {
    const {
      results, star2Count, star3Count, constantCount, pickupCount, lastDrawType,
    } = performGacha10();
    const draws = [
      star2Count - (lastDrawType === 'star2' ? 1 : 0),
      star3Count - (lastDrawType === 'star3' ? 1 : 0),
      constantCount - (lastDrawType === 'constant' ? 1 : 0),
      pickupCount - (lastDrawType === 'pickup' ? 1 : 0),
    ];
    const percent = (calculateCombinationProbability(draws, lastDrawType) * 100).toFixed(4);
    const summaryLines = [];
    if (constantCount > 0) summaryLines.push(`恒常が${constantCount}枚出ました。`);
    if (pickupCount > 0) summaryLines.push(`ピックアップが${pickupCount}枚出ました。`);
    summaryLines.push(`🎲 この組み合わせが出る確率は約 ${percent}% です。`);
    return {
      mode: 'fallback',
      reason,
      headerLines,
      chunkTexts: [bigEmojiRows(results).join('\n')],
      reveal: { emojis: results, restLines: [] },
      summaryLines,
    };
  }
  const { results, constantCount, pickupCount } = performSimpleGachaDraw(pulls);
  const summaryLines = [];
  if (constantCount > 0) summaryLines.push(`恒常が${constantCount}枚出ました。`);
  if (pickupCount > 0) summaryLines.push(`ピックアップが${pickupCount}枚出ました。`);
  return {
    mode: 'fallback',
    reason,
    headerLines,
    chunkTexts: [bigEmojiRows(results).join('\n')],
    reveal: null,
    summaryLines,
  };
}

// /gacha 1回分の実行。カタログが使えない・指定ガチャが開催中でない等は
// エラーにせず固定配分の簡易ガチャへフォールバックする。
export function runGachaCommand({
  catalog,
  nowMs = Date.now(),
  pulls,
  requestedId = null,
  random = Math.random,
}) {
  const { entry, reason } = resolveGachaEntry(catalog, nowMs, requestedId);
  if (!entry) return runFallback({ pulls, reason });
  const linked = runLinked({ catalog, entry, pulls, random });
  if (!linked) return runFallback({ pulls, reason: 'draw-failed' });
  return linked;
}
