// ポモドーロ機能の本体。
//
// - コマンドは単一の /pomodoro で、実行すると ephemeral パネル
//   （ボタン選択）が出る。開始・一時停止・設定はパネルから操作する。
// - VC単位の共有タイマー。同じVCでは1つだけ動く。
// - 表示は Embed 1枚を編集し続け、フェーズ切替時だけテキスト
//   チャンネルへ新規投稿する（メンションは開始者のみ）。
// - 音は TTS-Bot 内部APIへ鳩時計の再生を依頼するだけ。TTS-Bot が
//   そのVCに入っていない・連携未設定・到達不可でもテキスト通知で
//   動き続ける（開始時にだけ警告を出す）。
// - 状態は store.js のJSONに保存し、再起動後は endsAt から残りを
//   再計算して復元する。停止中に期限を過ぎていたら、連投せず
//   1回だけ通知して現在あるべきフェーズへ進める。
// - 全サイクル完遂時は、集中滞在と休憩中チェックインの資格を満たした
//   人へボイスEXPを付与する（exp.js）。レートは level 側 logic.json
//   管理で既定0（無効）。無効時はチェックインボタンも出さない。
// - 一時VC（temp-channels の生成部屋）へ最初の人が入ったら、聞き専
//   テキスト（無ければVCのテキストチャット）へ開始ダッシュボードを
import { registerGuildCommandProvider } from '../guild-commands.js';
import { createTtsLink } from '../temp-channels/tts-link.js';
import { buildPomodoroCommands } from './commands.js';
import { createChannelStatusClient } from './channel-status.js';
import { decodeDashboardCustomId, decodePanelCustomId } from './panel.js';
import { catchUpSession, isValidSession } from './logic.js';
import {
  CHECKIN_GRACE_MS,
  ensureExpState,
  resetAttendanceBaseline,
  settleAttendance,
  updatePresence,
} from './exp.js';
import { PomodoroStore } from './store.js';
import { collectionValues, createPomodoroEmbed } from './embed.js';
import { createPomodoroDashboard } from './dashboard.js';
import { createPomodoroStatusSound } from './status-sound.js';
import { createPomodoroTransitions } from './transitions.js';
import { createPomodoroActions } from './actions.js';
import { createPomodoroPanelUi } from './panel-ui.js';
import { createPomodoroDashboardInteractions } from './dashboard-interactions.js';

const BUTTON_ACTIONS = ['pause', 'resume', 'skip', 'stop'];

