import assert from 'node:assert/strict';
import test from 'node:test';
import { resolveAutomodConfig } from './config.js';
import { createDetector } from './logic.js';

const BASE = 1_700_000_000_000;

function makeDetector(env = {}) {
  const { config } = resolveAutomodConfig({
    AUTOMOD_LOG_CHANNEL_ID: '999',
    ...env,
  });
  return createDetector(config);
}

function input(overrides = {}) {
  return {
    guildId: 'guild-1',
    authorId: 'user-1',
    content: 'こんにちは',
    mentionCount: 0,
    mentionsEveryone: false,
    joinedAt: BASE - 30 * 24 * 60 * 60 * 1000, // 参加から30日
    verified: true,
    now: BASE,
    ...overrides,
  };
}

test('通常の投稿は検知されない', () => {
  const detector = makeDetector();
  assert.deepEqual(detector.evaluate(input()), []);
  assert.deepEqual(
    detector.evaluate(input({ content: 'https://example.com 見て', now: BASE + 1000 })),
    [],
  );
});

test('参加直後のリンク・招待リンクを検知する', () => {
  const detector = makeDetector();
  const joinedAt = BASE - 60 * 60 * 1000; // 1時間前参加
  const link = detector.evaluate(
    input({ content: 'https://example.com/free', joinedAt }),
  );
  assert.deepEqual(link.map((f) => f.rule), ['new-member-link']);

  const invite = detector.evaluate(
    input({ content: 'discord.gg/abc123 来て', joinedAt, now: BASE + 1000 }),
  );
  assert.deepEqual(invite.map((f) => f.rule), ['invite-link']);
});

test('認証済みロール未所持のリンクを検知する（ロール設定時）', () => {
  const detector = makeDetector({ AUTOMOD_VERIFIED_ROLE_ID: 'role-verified' });
  const findings = detector.evaluate(
    input({ content: 'https://example.com', verified: false }),
  );
  assert.deepEqual(findings.map((f) => f.rule), ['new-member-link']);
  // 認証済みなら検知しない
  assert.deepEqual(
    detector.evaluate(input({ content: 'https://example.com/2', now: BASE + 1000 })),
    [],
  );
});

test('同一文連投を検知し、クールダウン中は再通知しない', () => {
  const detector = makeDetector();
  const content = '同じ文章です';
  assert.deepEqual(detector.evaluate(input({ content })), []);
  assert.deepEqual(detector.evaluate(input({ content, now: BASE + 1000 })), []);
  const third = detector.evaluate(input({ content, now: BASE + 2000 }));
  assert.deepEqual(third.map((f) => f.rule), ['duplicate']);
  // 4回目も条件は満たすがクールダウンで通知は抑えられる
  assert.deepEqual(detector.evaluate(input({ content, now: BASE + 3000 })), []);
});

test('大量投稿を検知する', () => {
  const detector = makeDetector();
  let findings = [];
  for (let i = 0; i < 6; i++) {
    findings = detector.evaluate(
      input({ content: `投稿${i}`, now: BASE + i * 1000 }),
    );
  }
  assert.deepEqual(findings.map((f) => f.rule), ['flood']);
});

test('メンション累計を検知する', () => {
  const detector = makeDetector();
  assert.deepEqual(
    detector.evaluate(input({ content: 'a', mentionCount: 4 })),
    [],
  );
  assert.deepEqual(
    detector.evaluate(input({ content: 'b', mentionCount: 4, now: BASE + 1000 })),
    [],
  );
  const third = detector.evaluate(
    input({ content: 'c', mentionCount: 4, now: BASE + 2000 }),
  );
  assert.deepEqual(third.map((f) => f.rule), ['mention-flood']);
});

test('@everyone メンションを検知する', () => {
  const detector = makeDetector();
  const findings = detector.evaluate(input({ mentionsEveryone: true }));
  assert.deepEqual(findings.map((f) => f.rule), ['everyone-mention']);
});

test('ユーザーごとに履歴が分かれている', () => {
  const detector = makeDetector();
  const content = '同じ文章です';
  detector.evaluate(input({ content }));
  detector.evaluate(input({ content, authorId: 'user-2', now: BASE + 1000 }));
  // user-1 はまだ2回目なので検知されない
  assert.deepEqual(detector.evaluate(input({ content, now: BASE + 2000 })), []);
});
