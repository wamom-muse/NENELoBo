import assert from 'node:assert/strict';
import test from 'node:test';
import {
  normalizeCatalog,
  isCatalogFresh,
  isTargetGacha,
  selectActiveGacha,
  rankActiveGachas,
  classifyGacha,
  drawTen,
  createSeasonState,
  normalizeSeasonState,
  applyDrawResults,
  ensureSealEntry,
  settleEndedGachas,
  exchangeBirthdaySeals,
  pickRotationEntry,
  rotationKeyOf,
  collectionStats,
  duplicateReward,
} from './bump-gacha.js';

const NOW = Date.UTC(2027, 0, 1, 3, 0, 0); // 2027-01-01 12:00 JST

function fixtureCatalog() {
  return normalizeCatalog({
    version: 1,
    generatedAt: NOW,
    characters: { 10: '星乃一歌', 11: '天馬咲希' },
    cards: [
      { id: 1, rarity: 'rarity_4', prefix: '恒常PU', characterId: 10, supplyType: 'normal', releaseAt: NOW - 1000 },
      { id: 2, rarity: 'rarity_4', prefix: '限定PU', characterId: 11, supplyType: 'term_limited', releaseAt: NOW - 1000 },
      { id: 3, rarity: 'rarity_4', prefix: '恒常星4', characterId: 10, supplyType: 'normal', releaseAt: NOW - 1000 },
      { id: 4, rarity: 'rarity_3', prefix: '星3', characterId: 10, supplyType: 'normal', releaseAt: NOW - 1000 },
      { id: 5, rarity: 'rarity_2', prefix: '星2', characterId: 10, supplyType: 'normal', releaseAt: NOW - 1000 },
      { id: 6, rarity: 'rarity_1', prefix: '星1', characterId: 10, supplyType: 'normal', releaseAt: NOW - 1000 },
      { id: 7, rarity: 'rarity_birthday', prefix: 'バースデー', characterId: 10, supplyType: 'birthday', releaseAt: NOW - 1000 },
      { id: 8, rarity: 'rarity_4', prefix: '未実装', characterId: 10, supplyType: 'normal', releaseAt: NOW + 100000 },
      { id: 9, rarity: 'rarity_4', prefix: 'イベント報酬', characterId: 10, supplyType: 'normal', releaseAt: NOW - 1000 },
    ],
    gachas: [
      {
        id: 100, name: '恒常ガチャ', startAt: NOW - 1000, endAt: NOW + 100000,
        rates: { rarity_2: 88.5, rarity_3: 8.5, rarity_4: 3 },
        pickupCardIds: [1],
        details: [
          { cardId: 1, weight: 400000 },
          { cardId: 3, weight: 1000 },
          { cardId: 4, weight: 1000 },
          { cardId: 5, weight: 1000 },
        ],
        behaviors: [{ type: 'normal', costResourceType: 'jewel', costResourceQuantity: 3000 }],
      },
      {
        id: 101, name: '限定ガチャ', startAt: NOW - 500, endAt: NOW + 50000,
        rates: { rarity_2: 88.5, rarity_3: 8.5, rarity_4: 3 },
        pickupCardIds: [2],
        details: [
          { cardId: 2, weight: 400000 },
          { cardId: 3, weight: 1000 },
          { cardId: 4, weight: 1000 },
          { cardId: 5, weight: 1000 },
        ],
        behaviors: [{ type: 'normal', costResourceType: 'jewel', costResourceQuantity: 3000 }],
      },
      {
        id: 102, name: 'HAPPY BIRTHDAYガチャ', startAt: NOW - 1000, endAt: NOW + 10000,
        rates: { rarity_birthday: 3, rarity_2: 97 },
        pickupCardIds: [7],
        details: [{ cardId: 7, weight: 1 }, { cardId: 5, weight: 1 }],
        behaviors: [{ type: 'normal', costResourceType: 'jewel', costResourceQuantity: 3000 }],
      },
    ],
    everInGachaCardIds: [1, 2, 3, 4, 5, 6, 7, 8],
  });
}

function sequenceRandom(values) {
  let i = 0;
  return () => values[Math.min(i++, values.length - 1)];
}

test('カタログ正規化と鮮度判定', () => {
  const catalog = fixtureCatalog();
  assert.ok(catalog);
  assert.equal(isCatalogFresh(catalog, NOW), true);
  assert.equal(isCatalogFresh(catalog, NOW + 49 * 60 * 60 * 1000), false);
  assert.equal(normalizeCatalog(null), null);
  assert.equal(normalizeCatalog({ cards: [] }), null);
});

