// 権限上書き・アクセス制御の組み立て。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  OverwriteType,
  PermissionFlagsBits,
} from 'discord.js';
import { collectionValues } from './helpers.js';

const P = PermissionFlagsBits;

export function createTempChannelAccess(ctx) {
  // Botに足りない権限の表示名一覧。channel を渡すとそのチャンネルでの権限で見る。
  function missingBotPermissions(guild, channel, needed) {
    const me = guild?.members?.me;
    if (!me) return needed.map(([, label]) => label);
    let permissions = me.permissions;
    if (channel && typeof me.permissionsIn === 'function') {
      try {
        permissions = me.permissionsIn(channel);
      } catch {
        /* ギルド全体の権限で代用する */
      }
    }
    if (permissions?.has?.(P.Administrator)) return [];
    return needed
      .filter(([flag]) => !permissions?.has?.(flag))
      .map(([, label]) => label);
  }

  function botOverwrites(guild) {
    return {
      id: guild.members.me.id,
      type: OverwriteType.Member,
      allow: [
        P.ViewChannel,
        P.SendMessages,
        P.ReadMessageHistory,
        P.ManageChannels,
        P.ManageMessages,
      ],
    };
  }

  // --- 権限上書きの組み立て ---
  // 一時VCは permissionOverwrites を明示して作るため、入口VCやカテゴリの
  // 上書きは自動では引き継がれない。access 設定に応じてここで組み立てる
  // （既定 inherit は入口VCの上書きをそのままコピーする。認証済みロール
  // だけ入れるVCの隣に作っても、そのロールが入れるようにするため）。
  const ALL_FLAGS = [...new Set(Object.values(P).filter((v) => typeof v === 'bigint'))];

  function overwriteBitfield(value) {
    if (typeof value === 'bigint') return value;
    if (typeof value === 'number') return BigInt(value);
    if (Array.isArray(value)) {
      return value.reduce((bits, flag) => bits | BigInt(flag), 0n);
    }
    if (value && typeof value === 'object' && 'bitfield' in value) {
      return BigInt(value.bitfield);
    }
    return 0n;
  }

  function flagsFromBitfield(bits) {
    return ALL_FLAGS.filter((flag) => (bits & flag) === flag);
  }

  // 上書きを id ごとにマージする作業用マップ
  function overwriteMap() {
    const map = new Map();
    return {
      add(id, type, allowFlags = [], denyFlags = []) {
        if (!id) return;
        const entry = map.get(id) ?? { id, type, allow: 0n, deny: 0n };
        for (const flag of allowFlags) {
          entry.allow |= BigInt(flag);
          entry.deny &= ~BigInt(flag);
        }
        for (const flag of denyFlags) {
          entry.deny |= BigInt(flag);
          entry.allow &= ~BigInt(flag);
        }
        map.set(id, entry);
      },
      addRaw(overwrite) {
        if (!overwrite?.id) return;
        const entry = map.get(overwrite.id) ?? {
          id: overwrite.id,
          type: overwrite.type,
          allow: 0n,
          deny: 0n,
        };
        const allow = overwriteBitfield(overwrite.allow);
        const deny = overwriteBitfield(overwrite.deny);
        entry.allow = (entry.allow | allow) & ~deny;
        entry.deny = (entry.deny | deny) & ~allow;
        map.set(overwrite.id, entry);
      },
      denyConnectExcept(exceptIds) {
        for (const entry of map.values()) {
          if (exceptIds.has(entry.id)) continue;
          entry.deny |= P.Connect;
          entry.allow &= ~P.Connect;
        }
      },
      list() {
        return [...map.values()].map((entry) => ({
          id: entry.id,
          type: entry.type,
          allow: flagsFromBitfield(entry.allow),
          deny: flagsFromBitfield(entry.deny),
        }));
      },
    };
  }

  function channelOverwrites(channel) {
    return collectionValues(channel?.permissionOverwrites?.cache);
  }

  const VOICE_ACCESS_FLAGS = [P.ViewChannel, P.Connect, P.Speak, P.Stream];

  // 一時VCの権限上書き。locked のときは参加者・所有者・担当・Bot以外は
  // 接続できない（許可ロールや引き継いだ上書きも含めて塞ぐ）。
  function voiceAccessOverwrites(
    guild,
    setup,
    triggerChannel,
    { ownerId = null, locked = false, participantIds = [] } = {},
  ) {
    const map = overwriteMap();
    const access = setup?.access ?? 'inherit';
    // 所有者・参加者は連携アカウント全員へ展開する（サブ垢で入っても
    // メイン垢で入れる・鍵付きでも締め出されないように）。
    const ownerIds = ownerId ? ctx.identity.expandUserIds([ownerId]) : [];
    const expandedParticipantIds = ctx.identity.expandUserIds(participantIds);
    if (access === 'inherit') {
      for (const overwrite of channelOverwrites(triggerChannel)) {
        map.addRaw(overwrite);
      }
    } else if (access === 'everyone') {
      map.add(guild.roles.everyone.id, OverwriteType.Role, VOICE_ACCESS_FLAGS);
    } else if (access === 'role') {
      map.add(guild.roles.everyone.id, OverwriteType.Role, [], [P.ViewChannel, P.Connect]);
      map.add(setup.allowedRoleId, OverwriteType.Role, VOICE_ACCESS_FLAGS);
    } else if (access === 'private') {
      map.add(guild.roles.everyone.id, OverwriteType.Role, [], [P.ViewChannel, P.Connect]);
    }
    if (setup?.staffRoleId) {
      map.add(setup.staffRoleId, OverwriteType.Role, [...VOICE_ACCESS_FLAGS, P.MoveMembers]);
    }
    for (const id of ownerIds) {
      map.add(id, OverwriteType.Member, VOICE_ACCESS_FLAGS);
    }
    const bot = botOverwrites(guild);
    map.add(bot.id, bot.type, [...bot.allow, P.Connect, P.Speak]);
    // TTS親＋子Botは読み上げのため接続・発言できるようにする
    // （鍵をかけても締め出さない）。
    for (const ttsBotId of ctx.ttsBotUserIds) {
      map.add(ttsBotId, OverwriteType.Member, VOICE_ACCESS_FLAGS);
    }
    if (locked) {
      const except = new Set(
        [bot.id, ...ownerIds, setup?.staffRoleId, ...expandedParticipantIds, ...ctx.ttsBotUserIds].filter(Boolean),
      );
      map.denyConnectExcept(except);
      for (const userId of expandedParticipantIds) {
        map.add(userId, OverwriteType.Member, VOICE_ACCESS_FLAGS);
      }
    }
    return map.list();
  }

  // チャンネルの直後に置くための position（取れない環境では指定しない）
  function positionAfter(channel) {
    return Number.isFinite(channel?.position) ? channel.position + 1 : undefined;
  }

  // チャンネルが「確実に無い」かを見る。一時的なAPIエラーでは
  // null（不明）を返し、記録を誤って消さないようにする。
  async function channelDefinitelyMissing(guild, channelId) {
    if (!channelId) return true;
    if (guild.channels?.cache?.get?.(channelId)) return false;
    try {
      await guild.channels.fetch(channelId);
      return false;
    } catch (err) {
      return err?.code === 10003; // Unknown Channel
    }
  }

  return {
    missingBotPermissions,
    botOverwrites,
    overwriteBitfield,
    flagsFromBitfield,
    overwriteMap,
    channelOverwrites,
    voiceAccessOverwrites,
    positionAfter,
    channelDefinitelyMissing,
  };
}
