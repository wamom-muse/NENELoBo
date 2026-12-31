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
// 連動ガチャのカタログ（2027-01-01 12:00 JST 時点のフィクスチャ）
const LINKED_NOW = Date.UTC(2027, 0, 1, 3, 0, 0);
const catalogPath = path.join(dataDir, 'gacha-catalog.json');
fs.writeFileSync(catalogPath, JSON.stringify({
  version: 1,
  generatedAt: LINKED_NOW,
  characters: { 10: '星乃一歌' },
  cards: [
    { id: 1, rarity: 'rarity_4', prefix: '恒常PU', characterId: 10, supplyType: 'normal', releaseAt: LINKED_NOW - 1000 },
    { id: 2, rarity: 'rarity_4', prefix: '限定PU', characterId: 10, supplyType: 'term_limited', releaseAt: LINKED_NOW - 1000 },
    { id: 4, rarity: 'rarity_3', prefix: '星3', characterId: 10, supplyType: 'normal', releaseAt: LINKED_NOW - 1000 },
    { id: 5, rarity: 'rarity_2', prefix: '星2', characterId: 10, supplyType: 'normal', releaseAt: LINKED_NOW - 1000 },
  ],
  gachas: [{
    id: 100, name: '恒常ガチャ', startAt: LINKED_NOW - 1000, endAt: LINKED_NOW + 100000,
    rates: { rarity_2: 88.5, rarity_3: 8.5, rarity_4: 3 },
    pickupCardIds: [1],
    details: [
      { cardId: 1, weight: 400000 },
      { cardId: 4, weight: 1000 },
      { cardId: 5, weight: 1000 },
    ],
    behaviors: [{ type: 'normal', costResourceType: 'jewel', costResourceQuantity: 3000 }],
  }],
  everInGachaCardIds: [1, 2, 4, 5],
}));
process.env.BUMP_GACHA_CATALOG_PATH = catalogPath;
delete process.env.TO_TTS_BOT_IP;
delete process.env.TTS_BUMP_SERVER_SECRET;

const {
  buildNextBumpState,
  decideBumpRestore,
  notifyTtsBump,
  setupNextBumpOnStartup,
  stopBumpCountdown,
  shouldUseLinkedBumpGacha,
  runLinkedBumpGacha
} = await import('./BumpNotice.js');

const stateFile = path.join(dataDir, 'Nextbump.json');
const stubIsHoliday = async () => false;

async function waitFor(predicate, { timeoutMs = 2000, intervalMs = 5 } = {}) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() >= deadline) {
      throw new Error(`waitFor timed out after ${timeoutMs}ms`);
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}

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
  await setupNextBumpOnStartup(client, { isHolidayImpl: stubIsHoliday });
  // もう一度「再起動」しても同じ
  await setupNextBumpOnStartup(client, { isHolidayImpl: stubIsHoliday });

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
  await setupNextBumpOnStartup(client, { isHolidayImpl: stubIsHoliday });
  assert.equal(client.sent.length, 1);
  assert.equal(client.sent[0].channelId, 'thread-channel');
  assert.equal(client.sent[0].payload.content, '@here');
  assert.equal(readState().notified, true);
  assert.equal(client.renamed.length, 1);

  // 再起動を繰り返しても再通知しない
  await setupNextBumpOnStartup(client, { isHolidayImpl: stubIsHoliday });
  await setupNextBumpOnStartup(client, { isHolidayImpl: stubIsHoliday });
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

  try {
    await setupNextBumpOnStartup(client, { isHolidayImpl: stubIsHoliday });
    // 新しいメッセージは投稿されず、既存メッセージが編集される
    assert.equal(client.sent.length, 0);
    await waitFor(() => existing.edits.length >= 1);
    assert.ok(existing.edits.length >= 1);

    // 再起動しても増えない
    await setupNextBumpOnStartup(client, { isHolidayImpl: stubIsHoliday });
    assert.equal(client.sent.length, 0);
  } finally {
    stopBumpCountdown();
  }
});