test('開催中ガチャ選択: バースデーは新規限定より優先する', () => {
  const catalog = fixtureCatalog();
  const gacha = selectActiveGacha(catalog, NOW);
  assert.equal(gacha.id, 102);
  // バースデーカードを所持済みなら新規限定が選ばれる
  assert.equal(selectActiveGacha(catalog, NOW, [7]).id, 101);
});

// 同時開催の優先順位検証用フィクスチャ。
// 終了日時は優先順位と逆順にして、順位が終了日時より優先されることを見る。
function rankingCatalog() {
  const day = 24 * 60 * 60 * 1000;
  const startAt = NOW - day;
  const card = (id, supplyType, releaseAt) => ({
    id, rarity: 'rarity_4', prefix: `PU${id}`, characterId: 10, supplyType, releaseAt,
  });
  const gacha = (id, name, pickupId, star4Rate, endAt) => ({
    id, name, startAt, endAt,
    rates: { rarity_2: 97 - star4Rate - 8.5 + 3, rarity_3: 8.5, rarity_4: star4Rate },
    pickupCardIds: [pickupId],
    details: [{ cardId: pickupId, weight: 1000 }, { cardId: 5, weight: 1000 }],
    behaviors: [{ type: 'normal', costResourceType: 'jewel', costResourceQuantity: 3000 }],
  });
  return normalizeCatalog({
    version: 1,
    generatedAt: NOW,
    characters: { 10: '星乃一歌' },
    cards: [
      card(11, 'colorful_festival_limited', startAt),
      card(12, 'term_limited', startAt),
      card(13, 'term_limited', NOW - 180 * day), // 半年前に実装済み=復刻
      card(14, 'normal', startAt),
      card(15, 'term_limited', startAt),
      { id: 5, rarity: 'rarity_2', prefix: '星2', characterId: 10, supplyType: 'normal', releaseAt: NOW - 365 * day },
    ],
    gachas: [
      gacha(201, 'カラフルフェスティバルガチャ', 11, 6, NOW + 4 * day),
      gacha(202, '新規限定ガチャ', 12, 3, NOW + 3 * day),
      gacha(203, '[復刻]限定ガチャ', 13, 3, NOW + 2 * day),
      gacha(204, '新規恒常ガチャ', 14, 3, NOW + 1 * day),
      gacha(205, '新規限定ガチャ2', 15, 3, NOW + 5 * day),
    ],
    everInGachaCardIds: [5, 11, 12, 13, 14, 15],
  });
}

test('同時開催の優先順位: フェス>新規限定>復刻限定>新規恒常、同順位は終了早い順', () => {
  const catalog = rankingCatalog();
  const ranked = rankActiveGachas(catalog, NOW, []);
  assert.deepEqual(
    ranked.map((r) => [r.gacha.id, r.category, r.unownedPickupCount]),
    [
      [201, 'fes', 1],
      [202, 'newLimited', 1], // 205より終了が早い
      [205, 'newLimited', 1],
      [203, 'revivalLimited', 1],
      [204, 'newNormal', 1],
    ],
  );
  assert.equal(selectActiveGacha(catalog, NOW, []).id, 201);
});

test('同時開催の優先順位: フェスが無ければ新規限定、復刻限定は新規恒常より優先', () => {
  const catalog = rankingCatalog();
  // フェスPUを所持済みにするとフェスは「その他」へ落ち、新規限定が選ばれる
  assert.equal(selectActiveGacha(catalog, NOW, [11]).id, 202);
  // 新規限定も所持済みなら復刻限定（新規恒常より優先）
  assert.equal(selectActiveGacha(catalog, NOW, [11, 12, 15]).id, 203);
  // 復刻も所持済みなら新規恒常
  assert.equal(selectActiveGacha(catalog, NOW, [11, 12, 15, 13]).id, 204);
});

test('同時開催の優先順位: PU全所持のフェスは新規恒常より後', () => {
  const catalog = rankingCatalog();
  const ranked = rankActiveGachas(catalog, NOW, [11, 12, 15, 13]);
  assert.equal(ranked[0].gacha.id, 204);
  const fes = ranked.find((r) => r.gacha.id === 201);
  assert.equal(fes.category, 'other');
  assert.equal(fes.unownedPickupCount, 0);
  assert.ok(ranked.indexOf(fes) > 0);
});

