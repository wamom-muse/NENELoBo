// ポモドーロ機能の本体。
//
// - VC単位の共有タイマー。同じVCでは1つだけ動く。
// - 表示は Embed 1枚を編集し続け、フェーズ切替時だけテキスト
//   チャンネルへ新規投稿する（メンションは開始者のみ）。
// - 音は TTS-Bot 内部APIへ鳩時計の再生を依頼するだけ。TTS-Bot が
//   そのVCに入っていない・連携未設定・到達不可でもテキスト通知で
//   動き続ける（開始時にだけ警告を出す）。
// - 状態は store.js のJSONに保存し、再起動後は endsAt から残りを
//   再計算して復元する。停止中に期限を過ぎていたら、連投せず
//   1回だけ通知して現在あるべきフェーズへ進める。
import {
  ActionRowBuilder,
  ButtonBuilder,
  ButtonStyle,
  EmbedBuilder,
  MessageFlags,
  PermissionFlagsBits,
} from 'discord.js';
import { registerGuildCommandProvider } from '../guild-commands.js';
import { createTtsLink } from '../temp-channels/tts-link.js';
import { buildPomodoroCommands } from './commands.js';
import {
  PHASE_LABELS,
  START_SOUND_REPEAT,
  canOperate,
  catchUpSession,
  createSession,
  formatRemainingMs,
  isValidSession,
  pauseSession,
  resumeSession,
  sessionKey,
  skipSession,
  soundRepeatForTransition,
  validateStartOptions,
  volumePercentToGain,
} from './logic.js';
import { PomodoroStore } from './store.js';

const PHASE_COLORS = {
  work: 0xe74c3c,
  break: 0x2ecc71,
  long_break: 0x3498db,
  paused: 0x95a5a6,
  done: 0xf1c40f,
  stopped: 0x7f8c8d,
};

const BUTTON_ACTIONS = ['pause', 'resume', 'skip', 'stop'];

function collectionValues(collection) {
  if (!collection) return [];
  if (Array.isArray(collection)) return collection;
  if (typeof collection.values === 'function') return [...collection.values()];
  return [];
}

