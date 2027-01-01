import assert from 'node:assert/strict';
import test from 'node:test';
import { PermissionsBitField } from 'discord.js';
import { commands, handleInteraction } from './commands.js';

// 一覧の項目数を抑えるための統合（11→8）が崩れていないことを守る。
// グローバルは nenelobo / gacha / event / songpick の4個、
// ギルド限定は level / level-reload / ticket / temp-voice の4個。

test('グローバルコマンドは4個で、旧名は残っていない', () => {
  assert.deepEqual(
    commands.map((c) => c.name),
    ['nenelobo', 'gacha', 'event', 'songpick'],
  );
});

test('/nenelobo は info / dashboard サブコマンドを持つ', () => {
  const nenelobo = commands.find((c) => c.name === 'nenelobo');
  assert.deepEqual(
    nenelobo.options.map((o) => o.name),
    ['info', 'dashboard'],
  );
});

test('/event は set / mysekai サブコマンドで、管理者以外には表示されない', () => {
  const event = commands.find((c) => c.name === 'event');
  assert.deepEqual(
    event.options.map((o) => o.name),
    ['set', 'mysekai'],
  );
  assert.equal(
    event.default_member_permissions,
    PermissionsBitField.Flags.Administrator.toString(),
  );
  assert.equal(event.dm_permission, false);
  // どちらのサブコマンドも name オプション必須
  for (const sub of event.options) {
    assert.equal(sub.options[0].name, 'name');
    assert.equal(sub.options[0].required, true);
  }
});

function fakeInteraction(commandName, subcommand, { admin = false } = {}) {
  const calls = [];
  return {
    calls,
    commandName,
    user: { id: 'user-1' },
    member: {
      permissions: {
        has: (flag) => admin && flag === PermissionsBitField.Flags.Administrator,
      },
    },
    options: {
      getSubcommand: () => subcommand,
      getString: () => 'テストイベント',
      getInteger: () => null,
      getBoolean: () => null,
    },
    isAutocomplete: () => false,
    isButton: () => false,
    isChatInputCommand: () => true,
    async reply(payload) { calls.push(['reply', payload]); },
    async deferReply(payload) { calls.push(['deferReply', payload]); },
    async editReply(payload) { calls.push(['editReply', payload]); },
  };
}

test('/nenelobo dashboard はダッシュボードリンクを返す', async () => {
  const interaction = fakeInteraction('nenelobo', 'dashboard');
  await handleInteraction({ ws: { ping: 42 } }, interaction);
  assert.equal(interaction.calls.length, 1);
  assert.equal(interaction.calls[0][0], 'reply');
  assert.match(interaction.calls[0][1].content, /nenelobo\.wamom\.f5\.si/);
});

test('/nenelobo info は deferReply の後に editReply で返す', async () => {
  const interaction = fakeInteraction('nenelobo', 'info');
  await handleInteraction({ ws: { ping: 42 } }, interaction);
  assert.deepEqual(interaction.calls.map(([name]) => name), ['deferReply', 'editReply']);
});

test('/event set は管理者以外を弾く', async () => {
  const interaction = fakeInteraction('event', 'set', { admin: false });
  await handleInteraction({ ws: { ping: 42 } }, interaction);
  assert.equal(interaction.calls.length, 1);
  assert.match(interaction.calls[0][1].content, /管理者のみ/);
});

test('/gacha は pulls 必須・gacha 任意オートコンプリート', () => {
  const gacha = commands.find((c) => c.name === 'gacha');
  assert.deepEqual(gacha.options.map((o) => o.name), ['pulls', 'gacha']);
  assert.equal(gacha.options[0].required, true);
  assert.deepEqual(
    gacha.options[0].choices.map((c) => c.value),
    [1, 10, 100],
  );
  assert.equal(gacha.options[1].required, false);
  assert.equal(gacha.options[1].autocomplete, true);
});

test('/gacha オートコンプリートはカタログ無しでも空候補で応答する', async () => {
  const calls = [];
  const interaction = {
    commandName: 'gacha',
    options: { getFocused: () => ({ name: 'gacha', value: '' }) },
    isAutocomplete: () => true,
    isButton: () => false,
    isChatInputCommand: () => false,
    async respond(choices) { calls.push(choices); },
  };
  await handleInteraction({ ws: { ping: 42 } }, interaction);
  assert.equal(calls.length, 1);
  assert.ok(Array.isArray(calls[0]));
  assert.ok(calls[0].length <= 25);
});

// /gacha 10連の開示演出用フェイク。カタログはテスト環境に無い前提で
// フォールバック簡易ガチャになるが、表示経路は連動時と同じ。
function fakeGachaInteraction({ pulls = 10, editFails = false } = {}) {
  const calls = [];
  const message = {
    async edit(content) {
      calls.push(['edit', content]);
      if (editFails) throw new Error('edit failed');
    },
  };
  return {
    calls,
    commandName: 'gacha',
    user: { id: 'user-1' },
    options: {
      getSubcommand: () => null,
      getString: () => null,
      getInteger: (name) => (name === 'pulls' ? pulls : null),
      getBoolean: () => null,
    },
    isAutocomplete: () => false,
    isButton: () => false,
    isChatInputCommand: () => true,
    async reply(content) { calls.push(['reply', content]); },
    async fetchReply() { calls.push(['fetchReply']); return message; },
    async followUp(content) { calls.push(['followUp', content]); },
  };
}

