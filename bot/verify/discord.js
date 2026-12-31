// 認証（verify）の Discord 側処理。旧 toS-Verify-Bot の discordClient.js の移植。
// 自前 Client は作らず、NENELoBo 本体の client を受け取る。
// 本体側で GuildMembers インテントと Partials.GuildMember の有効化が必要（bot.js）。
import cron from 'node-cron';

/**
 * ロール付与・メンバー状態取得の関数群を作る（Web サーバーへ渡す）。
 */
export function createVerifyActions(client, config, db) {
  // ウェルカムメッセージを削除するヘルパー関数
  async function deleteWelcomeMessage(discordId) {
    const member = db.getMember(discordId);
    if (!member || !member.welcome_message_id || !config.welcomeChannelId) return;

    try {
      const channel = await client.channels.fetch(config.welcomeChannelId).catch(() => null);
      if (channel) {
        const msg = await channel.messages.fetch(member.welcome_message_id).catch(() => null);
        if (msg) {
          await msg.delete().catch(() => {});
          console.log(`[verify] ウェルカムメッセージを削除しました: ${member.welcome_message_id}`);
        }
      }
    } catch (e) {
      console.error('[verify] メッセージ削除エラー:', e.message);
    }
  }

  // 認証ロール付与 & メッセージ削除
  async function grantVerifiedRole(discordId) {
    const guild = await client.guilds.fetch(config.guildId);
    const member = await guild.members.fetch(discordId);
    await member.roles.add(config.verifiedRoleId);
    if (member.roles.cache.has(config.unverifiedRoleId)) {
      await member.roles.remove(config.unverifiedRoleId).catch(() => {});
    }
    await deleteWelcomeMessage(discordId);
  }

  // 指定ユーザーに非認証ロールを付与する
  async function grantUnverifiedRole(discordId) {
    const guild = await client.guilds.fetch(config.guildId);
    const member = await guild.members.fetch(discordId);
    await member.roles.add(config.unverifiedRoleId);
    await deleteWelcomeMessage(discordId);
  }

  /**
   * 指定ユーザーのギルドメンバー状態を取得する。
   * - ギルドメンバーでない場合: { isMember: false, ... } を返す
   * - Discord APIエラー等で判定できない場合: 例外を投げる（呼び出し側で fail-closed に扱うこと）
   */
  async function getMemberState(discordId) {
    const guild = await client.guilds.fetch(config.guildId);
    let member;
    try {
      member = await guild.members.fetch(discordId);
    } catch (e) {
      // 10007 = Unknown Member（ギルドにいない）
      if (e && e.code === 10007) {
        return { isMember: false, hasVerified: false, hasUnverified: false };
      }
      throw e;
    }
    return {
      isMember: true,
      hasVerified: member.roles.cache.has(config.verifiedRoleId),
      hasUnverified: member.roles.cache.has(config.unverifiedRoleId),
    };
  }

  async function hasUnverifiedRole(discordId) {
    const state = await getMemberState(discordId);
    return state.hasUnverified;
  }

  async function hasVerifiedRole(discordId) {
    const state = await getMemberState(discordId);
    return state.hasVerified;
  }

  return {
    deleteWelcomeMessage,
    grantVerifiedRole,
    grantUnverifiedRole,
    getMemberState,
    hasUnverifiedRole,
    hasVerifiedRole,
  };
}

/**
 * 参加から一定時間経過しても未認証なユーザーへの定期チェック1回分。
 * 脱退済み（ギルドメンバーでない）ユーザーは、退出イベントを取りこぼしても
 * ここでDBレコードを消して対象から外す。消さないと5分おきに
 * Unknown Member で失敗し続ける（2026-12-31 本番ログで28回）。
 * 認証済み・非認証化済みの場合も従来通りレコードを消す。
 */
export async function runVerifyTimeoutCheck(config, db, actions, logger = console) {
  const hours = config.joinTimeoutHours;
  const cutoff = Date.now() - hours * 60 * 60 * 1000;
  const targets = db.getPendingOlderThan(cutoff);

  for (const row of targets) {
    try {
      const state = await actions.getMemberState(row.discord_id);
      if (!state.isMember) {
        db.deleteMember(row.discord_id);
        logger.log(`[verify] ${row.discord_id} は脱退済みのためDBから削除しました`);
        continue;
      }
      if (state.hasVerified) {
        db.deleteMember(row.discord_id);
        continue;
      }
      await actions.grantUnverifiedRole(row.discord_id);
      db.deleteMember(row.discord_id);
      logger.log(`[verify] ${row.discord_id} を${hours}h超過のため非認証化しDBから削除しました`);
    } catch (e) {
      // 状態確認とロール付与の間に退出した場合も脱退済みとして片付ける
      if (e && e.code === 10007) {
        db.deleteMember(row.discord_id);
        logger.log(`[verify] ${row.discord_id} は脱退済みのためDBから削除しました`);
        continue;
      }
      logger.error(`[verify] ${row.discord_id} の処理に失敗:`, e.message);
    }
  }
}

/**
 * 参加/退出イベントと、参加から一定時間（VERIFY_JOIN_TIMEOUT_HOURS、既定24時間）
 * 経過しても未認証なユーザーへ非認証ロールを付与する定期チェック（5分おき）を登録する。
 */
export function registerVerifyEvents(client, config, db, actions) {
  // メンバー参加時：ウェルカムチャンネルにのみ通知してメッセージIDをDB保存
  client.on('guildMemberAdd', async (member) => {
    if (member.guild.id !== config.guildId) return;

    let messageId = null;

    if (config.welcomeChannelId) {
      const channel = await member.guild.channels.fetch(config.welcomeChannelId).catch(() => null);
      if (channel) {
        const sentMsg = await channel.send(
          `<@${member.id}> ようこそ！サーバーを利用するには認証が必要です。\n` +
          `以下のリンクからログインし、クイズに回答してください（制限時間: ${config.joinTimeoutHours}時間）。\n` +
          `${config.baseUrl}`
        ).catch(() => null);

        if (sentMsg) messageId = sentMsg.id;
      }
    }
    // DBにメッセージID含めて保存
    db.upsertJoin(member.id, member.guild.id, member.user.tag, messageId);
    console.log(`[verify] ${member.user.tag} (${member.id}) が参加しました（MsgID: ${messageId}）`);
  });

  // メンバー退出時：メッセージを消してDBから削除
  client.on('guildMemberRemove', async (member) => {
    if (member.guild.id !== config.guildId) return;

    await actions.deleteWelcomeMessage(member.id);
    db.deleteMember(member.id);
    console.log(`[verify] ${member.user.tag} が退出したため、メッセージとDBレコードを削除しました`);
  });

  let timeoutTask = null;
  function startTimeoutChecker() {
    if (timeoutTask) return;
    timeoutTask = cron.schedule('*/5 * * * *', () =>
      runVerifyTimeoutCheck(config, db, actions));
  }

  // 本体 client のログイン前後どちらで呼ばれても開始できるようにする
  if (typeof client.isReady === 'function' && client.isReady()) {
    startTimeoutChecker();
  } else {
    client.once('clientReady', startTimeoutChecker);
  }

  return {
    stop() {
      if (timeoutTask) timeoutTask.stop();
    },
  };
}

/**
 * ロール操作関数群の作成とイベント登録をまとめて行う。
 */
export function registerVerify(client, config, db) {
  const actions = createVerifyActions(client, config, db);
  const events = registerVerifyEvents(client, config, db, actions);
  return { actions, events };
}
