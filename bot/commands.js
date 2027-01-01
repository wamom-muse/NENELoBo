import crypto from 'crypto';
import { REST, Routes, SlashCommandBuilder, EmbedBuilder, PermissionsBitField, ActionRowBuilder, ButtonBuilder, ButtonStyle } from 'discord.js';
import { promises as fs } from 'fs';
import { loadGachaCatalog } from './gacha-catalog.js';
import { buildGachaChoices, runGachaCommand } from './gacha-command.js';
import { sendWithReveal } from './gacha-reveal.js';
import { resetSpoilerRoleAndChannel, setMysekaiChannel } from './events.js';
import { token, clientId, guildIds, dashboardUrl } from './config.js';
import {
  loadCatalog, filterSongs, pickSongs, buildSongEmbed, describeConditions,
  availableCollaborations, resolveCollaboration, encodeRerollId, decodeRerollId,
  jacketPath, UNIT_LABELS,
} from './songpick.js';
import {
  BANPICK_PREFIX, MIN_BANPICK_SONGS, DEFAULT_BANPICK_COUNT, SESSION_TTL_MS,
  createBanpickSession, getActiveSongs, getVoteCounts, getTotalVotes,
  isSessionExpired, expireSession, castVote, resetVotes, closeCurrentPhase,
  encodeBanpickVoteId, encodeBanpickActionId, decodeBanpickId,
} from './banpick.js';

// スラッシュコマンドの定義。
// 一覧の項目数を抑えるため、関連するものはサブコマンドにまとめている:
// - /nenelobo info・dashboard（旧 /nenelobo・/dashboard）
// - /event set・mysekai（旧 /eventset・/mysekai-eventset、管理者のみに表示）
// よく使う /gacha・/songpick は単独のまま。
export const commands = [
  new SlashCommandBuilder()
    .setName('nenelobo')
    .setDescription('Botの情報とダッシュボード')
    .addSubcommand(sub => sub
      .setName('info')
      .setDescription('Botの情報を返します。'))
    .addSubcommand(sub => sub
      .setName('dashboard')
      .setDescription('リザルト確認・SEKAI rec連携ダッシュボードのリンクを返します。'))
    .toJSON(),
  new SlashCommandBuilder()
    .setName('gacha')
    .setDescription('ガチャを引きます！')
    .addIntegerOption(option =>
      option.setName('pulls')
        .setDescription('引く回数（1, 10 または 100）')
        .addChoices(
          { name: '1回', value: 1 },
          { name: '10回', value: 10 },
          { name: '100回', value: 100 }
        )
        .setRequired(true)
    )
    .addStringOption(option =>
      option.setName('gacha')
        .setDescription('引くガチャ（候補から選択。未指定なら優先順位トップ）')
        .setAutocomplete(true)
    )
    .toJSON(),
  new SlashCommandBuilder()
    .setName('event')
    .setDescription('イベント用チャンネル・ロールのセット（管理者用）')
    // 管理者以外には一覧に出さない。実行時の権限チェックも併せて行う
    // （サーバー側で表示権限を上書きされても実行はできない）。
    .setDefaultMemberPermissions(PermissionsBitField.Flags.Administrator)
    .setDMPermission(false)
    .addSubcommand(sub => sub
      .setName('set')
      .setDescription('イベント用のネタバレロールをセットします')
      .addStringOption(option =>
        option.setName('name')
          .setDescription('イベント名')
          .setRequired(true)
      ))
    .addSubcommand(sub => sub
      .setName('mysekai')
      .setDescription('マイセカイコンテスト用のチャンネルをセットします')
      .addStringOption(option =>
        option.setName('name')
          .setDescription('テーマ')
          .setRequired(true)
      ))
    .toJSON(),
  new SlashCommandBuilder()
    .setName('songpick')
    .setDescription('条件に合う楽曲をランダムに選びます。')
    .addStringOption(option =>
      option.setName('difficulty')
        .setDescription('難易度（既定: MASTER）')
        .addChoices(
          { name: 'EASY', value: 'easy' },
          { name: 'NORMAL', value: 'normal' },
          { name: 'HARD', value: 'hard' },
          { name: 'EXPERT', value: 'expert' },
          { name: 'MASTER', value: 'master' },
          { name: 'APPEND', value: 'append' },
        )
    )
    .addIntegerOption(option =>
      option.setName('level_min')
        .setDescription('レベルの下限')
        .setMinValue(5)
        .setMaxValue(38)
    )
    .addIntegerOption(option =>
      option.setName('level_max')
        .setDescription('レベルの上限')
        .setMinValue(5)
        .setMaxValue(38)
    )
    .addStringOption(option =>
      option.setName('unit')
        .setDescription('ユニット')
        .addChoices(
          ...Object.entries(UNIT_LABELS).map(([value, name]) => ({ name, value })),
        )
    )
    .addStringOption(option =>
      option.setName('collab')
        .setDescription('コラボ（今選べる曲があるものだけ表示）')
        .setAutocomplete(true)
    )
    .addBooleanOption(option =>
      option.setName('newly_written')
        .setDescription('書き下ろし楽曲だけにする')
    )
    .addIntegerOption(option =>
      option.setName('count')
        .setDescription('選ぶ曲数（既定: 1曲、BAN/PICK時は候補曲数・既定5曲）')
        .addChoices(
          { name: '1曲', value: 1 },
          { name: '3曲', value: 3 },
          { name: '5曲', value: 5 },
          { name: '7曲', value: 7 },
          { name: '10曲', value: 10 },
        )
    )
    .addBooleanOption(option =>
      option.setName('banpick')
        .setDescription('みんなで投票して決めるBAN/PICKモードで開始する')
    )
    .addIntegerOption(option =>
      option.setName('players')
        .setDescription('BAN/PICKの参加人数（2〜5人。総票数が達すると自動で次へ）')
        .setMinValue(2)
        .setMaxValue(5)
    )
    .addUserOption(option =>
      option.setName('participant_1')
        .setDescription('BAN/PICKの参加者1（指定時は参加者のみ投票可）')
    )
    .addUserOption(option =>
      option.setName('participant_2')
        .setDescription('BAN/PICKの参加者2')
    )
    .addUserOption(option =>
      option.setName('participant_3')
        .setDescription('BAN/PICKの参加者3')
    )
    .addUserOption(option =>
      option.setName('participant_4')
        .setDescription('BAN/PICKの参加者4')
    )
    .toJSON(),
];