test('/gacha 10連は伏せて reply し、1枚ずつ開示してから summary を出す', async () => {
  const interaction = fakeGachaInteraction({ pulls: 10 });
  const sleeps = [];
  await handleInteraction({ ws: { ping: 42 } }, interaction, {
    sleep: async (ms) => { sleeps.push(ms); },
  });
  assert.deepEqual(sleeps, Array(10).fill(950));
  const kinds = interaction.calls.map(([name]) => name);
  assert.deepEqual(kinds, [
    'reply', 'fetchReply',
    ...Array(10).fill('edit'),
    'followUp',
  ]);
  // 最初は全て伏せた大きい行
  assert.match(interaction.calls[0][1], /# ❓ ❓ ❓ ❓ ❓\n# ❓ ❓ ❓ ❓ ❓/);
  const edits = interaction.calls.filter(([name]) => name === 'edit').map(([, c]) => c);
  // 1枚目だけ開示された状態
  assert.match(edits[0], /# \S+ ❓ ❓ ❓ ❓/);
  // 最終形は伏せなし・大きい行
  assert.ok(!edits.at(-1).includes('❓'));
  assert.match(edits.at(-1), /# .+\n# /);
  // summary は開示完了後の followUp
  assert.match(interaction.calls.at(-1)[1], /組み合わせが出る確率/);
});

test('/gacha 10連は編集失敗時に最終形を followUp で送り直す', async () => {
  const interaction = fakeGachaInteraction({ pulls: 10, editFails: true });
  await handleInteraction({ ws: { ping: 42 } }, interaction, {
    sleep: async () => {},
  });
  const followUps = interaction.calls
    .filter(([name]) => name === 'followUp')
    .map(([, content]) => content);
  assert.equal(followUps.length, 2);
  // 1つ目は最終形（伏せなし・大きい行）、2つ目が summary
  assert.ok(!followUps[0].includes('❓'));
  assert.match(followUps[0], /# .+\n# /);
  assert.match(followUps[1], /組み合わせが出る確率/);
});

test('/gacha 1連は開示演出なしで大きい行を即時表示する', async () => {
  const interaction = fakeGachaInteraction({ pulls: 1 });
  await handleInteraction({ ws: { ping: 42 } }, interaction, {
    sleep: async () => { throw new Error('sleep should not be called'); },
  });
  const kinds = interaction.calls.map(([name]) => name);
  assert.equal(kinds[0], 'reply');
  assert.ok(!kinds.includes('edit'));
  assert.match(interaction.calls[0][1], /\n# \S+$/);
});

test('/songpick は BAN/PICK オプションと拡張された count 選択肢を持ち、総数25以下', () => {
  const songpick = commands.find((c) => c.name === 'songpick');
  assert.ok(songpick);
  assert.ok(songpick.options.length <= 25);

  const byName = Object.fromEntries(songpick.options.map((o) => [o.name, o]));
  assert.deepEqual(
    byName.count.choices.map((c) => c.value),
    [1, 3, 5, 7, 10],
  );
  assert.equal(byName.banpick.type, 5); // BOOLEAN
  assert.equal(byName.players.type, 4); // INTEGER
  assert.equal(byName.players.min_value, 2);
  assert.equal(byName.players.max_value, 5);
  for (const name of ['participant_1', 'participant_2', 'participant_3', 'participant_4']) {
    assert.ok(byName[name], `${name} が定義されていること`);
    assert.equal(byName[name].type, 6); // USER
  }
});

test('/songpick で banpick なしに players / participant_* を指定すると ephemeral エラーになる', async () => {
  const calls = [];
  const interaction = {
    commandName: 'songpick',
    user: { id: 'host-1' },
    options: {
      getSubcommand: () => null,
      getString: () => null,
      getInteger: (name) => (name === 'players' ? 3 : null),
      getBoolean: () => null,
      getUser: () => null,
    },
    isAutocomplete: () => false,
    isButton: () => false,
    isChatInputCommand: () => true,
    async reply(payload) { calls.push(['reply', payload]); },
  };
  await handleInteraction({ ws: { ping: 42 } }, interaction);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][1].ephemeral, true);
  assert.match(calls[0][1].content, /banpick/);
});

test('/songpick で banpick=true かつ count=1 は ephemeral エラーになる', async () => {
  const calls = [];
  const interaction = {
    commandName: 'songpick',
    user: { id: 'host-1' },
    options: {
      getSubcommand: () => null,
      getString: () => null,
      getInteger: (name) => (name === 'count' ? 1 : null),
      getBoolean: (name) => (name === 'banpick' ? true : null),
      getUser: () => null,
    },
    isAutocomplete: () => false,
    isButton: () => false,
    isChatInputCommand: () => true,
    async reply(payload) { calls.push(['reply', payload]); },
  };
  await handleInteraction({ ws: { ping: 42 } }, interaction);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][1].ephemeral, true);
  assert.match(calls[0][1].content, /3曲以上/);
});

test('期限切れ・存在しない banpick ボタン押下は ephemeral で案内して終了する', async () => {
  const calls = [];
  const interaction = {
    customId: 'banpick|nonexistent|v|1',
    user: { id: 'u1' },
    isAutocomplete: () => false,
    isButton: () => true,
    isChatInputCommand: () => false,
    async reply(payload) { calls.push(['reply', payload]); },
  };
  await handleInteraction({ ws: { ping: 42 } }, interaction);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][1].ephemeral, true);
  assert.match(calls[0][1].content, /期限切れ|終了/);
});
