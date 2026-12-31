/**
* ==============================================================================
* 🚀 レベルシステム本体 (service.js)
* ==============================================================================
* 旧 discord-level-bot の bot.js（1413行モノリス）の移植。
* 本体Botの client を受け取り、対象ギルド（LEVEL_GUILD_ID）限定で動く。
*
*
* - テキストXP（メッセージ長・クールダウン制御）
* - ボイスXP（秒単位レート、10分ごとの定期精算＋退出時精算）
* - レベル報酬ロールの自動付与・剥奪、週次ロールパトロール
* - 定期ランキング集計・投稿・上位ロール更新（cron風設定）
* - DBバックアップ（起動時＋毎時）、異常停止検知
* - /level rank・/level top・/level-reload（対象ギルド限定のギルドコマンド）
* - SIGINT/SIGTERM 時のVC精算＋DB flush
*
* 旧実装との差分:
* - process.exit は全廃。初期化に失敗したらレベル機能だけ無効化する
* （index.js の fail-safe）。終了シグナル時のみ、精算後にプロセスを終了する。
* - コマンド登録は対象ギルドへのギルドコマンドのみ。本体のグローバル
* コマンドには触らない（旧実装の「グローバル消去」は移植していない）。
* - 設定・DB・バックアップはすべて LEVEL_DATA_DIR 配下。
* ==============================================================================
*/
import fs from 'node:fs';
import path from 'node:path';
import {
EmbedBuilder,
SlashCommandBuilder,
DiscordAPIError,
PermissionFlagsBits,
MessageFlags,
} from 'discord.js';
import { registerGuildCommandProvider } from '../guild-commands.js';
import { logger} from './logger.js';
import { createLogic} from './logic.js';
import {
aggregateRanking,
aggregateLabelingRanking,
aggregateNewSongRanking,
buildRankingEmbed,
cronMatchesJst,
isYearlyRanking,
jstParts,
labelingWindowDays,
nextCronRunJst,
parseAuditLog,
rankingPeriodKind,
} from './rankingLogic.js';
import { createLevelDatabase} from './database.js';
import { createRankDatabase} from './rankDatabase.js';

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const KEEP_DAYS = 4;
// 終了シグナル時の精算がDiscord API待ちで固まっても、
// docker stop の猶予内にプロセスを落とせるよう上限を設ける
const SHUTDOWN_TIMEOUT_MS = 8000;