test('復刻判定: releaseAt欠落時は名前の「復刻」で補助判定', () => {
  const catalog = normalizeCatalog({
    version: 1,
    generatedAt: NOW,
    characters: { 10: '星乃一歌' },
    cards: [
      { id: 21, rarity: 'rarity_4', prefix: '限定PU', characterId: 10, supplyType: 'term_limited' },
      { id: 5, rarity: 'rarity_2', prefix: '星2', characterId: 10, supplyType: 'normal' },
    ],
    gachas: [{
      id: 301, name: '[復刻]限定ガチャ', startAt: NOW - 1000, endAt: NOW + 100000,
      rates: { rarity_2: 88.5, rarity_3: 8.5, rarity_4: 3 },
      pickupCardIds: [21],
      details: [{ cardId: 21, weight: 1000 }, { cardId: 5, weight: 1000 }],
      behaviors: [{ type: 'normal', costResourceType: 'jewel', costResourceQuantity: 3000 }],
    }],
    everInGachaCardIds: [5, 21],
  });
  const [ranked] = rankActiveGachas(catalog, NOW, []);
  assert.equal(ranked.category, 'revivalLimited');
});

test('ガチャ種別判定: 恒常は緑券+ボーナス、限定はピンク券', () => {
  const catalog = fixtureCatalog();
  const normal = catalog.gachas.find((g) => g.id === 100);
  const limited = catalog.gachas.find((g) => g.id === 101);
  assert.deepEqual(
    (({ ticketType, bonusEligible }) => ({ ticketType, bonusEligible }))(classifyGacha(normal, catalog)),
    { ticketType: 'normal', bonusEligible: true },
  );
  assert.deepEqual(
    (({ ticketType, bonusEligible }) => ({ ticketType, bonusEligible }))(classifyGacha(limited, catalog)),
    { ticketType: 'limited', bonusEligible: false },
  );
});

test('○回限定ガチャは対象外（シール券の使用・交換ができないため）', () => {
  const catalog = fixtureCatalog();
  const limited = catalog.gachas.find((g) => g.id === 101);
  const prize = {
    ...limited,
    id: 900,
    name: '[100回限定]25時、ナイトコードで。 Memories 育成応援プライズガチャ',
  };
  assert.equal(isTargetGacha(prize, catalog), false);
  assert.equal(isTargetGacha(limited, catalog), true);
  // 開催中でも選択候補に入らない
  const withPrize = { ...catalog, gachas: [prize] };
  assert.equal(selectActiveGacha(withPrize, NOW, []), null);
  assert.deepEqual(rankActiveGachas(withPrize, NOW, []), []);
});

test('復刻限定ガチャ（星4率3%）の券はピンク（limited）', () => {
  const catalog = rankingCatalog();
  const revival = catalog.gachas.find((g) => g.id === 203);
  assert.equal(revival.rates.rarity_4, 3);
  assert.deepEqual(
    (({ ticketType, bonusEligible }) => ({ ticketType, bonusEligible }))(classifyGacha(revival, catalog)),
    { ticketType: 'limited', bonusEligible: false },
  );
});

test('10連: ラスト枠は星3以上確定', () => {
  const catalog = fixtureCatalog();
  const gacha = catalog.gachas.find((g) => g.id === 101);
  // 1〜9枠目は星2（レアリティ判定0）、ラスト枠は星3側の乱数
  const values = [...Array(18).fill(0), 0.5, 0];
  const draw = drawTen({ catalog, gacha, random: sequenceRandom(values) });
  assert.equal(draw.results.length, 10);
  assert.ok(draw.results.slice(0, 9).every((c) => c.rarity === 'rarity_2'));
  assert.equal(draw.results[9].rarity, 'rarity_3');
});

test('ガチャボーナス: 50Pで星4確定、100PでPU確定してリセット', () => {
  const catalog = fixtureCatalog();
  const gacha = catalog.gachas.find((g) => g.id === 100);
  // 45Pから開始: 10回で50P到達（10枠目）
  const draw1 = drawTen({ catalog, gacha, bonusPoints: 45, random: sequenceRandom([0]) });
  assert.deepEqual(draw1.bonusEvents, [{ index: 9, kind: 'star4' }]);
  assert.equal(draw1.results[9].rarity, 'rarity_4');
  assert.equal(draw1.bonusPoints, 50);
  // 95Pから開始: 10枠目で100P到達→PU確定
  const draw2 = drawTen({ catalog, gacha, bonusPoints: 95, random: sequenceRandom([0]) });
  assert.deepEqual(draw2.bonusEvents, [{ index: 9, kind: 'pickup' }]);
  assert.equal(draw2.results[9].cardId, 1);
  assert.equal(draw2.bonusPoints, 0);
  // 限定ガチャではボーナスが付かない
  const limited = catalog.gachas.find((g) => g.id === 101);
  const draw3 = drawTen({ catalog, gacha: limited, bonusPoints: 95, random: sequenceRandom([0]) });
  assert.deepEqual(draw3.bonusEvents, []);
  assert.equal(draw3.bonusPoints, 0);
});

