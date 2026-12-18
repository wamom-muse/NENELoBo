import { REST, Routes, SlashCommandBuilder, EmbedBuilder, PermissionsBitField, ActionRowBuilder, ButtonBuilder, ButtonStyle } from 'discord.js';
import { promises as fs } from 'fs';
import { performSimpleGachaDraw, performGacha100, performGacha10, calculateCombinationProbability } from './gacha.js';
import { resetSpoilerRoleAndChannel, setMysekaiChannel } from './events.js';
import { token, clientId, guildIds, dashboardUrl } from './config.js';
import {
  loadCatalog, filterSongs, pickSongs, buildSongEmbed, describeConditions,
  availableCollaborations, resolveCollaboration, encodeRerollId, decodeRerollId,
  jacketPath, UNIT_LABELS,
} from './songpick.js';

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
        .setDescription('選ぶ曲数（既定: 1曲）')
        .addChoices(
          { name: '1曲', value: 1 },
          { name: '3曲', value: 3 },
          { name: '5曲', value: 5 },
        )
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

// コマンド実行時の処理
export async function handleInteraction(client, interaction) {  console.log('💬 interactionCreate イベントが発生:', interaction.commandName);
  // /songpick のコラボ候補。今選べる曲が1曲以上あるコラボだけを出す。
  if (interaction.isAutocomplete()) {
    if (interaction.commandName !== 'songpick') return;
    const focused = interaction.options.getFocused(true);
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
      const count = interaction.options.getInteger('count') ?? 1;
      const reply = await buildSongpickReply(conditions, count, interaction.user.id);
      await interaction.editReply(reply);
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

      if (pulls === 100) {
        // 100回引く処理
        const results = [];
        let star2 = 0, star3 = 0, star4Constant = 0, star4Pickup = 0;

        for (let j = 0; j < 10; j++) {
          const row = [];
          let star2Count = 0;

          // 1〜9回目
          for (let i = 0; i < 9; i++) {
            const rand = Math.random() * 100;
            if (rand < 88.5) { row.push(process.env.EMOJI_STAR2); star2++; star2Count++; }
            else if (rand < 97) { row.push(process.env.EMOJI_STAR3); star3++; }
            else if (rand < 98.8) { row.push(process.env.EMOJI_STAR4); star4Pickup++; }
            else { row.push(process.env.EMOJI_STAR4); star4Constant++; }
          }

          // 10回目
          const rand = Math.random() * 100;
          if (star2Count === 9) {
            if (rand < 97) { row.push(process.env.EMOJI_STAR3); star3++; }
            else if (rand < 98.8) { row.push(process.env.EMOJI_STAR4); star4Pickup++; }
            else { row.push(process.env.EMOJI_STAR4); star4Constant++; }
          } else {
            if (rand < 88.5) { row.push(process.env.EMOJI_STAR2); star2++; }
            else if (rand < 97) { row.push(process.env.EMOJI_STAR3); star3++; }
            else if (rand < 98.8) { row.push(process.env.EMOJI_STAR4); star4Pickup++; }
            else { row.push(process.env.EMOJI_STAR4); star4Constant++; }
          }

          results.push(row);
        }

        const thinkingEmbed = new EmbedBuilder()
          .setTitle('100回引いています...')
          .setColor('Grey')
          .setTimestamp();

        await interaction.reply({ embeds: [thinkingEmbed] });
        const embedMsg = await interaction.fetchReply();

        // 10回ずつephemeralメッセージで送信
        for (let i = 0; i < results.length; i++) {
          const chunk = results[i].join(' ');
          await interaction.followUp({
            content: chunk,
            ephemeral: true
          });
        }

        // 統計結果でembedを編集
        const resultEmbed = new EmbedBuilder()
          .setTitle('100回引きました。')
          .setDescription(`> 星2..............${star2}枚\n> 星3..............${star3}枚\n> 星4(恒常)...${star4Constant}枚\n> 星4(PU)......${star4Pickup}枚`)
          .setColor('Green')
          .setTimestamp();

        await embedMsg.edit({ embeds: [resultEmbed] });
      } else if (pulls === 10) {
        // 10回引く処理
        // performGacha10で詳細な内訳とラスト1枠の型を取得
        const {
          results,
          star2Count,
          star3Count,
          constantCount,
          pickupCount,
          lastDrawType
        } = performGacha10();

        const line1 = results.slice(0, 5).join(' ');
        const line2 = results.slice(5).join(' ');

        // 組み合わせ確率を計算
        const draws = [star2Count - (lastDrawType === 'star2' ? 1 : 0),
                       star3Count - (lastDrawType === 'star3' ? 1 : 0),
                       constantCount - (lastDrawType === 'constant' ? 1 : 0),
                       pickupCount - (lastDrawType === 'pickup' ? 1 : 0)];
        const prob = calculateCombinationProbability(draws, lastDrawType);
        const percent = (prob * 100).toFixed(4);

        const summary = [];
        if (constantCount > 0) summary.push(`恒常が${constantCount}枚出ました。`);
        if (pickupCount > 0) summary.push(`ピックアップが${pickupCount}枚出ました。`);
        summary.push(`🎲 この組み合わせが出る確率は約 ${percent}% です。`);

        await interaction.reply(`${line1}\n${line2}`);
        await interaction.followUp(summary.join('\n'));
      } else {
        // 1回引く処理
        const { results, newMemberCount, slipCount } = performSimpleGachaDraw(pulls);

        const line1 = results.slice(0, 5).join(' ');
        const line2 = results.slice(5).join(' ');
        const summary = [];
        if (slipCount > 0) summary.push(`恒常が${slipCount}枚出ました。`);
        if (newMemberCount > 0) summary.push(`ピックアップが${newMemberCount}枚出ました。`);

        await interaction.reply(`${line1}\n${line2}`);
        if (summary.length > 0) {
          await interaction.followUp(summary.join('\n'));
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