// REST APIクライアントを作成してコマンド登録を実施
export async function registerCommands() {
  const rest = new REST({ version: '10' }).setToken(token);

(async () => {
  try {
    console.log('Started refreshing application (/) commands.');
    if (!clientId || !guildIds.length) {
      console.error('CLIENT_ID または GUILD_ID が設定されていません。');
      return;
    }

    // グローバルにも登録（最大1時間ほど反映にかかる）
    await rest.put(
      Routes.applicationCommands(clientId),
      { body: commands }
    );
    console.log('✅ グローバルコマンドを登録しました。');

  } catch (error) {
    console.error('❌ コマンド登録失敗:', error);
  }
})();
}

// /songpick の返信（Embed・ジャケット添付・引き直しボタン）を組み立てる
async function buildSongpickReply(conditions, count, userId) {
  const catalog = await loadCatalog();
  if (conditions.collaborationId != null && !conditions.collaborationLabel) {
    conditions = {
      ...conditions,
      collaborationLabel: catalog.collaborationLabels.get(conditions.collaborationId) ?? null,
    };
  }
  const candidates = filterSongs(catalog, conditions);
  if (candidates.length === 0) {
    return {
      content: `条件（${describeConditions(conditions)}）に合う曲が見つからなかったよ。条件を緩めてみてね。`,
      embeds: [],
      files: [],
      components: [],
    };
  }

  const picked = pickSongs(candidates, count);
  const embeds = [];
  const files = [];
  for (const song of picked) {
    const embed = buildSongEmbed(song, conditions, candidates.length);
    const jacket = jacketPath(song);
    let jacketExists = false;
    if (jacket) {
      try {
        await fs.access(jacket);
        jacketExists = true;
      } catch {
        jacketExists = false;
      }
    }
    if (jacketExists) {
      files.push({ attachment: jacket, name: `jacket_${song.id}.png` });
    } else {
      delete embed.thumbnail;
    }
    embeds.push(embed);
  }

  const rerollButton = new ButtonBuilder()
    .setCustomId(encodeRerollId(conditions, count, userId))
    .setLabel('引き直す')
    .setStyle(ButtonStyle.Secondary);

  return {
    content: '',
    embeds,
    files,
    components: [new ActionRowBuilder().addComponents(rerollButton)],
  };
}