test('被り変換レート', () => {
  assert.deepEqual(duplicateReward({ rarity: 'rarity_1', supplyType: 'normal' }), { fragments: 1, crystals: 0 });
  assert.deepEqual(duplicateReward({ rarity: 'rarity_2', supplyType: 'normal' }), { fragments: 5, crystals: 0 });
  assert.deepEqual(duplicateReward({ rarity: 'rarity_3', supplyType: 'normal' }), { fragments: 50, crystals: 0 });
  assert.deepEqual(duplicateReward({ rarity: 'rarity_birthday', supplyType: 'birthday' }), { fragments: 1000, crystals: 0 });
  assert.deepEqual(duplicateReward({ rarity: 'rarity_4', supplyType: 'normal' }), { fragments: 0, crystals: 1 });
});

test('抽選結果の反映: NEWは所持へ、被りはカケラ/純結晶へ', () => {
  const state = createSeasonState();
  state.ownedCardIds = [5];
  const results = [
    { cardId: 1, rarity: 'rarity_4', supplyType: 'normal', isPickup: true },
    { cardId: 1, rarity: 'rarity_4', supplyType: 'normal', isPickup: true },
    { cardId: 5, rarity: 'rarity_2', supplyType: 'normal', isPickup: false },
  ];
  const { newCards, fragmentsGained, crystalsGained } = applyDrawResults(state, results);
  assert.equal(newCards.length, 1);
  assert.equal(results[0].isNew, true);
  assert.equal(results[1].isNew, false);
  assert.equal(fragmentsGained, 5);
  assert.equal(crystalsGained, 1);
  assert.equal(state.fragments, 5);
  assert.equal(state.crystals, 1);
  assert.equal(state.star4PickupTotal, 2);
  assert.deepEqual([...state.ownedCardIds].sort(), [1, 5]);
});

function sealState({ seals, tickets = { normal: 0, limited: 0 }, owned = [], pickupCards }) {
  const state = createSeasonState();
  state.ownedCardIds = owned;
  state.tickets = tickets;
  state.gachaSeals['101'] = {
    name: '限定ガチャ',
    endAt: NOW - 1,
    ticketType: 'limited',
    seals,
    bonusPoints: 0,
    convertedTickets: 0,
    pickupCards,
  };
  return state;
}

test('精算: シール300枚で未所持PUと交換、残りは券化とカケラ化', () => {
  const catalog = fixtureCatalog();
  const state = sealState({
    seals: 350,
    pickupCards: [{ cardId: 2, supplyType: 'term_limited' }],
  });
  const events = settleEndedGachas(state, NOW, catalog);
  assert.equal(events.length, 1);
  assert.equal(events[0].exchanged.length, 1);
  assert.equal(events[0].exchanged[0].cardId, 2);
  // 350-300=50 → 券5枚、残り0
  assert.equal(events[0].ticketsGained, 5);
  assert.equal(events[0].fragmentsGained, 0);
  assert.equal(state.tickets.limited, 5);
  assert.ok(state.ownedCardIds.includes(2));
  assert.deepEqual(state.gachaSeals, {});
});

test('精算: 仮天井はシール200枚+券10枚、限定カードはピンク券のみ', () => {
  const catalog = fixtureCatalog();
  // 緑券しか無い場合は限定カードと交換できない
  const state1 = sealState({
    seals: 200,
    tickets: { normal: 10, limited: 0 },
    pickupCards: [{ cardId: 2, supplyType: 'term_limited' }],
  });
  const events1 = settleEndedGachas(state1, NOW, catalog);
  assert.equal(events1[0].exchanged.length, 0);
  // 200枚 → 券10枚（上限）+ 残り100枚→カケラ500
  assert.equal(events1[0].ticketsGained, 10);
  assert.equal(events1[0].fragmentsGained, 500);
  assert.equal(state1.tickets.normal, 10);
  assert.equal(state1.tickets.limited, 10);

  // ピンク券があれば交換できる
  const state2 = sealState({
    seals: 210,
    tickets: { normal: 0, limited: 10 },
    pickupCards: [{ cardId: 2, supplyType: 'term_limited' }],
  });
  const events2 = settleEndedGachas(state2, NOW, catalog);
  assert.equal(events2[0].exchanged.length, 1);
  assert.equal(events2[0].ticketsUsed.limited, 10);
  assert.equal(state2.tickets.limited, 1); // 残り10枚→券1枚
});

