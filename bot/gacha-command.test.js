import assert from 'node:assert/strict';
import test from 'node:test';
import { normalizeCatalog, drawOne } from './bump-gacha.js';
import {
  buildGachaChoices,
  gachaChoiceLabel,
  resolveGachaEntry,
  runGachaCommand,
} from './gacha-command.js';

const NOW = Date.UTC(2027, 0, 1, 3, 0, 0); // 2027-01-01 12:00 JST
const DAY = 24 * 60 * 60 * 1000;

function fixtureCatalog({ generatedAt = NOW, gachaCount = 3 } = {}) {
  const cards = [
    { id: 5, rarity: 'rarity_2', prefix: '星2', characterId: 10, supplyType: 'normal', releaseAt: NOW - 365 * DAY },
    { id: 4, rarity: 'rarity_3', prefix: '星3', characterId: 10, supplyType: 'normal', releaseAt: NOW - 365 * DAY },
    { id: 3, rarity: 'rarity_4', prefix: '恒常星4', characterId: 10, supplyType: 'normal', releaseAt: NOW - 365 * DAY },
  ];
  const gachas = [];
  const defs = [
    // id, name, supplyType, star4Rate, endAt
    [201, 'カラフルフェスティバルガチャ', 'colorful_festival_limited', 6, NOW + 4 * DAY],
    [202, '新規限定ガチャ', 'term_limited', 3, NOW + 3 * DAY],
    [204, '新規恒常ガチャ', 'normal', 3, NOW + 30 * DAY],
  ];
  for (let i = 0; i < gachaCount; i++) {
    const [id, name, supplyType, star4Rate, endAt] = defs[i % defs.length];
    const gachaId = gachaCount > defs.length ? 300 + i : id;
    const pickupId = 1000 + i;
    cards.push({
      id: pickupId, rarity: 'rarity_4', prefix: `PU${i}`, characterId: 10,
      supplyType, releaseAt: NOW - DAY,
    });
    gachas.push({
      id: gachaId,
      name: gachaCount > defs.length ? `${name}${i}` : name,
      startAt: NOW - DAY,
      endAt,
      rates: { rarity_2: 100 - 8.5 - star4Rate, rarity_3: 8.5, rarity_4: star4Rate },
      pickupCardIds: [pickupId],
      details: [
        { cardId: pickupId, weight: 1000 },
        { cardId: 3, weight: 1000 },
        { cardId: 4, weight: 1000 },
        { cardId: 5, weight: 1000 },
      ],
      behaviors: [{ type: 'normal', costResourceType: 'jewel', costResourceQuantity: 3000 }],
    });
  }
  return normalizeCatalog({
    version: 1,
    generatedAt,
    characters: { 10: '星乃一歌' },
    cards,
    gachas,
    everInGachaCardIds: cards.map((c) => c.id),
  });
}

test('候補: 優先順位順・ラベル形式・値はガチャID', () => {
  const choices = buildGachaChoices(fixtureCatalog(), NOW, '');
  assert.deepEqual(choices.map((c) => c.value), ['201', '202', '204']);
  assert.match(choices[0].name, /^\[フェス限定\] カラフルフェスティバルガチャ（1\/5 12:00まで）$/);
  assert.match(choices[1].name, /^\[新規限定\] /);
  assert.match(choices[2].name, /^\[新規恒常\] /);
  for (const choice of choices) assert.ok(choice.name.length <= 100);
});

test('候補: 部分一致フィルタと上限25件', () => {
  const catalog = fixtureCatalog();
  assert.deepEqual(
    buildGachaChoices(catalog, NOW, '限定').map((c) => c.value),
    ['201', '202'],
  );
  assert.deepEqual(buildGachaChoices(catalog, NOW, '存在しない'), []);
  const many = buildGachaChoices(fixtureCatalog({ gachaCount: 30 }), NOW, '');
  assert.equal(many.length, 25);
});

test('候補: カタログ鮮度切れ・無しでは空', () => {
  assert.deepEqual(buildGachaChoices(null, NOW, ''), []);
  const stale = fixtureCatalog({ generatedAt: NOW - 49 * 60 * 60 * 1000 });
  assert.deepEqual(buildGachaChoices(stale, NOW, ''), []);
});

test('ラベル: 長いガチャ名は100字以内に切り詰める', () => {
  const entry = {
    categoryLabel: '新規限定',
    gacha: { name: 'あ'.repeat(200), endAt: NOW + DAY },
  };
  const label = gachaChoiceLabel(entry);
  assert.ok(label.length <= 100);
  assert.match(label, /…（1\/2 12:00まで）$/);
});

test('選択: 未指定は優先順位トップ、指定はそのガチャ', () => {
  const catalog = fixtureCatalog();
  assert.equal(resolveGachaEntry(catalog, NOW, null).entry.gacha.id, 201);
  assert.equal(resolveGachaEntry(catalog, NOW, '204').entry.gacha.id, 204);
  assert.deepEqual(
    resolveGachaEntry(catalog, NOW, '999'),
    { entry: null, reason: 'not-active' },
  );
  assert.deepEqual(
    resolveGachaEntry(null, NOW, null),
    { entry: null, reason: 'catalog-unusable' },
  );
});

test('選択: 開催中が無ければ no-active', () => {
  const catalog = fixtureCatalog();
  const after = NOW + 31 * DAY;
  // 鮮度内として扱うため generatedAt を寄せたカタログで見る
  const fresh = fixtureCatalog({ generatedAt: after });
  assert.deepEqual(
    resolveGachaEntry(fresh, after, null),
    { entry: null, reason: 'no-active' },
  );
  assert.ok(catalog);
});

