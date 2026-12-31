// Bumpガチャのプロセカ連動ロジック（2027年シーズンから）。
// Discordにもファイルにも依存しない純粋ロジックとして切り出し、
// フィクスチャでテストできるようにしている。配線と表示は BumpNotice.js。
//
// カタログは assetdata-downloader がマスターデータから切り出して
// /app/assets/gacha-catalog.json に置く軽量JSON:
// {
//   version: 1,
//   generatedAt: <ms>,
//   cards: [{ id, rarity, prefix, characterId, supplyType, releaseAt }],
//   characters: { "<id>": "名前" },
//   gachas: [{ id, name, startAt, endAt, rates: { rarity_4: 3, ... },
//              pickupCardIds: [], details: [{ cardId, weight }],
//              behaviors: [{ type, costResourceType, costResourceQuantity }] }],
//   everInGachaCardIds: []
// }
// 実マスターデータのフィールド名の揺れは downloader 側で吸収し、
// ここでは欠落があっても落ちない防御的な解釈をする。

export const CATALOG_MAX_AGE_MS = 48 * 60 * 60 * 1000;
export const CEILING_SEALS = 300;
export const HALF_CEILING_SEALS = 200;
export const CEILING_TICKETS = 10;
export const MAX_TICKETS_PER_GACHA = 10;
export const FRAGMENTS_PER_SEAL = 5;
// バースデーガチャの天井はシール100枚（券は使用不可）。
export const BIRTHDAY_CEILING_SEALS = 100;