test('精算: 恒常カードはピンク優先で緑券も使える、全PU所持なら交換しない', () => {
  const catalog = fixtureCatalog();
  const state = sealState({
    seals: 200,
    tickets: { normal: 10, limited: 10 },
    pickupCards: [{ cardId: 1, supplyType: 'normal' }],
  });
  const events = settleEndedGachas(state, NOW, catalog);
  assert.equal(events[0].exchanged.length, 1);
  assert.equal(events[0].ticketsUsed.limited, 10);
  assert.equal(state.tickets.normal, 10);

  const ownedAll = sealState({
    seals: 300,
    owned: [2],
    pickupCards: [{ cardId: 2, supplyType: 'term_limited' }],
  });
  const events2 = settleEndedGachas(ownedAll, NOW, catalog);
  assert.equal(events2[0].exchanged.length, 0);
  assert.equal(events2[0].ticketsGained, 10);
  assert.equal(events2[0].fragmentsGained, 1000); // 残り200枚×5
});

test('精算: 終了していないガチャは精算しない', () => {
  const state = sealState({
    seals: 300,
    pickupCards: [{ cardId: 2, supplyType: 'term_limited' }],
  });
  state.gachaSeals['101'].endAt = NOW + 1000;
  assert.deepEqual(settleEndedGachas(state, NOW, fixtureCatalog()), []);
  assert.equal(state.gachaSeals['101'].seals, 300);
});

test('収集率: 分母は実装済みかつ排出実績のあるカード', () => {
  const catalog = fixtureCatalog();
  const state = createSeasonState();
  state.ownedCardIds = [1, 2, 5, 9]; // 9は排出実績なし
  const stats = collectionStats(state, catalog, NOW);
  // 分母: 1,2,3,4,5,6,7（8は未実装、9は排出実績なし）
  assert.equal(stats.total.denominator, 7);
  assert.equal(stats.total.owned, 3);
  assert.equal(stats.star4.denominator, 3);
  assert.equal(stats.star4.owned, 2);
  assert.equal(stats.normalStar4.denominator, 2);
  assert.equal(stats.normalStar4.owned, 1);
  assert.equal(stats.limitedStar4.denominator, 1);
  assert.equal(stats.limitedStar4.owned, 1);
  assert.equal(stats.birthday.denominator, 1);
  assert.equal(stats.birthday.owned, 0);
});

test('状態の正規化: 旧スキーマから累計を引き継ぐ', () => {
  const state = normalizeSeasonState({
    count: 42, star2Total: 100, star3Total: 10,
    star4ConstantTotal: 3, star4PickupTotal: 1,
  });
  assert.equal(state.version, 2);
  assert.equal(state.count, 42);
  assert.equal(state.star4Total, 4);
  assert.deepEqual(state.ownedCardIds, []);
  assert.deepEqual(state.tickets, { normal: 0, limited: 0 });
});

test('シールエントリ作成でPUスナップショットを保持する', () => {
  const catalog = fixtureCatalog();
  const state = createSeasonState();
  const gacha = catalog.gachas.find((g) => g.id === 101);
  const entry = ensureSealEntry(state, gacha, catalog);
  entry.seals += 10;
  assert.equal(entry.ticketType, 'limited');
  assert.deepEqual(entry.pickupCards, [{ cardId: 2, supplyType: 'term_limited' }]);
  // カタログ無しでも精算できる
  entry.endAt = NOW - 1;
  const events = settleEndedGachas(state, NOW, null);
  assert.equal(events[0].ticketsGained, 1);
});

