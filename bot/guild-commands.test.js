import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  registerGuildCommandProvider,
  combinedGuildCommands,
  resetGuildCommandRegistry,
} from './guild-commands.js';

function fakeRestFactory(calls) {
  return () => ({
    put: async (route, { body }) => {
      calls.push({ route, body: body.map((c) => c.name) });
      return body;
    },
  });
}

test('複数提供元のコマンドは和集合でPUTされ、後勝ちで消えない', async () => {
  resetGuildCommandRegistry();
  const calls = [];
  const deps = { restFactory: fakeRestFactory(calls) };
  const base = { clientId: '111', token: 't', guildId: '222' };

  await registerGuildCommandProvider(
    { ...base, providerId: 'level', commands: [{ name: 'rank' }, { name: 'top' }] },
    deps,
  );
  await registerGuildCommandProvider(
    { ...base, providerId: 'temp-channels', commands: [{ name: 'ticket' }, { name: 'voice' }] },
    deps,
  );

  assert.deepEqual(calls.at(-1).body, ['rank', 'top', 'ticket', 'voice']);
  assert.deepEqual(
    combinedGuildCommands('222').map((c) => c.name),
    ['rank', 'top', 'ticket', 'voice'],
  );
});

test('登録順が逆でも最終的な和集合は同じ', async () => {
  resetGuildCommandRegistry();
  const calls = [];
  const deps = { restFactory: fakeRestFactory(calls) };
  const base = { clientId: '111', token: 't', guildId: '222' };

  await registerGuildCommandProvider(
    { ...base, providerId: 'temp-channels', commands: [{ name: 'ticket' }] },
    deps,
  );
  await registerGuildCommandProvider(
    { ...base, providerId: 'level', commands: [{ name: 'rank' }] },
    deps,
  );

  assert.deepEqual(new Set(calls.at(-1).body), new Set(['ticket', 'rank']));
});

test('ギルドごとに独立している', async () => {
  resetGuildCommandRegistry();
  const calls = [];
  const deps = { restFactory: fakeRestFactory(calls) };

  await registerGuildCommandProvider(
    { clientId: '111', token: 't', guildId: '222', providerId: 'a', commands: [{ name: 'x' }] },
    deps,
  );
  await registerGuildCommandProvider(
    { clientId: '111', token: 't', guildId: '333', providerId: 'a', commands: [{ name: 'y' }] },
    deps,
  );

  assert.deepEqual(combinedGuildCommands('222').map((c) => c.name), ['x']);
  assert.deepEqual(combinedGuildCommands('333').map((c) => c.name), ['y']);
});