// 被りカードの控え室変換レート。
export function duplicateReward(card) {
  if (!card) return { fragments: 0, crystals: 0 };
  if (card.rarity === 'rarity_birthday' || card.supplyType === 'birthday') {
    return { fragments: 1000, crystals: 0 };
  }
  switch (card.rarity) {
    case 'rarity_1': return { fragments: 1, crystals: 0 };
    case 'rarity_2': return { fragments: 5, crystals: 0 };
    case 'rarity_3': return { fragments: 50, crystals: 0 };
    case 'rarity_4': return { fragments: 0, crystals: 1 };
    default: return { fragments: 0, crystals: 0 };
  }
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function asNumber(value, fallback = null) {
  const n = typeof value === 'string' ? Number(value) : value;
  return typeof n === 'number' && Number.isFinite(n) ? n : fallback;
}

// 生カタログJSONを bot が使いやすい形に正規化する。
// 壊れていたら null（呼び出し側は絵文字抽選へフォールバックする）。
export function normalizeCatalog(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const cardsById = new Map();
  for (const card of asArray(raw.cards)) {
    const id = asNumber(card?.id);
    if (id === null) continue;
    cardsById.set(id, {
      id,
      rarity: typeof card.rarity === 'string' ? card.rarity : 'rarity_2',
      prefix: typeof card.prefix === 'string' ? card.prefix : '',
      characterId: asNumber(card.characterId),
      supplyType: typeof card.supplyType === 'string' ? card.supplyType : 'normal',
      releaseAt: asNumber(card.releaseAt),
    });
  }
  if (cardsById.size === 0) return null;

  const characters = {};
  if (raw.characters && typeof raw.characters === 'object') {
    for (const [id, name] of Object.entries(raw.characters)) {
      if (typeof name === 'string' && name) characters[id] = name;
    }
  }

  const gachas = [];
  for (const gacha of asArray(raw.gachas)) {
    const id = asNumber(gacha?.id);
    const startAt = asNumber(gacha?.startAt);
    const endAt = asNumber(gacha?.endAt);
    if (id === null || startAt === null || endAt === null) continue;
    const rates = {};
    if (gacha.rates && typeof gacha.rates === 'object') {
      for (const [rarity, rate] of Object.entries(gacha.rates)) {
        const n = asNumber(rate);
        if (n !== null && n > 0) rates[rarity] = n;
      }
    }
    const details = [];
    for (const detail of asArray(gacha.details)) {
      const cardId = asNumber(detail?.cardId);
      const weight = asNumber(detail?.weight);
      if (cardId !== null && weight !== null && weight > 0 && cardsById.has(cardId)) {
        details.push({ cardId, weight });
      }
    }
    gachas.push({
      id,
      name: typeof gacha.name === 'string' && gacha.name ? gacha.name : `ガチャ${id}`,
      gachaType: typeof gacha.gachaType === 'string' ? gacha.gachaType : '',
      startAt,
      endAt,
      rates,
      pickupCardIds: asArray(gacha.pickupCardIds)
        .map((v) => asNumber(v))
        .filter((v) => v !== null && cardsById.has(v)),
      details,
      behaviors: asArray(gacha.behaviors).map((b) => ({
        type: typeof b?.type === 'string' ? b.type : '',
        costResourceType: typeof b?.costResourceType === 'string' ? b.costResourceType : '',
        costResourceQuantity: asNumber(b?.costResourceQuantity),
      })),
    });
  }

  const everInGachaCardIds = new Set(
    asArray(raw.everInGachaCardIds).map((v) => asNumber(v)).filter((v) => v !== null),
  );
  // ever集合が空なら、手元のガチャ詳細から補う（分母が0になるよりまし）。
  if (everInGachaCardIds.size === 0) {
    for (const gacha of gachas) {
      for (const detail of gacha.details) everInGachaCardIds.add(detail.cardId);
    }
  }

  return {
    generatedAt: asNumber(raw.generatedAt),
    cardsById,
    characters,
    gachas,
    everInGachaCardIds,
  };
}

export function isCatalogFresh(catalog, nowMs, maxAgeMs = CATALOG_MAX_AGE_MS) {
  if (!catalog || catalog.generatedAt === null) return false;
  const age = nowMs - catalog.generatedAt;
  return age >= -60 * 60 * 1000 && age <= maxAgeMs;
}

// 「[100回限定]…育成応援プライズガチャ」のような○回限定ガチャは
// ガチャシール券が使えず、シールから券への交換もできないため対象外
// （オーナーがデバッグ実機で確認、2026-12-24）。
const EXCLUDED_NAME_PATTERN = /セレクト|確定ガチャ|おまけ付き|ハピネスパッケージ|\d+回限定/i;

function isBirthdayCard(card) {
  return card?.rarity === 'rarity_birthday' || card?.supplyType === 'birthday';
}

// PUが全てバースデーカードならバースデーガチャ。対象キャラIDを返す。
// バースデーでなければ null。
export function birthdayCharacterId(gacha, catalog) {
  const pickupCards = gacha.pickupCardIds
    .map((id) => catalog.cardsById.get(id))
    .filter(Boolean);
  if (pickupCards.length === 0) return null;
  if (!pickupCards.every(isBirthdayCard)) return null;
  return pickupCards[0].characterId ?? null;
}

// そのキャラのバースデーカード全部（歴代含む）。releaseAt が
// limitMs より未来のもの（未実装の来年分など）は除く。
function birthdayCardsOf(catalog, characterId, limitMs) {
  return [...catalog.cardsById.values()]
    .filter((c) => c.characterId === characterId && isBirthdayCard(c)
      && (c.releaseAt === null || c.releaseAt <= limitMs))
    .sort((a, b) => (b.releaseAt ?? 0) - (a.releaseAt ?? 0)); // 最新優先
}

// 対象ガチャか: クリスタル3000の10連があるイベント系とバースデー。
// 有償確定・セレクト系・○回限定は除外する。
export function isTargetGacha(gacha, catalog) {
  if (!gacha || gacha.pickupCardIds.length === 0 || gacha.details.length === 0) return false;
  if (Object.keys(gacha.rates).length === 0) return false;
  if (EXCLUDED_NAME_PATTERN.test(gacha.name)) return false;
  const pickupCards = gacha.pickupCardIds.map((id) => catalog.cardsById.get(id)).filter(Boolean);
  if (pickupCards.length === 0) return false;
  // バースデーガチャは behavior の形が実データで未検証のため、
  // 10連 behavior の有無では弾かない（名前とPUで判定済み）。
  if (birthdayCharacterId(gacha, catalog) !== null) return true;
  // 10連（クリスタル3000）の behavior があること。
  // behavior 情報が無いカタログでは名前とPUで判断して通す。
  if (gacha.behaviors.length > 0) {
    const hasTenPull = gacha.behaviors.some((b) =>
      b.costResourceQuantity === 3000
      && (b.costResourceType === 'jewel' || b.costResourceType === ''));
    if (!hasTenPull) return false;
  }
  return true;
}

// 新規カードはガチャ開始とほぼ同時に実装される（releaseAt ≒ startAt）。
// 復刻ガチャのPUは数か月前に実装済みなので、開始3日前以降に実装された
// PUが1枚でもあれば「新規」とみなす。マスターデータの事前登録で
// releaseAt が開始より少し前にずれる場合を吸収するための幅。
const NEW_CARD_RELEASE_WINDOW_MS = 3 * 24 * 60 * 60 * 1000;

function isNewGacha(gacha, pickupCards) {
  const releaseAts = pickupCards
    .map((c) => c.releaseAt)
    .filter((v) => typeof v === 'number' && Number.isFinite(v));
  if (releaseAts.length === 0) {
    // releaseAt が取れないカタログでは名前の「復刻」表記で補助判定する。
    return !/復刻/.test(gacha.name);
  }
  return releaseAts.some((v) => v >= gacha.startAt - NEW_CARD_RELEASE_WINDOW_MS);
}

// 開催中ガチャの優先順位（オーナー決定 2026-12-24）。
// フェスは限定より希少で期間も短いため最優先。バースデーは
// 1週間限定で次回まで1年空くためフェスの次。恒常の新規カードは
// 後からでもプールに残るので、期間を逃すと取れない限定系より後。
// 未所持PUが無いガチャは順位に入らず「その他」扱い。
const GACHA_PRIORITY = {
  fes: { priority: 1, label: 'フェス限定' },
  birthday: { priority: 2, label: 'バースデー' },
  newLimited: { priority: 3, label: '新規限定' },
  revivalLimited: { priority: 4, label: '復刻限定' },
  newNormal: { priority: 5, label: '新規恒常' },
  other: { priority: 6, label: 'その他' },
};

function categorizeGacha(gacha, catalog, ownedSet, nowMs) {
  const pickupCards = gacha.pickupCardIds
    .map((id) => catalog.cardsById.get(id))
    .filter(Boolean);
  const characterId = birthdayCharacterId(gacha, catalog);
  const isBirthday = characterId !== null;
  // バースデーは歴代カード全部が交換対象なので、未所持数はその総数で数える。
  const targetCards = isBirthday
    ? birthdayCardsOf(catalog, characterId, nowMs)
    : pickupCards;
  const unownedPickupCount = targetCards.filter((c) => !ownedSet.has(c.id)).length;
  const isFes = (gacha.rates.rarity_4 ?? 0) > 3.5;
  const isLimited = pickupCards.some((c) => c.supplyType !== 'normal');
  const isNew = isNewGacha(gacha, pickupCards);
  const pickupReleaseAt = Math.max(
    ...pickupCards.map((c) => c.releaseAt ?? 0),
    0,
  );

  let category = 'other';
  if (unownedPickupCount > 0) {
    if (isFes) category = 'fes';
    else if (isBirthday) category = 'birthday';
    else if (isLimited && isNew) category = 'newLimited';
    else if (isLimited) category = 'revivalLimited';
    else if (isNew) category = 'newNormal';
  }
  const { priority, label } = GACHA_PRIORITY[category];
  return {
    gacha,
    category,
    categoryLabel: label,
    priority,
    unownedPickupCount,
    pickupCount: targetCards.length,
    isFes,
    isBirthday,
    characterId,
    pickupReleaseAt,
    isLimited,
    isNew,
    // バースデーのフェーズ判定用（rankActiveGachas で確定させる）。
    birthdayCards: isBirthday ? targetCards : null,
    birthdayPhase: null,
  };
}

// 同じキャラのバースデーガチャ群（最新版＋メモリーズ同時開催）から
// 候補を1つ選ぶ。実物の進め方（オーナー説明 2026-12-24）に合わせ、
// 最新メンバー未所持なら最新版、最新を取ったらメモリーズで歴代を
// 全員取るまで、というフェーズ制にする。全員所持なら降格済み
// （categorizeGacha で category='other'）の最新版を候補に残す。
function pickBirthdayCandidate(entries, ownedSet) {
  const cards = entries[0].birthdayCards ?? [];
  const latestCard = cards[0] ?? null;
  const unowned = cards.filter((c) => !ownedSet.has(c.id));
  const latestEntry = entries.find(
    (e) => latestCard && e.gacha.pickupCardIds.includes(latestCard.id),
  ) ?? [...entries].sort((a, b) => b.pickupReleaseAt - a.pickupReleaseAt
    || b.gacha.startAt - a.gacha.startAt)[0];
  const memoriesEntry = entries
    .filter((e) => e !== latestEntry)
    .sort((a, b) => Number(/メモリーズ|Memories/i.test(b.gacha.name))
      - Number(/メモリーズ|Memories/i.test(a.gacha.name))
      || b.pickupReleaseAt - a.pickupReleaseAt
      || b.gacha.startAt - a.gacha.startAt)[0] ?? null;

  let candidate;
  let phase = null;
  if (latestCard && !ownedSet.has(latestCard.id) && entries.includes(latestEntry)
    && latestEntry.gacha.pickupCardIds.includes(latestCard.id)) {
    candidate = latestEntry;
    phase = 'latest';
  } else if (unowned.length > 0) {
    candidate = memoriesEntry ?? latestEntry;
    phase = 'memories';
  } else {
    candidate = latestEntry;
  }
  candidate.birthdayPhase = phase;
  if (candidate.category === 'birthday') {
    candidate.categoryLabel = phase === 'memories' ? 'バースデーメモリーズ' : 'バースデー';
  }
  return candidate;
}

// 開催中の対象ガチャを優先順位順に並べる。同順位内は終了が早い順。
// ownedCardIds は所持カードIDの配列または Set（未指定なら未所持扱い）。
export function rankActiveGachas(catalog, nowMs, ownedCardIds = []) {
  if (!catalog) return [];
  const ownedSet = ownedCardIds instanceof Set ? ownedCardIds : new Set(ownedCardIds);
  const categorized = catalog.gachas
    .filter((g) => g.startAt <= nowMs && nowMs < g.endAt && isTargetGacha(g, catalog))
    .map((g) => categorizeGacha(g, catalog, ownedSet, nowMs));
  // 同じキャラのバースデーは最新版とメモリーズが同時開催される。
  // フェーズ（最新未所持か、歴代回収中か）で候補を1つに絞る。
  // シールはキャラ単位で共通、天井交換は歴代カード全部が対象。
  const deduped = [];
  const birthdayByCharacter = new Map();
  for (const entry of categorized) {
    if (!entry.isBirthday) {
      deduped.push(entry);
      continue;
    }
    const group = birthdayByCharacter.get(entry.characterId) ?? [];
    group.push(entry);
    birthdayByCharacter.set(entry.characterId, group);
  }
  for (const group of birthdayByCharacter.values()) {
    deduped.push(pickBirthdayCandidate(group, ownedSet));
  }
  return deduped
    .sort((a, b) => a.priority - b.priority
      || a.gacha.endAt - b.gacha.endAt
      || b.gacha.startAt - a.gacha.startAt
      || a.gacha.id - b.gacha.id);
}

// ローテーション用の同一性キー。バースデーは最新版↔メモリーズで
// ガチャが替わっても同じキャラとして扱う。
export function rotationKeyOf(entry) {
  if (!entry) return null;
  return entry.isBirthday ? `birthday:${entry.characterId}` : String(entry.gacha.id);
}

// 最上位階層に同レベルのガチャが複数ある場合、Bumpごとに順番に引く
// （バースデー2キャラ、復刻限定の複数同時開催など。オーナー指定
// 2026-12-24）。前回引いたガチャが最上位階層に残っていればその次、
// 無ければ（階層が変わった・終了・降格）先頭から。
export function pickRotationEntry(ranked, lastDrawnGachaKey = null) {
  if (!ranked || ranked.length === 0) return null;
  const topPriority = ranked[0].priority;
  const topTier = ranked.filter((e) => e.priority === topPriority);
  const lastIndex = topTier.findIndex((e) => rotationKeyOf(e) === lastDrawnGachaKey);
  if (lastIndex === -1) return topTier[0];
  return topTier[(lastIndex + 1) % topTier.length];
}

// 開催中の対象ガチャを1つ選ぶ。複数開催時は rankActiveGachas の順位と
// ローテーション（lastDrawnGachaKey）で決める。
export function selectActiveGacha(catalog, nowMs, ownedCardIds = [], lastDrawnGachaKey = null) {
  return pickRotationEntry(
    rankActiveGachas(catalog, nowMs, ownedCardIds),
    lastDrawnGachaKey,
  )?.gacha ?? null;
}

// ガチャの種別判定。
// - ticketType: シール券の色。PUに恒常以外が混ざる/フェスは limited（ピンク）。
//   バースデーは券が使えないため 'birthday'。
// - bonusEligible: ガチャボーナス対象か。PU全て恒常かつ星4率3%の恒常ガチャのみ。
export function classifyGacha(gacha, catalog) {
  const pickupCards = gacha.pickupCardIds.map((id) => catalog.cardsById.get(id)).filter(Boolean);
  const characterId = birthdayCharacterId(gacha, catalog);
  const isBirthday = characterId !== null;
  const allNormalPickup = pickupCards.length > 0
    && pickupCards.every((c) => c.supplyType === 'normal' && c.rarity === 'rarity_4');
  const star4Rate = gacha.rates.rarity_4 ?? 0;
  const isFesRate = star4Rate > 3.5;
  return {
    ticketType: isBirthday
      ? 'birthday'
      : (allNormalPickup && !isFesRate ? 'normal' : 'limited'),
    bonusEligible: allNormalPickup && Math.abs(star4Rate - 3) < 0.5,
    star4Rate,
    isBirthday,
    characterId,
  };
}

// ヘッダー表示用の最高レアリティ排出率（バースデーは星4が出ない）。
export function formatTopRate(gacha) {
  if ((gacha.rates.rarity_birthday ?? 0) > 0) {
    return `バースデー率${gacha.rates.rarity_birthday}%`;
  }
  return `星4率${gacha.rates.rarity_4 ?? '?'}%`;
}

function weightedPick(items, random) {
  const total = items.reduce((sum, item) => sum + item.weight, 0);
  if (total <= 0) return null;
  let roll = random() * total;
  for (const item of items) {
    roll -= item.weight;
    if (roll < 0) return item;
  }
  return items[items.length - 1];
}

function uniformPick(items, random) {
  if (items.length === 0) return null;
  return items[Math.min(items.length - 1, Math.floor(random() * items.length))];
}

function rollRarity(rates, random) {
  const entries = Object.entries(rates).filter(([, rate]) => rate > 0);
  const total = entries.reduce((sum, [, rate]) => sum + rate, 0);
  if (total <= 0) return null;
  let roll = random() * total;
  for (const [rarity, rate] of entries) {
    roll -= rate;
    if (roll < 0) return rarity;
  }
  return entries[entries.length - 1][0];
}

function describeCard(catalog, cardId, pickupSet) {
  const card = catalog.cardsById.get(cardId);
  if (!card) return null;
  return {
    cardId,
    rarity: card.rarity,
    prefix: card.prefix,
    supplyType: card.supplyType,
    characterName: catalog.characters[String(card.characterId)] ?? '',
    isPickup: pickupSet.has(cardId),
  };
}

// 抽選プール（レアリティ別の排出詳細・星4カード一覧・最高レアリティ）。
// 排出できない構成なら null。
function buildDrawPool(catalog, gacha, random) {
  const pickupSet = new Set(gacha.pickupCardIds);
  const detailsByRarity = new Map();
  const star4CardIds = [];
  for (const detail of gacha.details) {
    const card = catalog.cardsById.get(detail.cardId);
    if (!card) continue;
    if (!detailsByRarity.has(card.rarity)) detailsByRarity.set(card.rarity, []);
    detailsByRarity.get(card.rarity).push(detail);
    if (card.rarity === 'rarity_4' && !star4CardIds.includes(detail.cardId)) {
      star4CardIds.push(detail.cardId);
    }
  }
  // バースデーガチャは星4が出ず、代わりにバースデーレアリティが出る。
  const topRarity = (gacha.rates.rarity_birthday ?? 0) > 0
    ? 'rarity_birthday'
    : 'rarity_4';
  if (star4CardIds.length === 0 && !detailsByRarity.has(topRarity)) return null;

  const pickByRarity = (rarity) => {
    const pool = detailsByRarity.get(rarity);
    if (!pool || pool.length === 0) return null;
    const picked = weightedPick(pool, random);
    return picked ? describeCard(catalog, picked.cardId, pickupSet) : null;
  };
  return { pickupSet, star4CardIds, topRarity, pickByRarity };
}

// rates 通りに1枠引く。そのレアリティの排出が無い構成では
// 星2→星3→星4→バースデーの順に逃がす。
function drawSlot(pool, gacha, random) {
  const rarity = rollRarity(gacha.rates, random);
  let card = rarity ? pool.pickByRarity(rarity) : null;
  if (!card) {
    for (const fallback of ['rarity_2', 'rarity_3', 'rarity_4', 'rarity_birthday']) {
      card = pool.pickByRarity(fallback);
      if (card) break;
    }
  }
  return card;
}

// 開催中ガチャで単発を引く（星3以上確定枠なし、ボーナスなし）。
// 排出できない構成なら null（フォールバック用）。
export function drawOne({ catalog, gacha, random = Math.random }) {
  const pool = buildDrawPool(catalog, gacha, random);
  if (!pool) return null;
  return drawSlot(pool, gacha, random);
}

// 開催中ガチャで10連を引く。
// - レアリティは rates、カードは details の weight で選ぶ
// - ラスト1枠は星3以上確定（星4率はそのまま、残りは星3）
// - ガチャボーナス対象なら1回0.5P、50P到達枠で星4確定、
//   100P到達枠でPU確定して0にリセット
// 排出できない構成なら null（フォールバック用）。
export function drawTen({ catalog, gacha, bonusPoints = 0, random = Math.random }) {
  const { bonusEligible } = classifyGacha(gacha, catalog);
  const pool = buildDrawPool(catalog, gacha, random);
  if (!pool) return null;
  const { pickupSet, star4CardIds, topRarity, pickByRarity } = pool;

  const results = [];
  const bonusEvents = [];
  let points = bonusEligible ? bonusPoints : 0;

  for (let i = 0; i < 10; i++) {
    let card = null;
    if (bonusEligible) {
      points += 0.5;
      if (points >= 100) {
        const cardId = uniformPick(gacha.pickupCardIds, random);
        card = cardId !== null ? describeCard(catalog, cardId, pickupSet) : null;
        bonusEvents.push({ index: i, kind: 'pickup' });
        points = 0;
      } else if (points === 50) {
        const cardId = uniformPick(star4CardIds, random);
        card = cardId !== null ? describeCard(catalog, cardId, pickupSet) : null;
        bonusEvents.push({ index: i, kind: 'star4' });
      }
    }
    if (!card) {
      if (i === 9) {
        // 星3以上確定枠（バースデーガチャではバースデー率で判定）
        const topRate = gacha.rates[topRarity] ?? 3;
        const rarity = random() * 100 < topRate ? topRarity : 'rarity_3';
        card = pickByRarity(rarity);
        if (!card) {
          for (const fallback of ['rarity_2', 'rarity_3', 'rarity_4', 'rarity_birthday']) {
            card = pickByRarity(fallback);
            if (card) break;
          }
        }
      } else {
        card = drawSlot(pool, gacha, random);
      }
    }
    if (!card) return null;
    results.push(card);
  }

  return { results, bonusPoints: points, bonusEvents, bonusEligible };
}

// --- 状態 ---

export function createSeasonState() {
  return {
    version: 2,
    count: 0,
    star1Total: 0,
    star2Total: 0,
    star3Total: 0,
    star4Total: 0,
    star4ConstantTotal: 0,
    star4PickupTotal: 0,
    birthdayTotal: 0,
    ownedCardIds: [],
    fragments: 0,
    crystals: 0,
    tickets: { normal: 0, limited: 0 },
    // gachaId -> { name, endAt, ticketType, seals, bonusPoints,
    //              convertedTickets, pickupCards: [{ cardId, supplyType }] }
    // バースデーはキャラ単位でシール共通のためキーは `birthday:<characterId>`、
    // kind: 'birthday' と characterId を持ち、pickupCards は歴代カード全部。
    gachaSeals: {},
    // 同レベル複数ガチャのローテーション用。前回引いたガチャのキー
    // （rotationKeyOf 参照。バースデーは `birthday:<characterId>`）。
    lastDrawnGachaKey: null,
  };
}

// 保存済み状態を新スキーマとして読める形に整える。
// 旧スキーマ（versionなし）は累計だけ引き継いで新フィールドを補う。
export function normalizeSeasonState(raw) {
  const state = createSeasonState();
  if (!raw || typeof raw !== 'object') return state;
  for (const key of [
    'count', 'star1Total', 'star2Total', 'star3Total',
    'star4Total', 'star4ConstantTotal', 'star4PickupTotal', 'birthdayTotal',
    'fragments', 'crystals',
  ]) {
    const n = asNumber(raw[key]);
    if (n !== null) state[key] = n;
  }
  if (state.star4Total === 0) {
    state.star4Total = state.star4ConstantTotal + state.star4PickupTotal;
  }
  state.ownedCardIds = [...new Set(
    asArray(raw.ownedCardIds).map((v) => asNumber(v)).filter((v) => v !== null),
  )];
  state.lastDrawnGachaKey = typeof raw.lastDrawnGachaKey === 'string'
    ? raw.lastDrawnGachaKey
    : null;
  if (raw.tickets && typeof raw.tickets === 'object') {
    state.tickets.normal = asNumber(raw.tickets.normal, 0);
    state.tickets.limited = asNumber(raw.tickets.limited, 0);
  }
  if (raw.gachaSeals && typeof raw.gachaSeals === 'object') {
    for (const [gachaId, entry] of Object.entries(raw.gachaSeals)) {
      if (!entry || typeof entry !== 'object') continue;
      state.gachaSeals[gachaId] = {
        name: typeof entry.name === 'string' ? entry.name : `ガチャ${gachaId}`,
        endAt: asNumber(entry.endAt, 0),
        kind: entry.kind === 'birthday' ? 'birthday' : 'normal',
        characterId: asNumber(entry.characterId),
        ticketType: ['limited', 'birthday'].includes(entry.ticketType)
          ? entry.ticketType
          : 'normal',
        seals: asNumber(entry.seals, 0),
        bonusPoints: asNumber(entry.bonusPoints, 0),
        convertedTickets: asNumber(entry.convertedTickets, 0),
        pickupCards: asArray(entry.pickupCards)
          .map((c) => ({
            cardId: asNumber(c?.cardId),
            supplyType: typeof c?.supplyType === 'string' ? c.supplyType : 'normal',
          }))
          .filter((c) => c.cardId !== null),
      };
    }
  }
  return state;
}

function addToTotals(state, card) {
  switch (card.rarity) {
    case 'rarity_1': state.star1Total++; break;
    case 'rarity_2': state.star2Total++; break;
    case 'rarity_3': state.star3Total++; break;
    case 'rarity_4':
      state.star4Total++;
      if (card.isPickup) state.star4PickupTotal++;
      else state.star4ConstantTotal++;
      break;
    case 'rarity_birthday':
      state.birthdayTotal++;
      break;
    default:
      // 未知のレアリティは星4枠として数える。
      state.star4Total++;
      if (card.isPickup) state.star4PickupTotal++;
      else state.star4ConstantTotal++;
      break;
  }
}

// 抽選結果を状態へ反映する。新規は所持へ、被りはカケラ/純結晶へ。
// results の各要素に isNew を付け、増加分を返す。
export function applyDrawResults(state, results) {
  const owned = new Set(state.ownedCardIds);
  let fragmentsGained = 0;
  let crystalsGained = 0;
  const newCards = [];
  for (const card of results) {
    addToTotals(state, card);
    if (owned.has(card.cardId)) {
      card.isNew = false;
      const reward = duplicateReward(card);
      fragmentsGained += reward.fragments;
      crystalsGained += reward.crystals;
    } else {
      card.isNew = true;
      owned.add(card.cardId);
      newCards.push(card);
    }
  }
  state.ownedCardIds = [...owned];
  state.fragments += fragmentsGained;
  state.crystals += crystalsGained;
  return { newCards, fragmentsGained, crystalsGained };
}

// シール残高エントリを用意して返す（ガチャ情報は最新で上書き）。
// バースデーは同じキャラの歴代ガチャでシール共通のため、
// キャラ単位のキーにし、交換対象は歴代バースデーカード全部。
export function ensureSealEntry(state, gacha, catalog) {
  const { ticketType, isBirthday, characterId } = classifyGacha(gacha, catalog);
  const key = isBirthday ? `birthday:${characterId}` : String(gacha.id);
  const existing = state.gachaSeals[key];
  const entry = existing ?? {
    name: gacha.name,
    endAt: gacha.endAt,
    kind: isBirthday ? 'birthday' : 'normal',
    characterId: isBirthday ? characterId : null,
    ticketType,
    seals: 0,
    bonusPoints: 0,
    convertedTickets: 0,
    pickupCards: [],
  };
  entry.name = gacha.name;
  entry.endAt = gacha.endAt;
  entry.kind = isBirthday ? 'birthday' : 'normal';
  entry.characterId = isBirthday ? characterId : null;
  entry.ticketType = ticketType;
  entry.pickupCards = isBirthday
    ? birthdayCardsOf(catalog, characterId, gacha.endAt).map((card) => ({
      cardId: card.id,
      supplyType: card.supplyType,
    }))
    : gacha.pickupCardIds.map((cardId) => ({
      cardId,
      supplyType: catalog.cardsById.get(cardId)?.supplyType ?? 'normal',
    }));
  state.gachaSeals[key] = entry;
  return entry;
}

// バースデーシールの天井交換。シール100枚ごとに未所持カードと交換する
// （最新優先、券は使えない）。交換したカードの配列を返す。
// owned は呼び出し側と共有する Set で、state.ownedCardIds への反映も行う。
function exchangeBirthdayEntry(state, entry, owned, catalog) {
  const exchanged = [];
  const unownedPickups = () => entry.pickupCards.filter((c) => !owned.has(c.cardId));
  while (entry.seals >= BIRTHDAY_CEILING_SEALS) {
    const target = unownedPickups()[0];
    if (!target) break;
    entry.seals -= BIRTHDAY_CEILING_SEALS;
    owned.add(target.cardId);
    const card = catalog?.cardsById.get(target.cardId);
    exchanged.push({
      cardId: target.cardId,
      rarity: card?.rarity ?? 'rarity_birthday',
      prefix: card?.prefix ?? '',
      supplyType: target.supplyType,
      characterName: card ? (catalog.characters[String(card.characterId)] ?? '') : '',
      isPickup: true,
      isNew: true,
    });
    state.birthdayTotal++;
  }
  if (exchanged.length > 0) {
    state.ownedCardIds = [...owned];
  }
  return exchanged;
}

// バースデー天井の即時交換。実物は最新版100連で引けなくなり、
// シール100枚で最新メンバーと交換してからメモリーズへ移る流れのため、
// ガチャ終了後の精算を待たず、100枚到達時点で交換する
// （オーナー説明 2026-12-24）。抽選前と抽選後の両方で呼ぶ想定で、
// 交換済み分はシールが減るため二重交換にはならない。
// 戻り値は表示用イベントの配列（精算イベントと同形、immediate: true）。
export function exchangeBirthdaySeals(state, catalog = null) {
  const events = [];
  const owned = new Set(state.ownedCardIds);
  for (const [gachaId, entry] of Object.entries(state.gachaSeals)) {
    if (entry.kind !== 'birthday' || entry.seals < BIRTHDAY_CEILING_SEALS) continue;
    // カタログがあれば交換対象を歴代カード全部（最新優先）に更新する。
    if (catalog && entry.characterId !== null) {
      entry.pickupCards = birthdayCardsOf(catalog, entry.characterId, entry.endAt)
        .map((card) => ({ cardId: card.id, supplyType: card.supplyType }));
    }
    const exchanged = exchangeBirthdayEntry(state, entry, owned, catalog);
    if (exchanged.length === 0) continue;
    events.push({
      gachaId,
      gachaName: entry.name,
      ticketType: entry.ticketType,
      exchanged,
      ticketsUsed: { normal: 0, limited: 0 },
      ticketsGained: 0,
      fragmentsGained: 0,
      immediate: true,
    });
  }
  return events;
}

// 終了したガチャのシールを精算する。
// 天井交換（300枚 / 200枚+券10枚）→ 券へ変換（最大10枚）→ カケラ化。
// 交換で得たカードは所持へ入り、星4累計にも数える。
// 戻り値は表示用イベントの配列。catalog があればカード名解決に使う
// （無くても状態のスナップショットだけで精算できる）。
export function settleEndedGachas(state, nowMs, catalog = null) {
  const events = [];
  const owned = new Set(state.ownedCardIds);

  for (const [gachaId, entry] of Object.entries(state.gachaSeals)) {
    if (!(entry.endAt > 0 && entry.endAt <= nowMs)) continue;

    const exchanged = [];
    let ticketsUsed = { normal: 0, limited: 0 };

    const unownedPickups = () => entry.pickupCards.filter((c) => !owned.has(c.cardId));

    if (entry.kind === 'birthday') {
      // バースデー: シール100枚ごとに未所持カードと交換（券は使えない）。
      // 即時交換（exchangeBirthdaySeals）で交換済みの分はシールが
      // 減っているため、ここでは取りこぼし分だけが対象になる。
      // 余ったシールは券化せず想いのカケラへ。
      exchanged.push(...exchangeBirthdayEntry(state, entry, owned, catalog));
      const fragmentsGained = entry.seals * FRAGMENTS_PER_SEAL;
      state.fragments += fragmentsGained;
      events.push({
        gachaId,
        gachaName: entry.name,
        ticketType: entry.ticketType,
        exchanged,
        ticketsUsed,
        ticketsGained: 0,
        fragmentsGained,
      });
      delete state.gachaSeals[gachaId];
      continue;
    }

    // a/b. 天井交換。未所持PUがいる間、払える限り繰り返す。
    for (;;) {
      const target = unownedPickups()[0];
      if (!target) break;
      if (entry.seals >= CEILING_SEALS) {
        entry.seals -= CEILING_SEALS;
      } else if (entry.seals >= HALF_CEILING_SEALS) {
        // 限定カードはピンク券のみ。恒常カードはピンク優先で緑も可（混用不可）。
        const usableTypes = target.supplyType === 'normal'
          ? ['limited', 'normal']
          : ['limited'];
        const ticketType = usableTypes.find((t) => state.tickets[t] >= CEILING_TICKETS);
        if (!ticketType) break;
        entry.seals -= HALF_CEILING_SEALS;
        state.tickets[ticketType] -= CEILING_TICKETS;
        ticketsUsed[ticketType] += CEILING_TICKETS;
      } else {
        break;
      }
      owned.add(target.cardId);
      const card = catalog?.cardsById.get(target.cardId);
      exchanged.push({
        cardId: target.cardId,
        rarity: card?.rarity ?? 'rarity_4',
        prefix: card?.prefix ?? '',
        supplyType: target.supplyType,
        characterName: card ? (catalog.characters[String(card.characterId)] ?? '') : '',
        isPickup: true,
        isNew: true,
      });
      state.star4Total++;
      state.star4PickupTotal++;
    }

    // c. 余ったシールを券へ変換（1ガチャにつき最大10枚）。
    const convertible = Math.max(0, MAX_TICKETS_PER_GACHA - entry.convertedTickets);
    const ticketsGained = Math.min(convertible, Math.floor(entry.seals / 10));
    entry.seals -= ticketsGained * 10;
    entry.convertedTickets += ticketsGained;
    state.tickets[entry.ticketType] += ticketsGained;

    // d. 残りは想いのカケラへ。
    const fragmentsGained = entry.seals * FRAGMENTS_PER_SEAL;
    state.fragments += fragmentsGained;

    events.push({
      gachaId,
      gachaName: entry.name,
      ticketType: entry.ticketType,
      exchanged,
      ticketsUsed,
      ticketsGained,
      fragmentsGained,
    });
    delete state.gachaSeals[gachaId];
  }

  state.ownedCardIds = [...owned];
  return events;
}

// 収集率。分母は実装済み（releaseAt<=now）かつ排出実績のあるカード。
export function collectionStats(state, catalog, nowMs) {
  const owned = new Set(state.ownedCardIds);
  const categories = {
    total: { owned: 0, denominator: 0 },
    star4: { owned: 0, denominator: 0 },
    normalStar4: { owned: 0, denominator: 0 },
    limitedStar4: { owned: 0, denominator: 0 },
    birthday: { owned: 0, denominator: 0 },
  };
  for (const card of catalog.cardsById.values()) {
    if (!catalog.everInGachaCardIds.has(card.id)) continue;
    if (card.releaseAt !== null && card.releaseAt > nowMs) continue;
    const isOwned = owned.has(card.id);
    categories.total.denominator++;
    if (isOwned) categories.total.owned++;
    if (card.rarity === 'rarity_4') {
      categories.star4.denominator++;
      if (isOwned) categories.star4.owned++;
      const key = card.supplyType === 'normal' ? 'normalStar4' : 'limitedStar4';
      categories[key].denominator++;
      if (isOwned) categories[key].owned++;
    }
    if (card.rarity === 'rarity_birthday') {
      categories.birthday.denominator++;
      if (isOwned) categories.birthday.owned++;
    }
  }
  for (const category of Object.values(categories)) {
    category.rate = category.denominator > 0
      ? (category.owned / category.denominator) * 100
      : 0;
  }
  return categories;
}

export function rarityLabel(rarity) {
  switch (rarity) {
    case 'rarity_1': return '★1';
    case 'rarity_2': return '★2';
    case 'rarity_3': return '★3';
    case 'rarity_4': return '★4';
    case 'rarity_birthday': return 'バースデー';
    default: return rarity;
  }
}

export function formatCardName(card) {
  const name = [card.prefix, card.characterName].filter(Boolean).join(' ');
  return `[${rarityLabel(card.rarity)}] ${name || `カード${card.cardId}`}`;
}