export function createPomodoroService(client, config, deps = {}) {
  const logger = deps.logger ?? console;
  const nowFn = deps.nowFn ?? (() => Date.now());
  const setTimeoutFn = deps.setTimeoutFn ?? ((cb, ms) => setTimeout(cb, ms));
  const clearTimeoutFn = deps.clearTimeoutFn ?? ((handle) => clearTimeout(handle));
  const store = deps.store ?? new PomodoroStore(config.dataDir);
  // レベル機能のサービス（完遂EXPの付与口）。無効・未配線なら null で、
  // EXPまわりは静かに無効化される（タイマーは通常通り）。
  const levelService = deps.levelService ?? null;
  // 一時VCの部屋照会口（temp-channels service）。無効・未配線なら null で、
  // 入室時ダッシュボードだけが静かに無効化される。
  const tempChannels = deps.tempChannels ?? null;
  const ttsLink = deps.ttsLink ?? createTtsLink(config.ttsLink ?? {});
  const channelStatus =
    deps.channelStatus ?? createChannelStatusClient(client, { logger });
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

  // 完遂EXPがこのギルドで有効か（レベル有効＋対象ギルド＋レート>0）。
  // 判定に失敗したら無効扱い（チェックインボタンを出さない）。
  function expEnabledFor(guildId) {
    try {
      return Boolean(levelService?.isPomodoroXpEnabled?.(guildId));
    } catch {
      return false;
    }
  }

  // 完了メッセージへ名前を載せるときの無害化（メンション化・装飾崩れ防止）

  // 責務別モジュールへ共有依存を渡し、互いの関数を ctx 経由で
  // 参照できるようにする（切り出し前のクロージャ共有の置き換え）。
  const ctx = {
    client,
    config,
    logger,
    nowFn,
    setTimeoutFn,
    clearTimeoutFn,
    store,
    levelService,
    tempChannels,
    ttsLink,
    channelStatus,
    registerCommands,
    timers,
    sessions,
    save,
    allowedGuild,
    expEnabledFor,
  };
  Object.assign(ctx, createPomodoroEmbed(ctx));
  Object.assign(ctx, createPomodoroDashboard(ctx));
  Object.assign(ctx, createPomodoroStatusSound(ctx));
  Object.assign(ctx, createPomodoroTransitions(ctx));
  Object.assign(ctx, createPomodoroActions(ctx));
  Object.assign(ctx, createPomodoroPanelUi(ctx));
  Object.assign(ctx, createPomodoroDashboardInteractions(ctx));
  const {
    applyChannelStatus,
    buildDashboardPayload,
    buildPanelPayload,
    handleButton,
    handleCheckinButton,
    handleDashboardButton,
    handleDashboardChannelDelete,
    handleDashboardModal,
    handleDashboardVoiceState,
    handlePanelButton,
    handlePanelCommand,
    handlePanelModal,
    notifyTransition,
    onPhaseEnd,
    performAction,
    refreshEmbedMessage,
    removeSession,
    restoreDashboards,
    scheduleTimer,
    showDashboard,
    voiceMemberSnapshot,
  } = ctx;

  // 入退室で滞在計測の在室者を更新する。区間精算を先に行い、
  // 移動前後の両セッション（別VCで並行稼働）へ反映する。
  // あわせて一時VCダッシュボードの表示・掃除も行う（非同期、失敗しても
  // 本体は落とさない）。戻り値の Promise はテスト・確認用。
  function onVoiceStateUpdate(oldState, newState) {
    const guildId = newState?.guild?.id ?? oldState?.guild?.id;
    const userId = newState?.id ?? oldState?.id;
    if (!guildId || !userId) return Promise.resolve();
    if (newState?.member?.user?.bot ?? oldState?.member?.user?.bot) {
      return Promise.resolve();
    }
    const oldChannelId = oldState?.channelId ?? null;
    const newChannelId = newState?.channelId ?? null;
    if (String(oldChannelId) === String(newChannelId)) {
      return Promise.resolve();
    }
    const now = nowFn();
    let changed = false;
    for (const session of Object.values(sessions())) {
      if (String(session.guildId) !== String(guildId)) continue;
      const leaves =
        oldChannelId != null &&
        String(oldChannelId) === String(session.voiceChannelId);
      const joins =
        newChannelId != null &&
        String(newChannelId) === String(session.voiceChannelId);
      if (!leaves && !joins) continue;
      settleAttendance(session, now);
      if (leaves) updatePresence(session, userId, false);
      if (joins) updatePresence(session, userId, true);
      changed = true;
    }
    if (changed) save();
    return handleDashboardVoiceState(oldState, newState).catch((err) =>
      logger.error('[pomodoro] ダッシュボードの入退室処理に失敗:', err),
    );
  }

  async function handleInteraction(interaction) {
    if (!interaction.guildId || !allowedGuild(interaction.guildId)) {
      return undefined;
    }
    if (interaction.isButton?.()) {
      // チェックインボタン（pomodoro-checkin:<vcId>:<cycle>）
      const checkinParts = String(interaction.customId).split(':');
      if (checkinParts[0] === 'pomodoro-checkin') {
        return handleCheckinButton(
          interaction,
          checkinParts[1],
          checkinParts[2],
        );
      }
      // ダッシュボード用ボタン（pomodoro-dash:...）
      const dashboard = decodeDashboardCustomId(interaction.customId);
      if (dashboard) {
        return handleDashboardButton(
          interaction,
          dashboard.action,
          dashboard.voiceChannelId,
          dashboard.prefs,
        );
      }
      // パネル用ボタン（pomodoro-panel:...）とセッションEmbedの
      // ボタン（pomodoro:<action>:<vcId>）は名前空間で分ける。
      const panel = decodePanelCustomId(interaction.customId);
      if (panel) return handlePanelButton(interaction, panel.action, panel.prefs);
      const [kind, action, voiceChannelId] = String(interaction.customId).split(':');
      if (kind !== 'pomodoro' || !BUTTON_ACTIONS.includes(action)) {
        return undefined;
      }
      return handleButton(interaction, action, voiceChannelId);
    }
    if (interaction.isModalSubmit?.()) {
      const dashboard = decodeDashboardCustomId(interaction.customId);
      if (dashboard) {
        return handleDashboardModal(
          interaction,
          dashboard.voiceChannelId,
          dashboard.prefs,
        );
      }
      const panel = decodePanelCustomId(interaction.customId);
      if (!panel) return undefined;
      return handlePanelModal(interaction, panel.action, panel.prefs);
    }
    if (!interaction.isChatInputCommand?.()) return undefined;
    if (interaction.commandName !== 'pomodoro') return undefined;
    return handlePanelCommand(interaction);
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
      ensureExpState(session);
      // Bot停止中の空白は滞在に数えない。基準点は現在時刻にし、
      // 在室者は現在のVCメンバーで置き換える。
      const snapshot = await voiceMemberSnapshot(session);
      resetAttendanceBaseline(
        session,
        snapshot ?? session.presentMemberIds,
        now,
      );
      if (session.paused) {
        // 一時停止中はそのまま復元（タイマーは張らない）。
        // チェックイン受付窓も凍結したままにする（残りは概算で復元）。
        if (
          session.checkinWindow &&
          session.checkinWindow.pausedRemainingMs == null
        ) {
          session.checkinWindow.pausedRemainingMs = Math.min(
            session.remainingMs ?? 0,
            session.phase === 'work'
              ? CHECKIN_GRACE_MS
              : (session.remainingMs ?? 0),
          );
        }
        // ステータス文面は再適用する（停止中に消されていた場合に備える）。
        await Promise.all([
          refreshEmbedMessage(session),
          applyChannelStatus(session, { force: true }),
        ]);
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
        await Promise.all([
          refreshEmbedMessage(session),
          applyChannelStatus(session, { force: true }),
        ]);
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
    // セッション復元後（完了していた分の再表示含む）にダッシュボードの
    // 掃除・出し直しを行う。
    await restoreDashboards().catch((err) =>
      logger.error('[pomodoro] ダッシュボード復元に失敗:', err),
    );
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
  const onChannelDelete = (channel) => {
    handleDashboardChannelDelete(channel).catch((err) =>
      logger.error('[pomodoro] channelDelete の処理に失敗:', err),
    );
  };

  function start() {
    if (started) return;
    started = true;
    store.load();
    client.on('interactionCreate', onInteractionCreate);
    client.on('guildCreate', onGuildCreate);
    client.on('voiceStateUpdate', onVoiceStateUpdate);
    client.on('channelDelete', onChannelDelete);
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
    client.off?.('voiceStateUpdate', onVoiceStateUpdate);
    client.off?.('channelDelete', onChannelDelete);
    started = false;
  }

  return {
    start,
    stop,
    // テスト・確認用
    handleInteraction,
    performAction,
    buildPanelPayload,
    buildDashboardPayload,
    restoreSessions,
    restoreDashboards,
    showDashboard,
    onPhaseEnd,
    onVoiceStateUpdate,
    handleDashboardChannelDelete,
    get state() {
      return store.state;
    },
  };
}
