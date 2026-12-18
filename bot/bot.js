import { Client, GatewayIntentBits, Partials } from 'discord.js';
import { setupBumpNoticeHandler, setupNextBumpOnStartup } from './BumpNotice.js';
import { token } from './config.js';
import { registerCommands, handleInteraction } from './commands.js';
import { startAnnouncementScheduler } from './announcements.js';
import { registerMentionOCRHandler, registerOCRAlwaysHandler, registerRateToggleHandler, registerSekaiSendHandler } from './ocr.js';
import { initVerify } from './verify/index.js';

// クライアントの作成
// GuildMembers / Partials.GuildMember は認証（verify）機能用。
// 開発者ポータルで SERVER MEMBERS INTENT の有効化が必要。
const client = new Client({
  intents: [
    GatewayIntentBits.Guilds,
    GatewayIntentBits.GuildMessages,
    GatewayIntentBits.MessageContent,
    GatewayIntentBits.GuildMembers
  ],
  partials: [Partials.GuildMember]
});

// スラッシュコマンドを登録
registerCommands();

// Botが起動したらログ出力
client.once('clientReady', async () => {
  console.log('Bot is online!');
  startAnnouncementScheduler(client);
  console.log('📦 BumpNotice handler を登録します');
  setupBumpNoticeHandler(client);

  // Bot起動時にnextbump通知の予約
  setupNextBumpOnStartup(client);
});

// コマンド実行時の処理
client.on('interactionCreate', async interaction => {
  await handleInteraction(client, interaction);
});

// OCR処理（メンション / ocrAlwaysChannel）
registerMentionOCRHandler(client);
registerOCRAlwaysHandler(client);
registerRateToggleHandler(client);
registerSekaiSendHandler(client);

// 認証（verify）機能。VERIFY_* 未設定なら無効化されて従来通り起動する。
// 初期化失敗でも本体は落とさない（initVerify 内で握る）。
initVerify(client).catch((e) => {
  console.error('[verify] 初期化で予期しないエラー:', e);
});

// Botトークンでログイン
client.login(token);
