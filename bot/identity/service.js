// アカウント統合（identity）機能の本体。
//
// Discord の複数アカウントを「1人」として扱うための連携基盤。
// 代表（primary）アカウントへサブアカウントを紐付け、他機能は
// resolvePrimary() / linkedUserIds() で代表基準に寄せる。
//
// - 連携はセルフサービス: 代表側で /link start して一時コードを発行し、
//   サブ側で /link confirm <コード> して確定する。両方のアカウントを
//   操作できる本人だけが連携できる（他人のアカウントの横取り防止）。
// - コードは10分有効・1回限り。平文は保持せずハッシュで照合する。
// - 既に連携済み同士の再連携、代表（メンバーを持つ側）が他人の
//   サブになること、グループ同士のマージは弾く。
// - 解除（/link unlink）は管理者のみ。EXP の扱い（代表に残り、
//   サブは0から）は level 側の責務で、ここでは連携の付け外しと
//   リスナー通知だけを行う。
import crypto from 'node:crypto';
import {
  MessageFlags,
  PermissionFlagsBits,
  SlashCommandBuilder,
} from 'discord.js';
import { registerGuildCommandProvider } from '../guild-commands.js';
import { IdentityStore } from './store.js';

const CODE_TTL_MS = 10 * 60 * 1000;
const CODE_LENGTH = 10;
// 紛らわしい文字（0/O、1/I/L）を除いた31文字
const CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789';
const MAX_CONFIRM_FAILURES = 5;
const CONFIRM_LOCK_MS = 10 * 60 * 1000;

function hashCode(code) {
  return crypto.createHash('sha256').update(String(code).trim().toUpperCase()).digest('hex');
}

function generateCode() {
  let code = '';
  for (let i = 0; i < CODE_LENGTH; i++) {
    code += CODE_ALPHABET[crypto.randomInt(CODE_ALPHABET.length)];
  }
  return code;
}

export function buildIdentityCommands() {
  return [
    new SlashCommandBuilder()
      .setName('link')
      .setDescription('複数アカウントを1人として統合します')
      .setDMPermission(false)
      .addSubcommand((sub) =>
        sub
          .setName('start')
          .setDescription('メインアカウントで連携コードを発行します'),
      )
      .addSubcommand((sub) =>
        sub
          .setName('confirm')
          .setDescription('サブアカウントで連携コードを入力して統合します')
          .addStringOption((option) =>
            option
              .setName('code')
              .setDescription('メインアカウントで発行した連携コード')
              .setRequired(true),
          ),
      )
      .addSubcommand((sub) =>
        sub.setName('status').setDescription('自分の連携状態を確認します'),
      )
      .addSubcommand((sub) =>
        sub
          .setName('unlink')
          .setDescription('連携を解除します（管理者のみ）')
          .addUserOption((option) =>
            option
              .setName('user')
              .setDescription('解除するサブアカウント')
              .setRequired(true),
          ),
      )
      .toJSON(),
  ];
}

// identity 無効時・未注入時のフォールバック。全員「自分自身が代表」。
export function createNoopIdentity() {
  const self = (userId) => String(userId);
  return {
    resolvePrimary: self,
    linkedUserIds: (userId) => [String(userId)],
    expandUserIds: (userIds) => [...new Set((userIds ?? []).map(String))],
    isLinked: (a, b) => String(a) === String(b),
    groupOf: (userId) => ({
      primaryId: String(userId),
      memberIds: [String(userId)],
      isPrimary: true,
      isSub: false,
    }),
    allGroups: () => [],
    addLinkListener: () => {},
    addUnlinkListener: () => {},
    start: () => {},
    stop: () => {},
  };
}

