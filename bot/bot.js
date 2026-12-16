import { Client, GatewayIntentBits } from 'discord.js';
import { setupBumpNoticeHandler, setupNextBumpOnStartup } from './BumpNotice.js';
import { token } from './config.js';
import { registerCommands, handleInteraction } from './commands.js';
import { startAnnouncementScheduler } from './announcements.js';
import { registerMentionOCRHandler, registerOCRAlwaysHandler, registerRateToggleHandler, registerSekaiSendHandler } from './ocr.js';

// クライアントの作成
const client = new Client({
  intents: [
    GatewayIntentBits.Guilds,
    GatewayIntentBits.GuildMessages,
    GatewayIntentBits.MessageContent
  ]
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

// Botトークンでログイン
client.login(token);