export function createPomodoroService(client, config, deps = {}) {
  const logger = deps.logger ?? console;
  const nowFn = deps.nowFn ?? (() => Date.now());
  const setTimeoutFn = deps.setTimeoutFn ?? ((cb, ms) => setTimeout(cb, ms));
  const clearTimeoutFn = deps.clearTimeoutFn ?? ((handle) => clearTimeout(handle));
  const store = deps.store ?? new PomodoroStore(config.dataDir);
  const ttsLink = deps.ttsLink ?? createTtsLink(config.ttsLink ?? {});
  const registerCommands =
    deps.registerGuildCommands ??
    ((guildId) =>
      registerGuildCommandProvider({
        clientId: config.clientId,
        token: config.token,
        guildId,
        providerId: 'pomodoro',
        commands: buildPomodoroCommands(),
      }));

  const timers = new Map(); // sessionKey -> timeout handle
  let started = false;

  const sessions = () => store.state.sessions;

  function save() {
    try {
      store.save();
    } catch (err) {
      logger.error('[pomodoro] 状態の保存に失敗:', err);
    }
  }

  function allowedGuild(guildId) {
    return !config.guildIds?.length || config.guildIds.includes(String(guildId));
  }

  // ---- 表示 ----

  function buildEmbed(session, { finished = null } = {}) {
    const now = nowFn();
    const label = PHASE_LABELS[session.phase];
    let title;
    let color;
    let statusLine;
    if (finished === 'done') {
      title = '🍅 ポモドーロ完了';
      color = PHASE_COLORS.done;
      statusLine = `全${session.cycles}サイクル完了。おつかれさま！`;
    } else if (finished === 'stopped') {
      title = '🍅 ポモドーロ終了';
      color = PHASE_COLORS.stopped;
      statusLine = `${label}（${session.cycle}/${session.cycles}サイクル目）の途中で終了したよ。`;
    } else if (session.paused) {
      title = `🍅 ポモドーロ一時停止中（${label} ${session.cycle}/${session.cycles}）`;
      color = PHASE_COLORS.paused;
      statusLine = `残り ${formatRemainingMs(session.remainingMs ?? 0)} で止まってるよ。`;
    } else {
      title = `🍅 ${label}中（${session.cycle}/${session.cycles}サイクル目）`;
      color = PHASE_COLORS[session.phase];
      const endsSec = Math.floor(session.endsAt / 1000);
      statusLine = `残り <t:${endsSec}:R>（終了 <t:${endsSec}:T>）`;
    }

    const soundLine =
      session.sound === 'none'
        ? 'なし（テキスト通知だけ）'
        : `鳩時計（音量${session.volumePercent}%）`;
    return new EmbedBuilder()
      .setTitle(title)
      .setColor(color)
      .setDescription(statusLine)
      .addFields(
        {
          name: '設定',
          value:
            `集中${session.workMinutes}分 / 休憩${session.breakMinutes}分 / ` +
            `長休憩${session.longBreakMinutes}分 × ${session.cycles}サイクル`,
          inline: true,
        },
        { name: '音', value: soundLine, inline: true },
        {
          name: '場所',
          value: `<#${session.voiceChannelId}>（開始: <@${session.startedBy}>）`,
          inline: true,
        },
      )
      .setFooter({
        text: '操作は同じVCのメンバーだけ（停止は開始者・管理者も可）',
      })
      .setTimestamp(now);
  }

  function buildButtons(session) {
    const button = (action, label, style) =>
      new ButtonBuilder()
        .setCustomId(`pomodoro:${action}:${session.voiceChannelId}`)
        .setLabel(label)
        .setStyle(style);
    const buttons = session.paused
      ? [button('resume', '再開', ButtonStyle.Primary)]
      : [button('pause', '一時停止', ButtonStyle.Secondary)];
    buttons.push(
      button('skip', 'スキップ', ButtonStyle.Secondary),
      button('stop', '終了', ButtonStyle.Danger),
    );
    return [new ActionRowBuilder().addComponents(buttons)];
  }

  function embedPayload(session, options = {}) {
    return {
      embeds: [buildEmbed(session, options)],
      components: options.finished ? [] : buildButtons(session),
      allowedMentions: { parse: [] },
    };
  }

  async function fetchTextChannel(channelId) {
    if (!channelId) return null;
    const cached = client.channels?.cache?.get?.(channelId);
    if (cached) return cached;
    try {
      return (await client.channels?.fetch?.(channelId)) ?? null;
    } catch {
      return null;
    }
  }

  // Embedメッセージを編集する。消えていたら投稿し直して messageId を更新。
  async function refreshEmbedMessage(session, options = {}) {
    const channel = await fetchTextChannel(session.textChannelId);
    if (!channel?.send) return false;
    if (session.messageId && channel.messages?.fetch) {
      try {
        const message = await channel.messages.fetch(session.messageId);
        await message.edit(embedPayload(session, options));
        return true;
      } catch {
        /* 消えている・編集できない場合は投稿し直す */
      }
    }
    try {
      const message = await channel.send(embedPayload(session, options));
      if (!options.finished) {
        session.messageId = message.id;
        save();
      }
      return true;
    } catch (err) {
      logger.warn?.('[pomodoro] Embedの投稿・編集に失敗:', err?.message ?? err);
      return false;
    }
  }

  // ---- 音 ----

  // 鳩時計の再生依頼。失敗しても本体は止めない。
  async function playSound(session, repeat) {
    if (session.sound === 'none') return { ok: false, status: 'muted' };
    if (!ttsLink?.announce) return { ok: false, status: 'disabled' };
    try {
      return await ttsLink.announce(session.guildId, session.voiceChannelId, {
        repeat,
        volume: volumePercentToGain(session.volumePercent),
      });
    } catch (err) {
      logger.warn?.('[pomodoro] 鳩時計の再生依頼に失敗:', err?.message ?? err);
      return { ok: false, status: 'unreachable' };
    }
  }

  function soundWarning(result) {
    if (result.ok || result.status === 'muted') return null;
    if (result.status === 'no_session') {
      return '⚠️ TTS-BotがこのVCに入っていないので、音声通知は出ないよ（テキスト通知だけになる）。';
    }
    return '⚠️ TTS-Botへ接続できないので、音声通知は出ないよ（テキスト通知だけになる）。';
  }

  // ---- タイマー ----

  function clearTimer(key) {
    const handle = timers.get(key);
    if (handle != null) {
      clearTimeoutFn(handle);
      timers.delete(key);
    }
  }

  function scheduleTimer(session) {
    const key = sessionKey(session.guildId, session.voiceChannelId);
    clearTimer(key);
    if (session.paused || session.endsAt == null) return;
    const delay = Math.max(0, session.endsAt - nowFn());
    const handle = setTimeoutFn(() => {
      timers.delete(key);
      onPhaseEnd(key).catch((err) =>
        logger.error('[pomodoro] フェーズ切替処理で予期しないエラー:', err),
      );
    }, delay);
    handle?.unref?.();
    timers.set(key, handle);
  }

  function removeSession(session) {
    const key = sessionKey(session.guildId, session.voiceChannelId);
    clearTimer(key);
    delete sessions()[key];
    save();
  }

  // フェーズ切替・完了の通知（新規投稿1回 + Embed編集 + 鳩時計）。
  // transitions が複数でも通知は最後の遷移について1回だけ。
  async function notifyTransition(session, transitions, { restored = false } = {}) {
    const last = transitions[transitions.length - 1];
    if (!last) return;
    const mention = `<@${session.startedBy}>`;
    let text;
    if (last.to == null) {
      text = `${mention} 🍅 ポモドーロ完了！全${session.cycles}サイクルおつかれさま。`;
    } else {
      const endsSec = Math.floor(session.endsAt / 1000);
      const label = PHASE_LABELS[last.to];
      const cycleNote =
        last.to === 'work' ? `（${session.cycle}/${session.cycles}サイクル目）` : '';
      text =
        `${mention} 🍅 ${PHASE_LABELS[last.from]}おわり。` +
        `${label}${cycleNote}開始、残り <t:${endsSec}:R>。`;
    }
    if (restored && transitions.length > 1) {
      text += '（Bot停止中に時間が進んでいたので、今のフェーズに合わせたよ）';
    } else if (restored) {
      text += '（Bot再起動中に期限が来ていた分だよ）';
    }

    const channel = await fetchTextChannel(session.textChannelId);
    const post = channel?.send
      ? channel
          .send({ content: text, allowedMentions: { users: [session.startedBy] } })
          .catch((err) => {
            logger.warn?.('[pomodoro] 切替通知の投稿に失敗:', err?.message ?? err);
          })
      : Promise.resolve();
    const sound = playSound(
      session,
      soundRepeatForTransition(last.from, last.to),
    );
    await Promise.all([
      post,
      sound,
      refreshEmbedMessage(session, {
        finished: last.to == null ? 'done' : null,
      }),
    ]);
  }

  async function onPhaseEnd(key) {
    const session = sessions()[key];
    if (!session || session.paused) return;
    if (session.endsAt > nowFn()) {
      // 時計のずれ等で早めに起きたら残り分だけ寝直す
      scheduleTimer(session);
      return;
    }
    const { done, transitions } = catchUpSession(session, nowFn());
    if (transitions.length === 0) {
      scheduleTimer(session);
      return;
    }
    if (done) {
      removeSession(session);
    } else {
      save();
      scheduleTimer(session);
    }
    await notifyTransition(session, transitions);
  }

  // ---- 操作（コマンド・ボタン共通） ----

  function actorOf(interaction) {
    let isAdmin = false;
    try {
      isAdmin = Boolean(
        interaction.member?.permissions?.has?.(PermissionFlagsBits.Administrator),
      );
    } catch {
      isAdmin = false;
    }
    return {
      userId: interaction.user?.id,
      voiceChannelId: interaction.member?.voice?.channelId ?? null,
      isAdmin,
    };
  }

  // 操作対象セッションの特定。VCにいればそのVCのもの。
  // VC外からの stop は開始者本人のもの（管理者はギルド内で1つだけならそれ）。
  function findTargetSession(guildId, actor, action, voiceChannelIdHint = null) {
    const all = Object.values(sessions()).filter(
      (session) => String(session.guildId) === String(guildId),
    );
    if (voiceChannelIdHint) {
      return (
        all.find(
          (session) =>
            String(session.voiceChannelId) === String(voiceChannelIdHint),
        ) ?? null
      );
    }
    if (actor.voiceChannelId) {
      return (
        all.find(
          (session) =>
            String(session.voiceChannelId) === String(actor.voiceChannelId),
        ) ?? null
      );
    }
    if (action === 'stop') {
      const mine = all.filter(
        (session) => String(session.startedBy) === String(actor.userId),
      );
      if (mine.length === 1) return mine[0];
      if (actor.isAdmin && all.length === 1) return all[0];
    }
    return null;
  }

  async function replyEphemeral(interaction, content) {
    return interaction.reply({ content, flags: [MessageFlags.Ephemeral] });
  }

  async function handleStart(interaction) {
    const actor = actorOf(interaction);
    if (!actor.voiceChannelId) {
      return replyEphemeral(
        interaction,
        'ポモドーロはVCに入ってから開始してね（VC単位の共有タイマーだよ）。',
      );
    }
    const key = sessionKey(interaction.guildId, actor.voiceChannelId);
    const existing = sessions()[key];
    if (existing) {
      return replyEphemeral(
        interaction,
        `このVCではもうポモドーロが動いてるよ（${PHASE_LABELS[existing.phase]} ` +
          `${existing.cycle}/${existing.cycles}サイクル目${existing.paused ? '・一時停止中' : ''}）。` +
          '終わらせたいときは /pomodoro stop。',
      );
    }

    const { ok, options, errors } = validateStartOptions({
      workMinutes: interaction.options.getInteger('work'),
      breakMinutes: interaction.options.getInteger('break'),
      longBreakMinutes: interaction.options.getInteger('long_break'),
      cycles: interaction.options.getInteger('cycles'),
      sound: interaction.options.getString('sound'),
      volumePercent: interaction.options.getInteger('volume'),
    });
    if (!ok) {
      return replyEphemeral(interaction, errors.join('\n'));
    }

    // announce の応答待ちで初期応答期限（3秒）を超えないよう先に ack する
    await interaction.deferReply();
    const session = createSession({
      guildId: interaction.guildId,
      voiceChannelId: actor.voiceChannelId,
      textChannelId: interaction.channelId,
      startedBy: actor.userId,
      options,
      now: nowFn(),
    });
    sessions()[key] = session;
    save();
    scheduleTimer(session);

    const soundResult = await playSound(session, START_SOUND_REPEAT);
    const warning = soundWarning(soundResult);
    await interaction.editReply({
      content: warning ?? undefined,
      ...embedPayload(session),
    });
    try {
      const message = await interaction.fetchReply();
      session.messageId = message.id;
      save();
    } catch {
      /* messageId が取れなくても次回切替時に投稿し直す */
    }
    return undefined;
  }

  // pause / resume / skip / stop / status の共通処理。
  // 戻り値は結果オブジェクト（ボタン側の応答組み立てにも使う）。
  async function performAction(action, guildId, actor, voiceChannelIdHint = null) {
    const session = findTargetSession(guildId, actor, action, voiceChannelIdHint);
    if (!session) {
      return {
        ok: false,
        message: actor.voiceChannelId
          ? 'このVCではポモドーロは動いてないよ。/pomodoro start で開始できる。'
          : 'VCに入ってから操作してね（停止だけは開始者・管理者がVC外からでもできる）。',
      };
    }
    if (!canOperate(session, actor, action)) {
      return {
        ok: false,
        session,
        message:
          action === 'stop'
            ? '停止できるのは開始者・管理者・同じVCのメンバーだけだよ。'
            : '操作できるのは同じVCのメンバーだけだよ。',
      };
    }

    const now = nowFn();
    switch (action) {
      case 'status':
        return { ok: true, session, message: null };
      case 'pause': {
        if (!pauseSession(session, now)) {
          return { ok: false, session, message: 'もう一時停止中だよ。' };
        }
        clearTimer(sessionKey(session.guildId, session.voiceChannelId));
        save();
        await refreshEmbedMessage(session);
        return { ok: true, session, message: '一時停止したよ。' };
      }
      case 'resume': {
        if (!resumeSession(session, now)) {
          return { ok: false, session, message: '一時停止中じゃないよ。' };
        }
        save();
        scheduleTimer(session);
        await refreshEmbedMessage(session);
        return { ok: true, session, message: '再開したよ。' };
      }
      case 'skip': {
        const result = skipSession(session, now);
        const transitions = [
          { from: result.from, to: result.to, cycle: result.cycle },
        ];
        if (result.done) {
          removeSession(session);
        } else {
          save();
          scheduleTimer(session);
        }
        await notifyTransition(session, transitions);
        return {
          ok: true,
          session,
          finished: result.done ? 'done' : null,
          message: result.done
            ? 'スキップして全サイクル完了したよ。'
            : `${PHASE_LABELS[result.to]}へスキップしたよ。`,
        };
      }
      case 'stop': {
        removeSession(session);
        await refreshEmbedMessage(session, { finished: 'stopped' });
        return {
          ok: true,
          session,
          finished: 'stopped',
          message: 'ポモドーロを終了したよ。',
        };
      }
      default:
        return { ok: false, session, message: '不明な操作だよ。' };
    }
  }

  async function handleActionCommand(interaction, action) {
    const actor = actorOf(interaction);
    // skip の音再生依頼待ち等で初期応答期限（3秒）を超えないよう先に ack
    await interaction.deferReply({ flags: [MessageFlags.Ephemeral] });
    const result = await performAction(action, interaction.guildId, actor);
    if (action === 'status' && result.ok) {
      return interaction.editReply({
        ...embedPayload(result.session),
        components: [],
      });
    }
    return interaction.editReply({ content: result.message });
  }

  async function handleButton(interaction, action, voiceChannelId) {
    const actor = actorOf(interaction);
    // 先に ack し、Embed の編集は performAction 側に任せる
    // （skip の音再生依頼待ちで interaction を失効させないため）。
    await interaction.deferUpdate();
    const result = await performAction(
      action,
      interaction.guildId,
      actor,
      voiceChannelId,
    );
    return interaction.followUp({
      content: result.message,
      flags: [MessageFlags.Ephemeral],
    });
  }

  async function handleInteraction(interaction) {
    if (!interaction.guildId || !allowedGuild(interaction.guildId)) {
      return undefined;
    }
    if (interaction.isButton?.()) {
      const [kind, action, voiceChannelId] = String(interaction.customId).split(':');
      if (kind !== 'pomodoro' || !BUTTON_ACTIONS.includes(action)) {
        return undefined;
      }
      return handleButton(interaction, action, voiceChannelId);
    }
    if (!interaction.isChatInputCommand?.()) return undefined;
    if (interaction.commandName !== 'pomodoro') return undefined;
    const subcommand = interaction.options.getSubcommand();
    if (subcommand === 'start') return handleStart(interaction);
    if ([...BUTTON_ACTIONS, 'status'].includes(subcommand)) {
      return handleActionCommand(interaction, subcommand);
    }
    return undefined;
  }

  // ---- 起動・復元 ----

  async function restoreSessions() {
    const now = nowFn();
    for (const [key, session] of Object.entries(sessions())) {
      if (!isValidSession(session)) {
        logger.warn?.(`[pomodoro] 壊れたセッションを破棄します: ${key}`);
        delete sessions()[key];
        continue;
      }
      if (session.paused) {
        // 一時停止中はそのまま復元（タイマーは張らない）
        await refreshEmbedMessage(session);
        continue;
      }
      const { done, transitions } = catchUpSession(session, now);
      if (done) {
        removeSession(session);
        await notifyTransition(session, transitions, { restored: true });
      } else if (transitions.length > 0) {
        save();
        scheduleTimer(session);
        await notifyTransition(session, transitions, { restored: true });
      } else {
        scheduleTimer(session);
        await refreshEmbedMessage(session);
      }
    }
    save();
  }

  async function registerForGuild(guildId) {
    if (!allowedGuild(guildId)) return;
    try {
      await registerCommands(guildId);
    } catch (err) {
      logger.error(
        `[pomodoro] ギルド ${guildId} へのコマンド登録に失敗:`,
        err?.message ?? err,
      );
    }
  }

  async function onReady() {
    for (const guild of collectionValues(client.guilds?.cache)) {
      await registerForGuild(guild.id);
    }
    await restoreSessions();
    logger.log('[pomodoro] ポモドーロ機能を有効化しました');
  }

  const onInteractionCreate = (interaction) => {
    handleInteraction(interaction).catch((err) =>
      logger.error('[pomodoro] interaction 処理で予期しないエラー:', err),
    );
  };
  const onGuildCreate = (guild) => {
    registerForGuild(guild.id).catch((err) =>
      logger.error('[pomodoro] guildCreate の処理に失敗:', err),
    );
  };

  function start() {
    if (started) return;
    started = true;
    store.load();
    client.on('interactionCreate', onInteractionCreate);
    client.on('guildCreate', onGuildCreate);
    if (typeof client.isReady === 'function' && client.isReady()) {
      onReady().catch((err) =>
        logger.error('[pomodoro] 起動処理で予期しないエラー:', err),
      );
    } else {
      client.once('clientReady', () => {
        onReady().catch((err) =>
          logger.error('[pomodoro] 起動処理で予期しないエラー:', err),
        );
      });
    }
  }

  function stop() {
    for (const handle of timers.values()) clearTimeoutFn(handle);
    timers.clear();
    client.off?.('interactionCreate', onInteractionCreate);
    client.off?.('guildCreate', onGuildCreate);
    started = false;
  }

  return {
    start,
    stop,
    // テスト・確認用
    handleInteraction,
    performAction,
    restoreSessions,
    onPhaseEnd,
    get state() {
      return store.state;
    },
  };
}
