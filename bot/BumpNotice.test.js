import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

// BumpNotice.js は読み込み時に環境変数とデータディレクトリを確定するので、
// import より前にテスト用の値を入れる。
const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'bump-notice-test-'));
process.env.BUMP_DATA_DIR = dataDir;
process.env.MAIN_BUMP_CHANNEL_ID = 'main-channel';
process.env.BUMP_SURVEIL_GUILD = 'guild-1';
for (const slot of ['0', '3', '6', '9', '12', '15', '18', '22']) {
  process.env[`THREAD_WEEKDAY_${slot}`] = 'thread-channel';
  process.env[`THREAD_HOLIDAY_${slot}`] = 'thread-channel';
}
delete process.env.TO_TTS_BOT_IP;
delete process.env.TTS_BUMP_SERVER_SECRET;

const {
  buildNextBumpState,
  decideBumpRestore,
  notifyTtsBump,
  setupNextBumpOnStartup,
  stopBumpCountdown
} = await import('./BumpNotice.js');

const stateFile = path.join(dataDir, 'Nextbump.json');

function writeState(state) {
  fs.writeFileSync(stateFile, JSON.stringify(state, null, 2));
}

function readState() {
  return JSON.parse(fs.readFileSync(stateFile, 'utf-8'));
}

// Discord クライアントの代わり。送信・編集・名前変更を記録する。
function fakeClient() {
  const sent = [];
  const renamed = [];
  const messages = new Map();
  let nextId = 1;

  function makeMessage(channelId) {
    const message = {
      id: `msg-${nextId++}`,
      channelId,
      editable: true,
      edits: [],
      deleted: false,
      async edit(payload) { this.edits.push(payload); return this; },
      async delete() { this.deleted = true; }
    };
    messages.set(message.id, message);
    return message;
  }

  function makeChannel(id) {
    return {
      id,
      async send(payload) {
        const message = makeMessage(id);
        sent.push({ channelId: id, payload, message });
        return message;
      },
      async setName(name) { renamed.push({ channelId: id, name }); },
      messages: {
        async fetch(messageId) {
          const message = messages.get(messageId);
          if (!message || message.channelId !== id) throw new Error('Unknown Message');
          return message;
        }
      }
    };
  }

  const channels = new Map([
    ['main-channel', makeChannel('main-channel')],
    ['thread-channel', makeChannel('thread-channel')]
  ]);

  return {
    sent,
    renamed,
    messages,
    makeMessage,
    channels: {
      async fetch(id) {
        const channel = channels.get(id);
        if (!channel) throw new Error(`Unknown Channel ${id}`);
        return channel;
      }
    }
  };
}

test('decideBumpRestore: 状態なし・壊れた時刻は何もしない', () => {
  assert.equal(decideBumpRestore({}), 'none');
  assert.equal(decideBumpRestore(null), 'none');
  assert.equal(decideBumpRestore({ nextBumpTime: 'not-a-date' }), 'none');
});

test('decideBumpRestore: 未来で未通知ならカウントダウン再開', () => {
  const now = new Date('2026-12-18T12:00:00+09:00');
  const state = { nextBumpTime: '2026-12-18T13:00:00+09:00', notified: false };
  assert.equal(decideBumpRestore(state, now), 'resume-countdown');
});

test('decideBumpRestore: 過ぎていて未通知なら1回だけ通知', () => {
  const now = new Date('2026-12-18T12:00:00+09:00');
  const state = { nextBumpTime: '2026-12-18T11:00:00+09:00', notified: false };
  assert.equal(decideBumpRestore(state, now), 'notify-now');
});

test('decideBumpRestore: 通知済みなら時刻を過ぎていても何もしない（再起動で再通知しない）', () => {
  const now = new Date('2026-12-18T12:00:00+09:00');
  const state = { nextBumpTime: '2026-12-16T01:59:47+09:00', notified: true };
  assert.equal(decideBumpRestore(state, now), 'none');
});

test('buildNextBumpState: 復元に必要な項目をすべて保存する', () => {
  const bumpTime = new Date('2026-12-18T14:00:00+09:00');
  const state = buildNextBumpState({ bumpTime, guildId: 'guild-1', bumpFromMain: true });
  assert.equal(state.nextBumpTime, bumpTime.toISOString());
  assert.equal(state.guildId, 'guild-1');
  assert.equal(state.bumpFromMain, true);
  assert.equal(state.notified, false);
  assert.equal(state.countdownMessageId, null);
});