// --- /songpick BAN/PICK セッション管理と表示 ---

// メモリ保持の進行中セッション（Bot再起動で消えてよい）
const banpickSessions = new Map();

function buildBanpickAllowedMentions(session) {
  return { parse: [], users: session.participantIds };
}

function buildBanpickContent(session) {
  const lines = [];
  if (session.phase === 'ban') {
    lines.push('🚫 **BANフェーズ** — 除外したい曲の番号ボタンを押して投票してね！');
  } else if (session.phase === 'pick') {
    lines.push('🎯 **PICKフェーズ** — プレイしたい曲の番号ボタンを押して投票してね！');
  } else if (session.phase === 'done') {
    lines.push('🎉 **選曲決定！** この曲で遊ぼう！');
  } else {
    lines.push('🚫 **BAN/PICK**');
  }

  if (session.phase === 'pick' || session.phase === 'done') {
    if (session.bannedSong) {
      lines.push(`🚫 BAN除外: **${session.bannedSong.number}. ${session.bannedSong.song.title}**`);
    } else {
      lines.push('🚫 BAN除外: なし（0票）');
    }
  }

  if (session.phase === 'done' && session.pickedSong) {
    lines.push(`🎵 決定曲: **${session.pickedSong.number}. ${session.pickedSong.song.title}**`);
  }

  if (session.allowedUserIds) {
    lines.push(`👥 参加者: ${session.allowedUserIds.map(id => `<@${id}>`).join(' ')}`);
  }

  if (session.phase === 'ban' || session.phase === 'pick') {
    const totalVotes = getTotalVotes(session);
    if (session.maxVotes != null) {
      lines.push(`🗳️ 投票進捗: **${totalVotes} / ${session.maxVotes}票**（${session.maxVotes}票に達すると自動で次へ進みます）`);
    } else {
      lines.push(`🗳️ 現在の総票数: **${totalVotes}票**（発火した人の「締め切り」で進みます）`);
    }
    lines.push(`※ 発火した人（<@${session.hostId}>）の票は代理投票込み（押すたびに+1票）です。`);
  }

  return lines.join('\n');
}

function buildBanpickComponents(session) {
  if (session.phase !== 'ban' && session.phase !== 'pick') return [];
  const active = getActiveSongs(session);
  const counts = getVoteCounts(session);
  const voteStyle = session.phase === 'ban' ? ButtonStyle.Danger : ButtonStyle.Primary;

  const rows = [];
  for (let i = 0; i < active.length; i += 5) {
    const chunk = active.slice(i, i + 5);
    const row = new ActionRowBuilder().addComponents(
      ...chunk.map(entry => new ButtonBuilder()
        .setCustomId(encodeBanpickVoteId(session.id, entry.number))
        .setLabel(`${entry.number}番 (${counts.get(entry.number) ?? 0}票)`)
        .setStyle(voteStyle)),
    );
    rows.push(row);
  }

  const controlRow = new ActionRowBuilder().addComponents(
    new ButtonBuilder()
      .setCustomId(encodeBanpickActionId(session.id, 'reset'))
      .setLabel('票リセット')
      .setStyle(ButtonStyle.Secondary),
    new ButtonBuilder()
      .setCustomId(encodeBanpickActionId(session.id, 'close'))
      .setLabel(session.phase === 'ban' ? '締め切ってPICKへ' : '締め切って決定')
      .setStyle(ButtonStyle.Success),
  );
  rows.push(controlRow);
  return rows;
}

