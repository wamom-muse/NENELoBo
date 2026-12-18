// /ticket と /temp-voice のスラッシュコマンド定義。
// ギルドコマンドとして登録する（guild-commands.js の共有登録経由）。
// 管理者向けサブコマンドの権限チェックは service 側で行う
// （サブコマンド単位ではデフォルト権限を設定できないため）。
import { ChannelType, SlashCommandBuilder} from 'discord.js';

export function buildTempChannelCommands() {
const ticket = new SlashCommandBuilder()
.setName('ticket')
.setDescription('相談チケット（一時的な専用チャット）')
.setDMPermission(false)
.addSubcommand((sub) =>
sub
.setName('panel')
.setDescription('チケット作成パネルを投稿します')
.addChannelOption((opt) =>
opt
.setName('channel')
.setDescription('パネルを投稿するチャンネル（既定: このチャンネル）')
.addChannelTypes(ChannelType.GuildText),
)
.addChannelOption((opt) =>
opt
.setName('category')
.setDescription('チケットチャンネルを作るカテゴリ')
.addChannelTypes(ChannelType.GuildCategory),
)
.addRoleOption((opt) =>
opt
.setName('staff_role')
.setDescription('チケットを見られるロール（未指定なら管理者のみ）'),
)
.addChannelOption((opt) =>
opt
.setName('log_channel')
.setDescription('クローズ時の記録（トランスクリプト）の送信先')
.addChannelTypes(ChannelType.GuildText),
)
.addStringOption((opt) =>
opt.setName('title').setDescription('パネルのタイトル').setMaxLength(256),
)
.addStringOption((opt) =>
opt.setName('description').setDescription('パネルの説明文').setMaxLength(1000),
)
.addStringOption((opt) =>
opt.setName('button_label').setDescription('ボタンの表示名').setMaxLength(80),
)
.addIntegerOption((opt) =>
opt
.setName('max_open')
.setDescription('1人が同時に開けるチケット数（既定: 1）')
.setMinValue(1)
.setMaxValue(5),
)
.addStringOption((opt) =>
opt
.setName('name_prefix')
.setDescription('チケットチャンネル名の接頭辞（既定: ticket）')
.setMaxLength(20),
),
)
.addSubcommand((sub) =>
sub
.setName('close')
.setDescription('このチケットを閉じて記録を残し、チャンネルを削除します')
.addStringOption((opt) =>
opt.setName('reason').setDescription('クローズ理由（記録に残ります）').setMaxLength(200),
),
)
.addSubcommand((sub) =>
sub
.setName('add')
.setDescription('このチケットにメンバーを追加します')
.addUserOption((opt) =>
opt.setName('user').setDescription('追加するメンバー').setRequired(true),
),
)
.addSubcommand((sub) =>
sub
.setName('remove')
.setDescription('このチケットからメンバーを外します')
.addUserOption((opt) =>
opt.setName('user').setDescription('外すメンバー').setRequired(true),
),
)
.addSubcommand((sub) =>
sub.setName('status').setDescription('パネルと開いているチケットの一覧'),
);

const tempVoice = new SlashCommandBuilder()
.setName('temp-voice')
.setDescription('一時ボイスチャンネル')
.setDMPermission(false)
.addSubcommand((sub) =>
sub
.setName('setup')
.setDescription('一時VCの入口を設定します')
.addChannelOption((opt) =>
opt
.setName('channel')
.setDescription('入口になるボイスチャンネル')
.addChannelTypes(ChannelType.GuildVoice)
.setRequired(true),
)
.addStringOption((opt) =>
opt
.setName('mode')
.setDescription('作り方')
.setRequired(true)
.addChoices(
{
name: '個人部屋: 入口に入ると自分の名前の部屋ができて移動する',
value: 'owner',
},
{
name: '増設: VC1に人が入ったら空きのVC2を用意する',
value: 'overflow',
},
),
)
.addChannelOption((opt) =>
opt
.setName('category')
.setDescription('一時VCを作るカテゴリ（既定: 入口と同じカテゴリ）')
.addChannelTypes(ChannelType.GuildCategory),
)
.addStringOption((opt) =>
opt
.setName('access')
.setDescription('一時VCに入れる人（既定: 入口VCと同じ）')
.addChoices(
{ name: '入口VCと同じ権限設定を引き継ぐ', value: 'inherit' },
{ name: '指定ロールだけ（allowed_role が必要）', value: 'role' },
{ name: '全員', value: 'everyone' },
{ name: '所有者だけ（個人部屋）', value: 'private' },
),
)
.addRoleOption((opt) =>
opt
.setName('allowed_role')
.setDescription('入れるロール（access が指定ロールだけのとき必須。認証済みロールなど）'),
)
.addRoleOption((opt) =>
opt
.setName('staff_role')
.setDescription('担当ロール（鍵付きでも入れて、部屋の操作もできます）'),
)
.addBooleanOption((opt) =>
opt
.setName('paired_text')
.setDescription('聞き専用のテキストチャンネルをセットで作る（既定: 作る）'),
)
.addStringOption((opt) =>
opt
.setName('text_visibility')
.setDescription('聞き専テキストを見られる人（既定: VC参加者だけ）')
.addChoices(
{ name: 'VC参加者だけ', value: 'participants'},
{ name: 'VCに入れる人全員', value: 'everyone'},
),
)
.addStringOption((opt) =>
opt
.setName('name_template')
.setDescription('部屋名の型。個人部屋は {user}、増設は {n} が使えます')
.setMaxLength(100),
)
.addIntegerOption((opt) =>
opt
.setName('user_limit')
.setDescription('一時VCの人数上限（0=無制限）')
.setMinValue(0)
.setMaxValue(99),
)
.addIntegerOption((opt) =>
opt
.setName('max_rooms')
.setDescription('同時に作れる一時VCの上限（既定: 20）')
.setMinValue(1)
.setMaxValue(50),
)
.addIntegerOption((opt) =>
opt
.setName('bitrate')
.setDescription('一時VCのビットレート kbps（既定: 入口VCと同じ）')
.setMinValue(8)
.setMaxValue(384),
),
)
.addSubcommand((sub) =>
sub.setName('status').setDescription('一時VCの設定と稼働中の部屋の一覧'),
)
.addSubcommand((sub) =>
sub
.setName('disable')
.setDescription('一時VCの入口設定を解除します')
.addChannelOption((opt) =>
opt
.setName('channel')
.setDescription('解除する入口ボイスチャンネル')
.addChannelTypes(ChannelType.GuildVoice)
.setRequired(true),
),
)
.addSubcommand((sub) =>
sub
.setName('rename')
.setDescription('自分の部屋（参加中の個人部屋）の名前を変えます')
.addStringOption((opt) =>
opt.setName('name').setDescription('新しい名前').setRequired(true).setMaxLength(100),
),
)
.addSubcommand((sub) =>
sub.setName('lock').setDescription('自分の部屋を鍵付きにします（参加者以外は入れません）'),
)
.addSubcommand((sub) =>
sub.setName('unlock').setDescription('自分の部屋の鍵を外します'),
)
.addSubcommand((sub) =>
sub
.setName('limit')
.setDescription('自分の部屋の人数上限を変えます')
.addIntegerOption((opt) =>
opt
.setName('number')
.setDescription('人数上限（0=無制限）')
.setRequired(true)
.setMinValue(0)
.setMaxValue(99),
),
)
.addSubcommand((sub) =>
sub
.setName('owner')
.setDescription('自分の部屋の所有者を渡します')
.addUserOption((opt) =>
opt.setName('user').setDescription('新しい所有者（同じ部屋にいる人）').setRequired(true),
),
);

return [ticket.toJSON(), tempVoice.toJSON()];
}
