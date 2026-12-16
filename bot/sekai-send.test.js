import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHmac } from 'crypto';
import { mkdtempSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';
import {
  buildConfirmMessage,
  fetchSekaiRegistered,
  handleSekaiSendInteraction,
  internalSecret,
  parseSendCustomId,
} from './sekai-send.js';
import { loadCardState, saveCardState } from './result-card.js';

const USER = '111111111111111111';
const OTHER = '222222222222222222';
const ENV = { DASHBOARD_SESSION_SECRET: 'session-secret-for-test' };

// 難易度はプレイヤーごと。level は dashboard がマスターから引いた表示用値
const soloEntry = {
  key: 'img:solo.png',
  kind: 'solo',
  song_title: 'ジェヘナ',
  players: [{
    name: 'Player_1', difficulty: 'APPEND', level: 31,
    perfect: 1614, great: 19, good: 0, bad: 0, miss: 0,
  }],
  status: 'pending',
  sent_saved: false,
  locked: false,
  complete: true,
};

function fakeFetch(routes) {
  const calls = [];
  const fetchImpl = async (url, options = {}) => {
    calls.push({ url, options });
    for (const [pattern, data] of routes) {
      if (url.includes(pattern)) {
        return { json: async () => data };
      }
    }
    throw new Error(`unexpected fetch: ${url}`);
  };
  return { fetchImpl, calls };
}

function fakeInteraction({ customId, userId = USER, values = [], messageId = '20' }) {
  const replies = [];
  const interaction = {
    customId,
    user: { id: userId },
    values,
    message: { id: messageId },
    channel: {
      messages: {
        fetch: async () => interaction.originalMessage,
      },
    },
    originalMessage: {
      edits: [],
      async edit(payload) { this.edits.push(payload); },
    },
    isButton: () => !customId.includes('select') && !values.length,
    isStringSelectMenu: () => values.length > 0,
    async deferReply(payload) { replies.push({ deferReply: payload }); },
    async deferUpdate() { replies.push({ deferUpdate: true }); },
    async editReply(payload) { replies.push(payload); },
    async update(payload) { replies.push(payload); },
    replies,
  };
  return interaction;
}

test('internalSecret は明示指定を優先し、無ければセッション鍵から導出する', () => {
  assert.equal(internalSecret({ DASHBOARD_INTERNAL_SECRET: 'explicit' }), 'explicit');
  assert.equal(internalSecret({}), null);
  const expected = createHmac('sha256', 'session-secret-for-test')
    .update('nenelobo-dashboard-internal-v1')
    .digest('hex');
  assert.equal(internalSecret(ENV), expected);
});

test('parseSendCustomId は各アクションを解釈する', () => {
  assert.deepEqual(parseSendCustomId('sekai-send'), { action: 'open' });
  assert.deepEqual(parseSendCustomId('sekai-send-cancel'), { action: 'cancel' });
  assert.deepEqual(parseSendCustomId('sekai-send-entry:20'),
    { action: 'select-entry', messageId: '20' });
  assert.deepEqual(
    parseSendCustomId('sekai-send-player:20:card%3A30'),
    { action: 'select-player', messageId: '20', entryKey: 'card:30' });
  assert.deepEqual(
    parseSendCustomId('sekai-send-confirm:20:1:img%3Asolo.png'),
    { action: 'confirm', messageId: '20', playerIndex: 1, entryKey: 'img:solo.png' });
  assert.equal(parseSendCustomId('result-card-rate:101'), null);
});

test('fetchSekaiRegistered は登録状態を返し、失敗時は false', async () => {
  const { fetchImpl, calls } = fakeFetch([
    ['/internal/registered', { registered: true }],
  ]);
  assert.equal(await fetchSekaiRegistered(USER, { fetchImpl, env: ENV }), true);
  assert.equal(
    calls[0].options.headers['X-Internal-Secret'], internalSecret(ENV));
  const failing = async () => { throw new Error('down'); };
  assert.equal(
    await fetchSekaiRegistered(USER, { fetchImpl: failing, env: ENV }), false);
  // シークレット未設定なら呼ばずに false
  assert.equal(await fetchSekaiRegistered(USER, { fetchImpl, env: {} }), false);
});

test('確認画面に曲・判定・ダッシュボード案内が入る', () => {
  const msg = buildConfirmMessage(soloEntry, 0, '20', 'https://example.com');
  assert.match(msg.content, /この内容でプロセカレートへ送信しますか？/);
  assert.match(msg.content, /ジェヘナ/);
  assert.match(msg.content, /\*\*ジェヘナ\*\* APPEND Lv\.31/);
  assert.match(msg.content, /PERFECT 1614/);
  assert.match(msg.content, /違う場合はダッシュボードで修正してください: https:\/\/example\.com/);
  const buttons = msg.components[0].toJSON().components;
  assert.equal(buttons[0].label, '送信する');
  assert.equal(buttons[0].custom_id, 'sekai-send-confirm:20:0:img%3Asolo.png');
  assert.equal(buttons[1].label, 'やめる');
});

test('ソロ: ボタン押下で確認画面、送信で結果表示とボタン無効化', async () => {
  process.env.CARD_STATE_DIR = mkdtempSync(join(tmpdir(), 'card-states-'));
  await saveCardState('20', { type: 'single', rate_mode: '100', players: [] },
    '10', { author_id: USER, sekai_send_button: true });
  const entriesData = { author_id: USER, has_token: true, entries: [soloEntry] };
  const lockedData = {
    author_id: USER, has_token: true,
    entries: [{ ...soloEntry, locked: true, sent_saved: true }],
  };
  let byMessageCalls = 0;
  const { fetchImpl } = fakeFetch([
    ['/internal/send', {
      ok: true, saved: true, locked: true, error_code: null,
      message: 'SEKAI rec に送信しました。自己ベスト更新として保存されました。',
      problems: [],
    }],
  ]);
  const countingFetch = async (url, options) => {
    if (url.includes('/internal/entries/by-message')) {
      byMessageCalls += 1;
      const data = byMessageCalls === 1 ? entriesData : lockedData;
      return { json: async () => data };
    }
    return fetchImpl(url, options);
  };
  const deps = { fetchImpl: countingFetch, env: ENV, dashboardUrl: 'https://example.com' };

  const open = fakeInteraction({ customId: 'sekai-send' });
  assert.equal(await handleSekaiSendInteraction(open, deps), true);
  const confirmScreen = open.replies.at(-1);
  assert.match(confirmScreen.content, /送信しますか？/);

  const confirm = fakeInteraction({
    customId: 'sekai-send-confirm:20:0:img%3Asolo.png',
  });
  assert.equal(await handleSekaiSendInteraction(confirm, deps), true);
  assert.match(confirm.replies.at(-1).content, /自己ベスト更新として保存/);
  // 元メッセージのボタンが「送信済み」で無効化され、状態にも記録される
  const edit = confirm.originalMessage.edits.at(-1);
  const buttons = edit.components[0].toJSON().components;
  assert.equal(buttons[1].label, '送信済み');
  assert.equal(buttons[1].disabled, true);
  const state = await loadCardState('20');
  assert.equal(state.sekai_sent, true);
  assert.equal(state.author_id, USER);
});

test('他人が押したら投稿者本人のみと返す', async () => {
  const { fetchImpl } = fakeFetch([
    ['/internal/entries/by-message',
      { author_id: USER, has_token: false, entries: [] }],
  ]);
  const interaction = fakeInteraction({ customId: 'sekai-send', userId: OTHER });
  await handleSekaiSendInteraction(interaction,
    { fetchImpl, env: ENV, dashboardUrl: 'https://example.com' });
  assert.equal(interaction.replies.at(-1).content, '投稿者本人のみ送信できます。');
});

test('マルチは行選択、メドレーは曲選択を出す', async () => {
  const multi = {
    ...soloEntry,
    key: 'card:30',
    kind: 'multi',
    players: [
      { name: 'Alice', difficulty: 'APPEND', level: 31, perfect: 1614, great: 19, good: 0, bad: 0, miss: 0 },
      { name: 'Bob', difficulty: 'MASTER', level: 30, perfect: 1600, great: 30, good: 3, bad: 0, miss: 0 },
    ],
  };
  const { fetchImpl } = fakeFetch([
    ['/internal/entries/by-message',
      { author_id: USER, has_token: true, entries: [multi] }],
  ]);
  const deps = { fetchImpl, env: ENV, dashboardUrl: 'https://example.com' };
  const open = fakeInteraction({ customId: 'sekai-send', messageId: '30' });
  await handleSekaiSendInteraction(open, deps);
  const selectScreen = open.replies.at(-1);
  assert.match(selectScreen.content, /あなたはどれですか？/);
  const menu = selectScreen.components[0].toJSON().components[0];
  assert.equal(menu.custom_id, 'sekai-send-player:30:card%3A30');
  assert.equal(menu.options.length, 2);
  // 行選択の説明に各自の難易度・レベルが出る
  assert.match(menu.options[0].description, /^APPEND Lv\.31 ・ PERFECT 1614/);
  assert.match(menu.options[1].description, /^MASTER Lv\.30 ・ PERFECT 1600/);
  // 見出しは曲名のみ（難易度は各自）
  assert.match(selectScreen.content, /\*\*ジェヘナ\*\*/);
  assert.doesNotMatch(selectScreen.content, /APPEND|MASTER/);

  const medleyEntries = [
    { ...soloEntry, kind: 'medley' },
    { ...soloEntry, key: 'img:m2.png', kind: 'medley', song_title: 'テトリス' },
  ];
  const { fetchImpl: fetch2 } = fakeFetch([
    ['/internal/entries/by-message',
      { author_id: USER, has_token: true, entries: medleyEntries }],
  ]);
  const open2 = fakeInteraction({ customId: 'sekai-send', messageId: '50' });
  await handleSekaiSendInteraction(open2,
    { fetchImpl: fetch2, env: ENV, dashboardUrl: 'https://example.com' });
  const entrySelect = open2.replies.at(-1);
  assert.match(entrySelect.content, /曲ごとに分けて送信/);
  const menu2 = entrySelect.components[0].toJSON().components[0];
  assert.equal(menu2.custom_id, 'sekai-send-entry:50');
  assert.equal(menu2.options.length, 2);
  assert.match(menu2.options[0].label, /ジェヘナ APPEND/);
  assert.match(menu2.options[1].label, /テトリス/);
});

test('saved:false はボタンを無効化しない', async () => {
  const { fetchImpl } = fakeFetch([
    ['/internal/send', {
      ok: true, saved: false, locked: false, error_code: null,
      message: 'SEKAI rec に送信しました。自己ベスト更新ではなかったため保存はされていません（正常です）。',
      problems: [],
    }],
  ]);
  const confirm = fakeInteraction({
    customId: 'sekai-send-confirm:20:0:img%3Asolo.png',
  });
  await handleSekaiSendInteraction(confirm,
    { fetchImpl, env: ENV, dashboardUrl: 'https://example.com' });
  assert.match(confirm.replies.at(-1).content, /保存はされていません/);
  assert.equal(confirm.originalMessage.edits.length, 0);
});

test('マルチ行選択は名前ラベルと名前切り抜き添付を持つ', async () => {
  const tinyPng = Buffer.from([0x89, 0x50, 0x4e, 0x47]).toString('base64');
  const multi = {
    ...soloEntry,
    key: 'card:31',
    kind: 'multi',
    players: [
      { name: 'ねこまんま', name_image_base64: tinyPng, disconnected: true,
        perfect: 0, great: 0, good: 0, bad: 0, miss: 0 },
      { name: 'A(*≧ω≦)', name_image_base64: tinyPng,
        perfect: 1109, great: 17, good: 0, bad: 0, miss: 0 },
      { name: null, perfect: 1080, great: 46, good: 0, bad: 0, miss: 0 },
    ],
  };
  const { fetchImpl } = fakeFetch([
    ['/internal/entries/by-message',
      { author_id: USER, has_token: true, entries: [multi] }],
  ]);
  const open = fakeInteraction({ customId: 'sekai-send', messageId: '31' });
  await handleSekaiSendInteraction(open,
    { fetchImpl, env: ENV, dashboardUrl: 'https://example.com' });
  const screen = open.replies.at(-1);
  const menu = screen.components[0].toJSON().components[0];
  assert.deepEqual(menu.options.map(o => o.label),
    ['1人目 ねこまんま（切断）', '2人目 A(*≧ω≦)', '3人目']);
  assert.equal(screen.files.length, 2);
  assert.deepEqual(screen.files.map(f => f.name), ['name-1.png', 'name-2.png']);
});

test('マルチ難易度混在（Calc.）: 行選択と確認画面に各自の難易度・レベルが出る', async () => {
  const calc = {
    key: 'card:40',
    kind: 'multi',
    song_title: 'Calc.',
    players: [
      { name: 'Alice', difficulty: 'MASTER', level: 32, perfect: 1000, great: 10, good: 0, bad: 0, miss: 0 },
      { name: 'Bob', difficulty: 'EXPERT', level: 28, perfect: 900, great: 20, good: 0, bad: 0, miss: 0 },
      { name: 'Carol', difficulty: null, level: null, disconnected: true, perfect: 0, great: 0, good: 0, bad: 0, miss: 0 },
    ],
    status: 'pending',
    sent_saved: false,
    locked: false,
    complete: true,
  };
  const { fetchImpl } = fakeFetch([
    ['/internal/entries/by-message',
      { author_id: USER, has_token: true, entries: [calc] }],
  ]);
  const deps = { fetchImpl, env: ENV, dashboardUrl: 'https://example.com' };

  const open = fakeInteraction({ customId: 'sekai-send', messageId: '40' });
  await handleSekaiSendInteraction(open, deps);
  const selectScreen = open.replies.at(-1);
  assert.match(selectScreen.content, /\*\*Calc\.\*\*/);
  const menu = selectScreen.components[0].toJSON().components[0];
  assert.match(menu.options[0].description, /^MASTER Lv\.32 ・ PERFECT 1000/);
  assert.match(menu.options[1].description, /^EXPERT Lv\.28 ・ PERFECT 900/);
  // 切断・null は難易度表示なし
  assert.match(menu.options[2].label, /Carol（切断）/);
  assert.match(menu.options[2].description, /^PERFECT 0/);
  assert.doesNotMatch(menu.options[2].description, /Lv\.|難易度/);

  // MASTER の行を選ぶと確認画面も MASTER Lv.32
  const pickMaster = fakeInteraction({
    customId: 'sekai-send-player:40:card%3A40', values: ['0'], messageId: '40',
  });
  await handleSekaiSendInteraction(pickMaster, deps);
  assert.match(pickMaster.replies.at(-1).content, /あなたの行: 1人目 Alice/);
  assert.match(pickMaster.replies.at(-1).content, /\*\*Calc\.\*\* MASTER Lv\.32/);

  // EXPERT の行を選ぶと確認画面も EXPERT Lv.28
  const pickExpert = fakeInteraction({
    customId: 'sekai-send-player:40:card%3A40', values: ['1'], messageId: '40',
  });
  await handleSekaiSendInteraction(pickExpert, deps);
  assert.match(pickExpert.replies.at(-1).content, /あなたの行: 2人目 Bob/);
  assert.match(pickExpert.replies.at(-1).content, /\*\*Calc\.\*\* EXPERT Lv\.28/);
});
