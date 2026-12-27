// /announce コマンド定義。ギルドコマンドとして和集合登録する
// （bot/guild-commands.js）。全サブコマンド管理者用。
import { PermissionsBitField, SlashCommandBuilder } from 'discord.js';

export function buildAnnouncementCommands() {
  return [
    new SlashCommandBuilder()
      .setName('announce')
      .setDescription('お知らせ連動と新曲ランキングの設定（管理者用）')
      .setDefaultMemberPermissions(PermissionsBitField.Flags.Administrator)
      .setDMPermission(false)
      .addSubcommand((sub) => sub
        .setName('settings')
        .setDescription('連動アクションのON/OFFと投稿先を設定します'))
      .addSubcommand((sub) => sub
        .setName('ranking')
        .setDescription('開催中の新曲ランキングを表示します'))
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
  ];
}
