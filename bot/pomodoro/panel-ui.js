// /pomodoro パネル（表示・ボタン・モーダル・設定変更）。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  ActionRowBuilder,
  ButtonBuilder,
  ButtonStyle,
  EmbedBuilder,
  MessageFlags,
  ModalBuilder,
  TextInputBuilder,
  TextInputStyle,
} from 'discord.js';
import {
  STATUS_TEXT_MAX_LENGTH,
  validateConfigInput,
} from './channel-status.js';
import {
  CONFIG_TEXT_FIELDS,
  CUSTOM_START_FIELDS,
  DEFAULT_PANEL_PREFS,
  STATUS_MODE_LABELS,
  encodePanelCustomId,
  encodePanelModalCustomId,
  normalizePanelPrefs,
  panelButtonStates,
  panelStateOf,
  parseCustomStartInput,
  prefsToStartInput,
  toggleSoundPref,
  toggleStatusPref,
} from './panel.js';
import {
  DEFAULT_OPTIONS,
  PHASE_LABELS,
  formatRemainingMs,
  sessionKey,
} from './logic.js';
import { PHASE_COLORS } from './embed.js';

export function createPomodoroPanelUi(ctx) {
  const { config, logger, store, channelStatus, sessions, save } = ctx;
  const applyAutoDashboardSetting = (...args) => ctx.applyAutoDashboardSetting(...args);
  const guildSettings = (...args) => ctx.guildSettings(...args);
  const missingPermissionNames = (...args) => ctx.missingPermissionNames(...args);
  const applyChannelStatus = (...args) => ctx.applyChannelStatus(...args);
  const clearChannelStatus = (...args) => ctx.clearChannelStatus(...args);
  const actorOf = (...args) => ctx.actorOf(...args);
  const replyEphemeral = (...args) => ctx.replyEphemeral(...args);
  const startSession = (...args) => ctx.startSession(...args);
  const performAction = (...args) => ctx.performAction(...args);

  // パネルが対象にするセッションは実行者のVCのもの。
  // VC外なら対象なし（開始系は無効、設定の閲覧だけできる）。
  function panelSession(guildId, actor) {
    if (!actor.voiceChannelId) return null;
    return sessions()[sessionKey(guildId, actor.voiceChannelId)] ?? null;
  }

  function panelButton(action, label, style, prefs, disabled) {
    return new ButtonBuilder()
      .setCustomId(encodePanelCustomId(action, prefs))
      .setLabel(label)
      .setStyle(style)
      .setDisabled(Boolean(disabled));
  }

  function buildMainPanelPayload({ guildId, actor, prefs, notice = null }) {
    const normalized = normalizePanelPrefs(prefs);
    const session = panelSession(guildId, actor);
    const state = panelStateOf(session, actor.voiceChannelId);
    const enabled = panelButtonStates(state);

    let description;
    if (state === 'no-voice') {
      description =
        'VCに入ってから開始してね（VC単位の共有タイマーだよ）。' +
        '設定の閲覧はこのままできるよ。';
    } else if (!session) {
      description =
        `<#${actor.voiceChannelId}> ではポモドーロは動いてないよ。` +
        '既定は集中25分 / 休憩5分 / 長休憩15分 × 4サイクル。';
    } else if (session.paused) {
      description =
        `<#${session.voiceChannelId}> で${PHASE_LABELS[session.phase]} ` +
        `${session.cycle}/${session.cycles}サイクル目、一時停止中` +
        `（残り ${formatRemainingMs(session.remainingMs ?? 0)}）。`;
    } else {
      const endsSec = Math.floor(session.endsAt / 1000);
      description =
        `<#${session.voiceChannelId}> で${PHASE_LABELS[session.phase]}中 ` +
        `${session.cycle}/${session.cycles}サイクル目、残り <t:${endsSec}:R>。`;
    }

    const guildStatus = guildSettings(guildId).channelStatus;
    const statusLine =
      normalized.statusMode === 'guild'
        ? `${STATUS_MODE_LABELS.guild}（今は${guildStatus ? '表示する' : '表示しない'}）`
        : STATUS_MODE_LABELS[normalized.statusMode];
    const embed = new EmbedBuilder()
      .setTitle('🍅 ポモドーロ')
      .setColor(session ? PHASE_COLORS[session.paused ? 'paused' : session.phase] : PHASE_COLORS.done)
      .setDescription(description)
      .addFields(
        {
          name: '開始時の音',
          value: normalized.sound === 'none' ? 'なし（テキスト通知だけ）' : '鳩時計',
          inline: true,
        },
        { name: '開始時のステータス表示', value: statusLine, inline: true },
      )
      .setFooter({
        text: '操作は同じVCのメンバーだけ（終了は開始者・管理者も可）',
      });

    const rows = [
      new ActionRowBuilder().addComponents(
        panelButton('start', '開始（既定）', ButtonStyle.Primary, normalized, !enabled.start),
        panelButton('custom', 'カスタム開始', ButtonStyle.Secondary, normalized, !enabled.custom),
        panelButton('refresh', '状態を更新', ButtonStyle.Secondary, normalized, !enabled.refresh),
      ),
      new ActionRowBuilder().addComponents(
        panelButton('pause', '一時停止', ButtonStyle.Secondary, normalized, !enabled.pause),
        panelButton('resume', '再開', ButtonStyle.Primary, normalized, !enabled.resume),
        panelButton('skip', 'スキップ', ButtonStyle.Secondary, normalized, !enabled.skip),
        panelButton('stop', '終了', ButtonStyle.Danger, normalized, !enabled.stop),
      ),
      new ActionRowBuilder().addComponents(
        panelButton(
          'toggle-sound',
          `音: ${normalized.sound === 'none' ? 'なし' : '鳩時計'}`,
          ButtonStyle.Secondary,
          normalized,
          !enabled['toggle-sound'],
        ),
        panelButton(
          'toggle-status',
          `表示: ${STATUS_MODE_LABELS[normalized.statusMode]}`,
          ButtonStyle.Secondary,
          normalized,
          !enabled['toggle-status'],
        ),
        panelButton('config', '設定', ButtonStyle.Secondary, normalized, !enabled.config),
      ),
    ];
    return {
      content: notice ?? '',
      embeds: [embed],
      components: rows,
      allowedMentions: { parse: [] },
    };
  }

  function buildConfigPanelPayload({ guildId, actor, prefs, notice = null }) {
    const normalized = normalizePanelPrefs(prefs);
    const settings = guildSettings(guildId);
    const missing = missingPermissionNames(guildId, actor.voiceChannelId);
    const permissionLine =
      missing == null
        ? '確認できなかった（VCの個別権限上書きで変わる場合もあるよ）'
        : missing.length === 0
          ? 'ステータス表示に必要な権限はそろってるよ'
          : `「${missing.join('」「')}」が不足してるよ（このままだと表示できない）`;
    const canEdit = actor.canManageGuild;
    const embed = new EmbedBuilder()
      .setTitle('🍅 ポモドーロ設定')
      .setColor(PHASE_COLORS.done)
      .setDescription(
        canEdit
          ? 'ギルド全体の設定だよ。変更は進行中のセッションにもすぐ反映されるよ。'
          : '閲覧のみだよ。変更できるのはサーバー管理権限（ManageGuild）を持つ人だけ。',
      )
      .addFields(
        {
          name: 'ステータス表示',
          value: settings.channelStatus ? '有効' : '無効',
          inline: true,
        },
        {
          name: '一時VC入室時の自動表示',
          value: settings.autoDashboard ? '有効' : '無効',
          inline: true,
        },
        { name: 'Botの権限', value: permissionLine, inline: true },
        { name: '集中中', value: settings.texts.work },
        { name: '休憩中', value: settings.texts.break },
        { name: '長休憩中', value: settings.texts.long_break },
        { name: '一時停止中', value: settings.texts.paused },
      )
      .setFooter({
        text: '文面では {cycle} {cycles} {minutes} が使えるよ。空欄/defaultで既定に戻るよ',
      });
    const rows = [
      new ActionRowBuilder().addComponents(
        panelButton(
          'config-toggle',
          `ステータス表示: ${settings.channelStatus ? '有効' : '無効'}`,
          ButtonStyle.Secondary,
          normalized,
          !canEdit,
        ),
        panelButton('config-edit', '文面を編集', ButtonStyle.Primary, normalized, !canEdit),
        panelButton('config-reset', '既定に戻す', ButtonStyle.Danger, normalized, !canEdit),
      ),
      new ActionRowBuilder().addComponents(
        panelButton(
          'config-toggle-auto',
          `入室時の自動表示: ${settings.autoDashboard ? '有効' : '無効'}`,
          ButtonStyle.Secondary,
          normalized,
          !canEdit,
        ),
        panelButton('back', '戻る', ButtonStyle.Secondary, normalized, false),
      ),
    ];
    return {
      content: notice ?? '',
      embeds: [embed],
      components: rows,
      allowedMentions: { parse: [] },
    };
  }

  function buildPanelPayload({ guildId, actor, prefs, view = 'main', notice = null }) {
    return view === 'config'
      ? buildConfigPanelPayload({ guildId, actor, prefs, notice })
      : buildMainPanelPayload({ guildId, actor, prefs, notice });
  }

  function buildCustomStartModal(prefs) {
    const modal = new ModalBuilder()
      .setCustomId(encodePanelModalCustomId('custom', prefs))
      .setTitle('ポモドーロをカスタム開始');
    for (const { id, key, label } of CUSTOM_START_FIELDS) {
      modal.addComponents(
        new ActionRowBuilder().addComponents(
          new TextInputBuilder()
            .setCustomId(id)
            .setLabel(label)
            .setStyle(TextInputStyle.Short)
            .setRequired(false)
            .setMaxLength(4)
            .setValue(String(DEFAULT_OPTIONS[key])),
        ),
      );
    }
    return modal;
  }

  function buildConfigModal(guildId, prefs) {
    const settings = guildSettings(guildId);
    const modal = new ModalBuilder()
      .setCustomId(encodePanelModalCustomId('config', prefs))
      .setTitle('ステータス表示の文面を編集');
    for (const { id, label, settingsKey } of CONFIG_TEXT_FIELDS) {
      modal.addComponents(
        new ActionRowBuilder().addComponents(
          new TextInputBuilder()
            .setCustomId(id)
            .setLabel(`${label}（空欄/defaultで既定）`)
            .setStyle(TextInputStyle.Short)
            .setRequired(false)
            .setMaxLength(STATUS_TEXT_MAX_LENGTH)
            .setValue(settings.texts[settingsKey]),
        ),
      );
    }
    return modal;
  }

  // 設定変更の保存と進行中セッションへの即時反映（パネル設定共通）。
  // start で明示指定したセッションの ON/OFF は変えず、文面だけ追随する。
  async function applyConfigChanges(guildId, changes) {
    if (!store.state.settings || typeof store.state.settings !== 'object') {
      store.state.settings = {};
    }
    const raw = store.state.settings[guildId] ?? {};
    if (changes.channelStatus !== undefined) {
      raw.channelStatus = changes.channelStatus;
    }
    if (changes.autoDashboard !== undefined) {
      raw.autoDashboard = changes.autoDashboard;
    }
    raw.texts = { ...(raw.texts ?? {}) };
    for (const [key, value] of Object.entries(changes.texts ?? {})) {
      if (value == null) delete raw.texts[key]; // 既定に戻す
      else raw.texts[key] = value;
    }
    store.state.settings[guildId] = raw;
    save();

    const settings = guildSettings(guildId);
    const running = Object.values(sessions()).filter(
      (session) => String(session.guildId) === String(guildId),
    );
    for (const session of running) {
      if (!session.channelStatusExplicit) {
        session.channelStatus = settings.channelStatus;
      }
      if (session.channelStatus) {
        await applyChannelStatus(session, { force: true });
      } else {
        await clearChannelStatus(session);
      }
    }
    save();
    // 自動表示のON/OFFは表示中ダッシュボードへ即時反映する
    // （OFFで削除、ONで在室中の生成部屋へ表示）。
    let dashboardCount = 0;
    if (changes.autoDashboard !== undefined) {
      dashboardCount = await applyAutoDashboardSetting(
        guildId,
        settings.autoDashboard,
      ).catch((err) => {
        logger.error('[pomodoro] 自動表示設定の反映に失敗:', err);
        return 0;
      });
    }
    return { settings, runningCount: running.length, dashboardCount };
  }

  const CONFIG_PERMISSION_MESSAGE =
    '設定を変更できるのはサーバー管理権限（ManageGuild）を持つ人だけだよ。';

  async function handlePanelCommand(interaction) {
    const actor = actorOf(interaction);
    return interaction.reply({
      ...buildPanelPayload({
        guildId: interaction.guildId,
        actor,
        prefs: DEFAULT_PANEL_PREFS,
      }),
      flags: [MessageFlags.Ephemeral],
    });
  }

  async function handlePanelButton(interaction, action, prefs) {
    const actor = actorOf(interaction);
    const guildId = interaction.guildId;
    const main = (notice = null, nextPrefs = prefs) =>
      buildPanelPayload({ guildId, actor, prefs: nextPrefs, notice });
    const config = (notice = null) =>
      buildPanelPayload({ guildId, actor, prefs, view: 'config', notice });

    switch (action) {
      case 'toggle-sound':
        return interaction.update(main(null, toggleSoundPref(prefs)));
      case 'toggle-status':
        return interaction.update(main(null, toggleStatusPref(prefs)));
      case 'refresh':
      case 'back':
        return interaction.update(main());
      case 'config':
        return interaction.update(config());
      case 'custom':
        // モーダル表示は defer 前でないとできない
        return interaction.showModal(buildCustomStartModal(prefs));
      case 'config-edit': {
        if (!actor.canManageGuild) {
          return replyEphemeral(interaction, CONFIG_PERMISSION_MESSAGE);
        }
        return interaction.showModal(buildConfigModal(guildId, prefs));
      }
      case 'config-toggle':
      case 'config-toggle-auto':
      case 'config-reset': {
        if (!actor.canManageGuild) {
          return replyEphemeral(interaction, CONFIG_PERMISSION_MESSAGE);
        }
        await interaction.deferUpdate();
        const changes =
          action === 'config-toggle'
            ? { channelStatus: !guildSettings(guildId).channelStatus, texts: {} }
            : action === 'config-toggle-auto'
              ? {
                  autoDashboard: !guildSettings(guildId).autoDashboard,
                  texts: {},
                }
              : {
                  channelStatus: true,
                  autoDashboard: true,
                  texts: { work: null, break: null, long_break: null, paused: null },
                };
        const { settings, runningCount } = await applyConfigChanges(
          guildId,
          changes,
        );
        const notice =
          action === 'config-toggle'
            ? `ステータス表示を${settings.channelStatus ? '有効' : '無効'}にしたよ。`
            : action === 'config-toggle-auto'
              ? `一時VC入室時の自動表示を${settings.autoDashboard ? '有効' : '無効'}にしたよ。`
              : '設定を既定に戻したよ。';
        return interaction.editReply(
          config(
            runningCount > 0
              ? `${notice}進行中の${runningCount}件にも反映したよ。`
              : notice,
          ),
        );
      }
      case 'start': {
        // 鳩時計の応答待ちで初期応答期限（3秒）を超えないよう先に ack
        await interaction.deferUpdate();
        const result = await startSession(
          actor,
          guildId,
          interaction.channelId,
          prefsToStartInput(prefs),
        );
        const notice = result.ok
          ? ['開始したよ。', ...(result.warnings ?? [])].join('\n')
          : result.message;
        return interaction.editReply(main(notice));
      }
      case 'pause':
      case 'resume':
      case 'skip':
      case 'stop': {
        await interaction.deferUpdate();
        const result = await performAction(action, guildId, actor);
        return interaction.editReply(main(result.message));
      }
      default:
        return undefined;
    }
  }

  async function handlePanelModal(interaction, kind, prefs) {
    const actor = actorOf(interaction);
    const guildId = interaction.guildId;
    const fieldValue = (id) => {
      try {
        return interaction.fields?.getTextInputValue?.(id) ?? null;
      } catch {
        return null;
      }
    };
    // モーダルがパネル（コンポーネント）から開かれていればパネルを
    // その場で更新し、そうでなければ ephemeral 応答としてパネルを出す。
    const ackPanel = async () => {
      if (interaction.isFromMessage?.()) {
        await interaction.deferUpdate();
      } else {
        await interaction.deferReply({ flags: [MessageFlags.Ephemeral] });
      }
    };

    if (kind === 'custom') {
      const values = Object.fromEntries(
        CUSTOM_START_FIELDS.map(({ id }) => [id, fieldValue(id)]),
      );
      const parsed = parseCustomStartInput(values);
      if (!parsed.ok) {
        return replyEphemeral(interaction, parsed.errors.join('\n'));
      }
      await ackPanel();
      const result = await startSession(actor, guildId, interaction.channelId, {
        ...parsed.input,
        ...prefsToStartInput(prefs),
      });
      const notice = result.ok
        ? ['開始したよ。', ...(result.warnings ?? [])].join('\n')
        : result.message;
      return interaction.editReply(
        buildPanelPayload({ guildId, actor, prefs, notice }),
      );
    }

    if (kind === 'config') {
      if (!actor.canManageGuild) {
        return replyEphemeral(interaction, CONFIG_PERMISSION_MESSAGE);
      }
      const current = guildSettings(guildId);
      const input = {};
      for (const { id, key, settingsKey } of CONFIG_TEXT_FIELDS) {
        const value = fieldValue(id);
        // 現在値と同じ欄は変更なしとして扱う（既定文面を明示保存しない）
        if (value != null && value.trim() === current.texts[settingsKey]) {
          continue;
        }
        input[key] = value;
      }
      const { ok, errors, changes, hasChanges } = validateConfigInput(input);
      if (!ok) return replyEphemeral(interaction, errors.join('\n'));
      await ackPanel();
      let notice = '変更はなかったよ。';
      if (hasChanges) {
        const { runningCount } = await applyConfigChanges(guildId, changes);
        notice =
          runningCount > 0
            ? `設定を保存したよ。進行中の${runningCount}件にも反映したよ。`
            : '設定を保存したよ。';
      }
      return interaction.editReply(
        buildPanelPayload({ guildId, actor, prefs, view: 'config', notice }),
      );
    }
    return undefined;
  }

  // ---- ダッシュボード操作 ----

  return { applyConfigChanges, buildConfigModal, buildConfigPanelPayload, buildCustomStartModal, buildMainPanelPayload, buildPanelPayload, handlePanelButton, handlePanelCommand, handlePanelModal, panelButton, panelSession };
}
