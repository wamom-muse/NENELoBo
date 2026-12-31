// 一時チャンネル機能の本体。
//
// チケット:
//   管理者が /ticket panel で投稿したパネルのボタンから、本⼈と管理者
//   （+任意の担当ロール）だけが見られる専用チャンネルを作る。
//   クローズ時は記録（トランスクリプト）をログチャンネルと作成者DMへ
//   送ってからチャンネルを削除する。
//
// 一時VC（2モード、入口ごとに選択）:
//   owner    … 入口VCに入ると「{user}の部屋」が作られ、本人を移動する。
//              所有者は /temp-voice rename|lock|unlock|limit|owner で操作でき、
//              全員抜けると部屋ごと消える。
//   overflow … 入口VC（VC1）はそのまま使い、人が入ったら空きのVC2を
//              用意する。常に空きが1つある状態を保ち、誰もいなくなれば
//              増設分は全部消える。
//   どちらのモードでも、聞き専用のテキストチャンネルをセットで作れる
//   （スマホでVC内チャットが開きづらい問題への対処）。VCが消えると
//   テキストも一緒に消える。
//   入れる人は access で選べる（既定は入口VCの権限設定を引き継ぐので、
//   認証済みロールだけ入れる入口の隣でもそのロールが入れる）。
//
// 状態は store.js のJSONに保存し、再起動後も一時チャンネルを識別できる。
import { MessageFlags } from 'discord.js';
import { registerGuildCommandProvider } from '../guild-commands.js';
import { buildTempChannelCommands } from './commands.js';
import { TempChannelsStore } from './store.js';
import { createTtsLink } from './tts-link.js';
import { collectionValues } from './helpers.js';
import { createTempChannelAccess } from './access.js';
import { createTempChannelTtsSync } from './tts-sync.js';
import { createTempChannelTickets } from './tickets.js';
import { createTempChannelVoiceRooms } from './voice-rooms.js';
import { createTempChannelVoiceCommands } from './voice-commands.js';
import { createTempChannelLifecycle } from './lifecycle.js';
import { createNoopIdentity } from '../identity/service.js';

