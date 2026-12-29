// /pomodoro のスラッシュコマンド定義。
// ギルドコマンドとして登録する（guild-commands.js の共有登録経由）。
// 入力範囲はここ（min/max）と logic.js の検証で二重に守る。
import { SlashCommandBuilder } from 'discord.js';
import { OPTION_LIMITS } from './logic.js';
import { STATUS_TEXT_MAX_LENGTH } from './channel-status.js';

function integerOption(sub, name, description, limitKey) {
  const { min, max } = OPTION_LIMITS[limitKey];
  return sub.addIntegerOption((opt) =>
    opt.setName(name).setDescription(description).setMinValue(min).setMaxValue(max),
  );
}

export function buildPomodoroCommands() {
  const pomodoro = new SlashCommandBuilder()
    .setName('pomodoro')
    .setDescription('VCのみんなで使う共有ポモドーロタイマー')
    .setDMPermission(false)
    .addSubcommand((sub) => {
      sub
        .setName('start')
        .setDescription('今いるVCでポモドーロを開始します（既定: 集中25分/休憩5分/長休憩15分×4）');
      integerOption(sub, 'work', '集中の分数（既定: 25、一般は5分以上）', 'workMinutes');
      integerOption(sub, 'break', '休憩の分数（既定: 5、一般は3分以上）', 'breakMinutes');
      integerOption(sub, 'long_break', '長休憩の分数（既定: 15、一般は3分以上）', 'longBreakMinutes');
      integerOption(sub, 'cycles', 'サイクル数（既定: 4、一般は4まで）', 'cycles');
      sub.addStringOption((opt) =>
        opt
          .setName('sound')
          .setDescription('フェーズ切替の音（既定: 鳩時計）')
          .addChoices(
            { name: '鳩時計（TTS-BotがVCにいるときだけ鳴る）', value: 'cuckoo' },
            { name: 'なし（テキスト通知だけ）', value: 'none' },
          ),
      );
      integerOption(sub, 'volume', '音量%（既定: 15、5〜30）', 'volumePercent');
      sub.addBooleanOption((opt) =>
        opt
          .setName('status')
          .setDescription('VCのチャンネルステータスに集中中/休憩中を表示するか（省略時はギルド設定）'),
      );
      return sub;
    })
    .addSubcommand((sub) =>
      sub.setName('pause').setDescription('ポモドーロを一時停止します（同じVCのメンバーだけ）'),
    )
    .addSubcommand((sub) =>
      sub.setName('resume').setDescription('一時停止中のポモドーロを再開します（同じVCのメンバーだけ）'),
    )
    .addSubcommand((sub) =>
      sub.setName('skip').setDescription('今のフェーズを飛ばして次へ進みます（同じVCのメンバーだけ）'),
    )
    .addSubcommand((sub) =>
      sub.setName('stop').setDescription('ポモドーロを終了します（開始者・管理者・同じVCのメンバー）'),
    )
    .addSubcommand((sub) =>
      sub.setName('status').setDescription('今いるVCのポモドーロの状態を見ます'),
    )
    .addSubcommand((sub) => {
      sub
        .setName('config')
        .setDescription('ステータス表示のギルド設定（引数なしで表示、変更はサーバー管理権限のみ）');
      sub.addBooleanOption((opt) =>
        opt
          .setName('channel_status')
          .setDescription('VCチャンネルステータス表示の有効/無効（既定: 有効）'),
      );
      const textOption = (name, description) =>
        sub.addStringOption((opt) =>
          opt
            .setName(name)
            .setDescription(description)
            .setMaxLength(STATUS_TEXT_MAX_LENGTH),
        );
      textOption('work_text', '集中中の文面（{cycle} {cycles} {minutes}可、空欄/defaultで既定に戻す）');
      textOption('break_text', '休憩中の文面（{cycle} {cycles} {minutes}可、空欄/defaultで既定に戻す）');
      textOption('long_break_text', '長休憩中の文面（{cycle} {cycles} {minutes}可、空欄/defaultで既定に戻す）');
      textOption('paused_text', '一時停止中の文面（{cycle} {cycles} {minutes}可、空欄/defaultで既定に戻す）');
      return sub;
    });

  return [pomodoro.toJSON()];
}
