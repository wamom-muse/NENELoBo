// /announce（管理者用）と /notify（全メンバー用）コマンド定義。
// ギルドコマンドとして和集合登録する（bot/guild-commands.js）。
import { PermissionsBitField, SlashCommandBuilder } from 'discord.js';
import { EVENT_NAME } from './logic.js';

export function buildAnnouncementCommands() {
  return [
    new SlashCommandBuilder()
      .setName('announce')
      .setDescription(`お知らせ連動と${EVENT_NAME}の設定（管理者用）`)
      .setDefaultMemberPermissions(PermissionsBitField.Flags.Administrator)
      .setDMPermission(false)
      .addSubcommand((sub) => sub
        .setName('settings')
        .setDescription('連動アクションのON/OFFと投稿先を設定します'))
      .addSubcommand((sub) => sub
        .setName('notify-panel')
        .setDescription('DM購読パネルをお知らせチャンネルへ投稿します'))
      .addSubcommand((sub) => sub
        .setName('ranking')
        .setDescription(`開催中の${EVENT_NAME}を表示します`))
      .addSubcommand((sub) => sub
        .setName('exclude')
        .setDescription('リザルト投稿をランキングから除外します')
        .addStringOption((option) => option
          .setName('message_id')
          .setDescription('除外するリザルト投稿のメッセージID')
          .setRequired(true)))
      .addSubcommand((sub) => sub
        .setName('include')
        .setDescription('除外したリザルト投稿をランキングへ戻します')
        .addStringOption((option) => option
          .setName('message_id')
          .setDescription('戻すリザルト投稿のメッセージID')
          .setRequired(true)))
      .toJSON(),
    new SlashCommandBuilder()
      .setName('notify')
      .setDescription('お知らせDM通知の購読ON/OFFを切り替えます')
      .setDMPermission(false)
      .toJSON(),
  ];
}
