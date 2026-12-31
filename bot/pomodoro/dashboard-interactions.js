// ダッシュボードのボタン・モーダルと休憩チェックインボタン。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  ActionRowBuilder,
  MessageFlags,
  ModalBuilder,
  TextInputBuilder,
  TextInputStyle,
} from 'discord.js';
import {
  CUSTOM_START_FIELDS,
  encodeDashboardModalCustomId,
  parseCustomStartInput,
  prefsToStartInput,
  toggleSoundPref,
  toggleStatusPref,
} from './panel.js';
import {
  DEFAULT_OPTIONS,
  sessionKey,
} from './logic.js';
import { recordCheckin } from './exp.js';

export function createPomodoroDashboardInteractions(ctx) {
  const { logger, nowFn, sessions, save, expEnabledFor } = ctx;
  const dashboards = (...args) => ctx.dashboards(...args);
  const buildDashboardPayload = (...args) => ctx.buildDashboardPayload(...args);
  const suppressDashboard = (...args) => ctx.suppressDashboard(...args);
  const actorOf = (...args) => ctx.actorOf(...args);
  const replyEphemeral = (...args) => ctx.replyEphemeral(...args);
  const startSession = (...args) => ctx.startSession(...args);

  // 開始の一般ユーザー制限は startSession 側の検証がそのまま効く。

  function buildDashboardCustomModal(voiceChannelId, prefs) {
    const modal = new ModalBuilder()
      .setCustomId(encodeDashboardModalCustomId(voiceChannelId, prefs))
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

  function dashboardActorInRoom(actor, voiceChannelId) {
    return (
      actor.voiceChannelId != null &&
      String(actor.voiceChannelId) === String(voiceChannelId)
    );
  }

  // 公開メッセージへの deferUpdate は、同時操作で先に消されていると
  // 失敗しうる。その場合は ephemeral 応答へ切り替えて処理を続ける。
  // 戻り値 'update'（followUp で返す）| 'reply'（editReply で返す）
  async function ackDashboard(interaction) {
    try {
      await interaction.deferUpdate();
      return 'update';
    } catch {
      await interaction.deferReply({ flags: [MessageFlags.Ephemeral] });
      return 'reply';
    }
  }

  function respondDashboard(interaction, ack, content) {
    return ack === 'update'
      ? interaction.followUp({ content, flags: [MessageFlags.Ephemeral] })
      : interaction.editReply({ content });
  }

  async function handleDashboardButton(interaction, action, voiceChannelId, prefs) {
    const actor = actorOf(interaction);
    const guildId = interaction.guildId;
    if (!dashboardActorInRoom(actor, voiceChannelId)) {
      return replyEphemeral(
        interaction,
        'ダッシュボードを操作できるのはこのVCにいるメンバーだけだよ。',
      );
    }
    switch (action) {
      case 'toggle-sound':
      case 'toggle-status': {
        const nextPrefs =
          action === 'toggle-sound'
            ? toggleSoundPref(prefs)
            : toggleStatusPref(prefs);
        // トグル状態は再表示（完了時等）にも引き継ぐため保存する
        const entry = dashboards()[sessionKey(guildId, voiceChannelId)];
        if (entry) {
          entry.prefs = nextPrefs;
          save();
        }
        try {
          return await interaction.update(
            buildDashboardPayload({ guildId, voiceChannelId, prefs: nextPrefs }),
          );
        } catch (err) {
          logger.warn?.(
            '[pomodoro] ダッシュボードの更新に失敗（消えている可能性）:',
            err?.message ?? err,
          );
          return replyEphemeral(
            interaction,
            'そのダッシュボードはもう消えてるみたい。/pomodoro から開始できるよ。',
          ).catch(() => undefined);
        }
      }
      case 'custom':
        // モーダル表示は defer 前でないとできない
        return interaction.showModal(
          buildDashboardCustomModal(voiceChannelId, prefs),
        );
      case 'dismiss': {
        const ack = await ackDashboard(interaction);
        await suppressDashboard(guildId, voiceChannelId);
        // 状態側で消せていない場合（古いメッセージ等）もその場で消す
        await interaction.message?.delete?.().catch(() => {});
        return respondDashboard(
          interaction,
          ack,
          '了解、この部屋が空になるまでは出さないよ（/pomodoro からはいつでも開始できる）。',
        );
      }
      case 'start': {
        const ack = await ackDashboard(interaction);
        const result = await startSession(
          actor,
          guildId,
          interaction.channelId,
          prefsToStartInput(prefs),
        );
        return respondDashboard(
          interaction,
          ack,
          result.ok
            ? ['開始したよ。', ...(result.warnings ?? [])].join('\n')
            : result.message,
        );
      }
      default:
        return undefined;
    }
  }

  async function handleDashboardModal(interaction, voiceChannelId, prefs) {
    const actor = actorOf(interaction);
    const guildId = interaction.guildId;
    if (!dashboardActorInRoom(actor, voiceChannelId)) {
      return replyEphemeral(
        interaction,
        'ダッシュボードを操作できるのはこのVCにいるメンバーだけだよ。',
      );
    }
    const fieldValue = (id) => {
      try {
        return interaction.fields?.getTextInputValue?.(id) ?? null;
      } catch {
        return null;
      }
    };
    const values = Object.fromEntries(
      CUSTOM_START_FIELDS.map(({ id }) => [id, fieldValue(id)]),
    );
    const parsed = parseCustomStartInput(values);
    if (!parsed.ok) {
      return replyEphemeral(interaction, parsed.errors.join('\n'));
    }
    const ack = interaction.isFromMessage?.()
      ? await ackDashboard(interaction)
      : 'reply';
    if (ack === 'reply' && !interaction.isFromMessage?.()) {
      await interaction.deferReply({ flags: [MessageFlags.Ephemeral] });
    }
    const result = await startSession(actor, guildId, interaction.channelId, {
      ...parsed.input,
      ...prefsToStartInput(prefs),
    });
    const content = result.ok
      ? ['開始したよ。', ...(result.warnings ?? [])].join('\n')
      : result.message;
    return respondDashboard(interaction, ack, content);
  }

  // 休憩通知の「🙋 いるよ」ボタン。押せるのはそのVCにいる人間だけ。
  async function handleCheckinButton(interaction, voiceChannelId, cycle) {
    const actor = actorOf(interaction);
    const session =
      sessions()[sessionKey(interaction.guildId, voiceChannelId)] ?? null;
    if (!session) {
      return replyEphemeral(
        interaction,
        'このポモドーロはもう終わってるよ。',
      );
    }
    if (!expEnabledFor(session.guildId)) {
      return replyEphemeral(
        interaction,
        '今は完遂EXPが無効になってるよ（チェックインは不要）。',
      );
    }
    const result = recordCheckin(session, actor.userId, nowFn(), {
      cycle: Number(cycle),
      inVoiceChannel:
        actor.voiceChannelId != null &&
        String(actor.voiceChannelId) === String(session.voiceChannelId),
    });
    if (result.ok) {
      save();
      return replyEphemeral(
        interaction,
        '🙋 チェックイン受け付けたよ。完遂EXPの判定に入るね。',
      );
    }
    const messages = {
      'no-window': '今はチェックインの受付時間じゃないよ。',
      expired: 'チェックインの受付はもう終わってるよ。',
      'wrong-cycle': 'そのボタンは前の休憩のものだよ。最新の通知から押してね。',
      'not-in-voice': 'チェックインできるのはこのVCにいる人だけだよ。',
      already: 'もうチェックイン済みだよ。',
    };
    return replyEphemeral(
      interaction,
      messages[result.reason] ?? 'チェックインできなかったよ。',
    );
  }

  // 入退室で滞在計測の在室者を更新する。区間精算を先に行い、

  return { ackDashboard, buildDashboardCustomModal, dashboardActorInRoom, handleCheckinButton, handleDashboardButton, handleDashboardModal, respondDashboard };
}
