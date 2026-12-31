import assert from 'node:assert/strict';
import test from 'node:test';
import { bigEmojiRows, sendWithReveal } from './gacha-reveal.js';

const EMOJIS = Array.from({ length: 10 }, (_, i) => `e${i}`);

test('bigEmojiRows: 5枚ずつ # 見出し行、未開示は伏せ絵文字', () => {
  assert.deepEqual(bigEmojiRows(EMOJIS), ['# e0 e1 e2 e3 e4', '# e5 e6 e7 e8 e9']);
  assert.deepEqual(
    bigEmojiRows(EMOJIS, 0),
    ['# ❓ ❓ ❓ ❓ ❓', '# ❓ ❓ ❓ ❓ ❓'],
  );
  assert.deepEqual(
    bigEmojiRows(EMOJIS, 3),
    ['# e0 e1 e2 ❓ ❓', '# ❓ ❓ ❓ ❓ ❓'],
  );
  assert.deepEqual(bigEmojiRows(['e0']), ['# e0']);
  assert.deepEqual(bigEmojiRows([]), []);
});

test('bigEmojiRows: EMOJI_MASKED で伏せ絵文字を差し替えられる', () => {
  process.env.EMOJI_MASKED = '<:masked:1>';
  try {
    assert.deepEqual(
      bigEmojiRows(['e0', 'e1'], 1),
      ['# e0 <:masked:1>'],
    );
  } finally {
    delete process.env.EMOJI_MASKED;
  }
});

test('sendWithReveal: 伏せ→1枚ずつ→最終形の編集列', async () => {
  const sent = [];
  const edits = [];
  const sleeps = [];
  const message = await sendWithReveal({
    send: async (content) => {
      sent.push(content);
      return { async edit(next) { edits.push(next); } };
    },
    headerLines: ['ヘッダー'],
    emojis: EMOJIS,
    restLines: ['詳細'],
    revealIntervalMs: 950,
    sleep: async (ms) => { sleeps.push(ms); },
  });
  assert.ok(message);
  assert.deepEqual(sleeps, Array(10).fill(950));
  assert.equal(sent.length, 1);
  assert.equal(sent[0], 'ヘッダー\n# ❓ ❓ ❓ ❓ ❓\n# ❓ ❓ ❓ ❓ ❓');
  assert.equal(edits.length, 10);
  assert.equal(edits[0], 'ヘッダー\n# e0 ❓ ❓ ❓ ❓\n# ❓ ❓ ❓ ❓ ❓');
  assert.equal(edits[5], 'ヘッダー\n# e0 e1 e2 e3 e4\n# e5 ❓ ❓ ❓ ❓');
  // 最終形だけ詳細行が付く
  assert.equal(edits[9], 'ヘッダー\n# e0 e1 e2 e3 e4\n# e5 e6 e7 e8 e9\n詳細');
  for (const content of edits.slice(0, 9)) {
    assert.ok(!content.includes('詳細'));
  }
});

test('sendWithReveal: 編集失敗時は最終形を送り直す', async () => {
  const resent = [];
  const message = await sendWithReveal({
    send: async () => ({
      async edit() { throw new Error('edit failed'); },
    }),
    resend: async (content) => { resent.push(content); return { resent: true }; },
    headerLines: ['ヘッダー'],
    emojis: EMOJIS,
    restLines: ['詳細'],
    sleep: async () => {},
  });
  assert.deepEqual(message, { resent: true });
  assert.equal(resent.length, 1);
  assert.equal(resent[0], 'ヘッダー\n# e0 e1 e2 e3 e4\n# e5 e6 e7 e8 e9\n詳細');
});

test('sendWithReveal: 間隔0・絵文字なしは最終形を直接送る', async () => {
  const sent = [];
  const send = async (content) => { sent.push(content); return { content }; };
  await sendWithReveal({
    send,
    headerLines: ['ヘッダー'],
    emojis: EMOJIS,
    restLines: ['詳細'],
    revealIntervalMs: 0,
    sleep: async () => { throw new Error('sleep should not be called'); },
  });
  await sendWithReveal({
    send,
    headerLines: ['ヘッダー'],
    emojis: [],
    restLines: ['詳細'],
    sleep: async () => { throw new Error('sleep should not be called'); },
  });
  assert.deepEqual(sent, [
    'ヘッダー\n# e0 e1 e2 e3 e4\n# e5 e6 e7 e8 e9\n詳細',
    'ヘッダー\n詳細',
  ]);
});
