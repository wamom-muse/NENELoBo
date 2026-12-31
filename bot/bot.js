import { Client, GatewayIntentBits, Partials } from 'discord.js';
import { setupBumpNoticeHandler, setupNextBumpOnStartup } from './BumpNotice.js';
import { token } from './config.js';
import { registerCommands, handleInteraction } from './commands.js';
import { initAnnouncementRanking } from './announcement-ranking/index.js';
import { registerMentionOCRHandler, registerOCRAlwaysHandler, registerRateToggleHandler, registerSekaiSendHandler } from './ocr.js';
import { initVerify } from './verify/index.js';
import { initLevel } from './level/index.js';
import { initTempChannels } from './temp-channels/index.js';
import { initPomodoro } from './pomodoro/index.js';
import { initAutomod } from './automod/index.js';
import { initIdentity } from './identity/index.js';

// クライアントの作成
// GuildMembers / Partials.GuildMember は認証（verify）機能用。
// GuildVoiceStates はレベル（level）のVC XPと一時VC用（特権Intentではない）。
// 開発者ポータルで SERVER MEMBERS INTENT の有効化が必要。
const client = new Client({
  intents: [
    GatewayIntentBits.Guilds,
    GatewayIntentBits.GuildMessages,
    GatewayIntentBits.MessageContent,
    GatewayIntentBits.GuildMembers,
    GatewayIntentBits.GuildVoiceStates
  ],
  partials: [Partials.GuildMember]
});

// スラッシュコマンドを登録
registerCommands();

// Botが起動したらログ出力
client.once('clientReady', async () => {
  console.log('Bot is online!');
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

// アカウント統合（identity）機能。複数アカウントを1人として扱う連携基盤で、
// level / temp-channels より先に作って両方へ deps で渡す。
// IDENTITY_ENABLED=0 で無効化（全員「自分自身が代表」の従来動作）。
const identity = initIdentity(client);

// レベル（level）機能。LEVEL_* 未設定なら無効化されて従来通り起動する。
// 初期化失敗でも本体は落とさない（initLevel 内で握る）。
// ポモドーロ完遂EXPの付与口として service を後段へ渡す。
const levelReady = initLevel(client, process.env, {
  identity: identity.service,
}).catch((e) => {
  console.error('[level] 初期化で予期しないエラー:', e);
  return null;
});

// 一時チャンネル（チケット / 一時VC）機能。既定で有効、設定は
// Discord 上の管理者コマンドで行う。TEMP_CHANNELS_ENABLED=0 で無効化。
// 初期化失敗でも本体は落とさない（initTempChannels 内で握る）。
// service はポモドーロの入室時ダッシュボード用に部屋照会口として渡す。
const tempChannelsReady = initTempChannels(client, process.env, {
  identity: identity.service,
}).catch((e) => {
  console.error('[temp-channels] 初期化で予期しないエラー:', e);
  return null;
});

// ポモドーロ機能。VC単位の共有タイマーで、音はTTS-Bot内部APIへ
// 鳩時計の再生を依頼する。既定で有効、POMODORO_ENABLED=0 で無効化。
// 完遂EXPはレベル機能の service 経由で付与する（無効時はEXPなし）。
// 一時VC入室時のダッシュボードは temp-channels の service 経由で
// 生成部屋を照会する（無効時はダッシュボードだけ静かに無効）。
// 初期化失敗でも本体は落とさない（initPomodoro 内で握る）。
Promise.all([levelReady, tempChannelsReady])
  .then(([level, tempChannels]) =>
    initPomodoro(client, process.env, {
      levelService: level?.service ?? null,
      tempChannels: tempChannels?.service ?? null,
    }),
  )
  .catch((e) => {
    console.error('[pomodoro] 初期化で予期しないエラー:', e);
  });

// お知らせ連動・新曲チャレンジ機能。連動アクションはサーバーごとに
// /announce settings で設定し、状態はデータボリュームへ保存する。
// 新曲チャレンジEXPはレベル機能の service 経由で付与する
// （無効時はEXPなし）。初期化失敗でも本体は落とさない
// （initAnnouncementRanking 内で握る）。
levelReady
  .then((level) =>
    initAnnouncementRanking(client, process.env, {
      levelService: level?.service ?? null,
    }),
  )
  .catch((e) => {
    console.error('[announcement-ranking] 初期化で予期しないエラー:', e);
  });

// 自動モデレーション（automod、検知専用）機能。AUTOMOD_LOG_CHANNEL_ID
// 未設定なら無効化されて従来通り起動する。処罰はせずログへ流すだけ。
// 初期化失敗でも本体は落とさない（initAutomod 内で握る）。
initAutomod(client).catch((e) => {
  console.error('[automod] 初期化で予期しないエラー:', e);
});

// Botトークンでログイン
client.login(token);
