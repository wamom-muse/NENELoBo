import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Collection } from 'discord.js';
import { createLogic } from './logic.js';
import { aggregateRanking, buildRankingEmbed } from './rankingLogic.js';

// 存在しないパスを渡すとデフォルト係数で動く
const logic = createLogic('/nonexistent/logic.json');

test('calcLevelInfo: デフォルト曲線 S(n)=10n^2+10n-20 の境界', () => {
  // S(1)=0, S(2)=40, S(3)=100, S(10)=1080
  assert.deepEqual(logic.calcLevelInfo(0), { lvl: 1, base: 0, nextReq: 40 });
  assert.deepEqual(logic.calcLevelInfo(39), { lvl: 1, base: 0, nextReq: 40 });
  assert.deepEqual(logic.calcLevelInfo(40), { lvl: 2, base: 40, nextReq: 60 });
  assert.deepEqual(logic.calcLevelInfo(99), { lvl: 2, base: 40, nextReq: 60 });
  assert.deepEqual(logic.calcLevelInfo(100), { lvl: 3, base: 100, nextReq: 80 });
  assert.deepEqual(logic.calcLevelInfo(1080), { lvl: 10, base: 1080, nextReq: 220 });
});

test('calculateTextXp: クールダウン経過後は文字数の対数で決まる', () => {
  const now = 1_000_000_000;
  const longAgo = now - 10 * 60 * 1000;
  // 10 * log10(100+1) ≒ 20.04 → 20
  assert.equal(logic.calculateTextXp(100, longAgo, now), 20);
  // 10 * log10(10) = 10
  assert.equal(logic.calculateTextXp(9, longAgo, now), 10);
  // 空メッセージは0
  assert.equal(logic.calculateTextXp(0, longAgo, now), 0);
});

test('calculateTextXp: 連投は時間係数で抑制される', () => {
  const now = 1_000_000_000;
  // 30秒前（クールダウン60秒の半分）→ 係数0.5
  assert.equal(logic.calculateTextXp(100, now - 30_000, now), 10);
  // 1秒未満はスパム判定で係数0.01 → 0
  assert.equal(logic.calculateTextXp(100, now - 500, now), 0);
});

function mockMember({ selfMute = false, selfDeaf = false, others = [] } = {}) {
  const members = new Collection();
  members.set('me', { id: 'me', user: { bot: false }, voice: { selfMute, selfDeaf, mute: false, deaf: false } });
  others.forEach((o, i) => {
    members.set(`other${i}`, {
      id: `other${i}`,
      user: { bot: o.bot ?? false },
      voice: {
        selfMute: o.selfMute ?? false,
        selfDeaf: o.selfDeaf ?? false,
        mute: false,
        deaf: false,
      },
    });
  });
  return {
    id: 'me',
    voice: {
      selfMute,
      selfDeaf,
      mute: false,
      deaf: false,
      channel: { members },
    },
  };
}

test('calculateVoiceXpRate: 状態ごとの秒間レート（interval 60秒）', () => {
  // 人間が他にいる場合のデフ/ミュート
  assert.equal(
    logic.calculateVoiceXpRate(mockMember({ selfDeaf: true, others: [{}] })),
    0,
  );
  assert.equal(
    logic.calculateVoiceXpRate(mockMember({ selfMute: true, others: [{}] })),
    1 / 60,
  );
  // ぼっち判定がデフ/ミュートより優先される（aloneレート）
  assert.equal(logic.calculateVoiceXpRate(mockMember({ selfDeaf: true })), 1 / 60);
  assert.equal(logic.calculateVoiceXpRate(mockMember({ selfMute: true })), 1 / 60);
  // 一人だけ
  assert.equal(logic.calculateVoiceXpRate(mockMember()), 1 / 60);
  // Botしかいない場合も一人扱い
  assert.equal(logic.calculateVoiceXpRate(mockMember({ others: [{ bot: true }] })), 1 / 60);
  // 聞き専がいる（全員ミュート）
  assert.equal(
    logic.calculateVoiceXpRate(mockMember({ others: [{ selfMute: true }] })),
    2 / 60,
  );
  // 話せる人がいる
  assert.equal(logic.calculateVoiceXpRate(mockMember({ others: [{}] })), 5 / 60);
  // 全員デフなら一人扱い
  assert.equal(
    logic.calculateVoiceXpRate(mockMember({ others: [{ selfDeaf: true }] })),
    1 / 60,
  );
});