export function createTempChannelsService(client, config, deps = {}) {
  const store = deps.store ?? new TempChannelsStore(config.dataDir);
  const emptyGraceMs =
    deps.emptyGraceMs ?? Math.max(0, (config.emptyGraceSeconds ?? 5) * 1000);
  const registerCommands =
    deps.registerGuildCommands ??
    ((guildId) =>
      registerGuildCommandProvider({
        clientId: config.clientId,
        token: config.token,
        guildId,
        providerId: 'temp-channels',
        commands: buildTempChannelCommands(),
      }));

  // TTS-Bot 内部API連携。env 未設定なら無効で、通知はすべて no-op。
  const ttsLink = deps.ttsLink ?? createTtsLink(config.ttsLink ?? {});
  // TTS親＋子BotのID。内部APIから自動取得して更新する（手書き不要）。
  // 権限上書きの組み立てはこのスナップショットを見る。
  const initialTtsBotUserIds = [...(ttsLink.botUserIds ?? config.ttsLink?.botUserIds ?? [])];
  // 取得済みIDで既存部屋の上書きを一度同期したギルド
  const ttsOverwritesSyncedGuilds = new Set();

  const locks = new Map();
  const deletionTimers = new Map();
  let started = false;

  const state = () => store.state;

  function save() {
    try {
      store.save();
    } catch (err) {
      console.error('[temp-channels] 状態の保存に失敗:', err);
    }
  }

  function allowedGuild(guildId) {
    return !config.guildIds?.length || config.guildIds.includes(guildId);
  }

  // 同じキーへの処理を直列化する（ボタン連打・VC出入り競合対策）
  function withLock(key, fn) {
    const previous = locks.get(key) ?? Promise.resolve();
    const run = previous.catch(() => {}).then(fn);
    locks.set(key, run);
    run.finally(() => {
      if (locks.get(key) === run) locks.delete(key);
    }).catch(() => {});
    return run;
  }

  async function replyEphemeral(interaction, content) {
    if (interaction.deferred || interaction.replied) {
      return interaction.editReply({ content });
    }
    return interaction.reply({ content, flags: [MessageFlags.Ephemeral] });
  }

  async function fetchChannel(guild, channelId) {
    if (!guild || !channelId) return null;
    const cached = guild.channels?.cache?.get?.(channelId);
    if (cached) return cached;
    try {
      return await guild.channels.fetch(channelId);
    } catch {
      return null;
    }
  }

  // 責務別モジュールへ共有依存を渡し、互いの関数を ctx 経由で
  // 参照できるようにする（切り出し前のクロージャ共有の置き換え）。
  const ctx = {
    client,
    config,
    // アカウント統合。連携アカウントは1人として扱う（未注入時は全員単独）。
    identity: deps.identity ?? createNoopIdentity(),
    store,
    state,
    save,
    allowedGuild,
    withLock,
    replyEphemeral,
    fetchChannel,
    ttsLink,
    ttsBotUserIds: initialTtsBotUserIds,
    ttsOverwritesSyncedGuilds,
    emptyGraceMs,
    deletionTimers,
    registerCommands,
  };
  Object.assign(ctx, createTempChannelAccess(ctx));
  Object.assign(ctx, createTempChannelTtsSync(ctx));
  Object.assign(ctx, createTempChannelTickets(ctx));
  Object.assign(ctx, createTempChannelVoiceRooms(ctx));
  Object.assign(ctx, createTempChannelVoiceCommands(ctx));
  Object.assign(ctx, createTempChannelLifecycle(ctx));
  const {
    getTempVoiceRoom,
    listTempVoiceRooms,
    handleInteraction,
    handleVoiceStateUpdate,
    handleChannelDelete,
    handleGuildMemberRemove,
    reconcileGuild,
    reconcileOverflow,
  } = ctx;

  async function onReady() {
    for (const guild of collectionValues(client.guilds?.cache)) {
      await reconcileGuild(guild);
    }
    console.log('[temp-channels] 一時チャンネル機能を有効化しました');
  }

  const onInteractionCreate = (interaction) => {
    handleInteraction(interaction);
  };
  const onVoiceStateUpdate = (oldState, newState) => {
    handleVoiceStateUpdate(oldState, newState);
  };
  const onChannelDelete = (channel) => {
    handleChannelDelete(channel);
  };
  const onGuildCreate = (guild) => {
    reconcileGuild(guild).catch((err) =>
      console.error('[temp-channels] guildCreate の処理に失敗:', err),
    );
  };
  const onGuildMemberRemove = (member) => {
    handleGuildMemberRemove(member);
  };

  function start() {
    if (started) return;
    started = true;
    store.load();
    client.on('interactionCreate', onInteractionCreate);
    client.on('voiceStateUpdate', onVoiceStateUpdate);
    client.on('channelDelete', onChannelDelete);
    client.on('guildCreate', onGuildCreate);
    client.on('guildMemberRemove', onGuildMemberRemove);
    if (typeof client.isReady === 'function' && client.isReady()) {
      onReady().catch((err) =>
        console.error('[temp-channels] 起動処理で予期しないエラー:', err),
      );
    } else {
      client.once('clientReady', () => {
        onReady().catch((err) =>
          console.error('[temp-channels] 起動処理で予期しないエラー:', err),
        );
      });
    }
  }

  function stop() {
    for (const timer of deletionTimers.values()) clearTimeout(timer);
    deletionTimers.clear();
    client.off?.('interactionCreate', onInteractionCreate);
    client.off?.('voiceStateUpdate', onVoiceStateUpdate);
    client.off?.('channelDelete', onChannelDelete);
    client.off?.('guildCreate', onGuildCreate);
    client.off?.('guildMemberRemove', onGuildMemberRemove);
    started = false;
  }

  return {
    start,
    stop,
    // 他機能向け照会口（生成部屋の有無・聞き専テキストID）
    getTempVoiceRoom,
    listTempVoiceRooms,
    // テスト・確認用
    handleInteraction,
    handleVoiceStateUpdate,
    handleChannelDelete,
    reconcileGuild,
    reconcileOverflow,
    ttsLink,
    get state() {
      return store.state;
    },
    store,
  };
}