async function buildBanpickCards(entries, conditions, candidateCount, { largeImage = false } = {}) {
  const embeds = [];
  const files = [];
  for (const entry of entries) {
    const embed = buildSongEmbed(entry.song, conditions, candidateCount);
    embed.title = largeImage
      ? `🎉 ${entry.number}. ${entry.song.title}`
      : `${entry.number}. 🎵 ${entry.song.title}`;
    const jacket = jacketPath(entry.song);
    let jacketExists = false;
    if (jacket) {
      try {
        await fs.access(jacket);
        jacketExists = true;
      } catch {
        jacketExists = false;
      }
    }
    if (jacketExists) {
      const fileName = `jacket_${entry.song.id}.png`;
      files.push({ attachment: jacket, name: fileName });
      if (largeImage) {
        embed.image = { url: `attachment://${fileName}` };
        delete embed.thumbnail;
      }
    } else {
      delete embed.thumbnail;
      delete embed.image;
    }
    embeds.push(embed);
  }
  return { embeds, files };
}

function clearBanpickTimer(record) {
  if (record?.timer) {
    clearTimeout(record.timer);
    record.timer = null;
  }
}

function scheduleBanpickTimeout(sessionId, ttlMs = SESSION_TTL_MS) {
  const record = banpickSessions.get(sessionId);
  if (!record) return;
  clearBanpickTimer(record);
  const timer = setTimeout(async () => {
    const current = banpickSessions.get(sessionId);
    if (!current) return;
    if (current.session.phase !== 'ban' && current.session.phase !== 'pick') return;
    banpickSessions.delete(sessionId);
    const expired = expireSession(current.session);
    const content = `${buildBanpickContent(expired)}\n⏰ 10分間操作がなかったため、BAN/PICKを自動終了したよ。`;
    try {
      await current.message?.edit({
        content,
        components: [],
        allowedMentions: buildBanpickAllowedMentions(expired),
      });
    } catch (err) {
      console.error('banpick timeout edit error:', err);
    }
  }, ttlMs);
  timer.unref?.();
  record.timer = timer;
}

async function applyBanpickPhaseTransition(interaction, record, ttlMs) {
  await interaction.deferUpdate();
  const isDone = record.session.phase === 'done';
  const targetEntries = isDone
    ? [record.session.pickedSong]
    : getActiveSongs(record.session);
  const { embeds, files } = await buildBanpickCards(
    targetEntries,
    record.conditions,
    record.candidateCount,
    { largeImage: isDone },
  );
  await interaction.editReply({
    content: buildBanpickContent(record.session),
    embeds,
    files,
    attachments: [],
    components: buildBanpickComponents(record.session),
    allowedMentions: buildBanpickAllowedMentions(record.session),
  });
  if (isDone) {
    clearBanpickTimer(record);
    banpickSessions.delete(record.session.id);
  } else {
    scheduleBanpickTimeout(record.session.id, ttlMs);
  }
}

async function handleBanpickButton(interaction, deps = {}) {
  const decoded = decodeBanpickId(interaction.customId);
  if (!decoded) return;
  const ttlMs = deps.banpickTtlMs ?? SESSION_TTL_MS;
  const nowMs = Date.now();
  const record = banpickSessions.get(decoded.sessionId);

  if (!record || isSessionExpired(record.session, nowMs, ttlMs)) {
    if (record) {
      clearBanpickTimer(record);
      banpickSessions.delete(decoded.sessionId);
    }
    await interaction.reply({
      content: 'このBAN/PICKセッションは終了しているか、期限切れだよ。もう一度 /songpick で始めてね。',
      ephemeral: true,
    });
    return;
  }

  if (decoded.action === 'vote') {
    const result = castVote(record.session, interaction.user.id, decoded.songNumber, nowMs);
    if (!result.ok) {
      const messages = {
        not_allowed: 'このBAN/PICKは指定された参加者だけが投票できるよ。',
        limit_reached: '票数が上限に達しているため、これ以上投票できないよ。',
        invalid_song: 'その曲は現在投票できないよ。',
      };
      await interaction.reply({
        content: messages[result.reason] ?? 'このBAN/PICKセッションはもう終了しているよ。',
        ephemeral: true,
      });
      return;
    }
    record.session = result.session;
    if (result.shouldAutoClose) {
      const closed = closeCurrentPhase(record.session, {
        auto: true,
        rng: deps.rng,
        nowMs,
      });
      record.session = closed.session;
      await applyBanpickPhaseTransition(interaction, record, ttlMs);
      return;
    }
    scheduleBanpickTimeout(record.session.id, ttlMs);
    await interaction.update({
      content: buildBanpickContent(record.session),
      components: buildBanpickComponents(record.session),
      allowedMentions: buildBanpickAllowedMentions(record.session),
    });
    return;
  }

  if (decoded.action === 'reset') {
    const result = resetVotes(record.session, interaction.user.id, nowMs);
    if (!result.ok) {
      await interaction.reply({
        content: '票をリセットできるのは /songpick を実行した人だけだよ。',
        ephemeral: true,
      });
      return;
    }
    record.session = result.session;
    scheduleBanpickTimeout(record.session.id, ttlMs);
    await interaction.update({
      content: buildBanpickContent(record.session),
      components: buildBanpickComponents(record.session),
      allowedMentions: buildBanpickAllowedMentions(record.session),
    });
    return;
  }

  if (decoded.action === 'close') {
    const result = closeCurrentPhase(record.session, {
      userId: interaction.user.id,
      auto: false,
      rng: deps.rng,
      nowMs,
    });
    if (!result.ok) {
      await interaction.reply({
        content: '締め切れるのは /songpick を実行した人だけだよ。',
        ephemeral: true,
      });
      return;
    }
    record.session = result.session;
    await applyBanpickPhaseTransition(interaction, record, ttlMs);
  }
}