// バースデー検証用フィクスチャ。同じキャラ（10）の最新版＋メモリーズと、
// フェス・新規限定を同時開催させる。オプションで2人目のバースデーや
// 復刻限定2つも同時開催させられる。
function birthdayCatalog({ secondBirthday = false, revivalPair = false } = {}) {
  const day = 24 * 60 * 60 * 1000;
  const startAt = NOW - day;
  const behaviors = [{ type: 'normal', costResourceType: 'jewel', costResourceQuantity: 3000 }];
  const birthdayGacha = (id, name, pickupId) => ({
    id, name, startAt, endAt: NOW + 6 * day,
    rates: { rarity_2: 88.5, rarity_3: 8.5, rarity_birthday: 3 },
    pickupCardIds: [pickupId],
    details: [
      { cardId: pickupId, weight: 1000 },
      { cardId: 4, weight: 1000 },
      { cardId: 5, weight: 1000 },
    ],
    behaviors,
  });
  return normalizeCatalog({
    version: 1,
    generatedAt: NOW,
    characters: { 10: '星乃一歌', 11: '天馬咲希' },
    cards: [
      { id: 31, rarity: 'rarity_birthday', prefix: 'バースデー2025', characterId: 10, supplyType: 'birthday', releaseAt: NOW - 365 * day },
      { id: 32, rarity: 'rarity_birthday', prefix: 'バースデー2026', characterId: 10, supplyType: 'birthday', releaseAt: startAt },
      { id: 33, rarity: 'rarity_birthday', prefix: 'バースデー2026', characterId: 11, supplyType: 'birthday', releaseAt: startAt },
      { id: 34, rarity: 'rarity_4', prefix: 'フェスPU', characterId: 11, supplyType: 'colorful_festival_limited', releaseAt: startAt },
      { id: 35, rarity: 'rarity_4', prefix: '新規限定PU', characterId: 11, supplyType: 'term_limited', releaseAt: startAt },
      { id: 36, rarity: 'rarity_4', prefix: '復刻限定PU1', characterId: 10, supplyType: 'term_limited', releaseAt: NOW - 365 * day },
      { id: 37, rarity: 'rarity_4', prefix: '復刻限定PU2', characterId: 11, supplyType: 'term_limited', releaseAt: NOW - 365 * day },
      { id: 4, rarity: 'rarity_3', prefix: '星3', characterId: 10, supplyType: 'normal', releaseAt: NOW - 365 * day },
      { id: 5, rarity: 'rarity_2', prefix: '星2', characterId: 10, supplyType: 'normal', releaseAt: NOW - 365 * day },
    ],
    gachas: [
      {
        id: 401, name: 'カラフルフェスティバルガチャ', startAt, endAt: NOW + 4 * day,
        rates: { rarity_2: 85.5, rarity_3: 8.5, rarity_4: 6 },
        pickupCardIds: [34],
        details: [{ cardId: 34, weight: 1000 }, { cardId: 5, weight: 1000 }],
        behaviors,
      },
      birthdayGacha(402, '星乃一歌 HAPPY BIRTHDAYメモリーズガチャ', 31),
      birthdayGacha(403, '星乃一歌 HAPPY BIRTHDAYガチャ 2026', 32),
      ...(secondBirthday
        ? [birthdayGacha(405, '天馬咲希 HAPPY BIRTHDAYガチャ 2026', 33)]
        : []),
      ...(revivalPair ? [406, 407].map((id, i) => ({
        id, name: `[復刻]限定ガチャ${i + 1}`, startAt, endAt: NOW + (8 + i) * day,
        rates: { rarity_2: 88.5, rarity_3: 8.5, rarity_4: 3 },
        pickupCardIds: [36 + i],
        details: [{ cardId: 36 + i, weight: 1000 }, { cardId: 5, weight: 1000 }],
        behaviors,
      })) : []),
      {
        id: 404, name: '新規限定ガチャ', startAt, endAt: NOW + 9 * day,
        rates: { rarity_2: 88.5, rarity_3: 8.5, rarity_4: 3 },
        pickupCardIds: [35],
        details: [{ cardId: 35, weight: 1000 }, { cardId: 5, weight: 1000 }],
        behaviors,
      },
    ],
    everInGachaCardIds: [4, 5, 31, 32, 33, 34, 35, 36, 37],
  });
}

test('バースデー優先順位: フェスの次、新規限定より優先、全所持ならその他へ降格', () => {
  const catalog = birthdayCatalog();
  // フェスと同時開催ならフェス
  assert.equal(selectActiveGacha(catalog, NOW, []).id, 401);
  // フェスPU所持済みならバースデー（新規限定より優先）
  const ranked = rankActiveGachas(catalog, NOW, [34]);
  assert.equal(ranked[0].gacha.id, 403);
  assert.equal(ranked[0].category, 'birthday');
  assert.equal(ranked[0].categoryLabel, 'バースデー');
  // 未所持数は歴代カード全部で数える
  assert.equal(ranked[0].unownedPickupCount, 2);
  assert.equal(ranked[0].pickupCount, 2);
  // バースデーカード全所持ならその他へ降格し、新規限定が選ばれる
  const rankedOwned = rankActiveGachas(catalog, NOW, [34, 31, 32]);
  assert.equal(rankedOwned[0].gacha.id, 404);
  const birthday = rankedOwned.find((r) => r.isBirthday);
  assert.equal(birthday.category, 'other');
  assert.equal(birthday.unownedPickupCount, 0);
});