test('再起動復元: 通知済みの過去状態では送信・名前変更・書き換えをしない', async () => {
  const state = {
    nextBumpTime: new Date(Date.now() - 60 * 60 * 1000).toISOString(),
    nextBumpDisplayText: 'x',
    guildId: 'guild-1',
    notified: true
  };
  writeState(state);
  const before = fs.readFileSync(stateFile, 'utf-8');

  const client = fakeClient();
  await setupNextBumpOnStartup(client);
  // もう一度「再起動」しても同じ
  await setupNextBumpOnStartup(client);

  assert.equal(client.sent.length, 0);
  assert.equal(client.renamed.length, 0);
  assert.equal(fs.readFileSync(stateFile, 'utf-8'), before);
});

test('再起動復元: 停止中に過ぎた未通知は1回だけ通知し、再起動しても繰り返さない', async () => {
  writeState({
    nextBumpTime: new Date(Date.now() - 60 * 1000).toISOString(),
    guildId: 'guild-1',
    notified: false
  });

  const client = fakeClient();
  await setupNextBumpOnStartup(client);
  assert.equal(client.sent.length, 1);
  assert.equal(client.sent[0].channelId, 'thread-channel');
  assert.equal(client.sent[0].payload.content, '@here');
  assert.equal(readState().notified, true);
  assert.equal(client.renamed.length, 1);

  // 再起動を繰り返しても再通知しない
  await setupNextBumpOnStartup(client);
  await setupNextBumpOnStartup(client);
  assert.equal(client.sent.length, 1);
  assert.equal(client.renamed.length, 1);
});

test('再起動復元: 未来の状態は既存カウントダウンメッセージを引き継ぐ', async () => {
  const client = fakeClient();
  const existing = client.makeMessage('main-channel');
  writeState({
    nextBumpTime: new Date(Date.now() + 60 * 60 * 1000).toISOString(),
    guildId: 'guild-1',
    bumpFromMain: false,
    countdownChannelId: 'main-channel',
    countdownMessageId: existing.id,
    notified: false
  });

  await setupNextBumpOnStartup(client);
  // 新しいメッセージは投稿されず、既存メッセージが編集される
  assert.equal(client.sent.length, 0);
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.ok(existing.edits.length >= 1);

  // 再起動しても増えない
  await setupNextBumpOnStartup(client);
  assert.equal(client.sent.length, 0);
  stopBumpCountdown();
});

test('再起動復元: カウントダウンメッセージが無ければ1回だけ投稿してIDを保存する', async () => {
  writeState({
    nextBumpTime: new Date(Date.now() + 60 * 60 * 1000).toISOString(),
    guildId: 'guild-1',
    notified: false
  });

  const client = fakeClient();
  await setupNextBumpOnStartup(client);
  assert.equal(client.sent.length, 1);
  assert.equal(client.sent[0].channelId, 'main-channel');
  assert.equal(readState().countdownMessageId, client.sent[0].message.id);
  assert.equal(readState().countdownChannelId, 'main-channel');

  // 次の再起動では保存したメッセージを引き継ぐ
  await setupNextBumpOnStartup(client);
  assert.equal(client.sent.length, 1);
  stopBumpCountdown();
});

// BumpServer への通知。認証ヘッダーが付かないと受信側で弾かれる
// （シークレット未設定では待ち受け自体しない）ため、送信側の
// ヘッダー付与をここで固定する。
test('notifyTtsBump: シークレットがあれば X-Bump-Secret ヘッダーを付ける', async () => {
  const calls = [];
  const ok = await notifyTtsBump(
    { message: 'Bumpされました！', guildId: 'guild-1' },
    {
      url: 'http://tts-bot:50030/bump',
      secret: 'test-secret',
      fetchImpl: async (url, options) => {
        calls.push({ url, options });
        return { ok: true, status: 200, text: async () => 'ok' };
      }
    }
  );
  assert.equal(ok, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, 'http://tts-bot:50030/bump');
  assert.equal(calls[0].options.headers['X-Bump-Secret'], 'test-secret');
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    guild_id: 'guild-1',
    message: 'Bumpされました！'
  });
});

test('notifyTtsBump: シークレット未設定ならヘッダーを付けない', async () => {
  const calls = [];
  const ok = await notifyTtsBump(
    { message: 'Bumpできます！', guildId: 'guild-1' },
    {
      url: 'http://tts-bot:50030/bump',
      secret: undefined,
      fetchImpl: async (url, options) => {
        calls.push({ url, options });
        return { ok: true, status: 200, text: async () => 'ok' };
      }
    }
  );
  assert.equal(ok, true);
  assert.equal(calls.length, 1);
  assert.ok(!('X-Bump-Secret' in calls[0].options.headers));
});

test('notifyTtsBump: 宛先未設定なら送信しない', async () => {
  let called = false;
  const ok = await notifyTtsBump(
    { message: 'Bumpできます！', guildId: 'guild-1' },
    {
      url: undefined,
      secret: 'test-secret',
      fetchImpl: async () => { called = true; }
    }
  );
  assert.equal(ok, false);
  assert.equal(called, false);
});