// コマンド実行時の処理。deps はテスト用の差し替え口
// （ガチャ開示の sleep / 間隔）。
export async function handleInteraction(client, interaction, deps = {}) {  console.log('💬 interactionCreate イベントが発生:', interaction.commandName);
  // /songpick のコラボ候補。今選べる曲が1曲以上あるコラボだけを出す。
  if (interaction.isAutocomplete()) {
    const focused = interaction.options.getFocused(true);
    // /gacha の開催中ガチャ候補（優先順位順、部分一致フィルタ）。
    if (interaction.commandName === 'gacha') {
      if (focused.name !== 'gacha') {
        await interaction.respond([]);
        return;
      }
      try {
        await interaction.respond(
          buildGachaChoices(loadGachaCatalog(), Date.now(), focused.value),
        );
      } catch (err) {
        console.error('gacha autocomplete error:', err);
        await interaction.respond([]);
      }
      return;
    }
    if (interaction.commandName !== 'songpick') return;
    if (focused.name !== 'collab') {
      await interaction.respond([]);
      return;
    }
    try {
      const catalog = await loadCatalog();
      const choices = availableCollaborations(catalog)
        .filter(c => c.label.includes(focused.value))
        .slice(0, 25)
        .map(c => ({ name: `${c.label}（${c.count}曲）`, value: String(c.id) }));
      await interaction.respond(choices);
    } catch (err) {
      console.error('songpick autocomplete error:', err);
      await interaction.respond([]);
    }
    return;
  }
  // /songpick の引き直しボタン
  if (interaction.isButton() && interaction.customId.startsWith('songpick|')) {
    const decoded = decodeRerollId(interaction.customId);
    if (!decoded) return;
    if (interaction.user.id !== decoded.userId) {
      await interaction.reply({
        content: '引き直せるのは /songpick を実行した人だけだよ。',
        ephemeral: true,
      });
      return;
    }
    await interaction.deferUpdate();
    try {
      const reply = await buildSongpickReply(
        decoded.conditions, decoded.count, decoded.userId,
      );
      await interaction.editReply(reply);
    } catch (err) {
      console.error('songpick reroll error:', err);
      await interaction.editReply({
        content: '楽曲データを読み込めなかったよ。少し待ってから試してね。',
        embeds: [],
        files: [],
        components: [],
      });
    }
    return;
  }
  // /songpick の BAN/PICK 投票ボタン
  if (interaction.isButton() && interaction.customId.startsWith(`${BANPICK_PREFIX}|`)) {
    await handleBanpickButton(interaction, deps);
    return;
  }
  if (interaction.isChatInputCommand()) {
  const subcommand = interaction.options.getSubcommand(false);
  if (interaction.commandName === 'nenelobo' && subcommand === 'dashboard') {
    await interaction.reply({
      content: `リザルトの確認・修正とSEKAI recへの送信はこちらからどうぞ。\n${dashboardUrl}`,
      ephemeral: true,
    });
  } else if (interaction.commandName === 'songpick') {
    const levelMin = interaction.options.getInteger('level_min');
    const levelMax = interaction.options.getInteger('level_max');
    if (levelMin != null && levelMax != null && levelMin > levelMax) {
      await interaction.reply({
        content: 'レベルの下限が上限より大きいよ。指定を確認してね。',
        ephemeral: true,
      });
      return;
    }
    const banpick = interaction.options.getBoolean('banpick') ?? false;
    const players = interaction.options.getInteger('players');
    const rawParticipants = [1, 2, 3, 4].map(
      i => interaction.options.getUser?.(`participant_${i}`) ?? null,
    );
    const hasParticipantOption = rawParticipants.some(Boolean);
    if (!banpick && (players != null || hasParticipantOption)) {
      await interaction.reply({
        content: 'players や参加者の指定は banpick と一緒に指定してね。',
        ephemeral: true,
      });
      return;
    }
    const requestedCount = interaction.options.getInteger('count');
    if (banpick && requestedCount === 1) {
      await interaction.reply({
        content: 'BAN/PICKは3曲以上必要だよ。count を3曲以上にするか未指定にしてね。',
        ephemeral: true,
      });
      return;
    }
    await interaction.deferReply();
    try {
      const catalog = await loadCatalog();
      const collabInput = interaction.options.getString('collab');
      let collaboration = null;
      if (collabInput) {
        collaboration = resolveCollaboration(catalog, collabInput);
        if (!collaboration) {
          await interaction.editReply(
            'そのコラボは今選べる曲が無いか、見つからなかったよ。候補から選んでみてね。',
          );
          return;
        }
      }
      const conditions = {
        difficulty: interaction.options.getString('difficulty') ?? 'master',
        levelMin,
        levelMax,
        unit: interaction.options.getString('unit'),
        collaborationId: collaboration?.id ?? null,
        collaborationLabel: collaboration?.label ?? null,
        newlyWrittenOnly: interaction.options.getBoolean('newly_written') ?? false,
      };
      if (!banpick) {
        const count = requestedCount ?? 1;
        const reply = await buildSongpickReply(conditions, count, interaction.user.id);
        await interaction.editReply(reply);
        return;
      }

      const count = requestedCount ?? DEFAULT_BANPICK_COUNT;
      const candidates = filterSongs(catalog, conditions);
      if (candidates.length < MIN_BANPICK_SONGS) {
        await interaction.editReply({
          content: `条件（${describeConditions(conditions)}）に合う曲が${candidates.length}曲しかなかったよ。BAN/PICKには3曲以上必要なので条件を緩めてみてね。`,
          embeds: [],
          files: [],
          components: [],
        });
        return;
      }
      const picked = pickSongs(candidates, count, deps.rng);
      const sessionId = crypto.randomBytes(6).toString('hex');
      const session = createBanpickSession({
        id: sessionId,
        hostId: interaction.user.id,
        songs: picked,
        rawParticipants,
        requestedPlayers: players,
      });
      const { embeds, files } = await buildBanpickCards(
        getActiveSongs(session),
        conditions,
        candidates.length,
      );
      const message = await interaction.editReply({
        content: buildBanpickContent(session),
        embeds,
        files,
        components: buildBanpickComponents(session),
        allowedMentions: buildBanpickAllowedMentions(session),
      });
      banpickSessions.set(sessionId, {
        session,
        conditions,
        candidateCount: candidates.length,
        message,
        timer: null,
      });
      scheduleBanpickTimeout(sessionId, deps.banpickTtlMs ?? SESSION_TTL_MS);
    } catch (err) {
      console.error('songpick error:', err);
      await interaction.editReply('楽曲データを読み込めなかったよ。少し待ってから試してね。');
    }
  } else if (interaction.commandName === 'nenelobo' && subcommand === 'info') {
      await interaction.deferReply({ ephemeral: true });
    const ping = client.ws.ping;

    // 外部テキストファイルを読み込む
    let rawText;
    try {
      rawText = await fs.readFile('/app/data/ping_message.txt', 'utf-8');
    } catch (err) {
      console.error('ping_message.txt の読み込みに失敗:', err);
      rawText = 'BotのPingは${ping}msです！'; // fallback
    }

    // テキスト内の ${ping} を置換
    const replacedText = rawText.replace(/\$\{ping\}/g, `${ping}`);

    // Embedメッセージとして送信
    const embed = new EmbedBuilder()
      .setColor('Blue')
      .setTitle('📶 Ping 結果')
      .setDescription(replacedText)
      .setTimestamp();

    await interaction.editReply({ embeds: [embed] });
  } else if (interaction.commandName === 'gacha') {
      const pulls = interaction.options.getInteger('pulls');
      const requestedId = interaction.options.getString('gacha');
      // 開催中ガチャ連動。カタログが使えない等は簡易ガチャへ
      // フォールバックする（runGachaCommand 内で吸収）。
      const result = runGachaCommand({
        catalog: loadGachaCatalog(),
        pulls,
        requestedId,
      });

      if (pulls === 100) {
        const thinkingEmbed = new EmbedBuilder()
          .setTitle('100回引いています...')
          .setColor('Grey')
          .setTimestamp();

        await interaction.reply({ embeds: [thinkingEmbed] });
        const embedMsg = await interaction.fetchReply();

        // 10連ずつephemeralメッセージで送信
        for (const chunk of result.chunkTexts) {
          await interaction.followUp({
            content: chunk,
            ephemeral: true
          });
        }

        const resultEmbed = new EmbedBuilder()
          .setTitle(result.headerLines[0])
          .setDescription([...result.headerLines.slice(1), ...result.summaryLines].join('\n'))
          .setColor('Green')
          .setTimestamp();

        await embedMsg.edit({ embeds: [resultEmbed] });
      } else if (result.reveal) {
        // 10連はBumpガチャと同じく、伏せた状態から1枚ずつ開示する。
        // 編集に失敗したら最終形を followUp で送り直す。
        await sendWithReveal({
          send: async (content) => {
            await interaction.reply(content);
            return interaction.fetchReply();
          },
          resend: async (content) => {
            try {
              return await interaction.followUp(content);
            } catch {
              return interaction.reply(content);
            }
          },
          headerLines: result.headerLines,
          emojis: result.reveal.emojis,
          restLines: result.reveal.restLines,
          revealIntervalMs: deps.gachaRevealIntervalMs,
          sleep: deps.sleep,
        });
        if (result.summaryLines.length > 0) {
          await interaction.followUp(result.summaryLines.join('\n'));
        }
      } else {
        await interaction.reply(
          [...result.headerLines, ...result.chunkTexts].join('\n'),
        );
        if (result.summaryLines.length > 0) {
          await interaction.followUp(result.summaryLines.join('\n'));
        }
      }
  } else if (interaction.commandName === 'event' && subcommand === 'set') {
    // 管理者権限チェック
    if (!interaction.member?.permissions?.has(PermissionsBitField.Flags.Administrator)) {
      await interaction.reply({ content: 'このコマンドは管理者のみが実行できます。', ephemeral: true });
      return;
    }
    await interaction.deferReply({ ephemeral: true });
    const eventName = interaction.options.getString('name');

    // 「イベント開催で特定ロールをリセット」の処理を関数化して呼ぶ
    await resetSpoilerRoleAndChannel(client, eventName);

    await interaction.editReply(`イベント「${eventName}」のリセット処理を実行しました。`);
  } else if (interaction.commandName === 'event' && subcommand === 'mysekai') {
  // 管理者権限チェック
  if (!interaction.member?.permissions?.has(PermissionsBitField.Flags.Administrator)) {
    await interaction.reply({ content: 'このコマンドは管理者のみが実行できます。', ephemeral: true });
    return;
  }

  const eventName = interaction.options.getString('name');

  await interaction.deferReply({ ephemeral: true });

  await setMysekaiChannel(client, eventName);

  await interaction.editReply(`マイセカイ百景「${eventName}」のコンテスト開始処理を実行しました。`);
}
}
}
