// イベント振り分け・起動時整合。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import { humanMembers } from './helpers.js';

export function createTempChannelLifecycle(ctx) {
  const { state, save, allowedGuild, replyEphemeral, fetchChannel, registerCommands } = ctx;
  const refreshTtsBotUserIds = (...args) => ctx.refreshTtsBotUserIds(...args);
  const notifyTtsStart = (...args) => ctx.notifyTtsStart(...args);
  const notifyTtsStop = (...args) => ctx.notifyTtsStop(...args);
  const channelDefinitelyMissing = (...args) => ctx.channelDefinitelyMissing(...args);
  const isTicketStaff = (...args) => ctx.isTicketStaff(...args);
  const handleTicketPanel = (...args) => ctx.handleTicketPanel(...args);
  const handleTicketCreate = (...args) => ctx.handleTicketCreate(...args);
  const closeTicket = (...args) => ctx.closeTicket(...args);
  const handleTicketCloseCommand = (...args) => ctx.handleTicketCloseCommand(...args);
  const handleTicketCloseButton = (...args) => ctx.handleTicketCloseButton(...args);
  const handleTicketClaim = (...args) => ctx.handleTicketClaim(...args);
  const handleTicketAddRemove = (...args) => ctx.handleTicketAddRemove(...args);
  const handleTicketStatus = (...args) => ctx.handleTicketStatus(...args);
  const setupsInGuild = (...args) => ctx.setupsInGuild(...args);
  const tempVoicesForSetup = (...args) => ctx.tempVoicesForSetup(...args);
  const deleteTempVoice = (...args) => ctx.deleteTempVoice(...args);
  const scheduleEmptyCleanup = (...args) => ctx.scheduleEmptyCleanup(...args);
  const ensureBasePairedText = (...args) => ctx.ensureBasePairedText(...args);
  const syncPairedTextVisibility = (...args) => ctx.syncPairedTextVisibility(...args);
  const applyVoiceAccess = (...args) => ctx.applyVoiceAccess(...args);
  const reconcileOverflow = (...args) => ctx.reconcileOverflow(...args);
  const handleVoiceSetup = (...args) => ctx.handleVoiceSetup(...args);
  const handleVoiceDisable = (...args) => ctx.handleVoiceDisable(...args);
  const handleVoiceStatus = (...args) => ctx.handleVoiceStatus(...args);
  const handleVoiceOwnerCommand = (...args) => ctx.handleVoiceOwnerCommand(...args);

  // ------------------------------------------------------------------
  // イベント振り分け・起動時整合
  // ------------------------------------------------------------------

  async function handleInteraction(interaction) {
    try {
      if (!interaction.guildId || !allowedGuild(interaction.guildId)) return;

      if (interaction.isButton?.()) {
        const [kind, action, id] = String(interaction.customId).split(':');
        if (kind !== 'ticket') return;
        if (action === 'create') return await handleTicketCreate(interaction, id);
        if (action === 'close') return await handleTicketCloseButton(interaction, id);
        if (action === 'claim') return await handleTicketClaim(interaction, id);
        return undefined;
      }

      if (interaction.isModalSubmit?.()) {
        const [kind, action, id] = String(interaction.customId).split(':');
        if (kind !== 'ticket' || action !== 'close-modal') return undefined;
        const ticket = state().tickets[id];
        if (!ticket || ticket.guildId !== interaction.guildId) {
          return replyEphemeral(interaction, 'このチケットはもう閉じているみたい。');
        }
        if (
          interaction.user.id !== ticket.openerId &&
          !isTicketStaff(interaction.member, ticket)
        ) {
          return replyEphemeral(interaction, '閉じられるのは作成者と管理者・担当だけだよ。');
        }
        const channel = await fetchChannel(interaction.guild, id);
        if (!channel) {
          return replyEphemeral(interaction, 'チケットチャンネルが見つからないよ。');
        }
        const reason = interaction.fields.getTextInputValue('reason')?.trim() || null;
        return await closeTicket(interaction, channel, ticket, reason);
      }

      if (!interaction.isChatInputCommand?.()) return undefined;
      // 自分のコマンド以外は素通りさせる。他機能のサブコマンドなし
      // コマンド（/pomodoro 等）で getSubcommand() を呼ぶと例外になり、
      // catch のエラー返信が interaction を消費してしまうため、
      // コマンド名の確認を先に行う。
      if (
        interaction.commandName !== 'ticket' &&
        interaction.commandName !== 'temp-voice'
      ) {
        return undefined;
      }
      const subcommand = interaction.options.getSubcommand(false);

      if (interaction.commandName === 'ticket') {
        if (subcommand === 'panel') return await handleTicketPanel(interaction);
        if (subcommand === 'close') return await handleTicketCloseCommand(interaction);
        if (subcommand === 'add') return await handleTicketAddRemove(interaction, true);
        if (subcommand === 'remove') return await handleTicketAddRemove(interaction, false);
        if (subcommand === 'status') return await handleTicketStatus(interaction);
      }
      if (interaction.commandName === 'temp-voice') {
        if (subcommand === 'setup') return await handleVoiceSetup(interaction);
        if (subcommand === 'disable') return await handleVoiceDisable(interaction);
        if (subcommand === 'status') return await handleVoiceStatus(interaction);
        return await handleVoiceOwnerCommand(interaction, subcommand);
      }
      return undefined;
    } catch (err) {
      console.error('[temp-channels] interaction の処理に失敗:', err);
      if (interaction.isRepliable?.() && !interaction.replied && !interaction.deferred) {
        await replyEphemeral(
          interaction,
          '処理に失敗したよ。少し待ってからもう一度試してね。',
        ).catch(() => {});
      }
      return undefined;
    }
  }

  async function handleChannelDelete(channel) {
    try {
      const guild = channel.guild;
      if (!guild || !allowedGuild(guild.id)) return;

      if (state().tickets[channel.id]) {
        delete state().tickets[channel.id];
        save();
        return;
      }
      const record = state().tempVoices[channel.id];
      if (record) {
        // 一時VCが手動で消されたら聞き専テキストも片付ける
        await deleteTempVoice(guild, channel.id, '一時VCが削除されたため聞き専テキストも削除');
        if (record.mode === 'overflow') {
          await reconcileOverflow(guild, record.setupTriggerId);
        }
        return;
      }
      // 聞き専テキストだけ消された場合は記録から外す（次回参加時に作り直す）
      for (const [voiceId, record] of Object.entries(state().tempVoices)) {
        if (record.textChannelId === channel.id) {
          record.textChannelId = null;
          save();
          notifyTtsStop(guild.id, voiceId);
        }
      }
      const setup = state().voiceSetups[channel.id];
      if (setup) {
        // 入口VC自体が消えたら設定を解除し、空の増設分・聞き専を片付ける
        notifyTtsStop(guild.id, channel.id);
        delete state().voiceSetups[channel.id];
        save();
        if (setup.baseTextChannelId) {
          const text = await fetchChannel(guild, setup.baseTextChannelId);
          await text?.delete('入口VCが削除されたため聞き専テキストも削除').catch(() => {});
        }
        for (const [voiceId] of tempVoicesForSetup(channel.id)) {
          const voice = await fetchChannel(guild, voiceId);
          if (!voice || humanMembers(voice).length === 0) {
            await deleteTempVoice(guild, voiceId, '入口VCが削除されたため一時VCも削除');
          }
        }
      }
      for (const [triggerId, setupRecord] of Object.entries(state().voiceSetups)) {
        if (setupRecord.baseTextChannelId === channel.id) {
          setupRecord.baseTextChannelId = null;
          save();
          notifyTtsStop(guild.id, triggerId);
        }
      }
    } catch (err) {
      console.error('[temp-channels] channelDelete の処理に失敗:', err);
    }
  }

  async function handleGuildMemberRemove(member) {
    try {
      const guild = member.guild;
      if (!guild || !allowedGuild(guild.id)) return;
      for (const [channelId, ticket] of Object.entries(state().tickets)) {
        if (ticket.guildId === guild.id && ticket.openerId === member.id) {
          const channel = await fetchChannel(guild, channelId);
          await channel
            ?.send('⚠️ チケットの作成者がサーバーを退出したよ。対応が終わったら閉じてね。')
            .catch(() => {});
        }
      }
    } catch (err) {
      console.error('[temp-channels] guildMemberRemove の処理に失敗:', err);
    }
  }

  // 起動時・参加時に、記録と実際のチャンネルの食い違いを直す
  async function reconcileGuild(guild) {
    if (!guild || !allowedGuild(guild.id)) return;
    // 再起動整合の前にTTS Bot ID一覧を取り直し、既存部屋へ追随させる
    await refreshTtsBotUserIds(guild, { force: true });
    try {
      await registerCommands(guild.id);
    } catch (err) {
      console.error(`[temp-channels] ギルドコマンド登録に失敗 (${guild.id}):`, err);
    }

    // パネル: メッセージが消えていれば記録も消す
    // （一時的なAPIエラーでは消さない）
    for (const [panelId, panel] of Object.entries(state().panels)) {
      if (panel.guildId !== guild.id) continue;
      if (await channelDefinitelyMissing(guild, panel.channelId)) {
        delete state().panels[panelId];
        save();
        continue;
      }
      // 消えたカテゴリ・担当ロールへの参照は外す
      if (panel.categoryId && (await channelDefinitelyMissing(guild, panel.categoryId))) {
        panel.categoryId = null;
        save();
      }
      if (panel.staffRoleId && guild.roles?.cache && !guild.roles.cache.get(panel.staffRoleId)) {
        panel.staffRoleId = null;
        save();
      }
      const channel = await fetchChannel(guild, panel.channelId);
      if (channel && panel.messageId) {
        const messageMissing = await channel.messages
          .fetch(panel.messageId)
          .then(() => false)
          .catch((err) => err?.code === 10008); // Unknown Message
        if (messageMissing) {
          delete state().panels[panelId];
          save();
        }
      }
    }

    // チケット: チャンネルが消えていれば記録も消す
    for (const [channelId, ticket] of Object.entries(state().tickets)) {
      if (ticket.guildId !== guild.id) continue;
      if (await channelDefinitelyMissing(guild, channelId)) {
        delete state().tickets[channelId];
        save();
      }
    }

    // 一時VC: 消えた部屋の記録掃除、空の個人部屋の削除、増設の整合
    for (const [channelId, record] of Object.entries(state().tempVoices)) {
      if (record.guildId !== guild.id) continue;
      if (await channelDefinitelyMissing(guild, channelId)) {
        await deleteTempVoice(guild, channelId, '一時VCが見つからないため記録を削除');
        continue;
      }
      const channel = await fetchChannel(guild, channelId);
      if (channel && record.mode === 'owner' && humanMembers(channel).length === 0) {
        await scheduleEmptyCleanup(guild, channelId);
      }
      // 再起動後も読み上げを追随させる（使用中なら開始、空なら停止）
      const setup = state().voiceSetups[record.setupTriggerId];
      if (channel && humanMembers(channel).length > 0 && setup?.pairedText) {
        notifyTtsStart(guild, channelId, record.textChannelId);
      } else if (channel && humanMembers(channel).length === 0) {
        notifyTtsStop(guild.id, channelId);
      }
    }
    for (const [triggerId, setup] of setupsInGuild(guild.id)) {
      if (setup.categoryId && (await channelDefinitelyMissing(guild, setup.categoryId))) {
        setup.categoryId = null;
        save();
      }
      const base = await fetchChannel(guild, triggerId);
      if (!base) continue;
      if (setup.mode === 'overflow') {
        await ensureBasePairedText(guild, triggerId, setup, base).catch((err) =>
          console.error('[temp-channels] 聞き専テキスト作成に失敗:', err),
        );
        if (humanMembers(base).length > 0 && setup.pairedText) {
          notifyTtsStart(guild, triggerId, setup.baseTextChannelId);
        } else if (humanMembers(base).length === 0) {
          notifyTtsStop(guild.id, triggerId);
        }
        await reconcileOverflow(guild, triggerId);
      }
      // access 導入前の設定・部屋は、入口VCの権限を引き継ぐ形に修理する
      // （Bot製VCに管理者しか入れなかった問題への対処。一度だけ実行）
      const rooms = tempVoicesForSetup(triggerId);
      if (setup.accessVersion !== 1 || rooms.some(([, record]) => record.accessVersion !== 1)) {
        for (const [voiceId, record] of rooms) {
          await applyVoiceAccess(guild, triggerId, setup, voiceId, record);
        }
        await syncPairedTextVisibility(guild, triggerId, setup);
        setup.accessVersion = 1;
        save();
      }
    }
  }

  return {
    handleInteraction,
    handleChannelDelete,
    handleGuildMemberRemove,
    reconcileGuild,
  };
}