test('バースデー: 最新未所持なら最新版、最新所持済みならメモリーズが候補でシールは共通', () => {
  const catalog = birthdayCatalog();
  const ranked = rankActiveGachas(catalog, NOW, []);
  const birthdays = ranked.filter((r) => r.isBirthday);
  assert.equal(birthdays.length, 1);
  assert.equal(birthdays[0].gacha.id, 403); // 最新版

  const state = createSeasonState();
  const oldGacha = catalog.gachas.find((g) => g.id === 402);
  const newGacha = catalog.gachas.find((g) => g.id === 403);
  const entryOld = ensureSealEntry(state, oldGacha, catalog);
  entryOld.seals += 10;
  const entryNew = ensureSealEntry(state, newGacha, catalog);
  // 同じキャラ単位エントリを共有する
  assert.equal(entryNew, entryOld);
  assert.equal(entryNew.seals, 10);
  assert.equal(entryNew.kind, 'birthday');
  assert.deepEqual(Object.keys(state.gachaSeals), ['birthday:10']);
  // 交換対象は歴代全部（最新優先）
  assert.deepEqual(entryNew.pickupCards.map((c) => c.cardId), [32, 31]);
});

test('バースデー精算: シール100枚ごとに交換、券は消費せず余りはカケラ化', () => {
  const catalog = birthdayCatalog();
  const state = createSeasonState();
  state.tickets = { normal: 10, limited: 10 };
  const gacha = catalog.gachas.find((g) => g.id === 403);
  const entry = ensureSealEntry(state, gacha, catalog);
  entry.seals = 250;
  entry.endAt = NOW - 1;
  const events = settleEndedGachas(state, NOW, catalog);
  assert.equal(events.length, 1);
  // 250枚 → 歴代2枚と交換（最新優先）、残り50枚→カケラ250
  assert.deepEqual(events[0].exchanged.map((c) => c.cardId), [32, 31]);
  assert.equal(events[0].ticketsGained, 0);
  assert.deepEqual(events[0].ticketsUsed, { normal: 0, limited: 0 });
  assert.equal(events[0].fragmentsGained, 250);
  assert.deepEqual(state.tickets, { normal: 10, limited: 10 }); // 券は減らない・増えない
  assert.ok(state.ownedCardIds.includes(31));
  assert.ok(state.ownedCardIds.includes(32));
  assert.deepEqual(state.gachaSeals, {});
  // 累計はバースデー枠で数え、星4累計には混ぜない
  assert.equal(state.birthdayTotal, 2);
  assert.equal(state.star4Total, 0);
});

test('バースデー精算: 一部所持なら未所持分だけ交換する', () => {
  const catalog = birthdayCatalog();
  const state = createSeasonState();
  state.ownedCardIds = [32];
  const gacha = catalog.gachas.find((g) => g.id === 403);
  const entry = ensureSealEntry(state, gacha, catalog);
  entry.seals = 120;
  entry.endAt = NOW - 1;
  const events = settleEndedGachas(state, NOW, catalog);
  assert.deepEqual(events[0].exchanged.map((c) => c.cardId), [31]);
  assert.equal(events[0].fragmentsGained, 100); // 残り20枚×5
});

test('バースデー抽選: 星4は出ず、ボーナス対象外、behavior判定で弾かれない', () => {
  const catalog = birthdayCatalog();
  const gacha = catalog.gachas.find((g) => g.id === 403);
  const draw = drawTen({ catalog, gacha, bonusPoints: 95, random: sequenceRandom([0]) });
  assert.equal(draw.results.length, 10);
  assert.ok(draw.results.every((c) => c.rarity !== 'rarity_4'));
  assert.equal(draw.bonusEligible, false);
  assert.deepEqual(draw.bonusEvents, []);
  assert.equal(classifyGacha(gacha, catalog).ticketType, 'birthday');
  // behavior が想定と違っても対象から外れない（実データ未検証への防御）
  const oddBehavior = {
    ...gacha,
    behaviors: [{ type: 'unknown', costResourceType: 'paid_jewel', costResourceQuantity: 3000 }],
  };
  assert.equal(isTargetGacha(oddBehavior, catalog), true);
  // ○回限定の除外はバースデーでも維持
  assert.equal(isTargetGacha({ ...gacha, name: '[10回限定]HAPPY BIRTHDAYガチャ' }, catalog), false);
});

test('バースデーフェーズ: 最新を取ったらメモリーズへ移り、全員所持で降格する', () => {
  const catalog = birthdayCatalog();
  // 最新（32）未所持なら最新版（403）
  let ranked = rankActiveGachas(catalog, NOW, [34]);
  let birthday = ranked.find((r) => r.isBirthday);
  assert.equal(birthday.gacha.id, 403);
  assert.equal(birthday.birthdayPhase, 'latest');
  assert.equal(birthday.categoryLabel, 'バースデー');
  // 最新所持済みで歴代（31）未所持ならメモリーズ（402）
  ranked = rankActiveGachas(catalog, NOW, [34, 32]);
  birthday = ranked.find((r) => r.isBirthday);
  assert.equal(birthday.gacha.id, 402);
  assert.equal(birthday.birthdayPhase, 'memories');
  assert.equal(birthday.category, 'birthday');
  assert.equal(birthday.categoryLabel, 'バースデーメモリーズ');
  assert.equal(ranked[0].gacha.id, 402); // 新規限定より優先
  // 全員所持ならその他へ降格
  ranked = rankActiveGachas(catalog, NOW, [34, 32, 31]);
  birthday = ranked.find((r) => r.isBirthday);
  assert.equal(birthday.category, 'other');
  assert.equal(ranked[0].gacha.id, 404);
});