export function createLevelService(client, config, deps = {}) {
const guildId = config.guildId;
const dataDir = config.dataDir;
const backupDir = path.join(dataDir, 'backup');
const shutdownFlagPath = path.join(dataDir, 'normal_shutdown.flag');

logger.setLevel(config.logLevel || 'INFO');

const logic = createLogic(path.join(dataDir, 'config', 'logic.json'));

const activeVoiceUsers = new Map();
const userCache = new Map();
const lastMessageTimes = new Map();
let lastSettlementTimestamp = Date.now();
let dbUpdateQueue = new Set();

let rewardsConfig = {};
let rankingConfig = [];
let rankingRewards = {};

let db = null;
let rankDb = null;
const timers = {
flush: null,
voice: null,
ranking: null,
patrol: null,
patrolQueue: null,
backup: null,
startupBackup: null,
};
let shuttingDown = false;
let started = false;

function parseCron(cronString) {
const parts = cronString.split(' ');
return {
minute: parts[0] === '*'? '*': parseInt(parts[0]),
hour: parts[1] === '*'? '*': parseInt(parts[1]),
day: parts[2] === '*'? '*': parseInt(parts[2]),
month: parts[3] === '*'? '*': parseInt(parts[3]),
dayOfWeek: parts[4] === '*'? '*': parseInt(parts[4]),
};
}

// 設定ファイル3種（ranking_rewards / rewards / ranking_config）を
// LEVEL_DATA_DIR から読み直す。無い場合は旧実装通りフォールバックする。
function reloadRankingRewards() {
try {
rankingRewards = JSON.parse(
fs.readFileSync(path.join(dataDir, 'ranking_rewards.json'), 'utf8'),
);
logger.debug('ranking_rewards.json をキャッシュしました');
} catch (err) {
logger.error('ranking_rewards.json の読み込みに失敗しました:', err.message);
rankingRewards = {};
}
try {
const data = fs.readFileSync(path.join(dataDir, 'rewards.json'), 'utf8');
rewardsConfig = JSON.parse(data);
} catch (err) {
// 設定が無い場合は報酬なしで動作する（rewards.example.json をコピーして作成）
logger.warn(
'rewards.json の読み込みに失敗しました。報酬なしで動作します:',
err.message,
);
rewardsConfig = {};
}
try {
const configData = fs.readFileSync(path.join(dataDir, 'ranking_config.json'), 'utf8');
rankingConfig = JSON.parse(configData);
rankingConfig.forEach((cfg) => {
cfg.parsedCron = parseCron(cfg.cron);
});
logger.debug('ranking_config.json を再読み込みしたよ。');
if (timers.ranking) {
clearInterval(timers.ranking);
timers.ranking = null;
logger.debug('古いランキングタイマーを停止したよ。');
}
return true;
} catch (err) {
// 設定が無い場合は定期ランキングなしで動作する
// （ranking_config.example.json をコピーして作成）
logger.warn(
'ranking_config.json の読み込み・パースに失敗しました。定期ランキングなしで動作します:',
err.message,
);
rankingConfig = [];
return false;
}
}

function setCache(userId, data) {
userCache.set(userId, {
...data,
expiresAt: Date.now() + 10 * 60 * 1000, // 10分後に失効
});
}

function getCache(userId) {
const cached = userCache.get(userId);
if (!cached) return null;
if (Date.now() > cached.expiresAt) {
userCache.delete(userId);
return null;
}
return cached;
}

async function getChannelSafely(channelId) {
if (!channelId) return null;
let channel = client.channels.cache.get(channelId);
if (channel) return channel;
try {
logger.debug(
`[System] チャンネル ${channelId} がキャッシュにないから、直接Fetchするよ。`,
);
channel = await client.channels.fetch(channelId);
return channel;
} catch (err) {
logger.error(
`[Error] チャンネル ${channelId} の取得に失敗したよ: ${err.message}`,
);
return null;
}
}

async function getMemberSafely(guild, userId) {
try {
return await guild.members.fetch(userId);
} catch (err) {
if (err instanceof DiscordAPIError && err.code === 10007) {
// 10007 は Unknown Member (本当にサーバーにいない)
return null;
}
logger.error(`[MemberFetchError] User: ${userId}, Reason: ${err.message}`);
throw err;
}
}

// 秒数からXPを計算して「メモリ上」に蓄積する補助関数。
// レートは区間開始時点（入室・状態変化・前回精算の直後）に確定した
// data.rate を使う。精算時点の状態で過去の区間を遡って計算すると、
// 状態変化のタイミングで獲得量を操作できてしまうため。
function settleVoiceXp(data, elapsedMs) {
if (!data || elapsedMs <= 0) return;
const gain = (elapsedMs / 1000) * (data.rate || 0);
if (gain > 0) {
data.pendingXp += gain;
}
}

// 追跡中ユーザーの区間を現在時刻で区切り、保存済みレートで精算してから
// 次の区間のレートを現在の状態で再計算する。
function settleAndRefreshRate(userId, member, now) {
const data = activeVoiceUsers.get(userId);
if (!data) return;
settleVoiceXp(data, now - data.joinTime);
data.joinTime = now;
if (member) {
data.member = member;
data.channelId = member.voice.channelId;
data.rate = logic.calculateVoiceXpRate(member);
}
}

async function updateXp(member, addedXp, mode = 'text', originChannel = null, timestamp = null) {
if (addedXp < 1) return;
const userId = member.id;

try {
let userData = getCache(userId) || db.getUser(userId);

const oldLvl = mode === 'text'? userData.t_lvl: userData.v_lvl;
const oldTotalLvl = userData.t_lvl + userData.v_lvl;

if (mode === 'text') {
userData.t_xp += addedXp;
userData.last_message_at = timestamp || Date.now();
userData.t_lvl = logic.calcLevelInfo(userData.t_xp).lvl;
} else {
userData.v_xp += addedXp;
userData.v_lvl = logic.calcLevelInfo(userData.v_xp).lvl;
}

setCache(userId, userData);
dbUpdateQueue.add(userId);

logger.debug(
`[DB:Queue] ${member.user.tag} のXPを更新。保存待ちリストに入れたよ（現在のXP: ${mode === 'text'? userData.t_xp: userData.v_xp}）`,
);

const currentLvl = mode === 'text'? userData.t_lvl: userData.v_lvl;
const currentTotalLvl = userData.t_lvl + userData.v_lvl;

if (currentLvl > oldLvl) {
const cfg =
rewardsConfig[mode === 'text'? 'TEXT_REWARDS': 'VOICE_REWARDS']?.[
currentLvl.toString()
];
if (cfg) {
executeRewardActions(member, cfg, originChannel).catch((err) =>
logger.error(err),
);
}
}
if (currentTotalLvl > oldTotalLvl) {
for (let l = oldTotalLvl + 1; l <= currentTotalLvl; l++) {
const cfg = rewardsConfig['TOTAL_REWARDS']?.[l.toString()];
if (cfg) {
logger.info(`[Reward] 合計レベル ${l} の報酬を適用するよ。`);
executeRewardActions(member, cfg, originChannel).catch((err) =>
logger.error(err),
);
}
}
}
} catch (err) {
logger.error(`XP更新エラー: ${err.message}`);
}
}

// 10秒ごとの一括書き込み
function flushDbQueue() {
if (dbUpdateQueue.size === 0) return;
const ids = Array.from(dbUpdateQueue);
const count = ids.length;
dbUpdateQueue.clear();
const updates = ids.map((id) => getCache(id)).filter(Boolean);
try {
db.bulkUpdateXp(updates);
logger.debug(
`[DB:Commit] ${count}件のデータをまとめてDBに刻み込んだよ。完璧だね。`,
);
} catch (err) {
logger.error('バッチ保存失敗:', err);
ids.forEach((id) => dbUpdateQueue.add(id)); // 失敗時は次へ持ち越し
}
}

async function notifyAdmin(errorMessage, logContext = 'System') {
if (!config.mentionUserId) return;
try {
const admin = await client.users.fetch(config.mentionUserId);
await admin.send(
`## ⚠️ システム通知\n**Context:** ${logContext}\n\`\`\`\n${errorMessage}\n\`\`\``,
);
} catch (dmErr) {
logger.error('管理者へのDM通知に失敗したよ:', dmErr);
}
}

async function executeRewardActions(member, cfg, originChannel) {
if (!cfg) return;
const logContext = `[User: ${member.user.tag} (${member.id})]`;

// 1. ロールの剥奪
if (cfg.remove_roles?.length) {
for (const rId of cfg.remove_roles) {
try {
if (member.roles.cache.has(rId)) {
await member.roles.remove(rId);
await sleep(300); // API保護のための短い待機
}
} catch (err) {
const msg = `ロール剥奪失敗: ${err.message}`;
logger.error(`${logContext} ${msg}`);
notifyAdmin(msg, logContext);
}
}
}
// 2. ロールの付与
if (cfg.add_roles?.length) {
for (const rId of cfg.add_roles) {
try {
if (!member.roles.cache.has(rId)) {
await member.roles.add(rId);
await sleep(300);
}
} catch (err) {
const msg = `ロール付与失敗: ${err.message}`;
logger.error(`${logContext} ${msg}`);
notifyAdmin(msg, logContext);
}
}
}

// 3. 通知処理
if (cfg.message) {
let dmSuccessful = false;
if (cfg.dm_notice) {
await member
.send(cfg.message)
.then(() => {
dmSuccessful = true;
})
.catch((err) => {
const msg = `ユーザーへのDM通知失敗: ${err.message}`;
logger.warn(`${logContext} ⚠️ ${msg}`);
notifyAdmin(msg, logContext);
});
}

let targetChannel = null;
if (cfg.notify_channel === 'AUTO' && originChannel) {
targetChannel = originChannel;
} else if (cfg.notify_channel && cfg.notify_channel!== 'AUTO') {
targetChannel = await getChannelSafely(cfg.notify_channel);
}

if (targetChannel && (!dmSuccessful || cfg.force_channel_notice)) {
await targetChannel.send(`${member} ${cfg.message}`).catch((err) => {
const msg = `チャンネル通知失敗: ${err.message}`;
logger.error(`${logContext} ${msg}`);
notifyAdmin(msg, logContext);
});
}
}
}

// --- 精算用の補助ロジック ---
async function processVoiceSettle(userId, data, now) {
const guild = client.guilds.cache.get(guildId);
if (!guild) return;

const startTime = Math.max(data.joinTime, lastSettlementTimestamp || 0);
const elapsedMs = now - startTime;

// 二重加算を避けるため、計算を試みたら joinTime は必ず更新する
data.joinTime = now;

if (elapsedMs <= 0) return;

try {
const member = await getMemberSafely(guild, userId);

if (!member) {
logger.warn(`[Voice] ${userId} が見つからないため削除したよ。`);
activeVoiceUsers.delete(userId);
return;
}

settleVoiceXp(data, elapsedMs);

if (data.pendingXp >= 1) {
const xpToSave = Math.floor(data.pendingXp);
await updateXp(member, xpToSave, 'voice', null);
data.pendingXp -= xpToSave;
}

if (!member.voice.channelId) {
activeVoiceUsers.delete(userId);
} else {
data.channelId = member.voice.channelId;
data.member = member;
data.rate = logic.calculateVoiceXpRate(member);
}
} catch (err) {
logger.error(
`[Voice] ${userId} の精算中にエラーが発生したけど、XPは溜めたままにしておくね:`,
err,
);
}
}

async function updateRankingRoles(rankingId, topList) {
logger.debug(
`ランキング更新開始: ID=${rankingId}, データ件数=${topList.length}`,
);

const rewards = rankingRewards[rankingId];
if (!rewards) {
logger.error(`ランキング報酬設定が見つかりません: ${rankingId}`);
return;
}

const guild = client.guilds.cache.get(guildId);
if (!guild) {
logger.error(`ギルドが見つかりません: ${guildId}`);
return;
}

for (const reward of rewards) {
const role = guild.roles.cache.get(reward.role_id);
if (!role) {
logger.warn(
`ロールが見つかりません: ${reward.role_id} (Rank: ${reward.min}-${reward.max})`,
);
continue;
}

logger.debug(`処理中ロール: ${role.name} (${reward.min}位〜${reward.max}位)`);

const currentHolders = role.members;
const targetUserIds = new Set(
topList.slice(reward.min - 1, reward.max).map((item) => item.user_id),
);

logger.info(
`対象ユーザー数: ${targetUserIds.size}名 / 現在の保持者数: ${currentHolders.size}名`,
);

// A. ランク外になった人から剥奪
for (const [memberId, member] of currentHolders) {
if (!targetUserIds.has(memberId)) {
logger.debug(`ランク外のため剥奪: ${member.user.tag} (${memberId})`);
await sleep(1000); // API制限を考慮
await member.roles
.remove(role)
.catch((err) => logger.error(`剥奪失敗: ${memberId}`, err));
}
}

// B. 新たにランクインした人に付与
for (const userId of targetUserIds) {
try {
const member = await getMemberSafely(guild, userId);
if (!member) {
logger.warn(
`[Ranking] ユーザー ${userId} はもうギルドにいないみたいだね。ロール操作をスキップするよ。`,
);
continue;
}
if (!member.roles.cache.has(role.id)) {
logger.debug(`ランクインのため付与: ${member.user.tag} (${userId})`);
await sleep(1000);
await member.roles.add(role);
}
} catch (err) {
logger.error(
`[Ranking] ユーザー ${userId} のロール更新に失敗。スキップして次にいくよ。`,
);
continue;
}
}
}
logger.info(`ランキング更新完了: ID=${rankingId}`);
}

// ユーザーが現在のレベルに基づいて本来持っているべきロールの配列を算出する
function getExpectedRoles(userData) {
const expectedRoles = new Set();
if (!rewardsConfig) return [];

for (let l = 1; l <= userData.t_lvl; l++) {
const cfg = rewardsConfig['TEXT_REWARDS']?.[l.toString()];
if (cfg && cfg.add_roles) {
cfg.add_roles.forEach((id) => expectedRoles.add(id));
}
}
for (let l = 1; l <= userData.v_lvl; l++) {
const cfg = rewardsConfig['VOICE_REWARDS']?.[l.toString()];
if (cfg && cfg.add_roles) {
cfg.add_roles.forEach((id) => expectedRoles.add(id));
}
}
const totalLvl = userData.t_lvl + userData.v_lvl;
for (let l = 1; l <= totalLvl; l++) {
const cfg = rewardsConfig['TOTAL_REWARDS']?.[l.toString()];
if (cfg && cfg.add_roles) {
cfg.add_roles.forEach((id) => expectedRoles.add(id));
}
}

return Array.from(expectedRoles);
}

// 1分に1人ずつ、ズレているロールを安全に修正していくキュー処理（レート制限対策）
function processPatrolQueue(usersToFix, guild) {
if (usersToFix.length === 0) {
logger.info(
'🏁 修正が必要なアクティブユーザーは誰もいませんでした。完璧です！',
);
return;
}

logger.info(
`🚀 ${usersToFix.length} 人の低速ロール同期を開始します（間隔: 60秒）`,
);
let index = 0;

timers.patrolQueue = setInterval(async () => {
if (index >= usersToFix.length) {
clearInterval(timers.patrolQueue);
timers.patrolQueue = null;
logger.info('🏁 すべてのユーザーのロール同期が安全に完了したよ！');
return;
}

const task = usersToFix[index];
index++;

try {
const member = await guild.members.fetch(task.userId).catch(() => null);
if (!member) {
logger.warn(
`ユーザー ${task.userId} がサーバーにいないためスキップします。`,
);
return;
}

logger.info(
`🔄 (${index}/${usersToFix.length}) ${member.user.tag} のロールを同期中...`,
);

for (const roleId of task.rolesToAdd) {
if (!member.roles.cache.has(roleId)) {
await member.roles.add(roleId);
logger.info(` ➕ ロール付与: ${roleId}`);
await sleep(1000);
}
}
} catch (err) {
logger.error(
`❌ ユーザー ${task.userId} の処理中にエラーが発生したよ:`,
err,
);
}
}, 60000); // 1分に1人の超安全インターバル
}

// パトロールおよび退会ユーザー清掃のメイン実行関数
async function runWeeklyRolePatrol() {
logger.info('🔍 週次ロール監査および退会ユーザーの清掃を開始するよ...');

try {
const guild = await client.guilds.fetch(guildId);
if (!guild) return logger.error('❌ 指定されたギルドが見つからないよ。');

const allUsers = db.getAllUsers();
const usersToFix = [];
let deleteCount = 0;

for (const rawUser of allUsers) {
const userId = rawUser.user_id;

try {
await guild.members.fetch(userId);

const userData = {
userId,
t_xp: rawUser.t_xp,
v_xp: rawUser.v_xp,
t_lvl: rawUser.t_lvl,
v_lvl: rawUser.v_lvl,
};

if (userData.t_lvl + userData.v_lvl < 10) continue;

const expectedRoles = getExpectedRoles(userData);
if (expectedRoles.length > 0) {
usersToFix.push({ userId: userData.userId, rolesToAdd: expectedRoles});
}
} catch (err) {
if (err.code === 10007 || err.status === 404) {
logger.warn(
`👤 ユーザー ${userId} は退会済みのため、データベースから削除します。`,
);
db.deleteUser(userId);
userCache.delete(userId);
deleteCount++;
} else {
logger.error(
`❌ ユーザー ${userId} の生存確認中に予期せぬエラーが発生したよ:`,
err,
);
}
}

await sleep(200); // 生存確認APIの連打を抑える
}

logger.info(`扫 今回は合計 ${deleteCount} 件の退会済みデータを削除したよ。`);

processPatrolQueue(usersToFix, guild);
} catch (err) {
logger.error('❌ 監査中にエラーが発生したよ:', err);
}
}

function setupPatrolTimer() {
timers.patrol = setInterval(() => {
const now = new Date();
// 毎週日曜日(0) の 朝4時0分 に自動実行
if (now.getDay() === 0 && now.getHours() === 4 && now.getMinutes() === 0) {
runWeeklyRolePatrol();
}
}, 60000);
logger.info(
'🛡️ 週次自動ロールパトロールタイマーをセットしたよ（毎週日曜日 AM 4:00 稼働）',
);
}

  // 対象ギルド限定のギルドコマンドとして登録する。
  // 本体のグローバルコマンド（commands.js）には触らない。
  async function registerSlashCommands() {
    // 一覧の項目数を抑えるため rank / top は /level のサブコマンドに
    // まとめる。level-reload は管理者以外に表示しないため単独のまま
    // （サブコマンド単位では表示権限を設定できない）。
    const commands = [
      new SlashCommandBuilder()
        .setName('level')
        .setDescription('レベル・ランキング')
        .setDMPermission(false)
        .addSubcommand((sub) =>
          sub
            .setName('rank')
            .setDescription('ステータスを確認します')
            .addUserOption((option) =>
              option
                .setName('user')
                .setDescription('確認したいユーザーを選択（未指定なら自分自身）')
                .setRequired(false),
            ),
        )
        .addSubcommand((sub) =>
          sub
            .setName('top')
            .setDescription('ランキングを表示します')
            .addStringOption((opt) =>
              opt
                .setName('category')
                .setDescription('TextかVoiceか')
                .setRequired(true)
                .addChoices(
                  { name: 'Total', value: 'total_xp' },
                  { name: 'Text', value: 't_xp' },
                  { name: 'Voice', value: 'v_xp' },
                ),
            ),
        ),
      new SlashCommandBuilder()
        .setName('level-reload')
        .setDescription('レベル機能の報酬設定ファイルを再読み込みします')
        .setDefaultMemberPermissions(PermissionFlagsBits.Administrator),
    ].map((cmd) => cmd.toJSON());

    if (deps.registerCommands) {
      // テスト用の差し替え口（実トークンなしで検証するため）
      await deps.registerCommands(commands);
      return;
    }

    // ギルドコマンドのPUTは一覧の丸ごと置き換えになるため、他機能
    // （temp-channels 等）と共有レジストリ経由で和集合を登録する。
    // 直接PUTすると相手のコマンドを消してしまう。
    await registerGuildCommandProvider({
      clientId: config.clientId,
      token: config.token,
      guildId,
      providerId: 'level',
      commands,
    });
    logger.info('レベル機能のギルドコマンドを登録しました（即時反映）');
  }

  function setupVoiceXPTimers() {
    let isVoiceSettling = false;

    timers.voice = setInterval(async () => {
      if (isVoiceSettling) return;

      const now = Date.now();
      const intervalMs = 10 * 60 * 1000; // 10分

      if (now - lastSettlementTimestamp >= intervalMs) {
        isVoiceSettling = true;
        const currentSettlementTime = now;

        try {
          logger.debug('[Voice] 定期精算を開始。');
          await Promise.all(
            Array.from(activeVoiceUsers.entries()).map(([userId, data]) =>
              processVoiceSettle(userId, data, currentSettlementTime),
            ),
          );
          lastSettlementTimestamp = currentSettlementTime;
        } catch (err) {
          logger.error('ボイス精算中にエラーが発生したよ:', err);
        } finally {
          isVoiceSettling = false;
        }
      }
    }, 30000); // チェック頻度は30秒
  }

  // ラベリング部門: 前回発表時刻をランキングid別に永続化する
  const labelingStatePath = path.join(dataDir, 'labeling-ranking-state.json');
  function loadLabelingState() {
    try {
      const parsed = JSON.parse(fs.readFileSync(labelingStatePath, 'utf8'));
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch {
      return {};
    }
  }
  function saveLabelingState(state) {
    try {
      fs.mkdirSync(dataDir, { recursive: true });
      const tmp = `${labelingStatePath}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(state, null, 2));
      fs.renameSync(tmp, labelingStatePath);
    } catch (err) {
      logger.error('ラベリング部門の発表時刻の保存に失敗しました:', err.message);
    }
  }
  function labelingTopFor(cfg, announcedAt, limit = 5) {
    // 監査ログが無い・読めない場合は該当者なし（発表自体は止めない）
    try {
      const state = loadLabelingState();
      const last = state[cfg.id || cfg.table];
      let since = last ? new Date(last) : null;
      if (!since || !Number.isFinite(since.getTime())) {
        const days = labelingWindowDays(cfg.table || cfg.id);
        since = new Date(announcedAt.getTime() - days * 24 * 60 * 60 * 1000);
      }
      const auditPath = process.env.LABELING_AUDIT_LOG_PATH
        || '/app/data/labeling/audit.jsonl';
      const records = parseAuditLog(fs.readFileSync(auditPath, 'utf8'));
      return aggregateLabelingRanking(records, { since, until: announcedAt, limit });
    } catch (err) {
      logger.debug('ラベリング部門の集計をスキップします:', err.message);
      return [];
    }
  }

  // 新曲チャレンジ部門: 月間・年間だけ登場。前回発表時刻を
  // ランキングid別に永続化し、その間の付与記録を集計する。
  const newSongStatePath = path.join(dataDir, 'new-song-ranking-state.json');
  function loadNewSongState() {
    try {
      const parsed = JSON.parse(fs.readFileSync(newSongStatePath, 'utf8'));
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch {
      return {};
    }
  }
  function saveNewSongState(state) {
    try {
      fs.mkdirSync(dataDir, { recursive: true });
      const tmp = `${newSongStatePath}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(state, null, 2));
      fs.renameSync(tmp, newSongStatePath);
    } catch (err) {
      logger.error('新曲チャレンジ部門の発表時刻の保存に失敗しました:', err.message);
    }
  }
  function newSongTopFor(cfg, announcedAt, limit = 5) {
    const kind = rankingPeriodKind(cfg);
    if (kind !== 'monthly' && kind !== 'yearly') return null;
    try {
      const state = loadNewSongState();
      const last = state[cfg.id || cfg.table];
      let since = last ? new Date(last) : null;
      if (!since || !Number.isFinite(since.getTime())) {
        const days = labelingWindowDays(cfg.table || cfg.id);
        since = new Date(announcedAt.getTime() - days * 24 * 60 * 60 * 1000);
      }
      const grants = db.getNewSongXpGrants(
        since.getTime(), announcedAt.getTime());
      return aggregateNewSongRanking(grants, { limit });
    } catch (err) {
      logger.debug('新曲チャレンジ部門の集計をスキップします:', err.message);
      return [];
    }
  }

  function setupRankingTimer() {
    logger.debug('[RankingCheck] スケジューラー設定を開始するよ');
    let lastProcessedMin = -1;
    let isRankingProcessing = false;
    if (timers.ranking) clearInterval(timers.ranking);

    timers.ranking = setInterval(async () => {
      if (isRankingProcessing) return;
      const now = new Date();
      // cron設定はJST想定。コンテナはUTCのためJSTへ変換して照合する
      const currentMin = jstParts(now).minute;

      rankingConfig.forEach((cfg) => {
        if (!cfg.parsedCron) return;
        const p = cfg.parsedCron;
        const targetTime = nextCronRunJst(p, now);
        if (!targetTime) return;

        const totalDiffMin = Math.floor((targetTime - now) / (1000 * 60));
        const hours = Math.floor(totalDiffMin / 60);
        const mins = totalDiffMin % 60;

        logger.debug(
          `[RankingCheck] 次のタスク: ${cfg.title} (予定: ${p.hour}:${p.minute} JST) - あと ${hours}時間 ${mins}分`,
        );
      });

      // 1分間に1度だけ実行
      if (currentMin === lastProcessedMin) return;
      lastProcessedMin = currentMin;

      const tasksToRun = rankingConfig.filter(
        (cfg) => cronMatchesJst(cfg.parsedCron, now));

      if (tasksToRun.length === 0) return;

      isRankingProcessing = true;
      logger.info(`[Ranking] ${tasksToRun.length} 件の集計タスクを開始します...`);

      try {
        const currentSnap = db.getAllUsersXp();
        const rankingChannel = await getChannelSafely(config.rankingChannelId);

        if (!rankingChannel) {
          throw new Error(
            'ランキング投稿先チャンネルにアクセスできないよ。LEVEL_RANKING_CHANNEL_ID と権限を確認しなよ。',
          );
        }

        for (const cfg of tasksToRun) {
          const lastCache = rankDb.getCache(cfg.table);
          // 年間だけ豪華版（上位10名・MVP・全体合計）。他種別は現行維持
          const yearly = isYearlyRanking(cfg);
          const limit = yearly ? 10 : 5;
          const results = aggregateRanking(currentSnap, lastCache, { limit });
          const announcedAt = new Date();
          const labelingTop = labelingTopFor(cfg, announcedAt, limit);
          const newSongTop = newSongTopFor(cfg, announcedAt, limit);
          const embed = buildRankingEmbed(cfg.title, results, labelingTop, {
            deluxe: yearly,
            announcedAt,
            newSongTop,
          });

          await rankingChannel.send({ embeds: [embed] });
          logger.info(`ランキング投稿完了: ${cfg.title}`);

          // 投稿成功後にラベリング部門の前回発表時刻を更新する
          const labelingState = loadLabelingState();
          labelingState[cfg.id || cfg.table] = announcedAt.toISOString();
          saveLabelingState(labelingState);
          if (newSongTop !== null) {
            const newSongState = loadNewSongState();
            newSongState[cfg.id || cfg.table] = announcedAt.toISOString();
            saveNewSongState(newSongState);
          }

          if (cfg.update_db) {
            rankDb.updateCache(cfg.table, currentSnap);
            logger.info(`データベース更新完了: ${cfg.table}`);
          }

          // 上位ロール更新は従来通り上位5名分で判定する（年間豪華版でも変えない）
          await updateRankingRoles(cfg.id, results.topTotal.slice(0, 5));

          await sleep(2000); // API制限対策の微小待機
        }
      } catch (err) {
        logger.error('ランキングバッチ処理エラー:', err);
      } finally {
        isRankingProcessing = false;
      }
    }, 10000);
  }

  function restoreUserCooldowns() {
    try {
      const allUsers = db.getAllUsersXp();
      for (const user of allUsers) {
        if (user.last_message_at) {
          lastMessageTimes.set(user.user_id, parseInt(user.last_message_at));
        }
      }
      if (lastMessageTimes.size >= 1) {
        logger.info(`${lastMessageTimes.size}件のクールダウン情報を復元したよ。`);
      }
    } catch (err) {
      logger.error('データの読み込みに失敗:', err);
    }
  }

  async function handleStartupBackup() {
    try {
      logger.debug('起動時バックアップを開始します...');
      const firstPath = await db.backup(backupDir, KEEP_DAYS);
      logger.info(`［起動時バックアップ完了］: ${firstPath}`);
    } catch (err) {
      logger.error('［起動時バックアップ失敗］:', err);
    }
  }

  function scheduleNextBackup() {
    const now = new Date();
    const nextHour = new Date(
      now.getFullYear(),
      now.getMonth(),
      now.getDate(),
      now.getHours() + (now.getMinutes() >= 1 ? 1 : 0),
      1,
      0,
      0,
    );
    const delay = nextHour.getTime() - now.getTime();

    timers.backup = setTimeout(async () => {
      try {
        await db.backup(backupDir, KEEP_DAYS);
        logger.debug('定期バックアップ完了');
      } catch (err) {
        logger.error('定期バックアップ失敗:', err);
        notifyAdmin(`⚠️ バックアップ失敗\n\`\`\`\n${err.message}\n\`\`\``);
      }
      if (!shuttingDown) scheduleNextBackup(); // 再帰的に次を予約
    }, delay);
  }

  async function checkLastShutdownStatus() {
    if (!config.mentionUserId) return;
    try {
      await fs.promises.access(shutdownFlagPath);
      await fs.promises.unlink(shutdownFlagPath);
      logger.debug('正常終了フラグを回収したよ。');
    } catch (err) {
      if (err.code === 'ENOENT') {
        await notifyAdmin('Botが異常停止から復旧しました。');
      }
    }
  }

  function checkParticipatingVC() {
    logger.debug('現在VCに参加しているユーザーのスキャンを開始するよ。');
    const guild = client.guilds.cache.get(guildId);
    if (guild) {
      let scanCount = 0;
      guild.voiceStates.cache.forEach((voiceState) => {
        const member = voiceState.member;
        const channelId = voiceState.channelId;
        if (member && !member.user.bot && channelId) {
          const userId = member.id;
          if (!activeVoiceUsers.has(userId)) {
            activeVoiceUsers.set(userId, {
              joinTime: Date.now(),
              pendingXp: 0.0,
              member,
              channelId,
              rate: logic.calculateVoiceXpRate(member),
            });
            scanCount++;
          }
        }
      });
      if (scanCount >= 1) {
        logger.info(`${scanCount} 名の「先客」を追跡対象に追加したよ。`);
      }
    } else {
      logger.warn(
        '⚠️ ギルドが見つからないから、事前スキャンをスキップしたよ。LEVEL_GUILD_IDは正しいかな？',
      );
    }
  }

  // --- イベントハンドラ ---
  async function onVoiceStateUpdate(oldState, newState) {
    try {
      if (newState.guild.id !== guildId) return;

      const member = newState.member;
      if (!member || member.user.bot) return;

      const userId = member.id;
      const now = Date.now();
      const guild = newState.guild;

      const isJoined = !oldState.channelId && newState.channelId;
      const isLeft = oldState.channelId && !newState.channelId;
      const isMoved =
        oldState.channelId &&
        newState.channelId &&
        oldState.channelId !== newState.channelId;
      const isMuteChanged =
        oldState.selfMute !== newState.selfMute ||
        oldState.selfDeaf !== newState.selfDeaf ||
        oldState.mute !== newState.mute ||
        oldState.deaf !== newState.deaf;

      if (!isJoined && !isLeft && !isMoved && !isMuteChanged) return;

      // 自分の入退室・移動・ミュート変化は、同室メンバーのレートにも影響する。
      // 影響を受けるチャンネルの追跡中ユーザー全員について、まず区間開始時点の
      // レートで精算して区間を切り、その後に現在の状態でレートを再計算する。
      const affectedChannelIds = new Set(
        [oldState.channelId, newState.channelId].filter(Boolean),
      );
      for (const [trackedId, data] of activeVoiceUsers) {
        if (trackedId === userId) continue;
        if (!affectedChannelIds.has(data.channelId)) continue;
        const trackedMember = guild.members.cache.get(trackedId) || data.member;
        settleAndRefreshRate(trackedId, trackedMember, now);
      }

      if (isJoined) {
        activeVoiceUsers.set(userId, {
          joinTime: now,
          pendingXp: 0.0,
          member,
          channelId: newState.channelId,
          rate: logic.calculateVoiceXpRate(member),
        });
        logger.debug(`[Voice:Join] ${member.user.tag} が参加したよ。追跡を開始するね。`);
        return;
      }

      const data = activeVoiceUsers.get(userId);
      if (!data) return;

      settleVoiceXp(data, now - data.joinTime);
      data.joinTime = now;

      if (isLeft) {
        logger.debug(`[Voice:Leave] ${data.member.user.tag} が退出したよ。最終精算に入るね。`);
        if (data.pendingXp >= 1) {
          await updateXp(data.member, data.pendingXp, 'voice', null);
        }
        activeVoiceUsers.delete(userId);
      } else {
        data.member = member;
        data.channelId = newState.channelId;
        data.rate = logic.calculateVoiceXpRate(member);
      }
    } catch (err) {
      logger.error(`[VoiceStateUpdate Error] ${err.message}`);
    }
  }

  async function onMessageCreate(message) {
    if (message.author.bot || !message.guild) return;
    if (message.guild.id !== guildId) return;

    try {
      const now = Date.now();
      const lastTime = lastMessageTimes.get(message.author.id) || 0;
      const hasMedia =
        (message.attachments?.size ?? 0) > 0 || (message.stickers?.size ?? 0) > 0;
      const addedXp = logic.calculateTextXp(message.content.length, lastTime, now, {
        hasMedia,
      });
      if (addedXp < 1) return;

      lastMessageTimes.set(message.author.id, now);
      await updateXp(message.member, addedXp, 'text', message.channel, now);
    } catch (err) {
      logger.error(`[MessageCreate Error] ${err.message}`);
    }
  }

  async function onInteractionCreate(interaction) {
    if (!interaction.isChatInputCommand()) return;
    // 対象ギルド以外では一切反応しない（ギルドコマンド登録だが念のため）
    if (interaction.guildId !== guildId) return;

    if (interaction.commandName === 'level' && interaction.options.getSubcommand(false) === 'rank') {
      const targetUser = interaction.options.getUser('user') || interaction.user;
      const isSelf = targetUser.id === interaction.user.id;

      await interaction.reply({
        embeds: [
          {
            title: `📊 ${targetUser.username}'s Rank`,
            description: 'データを照会中...',
            color: 0xcccccc,
          },
        ],
      });

      try {
        const userId = targetUser.id;

        let data = getCache(userId);
        if (!data) {
          data = db.getUser(userId);
          setCache(userId, data);
        }

        const tRank = db.getUserRank(userId, 't_xp');
        const vRank = db.getUserRank(userId, 'v_xp');
        const totalRank = db.getUserRank(userId, 'total_xp');

        const makeBar = (xp, rankLabel) => {
          const { lvl, base, nextReq } = logic.calcLevelInfo(xp);
          const progress = xp - base;
          let filled = Math.floor((progress / nextReq) * 10);
          filled = Math.max(0, Math.min(10, filled));
          return `順位: **${rankLabel}位** Lv.${lvl} (${progress}/${nextReq} XP)\n${'🟦'.repeat(filled)}${'⬜'.repeat(10 - filled)}`;
        };

        const totalXp = (data.t_xp || 0) + (data.v_xp || 0);
        const isTracking = activeVoiceUsers.has(userId);

        const embed = new EmbedBuilder()
          .setTitle(`📊 ${targetUser.username}'s Rank`)
          .setThumbnail(targetUser.displayAvatarURL())
          .addFields(
            { name: '💬 テキストレベル', value: makeBar(data.t_xp, tRank) },
            { name: '🎙️ ボイスレベル', value: makeBar(data.v_xp, vRank) },
            {
              name: '✨ 合計XP順位',
              value: `**総合第 ${totalRank} 位** (${totalXp.toLocaleString()} XP)`,
            },
            {
              name: '📡 VC追跡状況',
              value: isTracking ? '✅ 追跡中だよ' : '❌ 追跡されてないね',
            },
          )
          .setColor(isSelf ? 0x2ecc71 : 0x3498db)
          .setTimestamp();

        await interaction.editReply({ embeds: [embed] });
      } catch (err) {
        logger.error('エラー rankコマンドで失敗:', err);
        await interaction.editReply({
          content: 'ランク情報の取得に失敗しました',
          embeds: [],
        }).catch(() => {});
      }
    } else if (interaction.commandName === 'level' && interaction.options.getSubcommand(false) === 'top') {
      await interaction.deferReply();
      if (!interaction.guild) return;

      const category = interaction.options.getString('category');
      const labels = { t_xp: 'Text XP', v_xp: 'Voice XP', total_xp: 'Total XP' };

      try {
        const topUsers = db.getTopUsers(category);

        if (!topUsers || topUsers.length === 0) {
          return interaction.editReply({ content: '［データが見つかりませんでした］' });
        }

        const fields = await Promise.all(
          topUsers.map(async (data, index) => {
            let displayName = 'Unknown User';
            try {
              const member = await getMemberSafely(interaction.guild, data.user_id);
              if (member) {
                displayName = member.displayName;
              } else {
                displayName = `退去済みユーザー(${data.user_id})`;
              }
            } catch (err) {
              logger.warn(`[TopCommand] ユーザー ${data.user_id} の取得に失敗したよ。`);
            }

            const xpValue = data[category] || 0;

            return {
              name: `${index + 1}. ${displayName}`,
              value: `⠀⠀**${xpValue.toLocaleString()} XP** (💬: ${data.t_xp} / 🎙️: ${data.v_xp})`,
              inline: false,
            };
          }),
        );

        await interaction.editReply({
          embeds: [
            {
              title: `🏆 レベルランキング (${labels[category]})`,
              color: 0xffd700,
              fields,
              footer: { text: '上位5名を表示中' },
              timestamp: new Date(),
            },
          ],
        });
      } catch (err) {
        logger.error('Top command error:', err);
        await interaction.editReply('ランキングの取得中にエラーが発生したよ。').catch(() => {});
      }
    } else if (interaction.commandName === 'level-reload') {
      if (interaction.user.id !== config.mentionUserId) {
        return interaction.reply({
          content: '君にはこのコマンドを動かす権限はないよ。僕のマスターに頼んでみてかな？',
          flags: [MessageFlags.Ephemeral],
        });
      }

      try {
        logic.reloadConfig(); // XP係数設定の再読み込み
        reloadRankingRewards(); // データの更新（ランキングタイマーは止まる）
        setupRankingTimer(); // タイマーの再起動

        await interaction.reply({
          content: '✅ 設定ファイルを再読み込みして、タイマーを再起動したよ。',
          flags: [MessageFlags.Ephemeral],
        });
      } catch (err) {
        logger.error('リロード失敗:', err);
        await interaction.reply({
          content: `リロード中にエラーが発生したよ: \`${err.message}\``,
          flags: [MessageFlags.Ephemeral],
        });
      }
    }
  }

  async function onReady() {
    // 各ステップは独立に失敗しても他を止めない（本体も落とさない）
    const step = async (name, fn) => {
      try {
        await fn();
      } catch (err) {
        logger.error(`[level] 起動ステップ「${name}」でエラー:`, err);
      }
    };

    await step('クールダウン復元', () => restoreUserCooldowns());

    // バックアップは重いので遅らせてバックグラウンドで
    timers.startupBackup = setTimeout(() => {
      handleStartupBackup().catch((err) =>
        logger.error('起動時バックアップで予期しないエラー:', err),
      );
    }, 5000);

    await step('ギルドコマンド登録', () => registerSlashCommands());
    await step('VC先客スキャン', () => checkParticipatingVC());
    await step('タイマー開始', () => {
      setupVoiceXPTimers();
      setupRankingTimer();
      setupPatrolTimer();
      scheduleNextBackup();
    });
    await step('異常停止チェック', () => checkLastShutdownStatus());

    if (rankingConfig.length > 0 && !config.rankingChannelId) {
      logger.warn(
        'ranking_config.json があるのに LEVEL_RANKING_CHANNEL_ID が未設定だよ。定期ランキングは投稿できないね。',
      );
    }

    logger.info('🚀 レベル機能がオンラインになったよ。');
  }

  // --- クリーンアップと安全な終了処理 ---
  // 本体Botには既存の終了ハンドラが無いため、レベル機能有効時はここが
  // プロセス全体の終了処理を担う。精算とflushを終えてから必ず exit する
  // （ハンドラを付けただけだとプロセスが終了しなくなるため）。
  async function shutdown(signal, { exit = (code) => process.exit(code) } = {}) {
    if (shuttingDown) return;
    shuttingDown = true;
    logger.info(`\n${signal} を受信しました。クリーンアップを開始します...`);

    let exitCode = 0;
    try {
      for (const key of Object.keys(timers)) {
        if (timers[key]) {
          clearInterval(timers[key]);
          clearTimeout(timers[key]);
          timers[key] = null;
        }
      }

      const settle = async () => {
        const now = Date.now();
        await Promise.all(
          Array.from(activeVoiceUsers.entries()).map(([userId, data]) =>
            processVoiceSettle(userId, data, now),
          ),
        );
        logger.info('最終データをDBに書き込み中...');
        flushDbQueue();
      };
      await Promise.race([
        settle(),
        new Promise((resolve) => {
          const timer = setTimeout(() => {
            logger.warn('精算が時間内に終わらなかったため、打ち切って終了するよ。');
            resolve();
          }, SHUTDOWN_TIMEOUT_MS);
          timer.unref?.();
        }),
      ]);

      fs.writeFileSync(shutdownFlagPath, 'OK');
      logger.info('🏁 正常終了フラグを作成しました。');
    } catch (err) {
      logger.error('シャットダウン中にエラーが発生したよ:', err);
      exitCode = 1;
    }

    try {
      await client.destroy();
      logger.info('📡 Discordから切断しました。');
    } catch (err) {
      logger.error('Discord切断でエラー:', err);
    }
    try {
      db?.close();
      rankDb?.close();
    } catch (err) {
      logger.error('DBクローズでエラー:', err);
    }

    logger.info('👋 すべてのリソースを解放したよ。');
    exit(exitCode);
  }

  const onSigint = () => shutdown('SIGINT');
  const onSigterm = () => shutdown('SIGTERM');

  function start() {
    if (started) return;
    started = true;

    fs.mkdirSync(dataDir, { recursive: true });
    db = createLevelDatabase(path.join(dataDir, 'level_system.db'));
    rankDb = createRankDatabase(path.join(dataDir, 'ranking.db'));
    logger.info('DB接続・初期化完了');

    reloadRankingRewards();

    timers.flush = setInterval(flushDbQueue, 10000);

    client.on('voiceStateUpdate', onVoiceStateUpdate);
    client.on('messageCreate', onMessageCreate);
    client.on('interactionCreate', onInteractionCreate);

    process.once('SIGINT', onSigint);
    process.once('SIGTERM', onSigterm);

    if (typeof client.isReady === 'function' && client.isReady()) {
      onReady().catch((err) => logger.error('[level] 起動処理で予期しないエラー:', err));
    } else {
      client.once('clientReady', () => {
        onReady().catch((err) => logger.error('[level] 起動処理で予期しないエラー:', err));
      });
    }
  }

  // テスト・無効化用。プロセスは終了しない。
  function stop() {
    for (const key of Object.keys(timers)) {
      if (timers[key]) {
        clearInterval(timers[key]);
        clearTimeout(timers[key]);
        timers[key] = null;
      }
    }
    client.off?.('voiceStateUpdate', onVoiceStateUpdate);
    client.off?.('messageCreate', onMessageCreate);
    client.off?.('interactionCreate', onInteractionCreate);
    process.off('SIGINT', onSigint);
    process.off('SIGTERM', onSigterm);
    try {
      db?.close();
    } catch { /* 既に閉じている場合は無視 */ }
    try {
      rankDb?.close();
    } catch { /* 既に閉じている場合は無視 */ }
    db = null;
    rankDb = null;
    started = false;
  }

  // --- ポモドーロ完遂EXP（pomodoro 機能からの依頼口） ---
  // レートは logic.json の pomodoroXp.xpPerFocusMinute（既定0で無効）。
  // 対象ギルド以外・レベル未起動・レート0では静かに無効を返す。
  function isPomodoroXpEnabled(targetGuildId) {
    return Boolean(
      started &&
        db &&
        String(targetGuildId) === String(guildId) &&
        logic.pomodoroXpPerFocusMinute() > 0,
    );
  }

  // entries: [{ userId, focusSeconds }]（資格判定は pomodoro 側）。
  // ボイスXPとして既存 updateXp 経路（レベルアップ報酬・合計報酬・
  // DBキュー）を通す。戻り値 { enabled, grants: [{userId, displayName, xp}] }
  async function grantPomodoroXp({ guildId: targetGuildId, entries, originChannel = null } = {}) {
    if (!isPomodoroXpEnabled(targetGuildId)) {
      return { enabled: false, grants: [] };
    }
    const guild = client.guilds?.cache?.get?.(String(guildId));
    if (!guild) return { enabled: false, grants: [] };
    const grants = [];
    for (const entry of entries ?? []) {
      const xp = logic.calculatePomodoroXp(entry?.focusSeconds);
      if (xp < 1) continue;
      let member = guild.members?.cache?.get?.(String(entry.userId)) ?? null;
      if (!member) {
        try {
          member = await getMemberSafely(guild, String(entry.userId));
        } catch (err) {
          logger.error(
            `[pomodoro-xp] メンバー取得に失敗 (${entry.userId}):`,
            err?.message ?? err,
          );
          continue;
        }
      }
      if (!member || member.user?.bot) continue;
      await updateXp(member, xp, 'voice', originChannel);
      grants.push({
        userId: String(entry.userId),
        displayName:
          member.displayName ?? member.user?.username ?? member.user?.tag ?? String(entry.userId),
        xp,
      });
    }
    if (grants.length > 0) {
      logger.info(
        `[pomodoro-xp] 完遂EXPを付与: ${grants
          .map((grant) => `${grant.displayName} +${grant.xp}`)
          .join(', ')}`,
      );
    }
    return { enabled: true, grants };
  }

  // --- 新曲チャレンジEXP（announcement-ranking 機能からの依頼口） ---
  // 金額は logic.json の newSongXp（既定0で無効）。難易度ごとの
  // 初投稿と全難易度投稿ボーナスを、付与記録テーブルで
  // ランキング×ユーザーにつき1回だけに固定する。対象から外れた
  // 場合の取り消しはしない（付与済みは残す）。
  function isNewSongXpEnabled(targetGuildId) {
    const rates = logic.newSongXpRates();
    return Boolean(
      started &&
        db &&
        String(targetGuildId) === String(guildId) &&
        (rates.xpPerDifficulty > 0 || rates.allDifficultiesBonusXp > 0),
    );
  }

  // entries: [{ userId, postedDifficulties: [難易度...] }]
  // difficulties: そのランキングの全難易度一覧。
  // テキストXPとして既存 updateXp 経路を通す（総合増加量にも入る）。
  // 戻り値 { enabled, grants: [{userId, displayName, xp}] }
  async function grantNewSongXp({
    guildId: targetGuildId, rankingId, difficulties, entries,
  } = {}) {
    if (!isNewSongXpEnabled(targetGuildId) || !rankingId) {
      return { enabled: false, grants: [] };
    }
    const rates = logic.newSongXpRates();
    const allDifficulties = [...new Set((difficulties ?? []).map(String))];
    const guild = client.guilds?.cache?.get?.(String(guildId));
    if (!guild) return { enabled: false, grants: [] };
    const grants = [];
    for (const entry of entries ?? []) {
      const userId = String(entry?.userId ?? '');
      if (!userId) continue;
      const posted = [...new Set(
        (entry.postedDifficulties ?? []).map(String),
      )].filter((d) => allDifficulties.includes(d));
      if (!posted.length) continue;
      let member = guild.members?.cache?.get?.(userId) ?? null;
      if (!member) {
        try {
          member = await getMemberSafely(guild, userId);
        } catch (err) {
          logger.error(
            `[new-song-xp] メンバー取得に失敗 (${userId}):`,
            err?.message ?? err,
          );
          continue;
        }
      }
      if (!member || member.user?.bot) continue;
      // 先に付与記録を確定させてからXPを入れる（再集計・再起動で
      // 二重付与しないことを優先する）。金額0の種別は記録しない
      // ので、後から金額を設定すれば開催中分から付与される。
      const grantedAt = Date.now();
      let xp = 0;
      if (rates.xpPerDifficulty > 0) {
        for (const difficulty of posted) {
          if (db.recordNewSongXpGrant({
            rankingId, userId, kind: 'difficulty', difficulty,
            xp: rates.xpPerDifficulty, grantedAt,
          })) {
            xp += rates.xpPerDifficulty;
          }
        }
      }
      if (rates.allDifficultiesBonusXp > 0
        && allDifficulties.length > 0
        && allDifficulties.every((d) => posted.includes(d))) {
        if (db.recordNewSongXpGrant({
          rankingId, userId, kind: 'bonus', difficulty: '',
          xp: rates.allDifficultiesBonusXp, grantedAt,
        })) {
          xp += rates.allDifficultiesBonusXp;
        }
      }
      if (xp < 1) continue;
      await updateXp(member, xp, 'text', null);
      grants.push({
        userId,
        displayName:
          member.displayName ?? member.user?.username ?? member.user?.tag ?? userId,
        xp,
      });
    }
    if (grants.length > 0) {
      flushDbQueue();
      logger.info(
        `[new-song-xp] 新曲チャレンジEXPを付与: ${grants
          .map((grant) => `${grant.displayName} +${grant.xp}`)
          .join(', ')}`,
      );
    }
    return { enabled: true, grants };
  }

  /**
   * 1ランキング分の獲得集計（終了時のお知らせ用）。
   * 金額設定を後から0へ戻しても、付与済み記録の分は知らせる。
   * 戻り値 [{ userId, xp, difficultyCount, bonus }]（獲得EXP降順）。
   */
  function newSongXpSummary({ guildId: targetGuildId, rankingId } = {}) {
    if (!started || !db || !rankingId
      || String(targetGuildId) !== String(guildId)) {
      return [];
    }
    const byUser = new Map();
    for (const grant of db.getNewSongXpGrantsForRanking(rankingId)) {
      const userId = String(grant.user_id);
      const row = byUser.get(userId)
        ?? { userId, xp: 0, difficultyCount: 0, bonus: false };
      row.xp += grant.xp;
      if (grant.kind === 'difficulty') row.difficultyCount += 1;
      if (grant.kind === 'bonus') row.bonus = true;
      byUser.set(userId, row);
    }
    return [...byUser.values()]
      .filter((row) => row.xp >= 1)
      .sort((a, b) => b.xp - a.xp || a.userId.localeCompare(b.userId));
  }

  return {
    start,
    stop,
    shutdown,
    isPomodoroXpEnabled,
    grantPomodoroXp,
    isNewSongXpEnabled,
    grantNewSongXp,
    newSongXpSummary,
    // テスト・確認用
    flushDbQueue,
    activeVoiceUsers,
    get db() { return db; },
    get rankDb() { return rankDb; },
  };
}