export function createIdentityService(client, config, deps = {}) {
  const store = deps.store ?? new IdentityStore(config.dataDir);
  const now = deps.now ?? (() => Date.now());
  const registerCommands =
    deps.registerGuildCommands ??
    ((guildId, commands) =>
      registerGuildCommandProvider({
        clientId: config.clientId,
        token: config.token,
        guildId,
        providerId: 'identity',
        commands,
      }));

  // 発行中コード: hash -> { primaryId, expiresAt }（メモリのみ、再起動で失効）
  const pendingCodes = new Map();
  // primaryId -> hash（再発行時に旧コードを無効化するため）
  const pendingByPrimary = new Map();
  // confirm 失敗回数: userId -> { count, lockedUntil }
  const confirmFailures = new Map();
  const linkListeners = [];
  const unlinkListeners = [];
  let started = false;

  const links = () => store.state.links;

  function save() {
    try {
      store.save();
    } catch (err) {
      console.error('[identity] 状態の保存に失敗:', err);
    }
  }

  function allowedGuild(guildId) {
    return !config.guildIds?.length || config.guildIds.includes(guildId);
  }

  // --- 参照API（他機能向け、同期） ---

  function resolvePrimary(userId) {
    let current = String(userId);
    const seen = new Set([current]);
    while (links()[current]) {
      const next = String(links()[current].primaryId);
      if (seen.has(next)) break; // 壊れたデータでも無限ループしない
      seen.add(next);
      current = next;
    }
    return current;
  }

  function linkedUserIds(userId) {
    const primaryId = resolvePrimary(userId);
    const members = [primaryId];
    for (const subId of Object.keys(links())) {
      if (subId !== primaryId && resolvePrimary(subId) === primaryId) {
        members.push(subId);
      }
    }
    return [members[0], ...members.slice(1).sort()];
  }

  function expandUserIds(userIds) {
    const expanded = new Set();
    for (const userId of userIds ?? []) {
      if (userId == null) continue;
      for (const linkedId of linkedUserIds(userId)) expanded.add(linkedId);
    }
    return [...expanded];
  }

  function isLinked(a, b) {
    return resolvePrimary(a) === resolvePrimary(b);
  }

  function groupOf(userId) {
    const id = String(userId);
    const primaryId = resolvePrimary(id);
    const memberIds = linkedUserIds(id);
    return {
      primaryId,
      memberIds,
      isPrimary: primaryId === id,
      isSub: primaryId !== id,
    };
  }

  function allGroups() {
    const primaries = new Set();
    for (const subId of Object.keys(links())) {
      primaries.add(resolvePrimary(subId));
    }
    return [...primaries].map((primaryId) => ({
      primaryId,
      memberIds: linkedUserIds(primaryId),
    }));
  }

  function addLinkListener(fn) {
    linkListeners.push(fn);
  }

  function addUnlinkListener(fn) {
    unlinkListeners.push(fn);
  }

  function emit(listeners, payload) {
    for (const fn of listeners) {
      try {
        const result = fn(payload);
        if (result?.catch) {
          result.catch((err) =>
            console.error('[identity] リスナー処理に失敗:', err),
          );
        }
      } catch (err) {
        console.error('[identity] リスナー処理に失敗:', err);
      }
    }
  }

  // --- 連携操作 ---

  function startLink(userId) {
    const id = String(userId);
    const group = groupOf(id);
    if (group.isSub) {
      return { ok: false, reason: 'already-sub', primaryId: group.primaryId };
    }
    const previousHash = pendingByPrimary.get(id);
    if (previousHash) pendingCodes.delete(previousHash);
    const code = generateCode();
    const hash = hashCode(code);
    const expiresAt = now() + CODE_TTL_MS;
    pendingCodes.set(hash, { primaryId: id, expiresAt });
    pendingByPrimary.set(id, hash);
    return { ok: true, code, expiresAt, primaryId: id };
  }

  function recordConfirmFailure(userId) {
    const entry = confirmFailures.get(userId) ?? { count: 0, lockedUntil: 0 };
    entry.count += 1;
    if (entry.count >= MAX_CONFIRM_FAILURES) {
      entry.lockedUntil = now() + CONFIRM_LOCK_MS;
      entry.count = 0;
    }
    confirmFailures.set(userId, entry);
  }

  function confirmLink(userId, code) {
    const id = String(userId);
    const failure = confirmFailures.get(id);
    if (failure && failure.lockedUntil > now()) {
      return { ok: false, reason: 'locked', retryAt: failure.lockedUntil };
    }
    const hash = hashCode(code ?? '');
    const pending = pendingCodes.get(hash);
    if (!pending || pending.expiresAt <= now()) {
      if (pending) {
        pendingCodes.delete(hash);
        if (pendingByPrimary.get(pending.primaryId) === hash) {
          pendingByPrimary.delete(pending.primaryId);
        }
      }
      recordConfirmFailure(id);
      return { ok: false, reason: 'invalid-code' };
    }
    const primaryId = pending.primaryId;
    if (id === primaryId) return { ok: false, reason: 'same-account', primaryId };
    const group = groupOf(id);
    if (group.isSub) {
      return { ok: false, reason: 'already-sub', primaryId: group.primaryId };
    }
    if (group.memberIds.length > 1) {
      // メンバーを持つ代表が他人のサブになる＝グループ同士のマージは不可
      return { ok: false, reason: 'already-primary', primaryId: id };
    }
    if (resolvePrimary(primaryId) !== primaryId) {
      // コード発行後に代表側が他人のサブになっていたら無効化する
      pendingCodes.delete(hash);
      pendingByPrimary.delete(primaryId);
      return { ok: false, reason: 'primary-already-linked', primaryId };
    }

    pendingCodes.delete(hash);
    pendingByPrimary.delete(primaryId);
    confirmFailures.delete(id);
    links()[id] = { primaryId, linkedAt: new Date(now()).toISOString() };
    save();
    emit(linkListeners, { primaryId, subId: id });
    return { ok: true, primaryId, subId: id };
  }

  function unlink(userId) {
    const id = String(userId);
    const group = groupOf(id);
    if (group.isSub) {
      delete links()[id];
      save();
      emit(unlinkListeners, { primaryId: group.primaryId, subId: id });
      return { ok: true, primaryId: group.primaryId, subId: id };
    }
    if (group.memberIds.length > 1) {
      return { ok: false, reason: 'is-primary', memberIds: group.memberIds };
    }
    return { ok: false, reason: 'not-linked' };
  }

  // --- コマンド ---

  async function replyEphemeral(interaction, content) {
    if (interaction.deferred || interaction.replied) {
      return interaction.editReply({ content });
    }
    return interaction.reply({ content, flags: [MessageFlags.Ephemeral] });
  }

  const EXP_NOTE =
    'EXPは部門ごとに大きい方を残してメインアカウントへ統合されるよ（合算はしない）。' +
    '解除したらEXPはメイン側に残って、サブ側は0から再スタートになるよ。';

  async function handleInteraction(interaction) {
    try {
      if (!interaction.guildId || !allowedGuild(interaction.guildId)) return;
      if (!interaction.isChatInputCommand?.()) return;
      if (interaction.commandName !== 'link') return;
      const subcommand = interaction.options.getSubcommand(false);
      const userId = String(interaction.user.id);

      if (subcommand === 'start') {
        const result = startLink(userId);
        if (!result.ok) {
          return replyEphemeral(
            interaction,
            `このアカウントは既に <@${result.primaryId}> のサブアカウントとして連携済みだよ。` +
              'コードの発行はメインアカウントからしてね。',
          );
        }
        const minutes = Math.round(CODE_TTL_MS / 60000);
        return replyEphemeral(
          interaction,
          `連携コード: **${result.code}**（${minutes}分有効・1回限り）\n` +
            `サブアカウントで \`/link confirm code:${result.code}\` を実行してね。\n${EXP_NOTE}`,
        );
      }

      if (subcommand === 'confirm') {
        const result = confirmLink(userId, interaction.options.getString('code'));
        if (!result.ok) {
          const messages = {
            'invalid-code': 'コードが違うか、期限切れだよ。メインアカウントで `/link start` し直してね。',
            'same-account': '同じアカウント同士は連携できないよ。サブアカウントで実行してね。',
            'already-sub': `このアカウントは既に <@${result.primaryId}> と連携済みだよ。`,
            'already-primary':
              'このアカウントは既にメインアカウントとして連携を持ってるから、他人のサブにはなれないよ。',
            'primary-already-linked':
              'コードを発行したアカウントが既に別のアカウントと連携済みだから、このコードは使えないよ。',
            locked: 'コード入力の失敗が続いたから、しばらく待ってから試してね。',
          };
          return replyEphemeral(interaction, messages[result.reason] ?? '連携できなかったよ。');
        }
        return replyEphemeral(
          interaction,
          `連携したよ。このアカウントは <@${result.primaryId}> と同一人物として扱われるよ。\n${EXP_NOTE}`,
        );
      }

      if (subcommand === 'status') {
        const group = groupOf(userId);
        if (group.memberIds.length === 1) {
          return replyEphemeral(
            interaction,
            'まだ連携してないよ。メインアカウントで `/link start`、サブアカウントで `/link confirm` してね。',
          );
        }
        const lines = group.memberIds.map(
          (id) => `- <@${id}>${id === group.primaryId ? '（メイン）' : '（サブ）'}`,
        );
        return replyEphemeral(interaction, `連携中のアカウント:\n${lines.join('\n')}`);
      }

      if (subcommand === 'unlink') {
        const isAdmin = interaction.member?.permissions?.has?.(
          PermissionFlagsBits.Administrator,
        );
        if (!isAdmin) {
          return replyEphemeral(interaction, '解除は管理者だけができるよ。');
        }
        const target = interaction.options.getUser('user');
        if (!target || target.bot) {
          return replyEphemeral(interaction, '解除するサブアカウントを指定してね。');
        }
        const result = unlink(target.id);
        if (!result.ok) {
          if (result.reason === 'is-primary') {
            const subs = result.memberIds
              .filter((id) => id !== String(target.id))
              .map((id) => `<@${id}>`)
              .join('、');
            return replyEphemeral(
              interaction,
              `<@${target.id}> はメインアカウントだよ。解除するサブアカウント（${subs}）を指定してね。`,
            );
          }
          return replyEphemeral(interaction, `<@${target.id}> は連携してないよ。`);
        }
        return replyEphemeral(
          interaction,
          `<@${result.subId}> と <@${result.primaryId}> の連携を解除したよ。` +
            'EXPはメイン側に残り、サブ側は0から再スタートになるよ。',
        );
      }
      return undefined;
    } catch (err) {
      console.error('[identity] interaction の処理に失敗:', err);
      if (interaction.isRepliable?.() && !interaction.replied && !interaction.deferred) {
        await replyEphemeral(
          interaction,
          '処理に失敗したよ。少し待ってからもう一度試してね。',
        ).catch(() => {});
      }
      return undefined;
    }
  }

  async function registerForGuild(guildId) {
    if (!allowedGuild(guildId)) return;
    if (!deps.registerGuildCommands && (!config.token || !config.clientId)) {
      console.warn('[identity] トークン/Client ID未設定のためコマンド登録をスキップします');
      return;
    }
    await registerCommands(guildId, buildIdentityCommands());
  }

  async function onReady() {
    const guilds = client.guilds?.cache;
    const values = guilds
      ? typeof guilds.values === 'function'
        ? [...guilds.values()]
        : []
      : [];
    for (const guild of values) {
      await registerForGuild(guild.id).catch((err) =>
        console.error(`[identity] ギルド ${guild.id} のコマンド登録に失敗:`, err),
      );
    }
    console.log('[identity] アカウント統合機能を有効化しました');
  }

  const onInteractionCreate = (interaction) => {
    handleInteraction(interaction);
  };
  const onGuildCreate = (guild) => {
    registerForGuild(guild.id).catch((err) =>
      console.error(`[identity] ギルド ${guild.id} のコマンド登録に失敗:`, err),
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
        console.error('[identity] 起動処理で予期しないエラー:', err),
      );
    } else {
      client.once('clientReady', () => {
        onReady().catch((err) =>
          console.error('[identity] 起動処理で予期しないエラー:', err),
        );
      });
    }
  }

  function stop() {
    client.off?.('interactionCreate', onInteractionCreate);
    client.off?.('guildCreate', onGuildCreate);
    started = false;
  }

  return {
    start,
    stop,
    resolvePrimary,
    linkedUserIds,
    expandUserIds,
    isLinked,
    groupOf,
    allGroups,
    addLinkListener,
    addUnlinkListener,
    startLink,
    confirmLink,
    unlink,
    handleInteraction,
    store,
  };
}
