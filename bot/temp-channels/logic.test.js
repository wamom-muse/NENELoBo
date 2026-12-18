import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
  formatTranscript,
  nextOverflowNumber,
  overflowChannelName,
  pairedTextChannelName,
  renderTemplate,
  sanitizeTextChannelName,
  ticketChannelName,
} from './logic.js';
import { resolveTempChannelsConfig } from './config.js';
import { TempChannelsStore } from './store.js';
import { buildTempChannelCommands } from './commands.js';
import { initTempChannels } from './index.js';

test('テキストチャンネル名の整形', () => {
  assert.equal(sanitizeTextChannelName('Hello World!'), 'hello-world');
  assert.equal(sanitizeTextChannelName('わもさんの部屋'), 'わもさんの部屋');
  assert.equal(sanitizeTextChannelName('!!!'), 'channel');
  assert.equal(pairedTextChannelName('VC 1'), 'vc-1-chat');
});

test('overflow の増設名: 末尾数字の差し替え・テンプレート・番号なし', () => {
  assert.equal(overflowChannelName('VC1', 2), 'VC2');
  assert.equal(overflowChannelName('雑談 9', 10), '雑談 10');
  assert.equal(overflowChannelName('雑談', 2), '雑談 2');
  assert.equal(overflowChannelName('VC1', 3, '部屋{n}'), '部屋3');
});

test('nextOverflowNumber は最小の空き番号を返す', () => {
  assert.equal(nextOverflowNumber([]), 2);
  assert.equal(nextOverflowNumber([2, 3]), 4);
  assert.equal(nextOverflowNumber([2, 4]), 3);
});

test('チケットチャンネル名とテンプレート置換', () => {
  assert.equal(ticketChannelName('ticket', 'WaMom', 1), 'ticket-wamom-0001');
  assert.equal(renderTemplate('{user}の部屋', { user: 'わも' }), 'わもの部屋');
  assert.equal(renderTemplate('{unknown}', {}), '{unknown}');
});

test('トランスクリプト整形（本文・添付・埋め込み）', () => {
  const text = formatTranscript({
    ticket: {
      number: 3,
      openerId: '111',
      openerTag: 'user#0001',
      createdAt: '2026-12-18T00:00:00.000Z',
    },
    channelName: 'ticket-user-0003',
    closedBy: { id: '222', tag: 'admin#0001' },
    reason: '解決',
    messages: [
      {
        createdAt: new Date('2026-12-18T01:00:00Z'),
        authorTag: 'user#0001',
        content: 'こんにちは',
        attachmentUrls: ['https://example.com/a.png'],
        embeds: [{ title: '題', description: '本文' }],
      },
    ],
  });
  assert.match(text, /チケット #3/);
  assert.match(text, /理由: 解決/);
  assert.match(text, /user#0001: こんにちは/);
  assert.match(text, /添付: https:\/\/example\.com\/a\.png/);
  assert.match(text, /埋め込み: 題 \/ 本文/);
});

test('設定解決: 既定有効・無効化・対象ギルド絞り込み', () => {
  const base = { DISCORD_TOKEN: 't', CLIENT_ID: '111' };
  assert.equal(resolveTempChannelsConfig(base).enabled, true);
  assert.equal(
    resolveTempChannelsConfig({ ...base, TEMP_CHANNELS_ENABLED: '0' }).enabled,
    false,
  );
  assert.equal(resolveTempChannelsConfig({}).enabled, false);
  const scoped = resolveTempChannelsConfig({
    ...base,
    TEMP_CHANNELS_GUILD_IDS: '222, 333',
    TEMP_CHANNELS_EMPTY_GRACE_SECONDS: '10',
  });
  assert.deepEqual(scoped.config.guildIds, ['222', '333']);
  assert.equal(scoped.config.emptyGraceSeconds, 10);
});

test('状態ストア: 保存と再読み込み、壊れたファイルの退避', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'temp-channels-store-'));
  try {
    const store = new TempChannelsStore(dir);
    store.load();
    store.state.panels.abc = { guildId: '222' };
    store.state.counters['222'] = { ticket: 5 };
    store.save();

    const reloaded = new TempChannelsStore(dir);
    reloaded.load();
    assert.equal(reloaded.state.panels.abc.guildId, '222');
    assert.equal(reloaded.state.counters['222'].ticket, 5);
    assert.deepEqual(reloaded.state.tickets, {});

    fs.writeFileSync(path.join(dir, 'state.json'), '{broken');
    const recovered = new TempChannelsStore(dir);
    recovered.load();
    assert.deepEqual(recovered.state.panels, {});
    assert.ok(
      fs.readdirSync(dir).some((name) => name.includes('.broken-')),
      '壊れたファイルが退避されること',
    );
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('コマンド定義: /ticket と /temp-voice のサブコマンドが揃っている', () => {
  const commands = buildTempChannelCommands();
  assert.deepEqual(commands.map((c) => c.name), ['ticket', 'temp-voice']);
  const subNames = (command) => command.options.map((o) => o.name);
  assert.deepEqual(subNames(commands[0]), ['panel', 'close', 'add', 'remove', 'status']);
  assert.deepEqual(subNames(commands[1]), [
    'setup',
    'status',
    'disable',
    'rename',
    'lock',
    'unlock',
    'limit',
    'owner',
  ]);
  const setup = commands[1].options.find((o) => o.name === 'setup');
  const mode = setup.options.find((o) => o.name === 'mode');
  assert.deepEqual(mode.choices.map((c) => c.value), ['owner', 'overflow']);
  const access = setup.options.find((o) => o.name === 'access');
  assert.deepEqual(access.choices.map((c) => c.value), [
    'inherit',
    'role',
    'everyone',
    'private',
  ]);
  for (const name of ['allowed_role', 'staff_role', 'bitrate']) {
    assert.ok(setup.options.some((o) => o.name === name), name);
  }
  // Discord の上限（説明100文字・選択肢名100文字）に収まること
  for (const command of commands) {
    assert.ok(command.description.length <= 100);
    for (const sub of command.options) {
      assert.ok(sub.description.length <= 100, sub.name);
      for (const option of sub.options ?? []) {
        assert.ok(option.description.length <= 100, option.name);
        for (const choice of option.choices ?? []) {
          assert.ok(choice.name.length <= 100, choice.name);
        }
      }
    }
  }
});

test('initTempChannels: 無効化envでは何も登録しない', async () => {
  const { EventEmitter } = await import('node:events');
  const client = new EventEmitter();
  const result = await initTempChannels(client, {
    DISCORD_TOKEN: 't',
    CLIENT_ID: '111',
    TEMP_CHANNELS_ENABLED: '0',
  });
  assert.equal(result.enabled, false);
  assert.equal(client.eventNames().length, 0);
});