test('drawOne: 単発は確定枠なしで rates 通りに引く', () => {
  const catalog = fixtureCatalog();
  const gacha = catalog.gachas.find((g) => g.id === 201);
  const card = drawOne({ catalog, gacha, random: () => 0 });
  assert.equal(card.rarity, 'rarity_2');
});

test('連動10連: 指定ガチャのヘッダー・絵文字・PU名・内訳・注記', () => {
  const result = runGachaCommand({
    catalog: fixtureCatalog(),
    nowMs: NOW,
    pulls: 10,
    requestedId: '201',
    random: () => 0,
  });
  assert.equal(result.mode, 'linked');
  assert.match(result.headerLines[0], /\[フェス限定\] カラフルフェスティバルガチャ/);
  assert.match(result.headerLines[1], /星4率6%・1\/5 12:00まで/);
  assert.equal(result.chunkTexts.length, 1);
  // 絵文字行は見出し記法で大きく、env未設定でもテキスト絵文字で表示される
  assert.match(result.chunkTexts[0], /^# ★2( ★2){4}\n# /);
  // 10連は開示演出の材料（絵文字10枚＋詳細行）が付く
  assert.equal(result.reveal.emojis.length, 10);
  assert.ok(result.reveal.restLines.some((l) => /PU0 星乃一歌/.test(l)));
  // ラスト枠は星4確定枠でPUが出る
  assert.match(result.chunkTexts[0], /\[★4\] PU0 星乃一歌（PU）/);
  assert.match(result.summaryLines[0], /内訳: ★2×9 ★4×1（PU 1枚）/);
  assert.match(result.summaryLines.at(-1), /シミュレーション/);
  for (const text of [...result.headerLines, ...result.chunkTexts, ...result.summaryLines]) {
    assert.ok(text.length <= 2000);
  }
});

test('連動1回: 単発表示で内訳が出る', () => {
  const result = runGachaCommand({
    catalog: fixtureCatalog(),
    nowMs: NOW,
    pulls: 1,
    requestedId: null,
    random: () => 0,
  });
  assert.equal(result.mode, 'linked');
  assert.equal(result.entry.gacha.id, 201);
  assert.equal(result.chunkTexts.length, 1);
  // 1連も絵文字行は大きく、開示演出は無し
  assert.match(result.chunkTexts[0], /^# ★2$/);
  assert.equal(result.reveal, null);
  assert.match(result.summaryLines[0], /内訳: ★2×1（PU 0枚）/);
});

test('連動100連: 10連×10チャンク、ボーナスはコマンド内で引き継ぐ', () => {
  const result = runGachaCommand({
    catalog: fixtureCatalog(),
    nowMs: NOW,
    pulls: 100,
    requestedId: '204', // 恒常ガチャ（ボーナス対象）
    random: () => 0,
  });
  assert.equal(result.mode, 'linked');
  assert.equal(result.chunkTexts.length, 10);
  // 100連は開示演出なし、chunkの絵文字行だけ大きくする
  assert.equal(result.reveal, null);
  for (const text of result.chunkTexts) {
    const emojiLines = text.split('\n').filter((l) => l.includes('★'));
    assert.ok(emojiLines.length >= 2);
    assert.ok(emojiLines.slice(0, 2).every((l) => l.startsWith('# ')));
  }
  // 100回×0.5Pで50P到達枠が1回出る
  const bonusLines = result.chunkTexts.filter((t) => t.includes('ガチャボーナス50P到達'));
  assert.equal(bonusLines.length, 1);
  assert.ok(result.summaryLines.some((l) => /ガチャボーナス 50\/100P/.test(l)));
  for (const text of result.chunkTexts) assert.ok(text.length <= 2000);
});

test('フォールバック: 鮮度切れカタログでは簡易ガチャ＋注記', () => {
  const stale = fixtureCatalog({ generatedAt: NOW - 49 * 60 * 60 * 1000 });
  const result = runGachaCommand({ catalog: stale, nowMs: NOW, pulls: 10 });
  assert.equal(result.mode, 'fallback');
  assert.equal(result.reason, 'catalog-unusable');
  assert.match(result.headerLines[1], /カタログが使えないため/);
  assert.ok(result.summaryLines.some((l) => /組み合わせが出る確率/.test(l)));
  // フォールバック10連も大きい絵文字行＋開示材料
  assert.match(result.chunkTexts[0], /^# .+\n# /);
  assert.equal(result.reveal.emojis.length, 10);
  assert.deepEqual(result.reveal.restLines, []);
});

test('フォールバック: 開催中でない指定・カタログ無し100連', () => {
  const notActive = runGachaCommand({
    catalog: fixtureCatalog(), nowMs: NOW, pulls: 1, requestedId: '999',
  });
  assert.equal(notActive.mode, 'fallback');
  assert.equal(notActive.reason, 'not-active');
  assert.match(notActive.headerLines[1], /開催中じゃないため/);

  const noCatalog = runGachaCommand({ catalog: null, nowMs: NOW, pulls: 100 });
  assert.equal(noCatalog.mode, 'fallback');
  assert.equal(noCatalog.chunkTexts.length, 10);
  assert.match(noCatalog.summaryLines[0], /星2/);
  // フォールバック100連もchunkの絵文字行は大きく、開示演出は無し
  assert.equal(noCatalog.reveal, null);
  for (const text of noCatalog.chunkTexts) {
    assert.match(text, /^# .+\n# /);
  }
  // フォールバック1連も大きい行だけ
  assert.match(notActive.chunkTexts[0], /^# /);
  assert.equal(notActive.reveal, null);
});