test('再起動復元: カウントダウンメッセージが無ければ1回だけ投稿してIDを保存する', async () => {
  writeState({
    nextBumpTime: new Date(Date.now() + 60 * 60 * 1000).toISOString(),
    guildId: 'guild-1',
    notified: false
  });

  const client = fakeClient();
  try {
    await setupNextBumpOnStartup(client, { isHolidayImpl: stubIsHoliday });
    assert.equal(client.sent.length, 1);
    assert.equal(client.sent[0].channelId, 'main-channel');
    assert.equal(readState().countdownMessageId, client.sent[0].message.id);
    assert.equal(readState().countdownChannelId, 'main-channel');

    // 次の再起動では保存したメッセージを引き継ぐ
    await setupNextBumpOnStartup(client, { isHolidayImpl: stubIsHoliday });
    assert.equal(client.sent.length, 1);
  } finally {
    stopBumpCountdown();
  }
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

test('shouldUseLinkedBumpGacha: JST 2027年0時から連動ガチャに切り替わる', () => {
  assert.equal(shouldUseLinkedBumpGacha(Date.UTC(2026, 11, 31, 14, 59, 59)), false);
  assert.equal(shouldUseLinkedBumpGacha(Date.UTC(2026, 11, 31, 15, 0, 0)), true);
});

test('連動Bumpガチャ: 精算→抽選→シール付与→保存まで通る', async () => {
  const gachaStateFile = path.join(dataDir, 'bumpGachaCount2027.json');
  // 終了済み限定ガチャのシール300枚（天井交換待ち）を仕込む
  fs.writeFileSync(gachaStateFile, JSON.stringify({
    version: 2,
    count: 30,
    ownedCardIds: [],
    tickets: { normal: 0, limited: 0 },
    gachaSeals: {
      101: {
        name: '終わった限定ガチャ',
        endAt: LINKED_NOW - 1,
        ticketType: 'limited',
        seals: 300,
        bonusPoints: 0,
        convertedTickets: 0,
        pickupCards: [{ cardId: 2, supplyType: 'term_limited' }],
      },
    },
  }));

  const sent = [];
  const edits = [];
  const channel = {
    async send(text) {
      sent.push(text);
      return { async edit(next) { edits.push(next); } };
    },
  };
  await runLinkedBumpGacha(channel, {
    nowMs: LINKED_NOW, random: () => 0, revealIntervalMs: 1, sleep: async () => {},
  });

  // 1投稿にまとまり、編集で1枚ずつ開示されて最終形になる
  assert.equal(sent.length, 1);
  assert.match(sent[0], /Bumpガチャ31回目/);
  assert.equal(edits.length, 10);
  const final = edits[edits.length - 1];
  assert.match(final, /Bumpガチャ31回目/);
  // ヘッダーの分類行（未所持PUは抽選前、終了日時はJST）
  assert.match(final, /-# \[新規恒常\] 恒常ガチャ（未所持PU 1\/1・星4率3%・1\/1 12:01まで）/);
  assert.match(final, /精算「終わった限定ガチャ」: 天井交換 \[★4\] 限定PU 星乃一歌/);
  assert.match(final, /シール 10\/300/);
  // 券はこのガチャ（恒常）に対応する緑だけ出す
  assert.match(final, /シール 10\/300（券 緑0）/);
  // 累計は > -# で小さく、星1は0枚なので行が出ない
  assert.match(final, /> -# 収集率 全体/);
  assert.match(final, /> -# 星2\.+\d+枚/);
  assert.doesNotMatch(final, /星1\./);
  assert.doesNotMatch(final, /❓/); // 最終形に伏せ字は残らない
  // カード絵文字の2行は見出し記法で大きく表示する
  assert.equal(final.match(/^# /gm).length, 2);

  const saved = JSON.parse(fs.readFileSync(gachaStateFile, 'utf-8'));
  assert.equal(saved.count, 31);
  assert.ok(saved.ownedCardIds.includes(2)); // 天井交換で入手
  assert.equal(saved.gachaSeals['100'].seals, 10);
  assert.equal(saved.gachaSeals['100'].bonusPoints, 5); // 10回×0.5P
  assert.equal(saved.gachaSeals['101'], undefined); // 精算済みは消える
});

test('連動Bumpガチャ: 絵文字環境変数がシール行・累計行に反映される', async () => {
  process.env.EMOJI_FRAGMENT = '<:fragment:1>';
  process.env.EMOJI_CRYSTAL = '<:crystal:2>';
  process.env.EMOJI_TICKET_NORMAL = '<:ticketN:3>';
  process.env.EMOJI_TICKET_LIMITED = '<:ticketL:4>';
  process.env.EMOJI_SEAL_NORMAL = '<:sealN:5>';
  try {
    let final = '';
    const channel = {
      async send(text) {
        final = text;
        return { async edit(next) { final = next; } };
      },
    };
    await runLinkedBumpGacha(channel, {
      nowMs: LINKED_NOW, random: () => 0, revealIntervalMs: 0,
    });
    // シール行の券は対応する色（恒常ガチャなので緑）だけ。累計行は両色出す。
    assert.match(final, /<:sealN:5> \d+\/300（券 <:ticketN:3>\d+）/);
    assert.match(final, /> -# <:fragment:1>想いのカケラ/);
    assert.match(final, /> -# <:crystal:2>純結晶/);
    assert.match(final, /> -# <:ticketN:3>\.+0枚/);
    assert.match(final, /> -# <:ticketL:4>\.+0枚/);
  } finally {
    delete process.env.EMOJI_FRAGMENT;
    delete process.env.EMOJI_CRYSTAL;
    delete process.env.EMOJI_TICKET_NORMAL;
    delete process.env.EMOJI_TICKET_LIMITED;
    delete process.env.EMOJI_SEAL_NORMAL;
  }
});

test('連動Bumpガチャ: 開示編集が失敗しても最終形が送り直される', async () => {
  const sent = [];
  const channel = {
    async send(text) {
      sent.push(text);
      return { async edit() { throw new Error('edit failed'); } };
    },
  };
  await runLinkedBumpGacha(channel, {
    nowMs: LINKED_NOW, random: () => 0, revealIntervalMs: 1, sleep: async () => {},
  });
  assert.equal(sent.length, 2);
  assert.match(sent[1], /Bumpガチャ累計/);
  assert.doesNotMatch(sent[1], /❓/);
});