test('バースデー即時交換: シール100枚到達で最新と交換し、次回メモリーズへ移る', () => {
  const catalog = birthdayCatalog();
  const state = createSeasonState();
  state.ownedCardIds = [34]; // フェスPU所持済み
  const latest = catalog.gachas.find((g) => g.id === 403);
  const entry = ensureSealEntry(state, latest, catalog);
  entry.seals = 100; // 100連到達
  const events = exchangeBirthdaySeals(state, catalog);
  assert.equal(events.length, 1);
  assert.equal(events[0].immediate, true);
  assert.deepEqual(events[0].exchanged.map((c) => c.cardId), [32]); // 最新メンバー
  assert.equal(entry.seals, 0);
  assert.ok(state.ownedCardIds.includes(32));
  // 二重交換しない
  assert.deepEqual(exchangeBirthdaySeals(state, catalog), []);
  // 次回選択はメモリーズ
  const ranked = rankActiveGachas(catalog, NOW, state.ownedCardIds);
  assert.equal(ranked[0].gacha.id, 402);
  // メモリーズで貯めたシールでも歴代と即時交換できる（シール共通）
  const memories = catalog.gachas.find((g) => g.id === 402);
  const entry2 = ensureSealEntry(state, memories, catalog);
  assert.equal(entry2, entry);
  entry2.seals = 110;
  const events2 = exchangeBirthdaySeals(state, catalog);
  assert.deepEqual(events2[0].exchanged.map((c) => c.cardId), [31]);
  assert.equal(entry2.seals, 10);
  // 全員所持後は交換せず、精算でカケラ化される
  entry2.seals = 100;
  assert.deepEqual(exchangeBirthdaySeals(state, catalog), []);
  entry2.endAt = NOW - 1;
  const settled = settleEndedGachas(state, NOW, catalog);
  assert.equal(settled[0].fragmentsGained, 500);
  assert.deepEqual(settled[0].exchanged, []);
});

test('ローテーション: バースデー2キャラは交互に引く', () => {
  const catalog = birthdayCatalog({ secondBirthday: true });
  const owned = [34]; // フェスPU所持済みでバースデーが最上位
  const first = selectActiveGacha(catalog, NOW, owned, null);
  const ranked = rankActiveGachas(catalog, NOW, owned);
  const firstEntry = ranked.find((r) => r.gacha.id === first.id);
  const second = selectActiveGacha(catalog, NOW, owned, rotationKeyOf(firstEntry));
  assert.notEqual(second.id, first.id);
  assert.ok([403, 405].includes(first.id));
  assert.ok([403, 405].includes(second.id));
  // 次はまた最初に戻る
  const secondEntry = ranked.find((r) => r.gacha.id === second.id);
  assert.equal(selectActiveGacha(catalog, NOW, owned, rotationKeyOf(secondEntry)).id, first.id);
  // 前回が最上位階層に無いキーなら先頭から
  assert.equal(selectActiveGacha(catalog, NOW, owned, '401').id, first.id);
});

test('ローテーション: 復刻限定が複数あれば順繰りに引く', () => {
  const catalog = birthdayCatalog({ revivalPair: true });
  // フェス・バースデー・新規限定のPUを所持済みにして復刻限定を最上位にする
  const owned = [34, 31, 32, 35];
  const ranked = rankActiveGachas(catalog, NOW, owned);
  assert.equal(ranked[0].category, 'revivalLimited');
  const first = pickRotationEntry(ranked, null);
  const second = pickRotationEntry(ranked, rotationKeyOf(first));
  const third = pickRotationEntry(ranked, rotationKeyOf(second));
  assert.deepEqual([first.gacha.id, second.gacha.id, third.gacha.id], [406, 407, 406]);
});

test('状態: lastDrawnGachaKey を保存・復元できる（旧状態でも壊れない）', () => {
  const state = normalizeSeasonState({ version: 2, lastDrawnGachaKey: 'birthday:10' });
  assert.equal(state.lastDrawnGachaKey, 'birthday:10');
  assert.equal(normalizeSeasonState({ version: 2 }).lastDrawnGachaKey, null);
  assert.equal(normalizeSeasonState(null).lastDrawnGachaKey, null);
});
