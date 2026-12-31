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
