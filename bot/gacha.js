// ガチャの配分はここを正とする。Bumpガチャ側の表示・確率計算も同じ値。
// 星2: 88.5% / 星3: 8.5% / 星4(恒常): 1.8% / 星4(PU): 1.2%
const RATES = {
  star2: 0.885,
  star3: 0.085,
  constant: 0.018,
  pickup: 0.012,
};

// rand は 0 以上 100 未満。97〜98.8 が恒常、98.8 以上がPU。
function drawType(rand) {
  if (rand < 88.5) return 'star2';
  if (rand < 97) return 'star3';
  if (rand < 98.8) return 'constant';
  return 'pickup';
}

function emojiFor(type) {
  // env未設定時はテキスト表記にフォールバック（空表示にしない）。
  if (type === 'star2') return process.env.EMOJI_STAR2 || '★2';
  if (type === 'star3') return process.env.EMOJI_STAR3 || '★3';
  return process.env.EMOJI_STAR4 || '★4';
}

export const performSimpleGachaDraw = (pulls) => {
  const results = [];
  let constantCount = 0;
  let pickupCount = 0;

  for (let i = 0; i < pulls; i++) {
    const type = drawType(Math.random() * 100);
    results.push(emojiFor(type));
    if (type === 'constant') constantCount++;
    else if (type === 'pickup') pickupCount++;
  }

  return { results, constantCount, pickupCount };
};

// 10連ガチャの結果と内訳を返す関数
export function performGacha10() {
  const results = [];
  const counts = { star2: 0, star3: 0, constant: 0, pickup: 0 };

  // 1〜9回目
  for (let i = 0; i < 9; i++) {
    const type = drawType(Math.random() * 100);
    results.push(emojiFor(type));
    counts[type]++;
  }

  // 10回目。1〜9回目が全て星2なら星3以上確定
  // （星3: 97% / 星4恒常: 1.8% / 星4PU: 1.2%）。
  const rand = Math.random() * 100;
  let lastDrawType;
  if (counts.star2 === 9) {
    if (rand < 97) lastDrawType = 'star3';
    else if (rand < 98.8) lastDrawType = 'constant';
    else lastDrawType = 'pickup';
  } else {
    lastDrawType = drawType(rand);
  }
  results.push(emojiFor(lastDrawType));
  counts[lastDrawType]++;

  return {
    results,
    star2Count: counts.star2,
    star3Count: counts.star3,
    constantCount: counts.constant,
    pickupCount: counts.pickup,
    lastDrawType,
  };
}

// 100連は10連を10回分。10連ごとの星3以上確定枠もそのまま効く。
export function performGacha100() {
  const results = [];
  let star2 = 0, star3 = 0, star4Constant = 0, star4Pickup = 0;

  for (let i = 0; i < 10; i++) {
    const draw = performGacha10();
    results.push(draw.results);
    star2 += draw.star2Count;
    star3 += draw.star3Count;
    star4Constant += draw.constantCount;
    star4Pickup += draw.pickupCount;
  }

  return { results, star2, star3, star4Constant, star4Pickup };
}

// 多項分布による確率計算
export function calculateCombinationProbability(draws, lastDrawType) {
  // draws: [star2, star3, constant, pickup] (最初の9回)
  // lastDrawType: 'star2' | 'star3' | 'constant' | 'pickup'
  const n = 9;
  const [x1, x2, x3, x4] = draws;

  // 多項分布
  function factorial(n) {
    let res = 1;
    for (let i = 2; i <= n; i++) res *= i;
    return res;
  }
  const multinom = factorial(n) / (factorial(x1) * factorial(x2) * factorial(x3) * factorial(x4));
  const prob9 = multinom
    * Math.pow(RATES.star2, x1)
    * Math.pow(RATES.star3, x2)
    * Math.pow(RATES.constant, x3)
    * Math.pow(RATES.pickup, x4);

  // ラスト1枠の確率
  let probLast = 0;
  if (x1 === 9) {
    // 星2が9枚→星3以上確定（星3: 97% / 恒常: 1.8% / PU: 1.2%）
    if (lastDrawType === 'star3') probLast = 0.97;
    else if (lastDrawType === 'constant') probLast = RATES.constant;
    else if (lastDrawType === 'pickup') probLast = RATES.pickup;
  } else {
    // 通常抽選
    probLast = RATES[lastDrawType] ?? 0;
  }

  return prob9 * probLast;
}
