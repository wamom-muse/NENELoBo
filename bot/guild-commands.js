// ギルドコマンドの共有登録。
//
// Discord の PUT /applications/{id}/guilds/{guild}/commands は
// そのギルドのコマンド一覧を丸ごと置き換える。機能モジュール（level /
// temp-channels 等）がそれぞれ PUT すると後勝ちで相手のコマンドを
// 消してしまうため、モジュールはここへ「提供元（provider）」として
// 自分のコマンドを登録し、登録側が全提供元の和集合を1回で PUT する。
//
// - 提供元の登録順に依存しない（後から登録されたら和集合で再 PUT する）。
// - 同名コマンドが複数提供元から来たら、後から登録した方を優先し警告する。
// - 同じギルドへの PUT は直列化し、古い和集合が新しい和集合を
//   上書きしないようにする。
import { REST, Routes } from 'discord.js';

// guildId -> Map<providerId, commandJson[]>
const providersByGuild = new Map();
// guildId -> Promise（PUT の直列化用チェーン）
const putChainByGuild = new Map();

export function combinedGuildCommands(guildId) {
  const providers = providersByGuild.get(guildId);
  if (!providers) return [];
  const byName = new Map();
  for (const [providerId, commands] of providers) {
    for (const command of commands) {
      if (byName.has(command.name)) {
        console.warn(
          `[guild-commands] コマンド /${command.name} が複数の提供元から登録されています` +
            `（${providerId} の定義を優先します）`,
        );
      }
      byName.set(command.name, command);
    }
  }
  return [...byName.values()];
}

/**
 * 機能モジュールのギルドコマンドを登録し、和集合を Discord へ PUT する。
 * deps.restFactory はテスト用の差し替え口（実トークンなしで検証するため）。
 */
export async function registerGuildCommandProvider(
  { clientId, token, guildId, providerId, commands },
  deps = {},
) {
  if (!clientId || !token || !guildId || !providerId) {
    throw new Error('guild-commands: clientId / token / guildId / providerId が必要です');
  }
  let providers = providersByGuild.get(guildId);
  if (!providers) {
    providers = new Map();
    providersByGuild.set(guildId, providers);
  }
  providers.set(providerId, commands);

  const previous = putChainByGuild.get(guildId) ?? Promise.resolve();
  const put = previous
    .catch(() => {})
    .then(async () => {
      // チェーン実行時点で最新の和集合を使う（登録が重なっても取りこぼさない）
      const body = combinedGuildCommands(guildId);
      const rest = deps.restFactory
        ? deps.restFactory(token)
        : new REST({ version: '10' }).setToken(token);
      await rest.put(Routes.applicationGuildCommands(clientId, guildId), { body });
      return body;
    });
  putChainByGuild.set(guildId, put);
  return put;
}

// テスト用: レジストリを空に戻す
export function resetGuildCommandRegistry() {
  providersByGuild.clear();
  putChainByGuild.clear();
}