test('calculateVoiceXpRate: Botのみ同室はミュート/デフでもぼっち判定', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-logic-'));
  const configPath = path.join(dir, 'logic.json');
  // 判定の区別が付くよう、レートごとに異なるダミー値を入れる
  fs.writeFileSync(
    configPath,
    JSON.stringify({
      voiceXp: {
        intervalSeconds: 60,
        rates: { deaf: 2, muted: 3, alone: 7, listener: 11, speaker: 13 },
      },
    }),
  );
  try {
    const custom = createLogic(configPath);
    const botsOnly = [{ bot: true }, { bot: true }];
    // ミュート＋人間0人（Botのみ）→ alone
    assert.equal(
      custom.calculateVoiceXpRate(mockMember({ selfMute: true, others: botsOnly })),
      7 / 60,
    );
    // デフ＋人間0人（Botのみ）→ alone
    assert.equal(
      custom.calculateVoiceXpRate(mockMember({ selfDeaf: true, others: botsOnly })),
      7 / 60,
    );
    // ミュート＋人間が他にいる → muted（従来通り）
    assert.equal(
      custom.calculateVoiceXpRate(mockMember({ selfMute: true, others: [{}] })),
      3 / 60,
    );
    // デフ＋人間が他にいる → deaf（従来通り）
    assert.equal(
      custom.calculateVoiceXpRate(mockMember({ selfDeaf: true, others: [{}] })),
      2 / 60,
    );
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('calculateTextXp: メディア最低文字数換算は設定時のみメディア投稿に効く', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-logic-'));
  const configPath = path.join(dir, 'logic.json');
  fs.writeFileSync(
    configPath,
    JSON.stringify({ textXp: { mediaMinimumContentLength: 9 } }),
  );
  try {
    const custom = createLogic(configPath);
    const now = 1_000_000_000;
    const longAgo = now - 10 * 60 * 1000;
    // メディア有り・文字数0 → 9文字換算: 10 * log10(10) = 10
    assert.equal(custom.calculateTextXp(0, longAgo, now, { hasMedia: true }), 10);
    // メディア無しでは最低換算は効かない
    assert.equal(custom.calculateTextXp(0, longAgo, now, { hasMedia: false }), 0);
    assert.equal(custom.calculateTextXp(0, longAgo, now), 0);
    // 実文字数が最低換算より長ければ実文字数が優先される
    assert.equal(custom.calculateTextXp(100, longAgo, now, { hasMedia: true }), 20);
    // 設定0（デフォルト）ではメディア有りでも従来通り
    assert.equal(logic.calculateTextXp(0, longAgo, now, { hasMedia: true }), 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('createLogic: config/logic.json の係数で上書きでき、壊れた値は無視される', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-logic-'));
  const configPath = path.join(dir, 'logic.json');
  fs.writeFileSync(
    configPath,
    JSON.stringify({
      textXp: { charCoefficient: 20, cooldownSeconds: 'bad' },
      unknown: { value: 1 },
    }),
  );
  try {
    const custom = createLogic(configPath);
    const now = 1_000_000_000;
    // 20 * log10(10) = 20（cooldownSeconds はデフォルト60のまま）
    assert.equal(custom.calculateTextXp(9, now - 10 * 60 * 1000, now), 20);
    assert.equal(custom.calculateTextXp(9, now - 30_000, now), 10);

    // reloadConfig で再読み込みできる
    fs.writeFileSync(configPath, JSON.stringify({ textXp: { charCoefficient: 30 } }));
    custom.reloadConfig();
    assert.equal(custom.calculateTextXp(9, now - 10 * 60 * 1000, now), 30);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('aggregateRanking: 差分を部門別に集計し、増加0は除外する', () => {
  const current = [
    { user_id: 'a', t_xp: 100, v_xp: 50 },
    { user_id: 'b', t_xp: 80, v_xp: 200 },
    { user_id: 'c', t_xp: 10, v_xp: 10 },
  ];
  const last = [
    { user_id: 'a', last_t_xp: 60, last_v_xp: 50 },
    { user_id: 'b', last_t_xp: 80, last_v_xp: 100 },
    { user_id: 'c', last_t_xp: 10, last_v_xp: 10 },
  ];
  const { topText, topVoice, topTotal } = aggregateRanking(current, last);
  assert.deepEqual(topText.map((r) => [r.user_id, r.diffT]), [['a', 40]]);
  assert.deepEqual(topVoice.map((r) => [r.user_id, r.diffV]), [['b', 100]]);
  assert.deepEqual(
    topTotal.map((r) => [r.user_id, r.diffTotal]),
    [['b', 100], ['a', 40]],
  );
});

test('aggregateRanking: 前回キャッシュに無いユーザーは0起点、負の差分は0に丸める', () => {
  const { topTotal } = aggregateRanking(
    [
      { user_id: 'new', t_xp: 30, v_xp: 0 },
      { user_id: 'shrunk', t_xp: 10, v_xp: 0 },
    ],
    [{ user_id: 'shrunk', last_t_xp: 50, last_v_xp: 0 }],
  );
  assert.deepEqual(topTotal.map((r) => [r.user_id, r.diffTotal]), [['new', 30]]);
});

test('buildRankingEmbed: 部門ごとのフィールドと該当者なし表示', () => {
  const embed = buildRankingEmbed('週間', {
    topText: [{ user_id: 'a', diffT: 40 }],
    topVoice: [],
    topTotal: [{ user_id: 'a', diffTotal: 40 }],
  });
  assert.equal(embed.title, '🏆 週間 増加量ランキング');
  assert.match(embed.fields[0].value, /<@a> : \*\*\+40 XP\*\*/);
  assert.equal(embed.fields[1].value, '［該当者なし］');
});

test('calculatePomodoroXp: 既定レート0で無効、設定時は滞在分×レート切り捨て', () => {
  // デフォルト（logic.jsonなし）は無効
  assert.equal(logic.pomodoroXpPerFocusMinute(), 0);
  assert.equal(logic.calculatePomodoroXp(3600), 0);

  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-logic-'));
  const configPath = path.join(dir, 'logic.json');
  // ダミーのレートで計算だけを検証する（本番係数ではない）
  fs.writeFileSync(
    configPath,
    JSON.stringify({ pomodoroXp: { xpPerFocusMinute: 2 } }),
  );
  try {
    const custom = createLogic(configPath);
    assert.equal(custom.pomodoroXpPerFocusMinute(), 2);
    assert.equal(custom.calculatePomodoroXp(90), 3);
    assert.equal(custom.calculatePomodoroXp(29), 0);
    assert.equal(custom.calculatePomodoroXp(0), 0);
    assert.equal(custom.calculatePomodoroXp(-100), 0);
    // reloadで無効化に戻せる
    fs.writeFileSync(
      configPath,
      JSON.stringify({ pomodoroXp: { xpPerFocusMinute: 0 } }),
    );
    custom.reloadConfig();
    assert.equal(custom.calculatePomodoroXp(3600), 0);
    // 負数は無効扱い
    fs.writeFileSync(
      configPath,
      JSON.stringify({ pomodoroXp: { xpPerFocusMinute: -5 } }),
    );
    custom.reloadConfig();
    assert.equal(custom.pomodoroXpPerFocusMinute(), 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
