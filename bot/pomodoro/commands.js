// /pomodoro のスラッシュコマンド定義。
// ギルドコマンドとして登録する（guild-commands.js の共有登録経由）。
//
// サブコマンドは持たず単一コマンドにする。Discord のコマンド
// ピッカーに /pomodoro が1行だけ出て、実行すると ephemeral
// パネル（ボタン選択）が出る。開始・一時停止・設定などは
// すべてパネルから操作する（panel.js / service.js 参照）。
import { SlashCommandBuilder } from 'discord.js';

export function buildPomodoroCommands() {
  const pomodoro = new SlashCommandBuilder()
    .setName('pomodoro')
    .setDescription('VCのみんなで使う共有ポモドーロタイマー（パネルで操作）')
    .setDMPermission(false);

  return [pomodoro.toJSON()];
}
