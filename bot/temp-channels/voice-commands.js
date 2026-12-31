// /temp-voice コマンド（setup/disable/status/所有者操作）。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  ChannelType,
  PermissionFlagsBits,
} from 'discord.js';
import {
  pairedTextChannelName,
  sanitizeVoiceChannelName,
} from './logic.js';
import { humanMembers, hasRole, isChannelAdmin } from './helpers.js';

const P = PermissionFlagsBits;

export function createTempChannelVoiceCommands(ctx) {
  const { state, save, replyEphemeral, fetchChannel } = ctx;
  const notifyTtsStop = (...args) => ctx.notifyTtsStop(...args);
  const missingBotPermissions = (...args) => ctx.missingBotPermissions(...args);
  const setupsInGuild = (...args) => ctx.setupsInGuild(...args);
  const tempVoicesForSetup = (...args) => ctx.tempVoicesForSetup(...args);
  const grantTextAccess = (...args) => ctx.grantTextAccess(...args);
  const deleteTempVoice = (...args) => ctx.deleteTempVoice(...args);
  const ensureBasePairedText = (...args) => ctx.ensureBasePairedText(...args);
  const syncPairedTextVisibility = (...args) => ctx.syncPairedTextVisibility(...args);
  const applyVoiceAccess = (...args) => ctx.applyVoiceAccess(...args);
  const reconcileOverflow = (...args) => ctx.reconcileOverflow(...args);
  const handleVoiceLeave = (...args) => ctx.handleVoiceLeave(...args);

  async function handleVoiceSetup(interaction) {
    if (!isChannelAdmin(interaction.member)) {
      return replyEphemeral(interaction, '設定は管理者（チャンネルの管理権限）だけができるよ。');
    }
    const guild = interaction.guild;
    const channel = interaction.options.getChannel('channel');
    if (channel.type !== ChannelType.GuildVoice) {
      return replyEphemeral(interaction, '入口はボイスチャンネルを指定してね。');
    }
    const mode = interaction.options.getString('mode');
    const category =
      interaction.options.getChannel('category') ??
      (channel.parent?.type === ChannelType.GuildCategory ? channel.parent : null);

    const needed = [[P.ManageChannels, 'チャンネルの管理']];
    if (mode === 'owner') needed.push([P.MoveMembers, 'メンバーを移動']);
    const missing = missingBotPermissions(guild, category, needed);
    if (missing.length) {
      return replyEphemeral(
        interaction,
        `Botに権限が足りないよ: ${missing.join('、')}。サーバー設定でBotのロールに付けてからもう一度試してね。`,
      );
    }

    const allowedRole = interaction.options.getRole?.('allowed_role') ?? null;
    const staffRole = interaction.options.getRole?.('staff_role') ?? null;
    const access =
      interaction.options.getString('access') ?? (allowedRole ? 'role' : 'inherit');
    if (access === 'role' && !allowedRole) {
      return replyEphemeral(
        interaction,
        'access が「指定ロールだけ」のときは allowed_role も指定してね。',
      );
    }
    if (allowedRole?.id === guild.roles.everyone.id) {
      return replyEphemeral(
        interaction,
        'allowed_role に @everyone は指定できないよ。全員入れるなら access を「全員」にしてね。',
      );
    }
    if (staffRole?.id === guild.roles.everyone.id) {
      return replyEphemeral(interaction, 'staff_role に @everyone は指定できないよ。');
    }
    const bitrateKbps = interaction.options.getInteger('bitrate');

    const previous = state().voiceSetups[channel.id];
    const setup = {
      guildId: guild.id,
      mode,
      categoryId: category?.id ?? null,
      access,
      allowedRoleId: allowedRole?.id ?? null,
      staffRoleId: staffRole?.id ?? null,
      pairedText: interaction.options.getBoolean('paired_text') ?? true,
      textVisibility: interaction.options.getString('text_visibility') ?? 'participants',
      nameTemplate: interaction.options.getString('name_template'),
      userLimit:
        interaction.options.getInteger('user_limit') ??
        (mode === 'overflow' ? channel.userLimit || 0 : 0),
      maxRooms: interaction.options.getInteger('max_rooms') ?? 20,
      bitrate: bitrateKbps ? bitrateKbps * 1000 : null,
      accessVersion: 1,
      baseTextChannelId: previous?.baseTextChannelId ?? null,
      createdBy: interaction.user.id,
      createdAt: previous?.createdAt ?? new Date().toISOString(),
    };
    state().voiceSetups[channel.id] = setup;
    save();

    // 聞き専テキスト（入口VC分）の付け外し
    if (mode === 'overflow' && setup.pairedText) {
      await ensureBasePairedText(guild, channel.id, setup, channel).catch((err) =>
        console.error('[temp-channels] 聞き専テキスト作成に失敗:', err),
      );
      await reconcileOverflow(guild, channel.id);
    } else if (setup.baseTextChannelId) {
      notifyTtsStop(guild.id, channel.id);
      const text = await fetchChannel(guild, setup.baseTextChannelId);
      await text?.delete('一時VC設定の変更により聞き専テキストを削除').catch(() => {});
      setup.baseTextChannelId = null;
      save();
    }
    if (!setup.pairedText) {
      // 聞き専なしに変えたら既存の部屋の自動読み上げも止める
      for (const [voiceId] of tempVoicesForSetup(channel.id)) {
        notifyTtsStop(guild.id, voiceId);
      }
    }
    // 既存の部屋にも新しい access 設定を反映する
    for (const [voiceId, record] of tempVoicesForSetup(channel.id)) {
      await applyVoiceAccess(guild, channel.id, setup, voiceId, record);
    }
    if (setup.pairedText) {
      await syncPairedTextVisibility(guild, channel.id, setup);
    }

    const modeText =
      mode === 'owner'
        ? `<#${channel.id}> に入ると、その人の名前の部屋が作られて移動するよ。全員抜けると部屋は消えるよ。`
        : `<#${channel.id}> に人が入ったら、空きの増設VCを用意するよ。誰もいなくなれば増設分は消えるよ。`;
    const accessText = {
      inherit: '入れる人は入口VCと同じ権限設定を引き継ぐよ。',
      role: `入れるのは <@&${setup.allowedRoleId}> だけだよ。`,
      everyone: '誰でも入れるよ。',
      private: '入れるのは部屋の所有者だけだよ。',
    }[setup.access];
    const staffText = setup.staffRoleId
      ? `担当ロール <@&${setup.staffRoleId}> は鍵付きでも入れて操作もできるよ。`
      : '';
    const textText = setup.pairedText
      ? `聞き専テキストもセットで作るよ（見られる人: ${setup.textVisibility === 'everyone' ? 'VCに入れる人全員' : 'VC参加者だけ'}）。`
      : '聞き専テキストは作らないよ。';
    return replyEphemeral(
      interaction,
      `${previous ? '設定を更新したよ。' : '設定したよ。'}\n${modeText}\n${accessText}${staffText}\n${textText}`,
    );
  }

  async function handleVoiceDisable(interaction) {
    if (!isChannelAdmin(interaction.member)) {
      return replyEphemeral(interaction, '解除は管理者（チャンネルの管理権限）だけができるよ。');
    }
    const guild = interaction.guild;
    const channel = interaction.options.getChannel('channel');
    const setup = state().voiceSetups[channel.id];
    if (!setup || setup.guildId !== guild.id) {
      return replyEphemeral(interaction, 'そのチャンネルには一時VCの設定が無いよ。');
    }
    delete state().voiceSetups[channel.id];
    save();
    notifyTtsStop(guild.id, channel.id);

    if (setup.baseTextChannelId) {
      const text = await fetchChannel(guild, setup.baseTextChannelId);
      await text?.delete('一時VC設定の解除により聞き専テキストを削除').catch(() => {});
    }
    // 空の増設分はすぐ片付け、使用中の部屋は空になった時点で消える
    // （記録が残っている間は handleVoiceLeave が掃除する）
    let kept = 0;
    for (const [channelId] of tempVoicesForSetup(channel.id)) {
      const voice = await fetchChannel(guild, channelId);
      if (!voice || humanMembers(voice).length === 0) {
        await deleteTempVoice(guild, channelId, '一時VC設定の解除により削除');
      } else {
        kept += 1;
        notifyTtsStop(guild.id, channelId);
      }
    }
    return replyEphemeral(
      interaction,
      `設定を解除したよ。${kept ? `使用中の部屋が${kept}件あるから、空になった時点で片付けるよ。` : ''}`,
    );
  }

  async function handleVoiceStatus(interaction) {
    if (!isChannelAdmin(interaction.member)) {
      return replyEphemeral(interaction, '一覧を見られるのは管理者だけだよ。');
    }
    const setups = setupsInGuild(interaction.guildId);
    if (!setups.length) {
      return replyEphemeral(
        interaction,
        '一時VCの設定はまだ無いよ。`/temp-voice setup` で入口を設定してね。',
      );
    }
    const lines = ['**一時VCの設定**'];
    for (const [triggerId, setup] of setups) {
      const rooms = tempVoicesForSetup(triggerId);
      const accessLabel = {
        inherit: '入口VCと同じ',
        role: `<@&${setup.allowedRoleId}>だけ`,
        everyone: '全員',
        private: '所有者だけ',
      }[setup.access ?? 'inherit'];
      lines.push(
        `- <#${triggerId}>: ${setup.mode === 'owner' ? '個人部屋' : '増設'} / 入れる人 ${accessLabel}${setup.staffRoleId ? ` / 担当 <@&${setup.staffRoleId}>` : ''}${setup.bitrate ? ` / ${Math.round(setup.bitrate / 1000)}kbps` : ''} / 聞き専テキスト${setup.pairedText ? `あり（${setup.textVisibility === 'everyone' ? 'VCに入れる人全員' : '参加者だけ'}）` : 'なし'} / 稼働中 ${rooms.length}部屋`,
      );
      for (const [channelId, record] of rooms.slice(0, 10)) {
        lines.push(
          `  - <#${channelId}>${record.ownerId ? ` 所有者 <@${record.ownerId}>` : ''}${record.textChannelId ? ` 聞き専 <#${record.textChannelId}>` : ''}`,
        );
      }
    }
    return replyEphemeral(interaction, lines.join('\n').slice(0, 1900));
  }

  // 所有者操作（rename / lock / unlock / limit / owner）
  async function handleVoiceOwnerCommand(interaction, subcommand) {
    const guild = interaction.guild;
    const voiceChannelId = interaction.member?.voice?.channelId;
    const record = voiceChannelId ? state().tempVoices[voiceChannelId] : null;
    if (!record || record.mode !== 'owner' || record.guildId !== guild.id) {
      return replyEphemeral(
        interaction,
        'この操作は、参加中の個人部屋（入口VCから作られた部屋）の中でだけ使えるよ。',
      );
    }
    const setup = state().voiceSetups[record.setupTriggerId];
    const isStaff = setup?.staffRoleId && hasRole(interaction.member, setup.staffRoleId);
    // 所有者判定は代表ID基準（連携したどのアカウントからでも操作できる）。
    const isOwner =
      record.ownerId &&
      ctx.identity.resolvePrimary(record.ownerId) ===
        ctx.identity.resolvePrimary(interaction.user.id);
    if (!isOwner && !isChannelAdmin(interaction.member) && !isStaff) {
      return replyEphemeral(
        interaction,
        `この部屋の所有者は <@${record.ownerId}> だよ。操作できるのは所有者と管理者${setup?.staffRoleId ? 'と担当ロール' : ''}だけだよ。`,
      );
    }
    const channel = await fetchChannel(guild, voiceChannelId);
    if (!channel) {
      return replyEphemeral(interaction, '部屋が見つからないよ。');
    }

    try {
      if (subcommand === 'rename') {
        const name = sanitizeVoiceChannelName(interaction.options.getString('name'));
        await channel.setName(name);
        if (record.textChannelId) {
          const text = await fetchChannel(guild, record.textChannelId);
          await text
            ?.setName(pairedTextChannelName(name))
            .catch(() => {});
        }
        return replyEphemeral(interaction, `部屋名を「${name}」にしたよ。`);
      }
      if (subcommand === 'lock') {
        record.locked = true;
        save();
        await applyVoiceAccess(guild, record.setupTriggerId, setup ?? {}, voiceChannelId, record);
        if (setup) await syncPairedTextVisibility(guild, record.setupTriggerId, setup);
        return replyEphemeral(interaction, '鍵をかけたよ。今いる人以外は入れないよ。');
      }
      if (subcommand === 'unlock') {
        record.locked = false;
        save();
        await applyVoiceAccess(guild, record.setupTriggerId, setup ?? {}, voiceChannelId, record);
        if (setup) await syncPairedTextVisibility(guild, record.setupTriggerId, setup);
        return replyEphemeral(interaction, '鍵を外したよ。設定どおり入れるようになったよ。');
      }
      if (subcommand === 'limit') {
        const number = interaction.options.getInteger('number');
        await channel.setUserLimit(number);
        return replyEphemeral(
          interaction,
          number === 0 ? '人数上限を無制限にしたよ。' : `人数上限を${number}人にしたよ。`,
        );
      }
      if (subcommand === 'owner') {
        const target = interaction.options.getUser('user');
        if (target.bot) return replyEphemeral(interaction, 'Botには渡せないよ。');
        const inRoom = humanMembers(channel).some((member) => member.id === target.id);
        if (!inRoom) {
          return replyEphemeral(interaction, '新しい所有者は同じ部屋にいる人を指定してね。');
        }
        record.ownerId = ctx.identity.resolvePrimary(target.id);
        save();
        await applyVoiceAccess(guild, record.setupTriggerId, setup ?? {}, voiceChannelId, record);
        await grantTextAccess(guild, setup, record.textChannelId, target.id);
        if (record.textChannelId) {
          const text = await fetchChannel(guild, record.textChannelId);
          await text
            ?.send(`👑 <@${target.id}> がこの部屋の所有者になったよ。`)
            .catch(() => {});
        }
        return replyEphemeral(interaction, `所有者を <@${target.id}> に渡したよ。`);
      }
    } catch (err) {
      console.error(`[temp-channels] /temp-voice ${subcommand} に失敗:`, err);
      return replyEphemeral(
        interaction,
        '操作できなかったよ。チャンネル名の変更はDiscord側で回数制限があるから、少し待って試してね。',
      );
    }
    return undefined;
  }

  return {
    handleVoiceSetup,
    handleVoiceDisable,
    handleVoiceStatus,
    handleVoiceOwnerCommand,
  };
}
