// 自動モデレーション（検知専用）の Discord 接続部。
//
// - messageCreate を見て logic.js の検知にかけ、引っかかったら
//   ログチャンネルへ Embed で流すだけ。削除・タイムアウトはしない。
// - Bot・Webhook・DM は対象外。管理者・メッセージ管理権限・
//   除外ロールを持つメンバーも対象外。
// - 検知やログ投稿で失敗しても本体は落とさない。
import { EmbedBuilder, PermissionFlagsBits } from 'discord.js';
import { createDetector } from './logic.js';

const RULE_LABELS = {
  'invite-link': '招待リンク',
  'new-member-link': '新規メンバーのリンク',
  'everyone-mention': '@everyone / @here',
  duplicate: '同一文連投',
  flood: '大量投稿',
  'mention-flood': 'メンション累計',
};

function truncate(text, max) {
  const s = String(text ?? '');
  return s.length > max ? `${s.slice(0, max)}…` : s;
}

export function createAutomodService(client, config, deps = {}) {
  const detector = deps.detector ?? createDetector(config);
  const now = deps.now ?? (() => Date.now());
  let logChannelPromise = null;

  async function resolveLogChannel() {
    if (!logChannelPromise) {
      logChannelPromise = (async () => {
        const cached = client.channels?.cache?.get(config.logChannelId);
        if (cached) return cached;
        return client.channels.fetch(config.logChannelId);
      })().catch((err) => {
        logChannelPromise = null;
        throw err;
      });
    }
    return logChannelPromise;
  }

  function isExempt(message) {
    const member = message.member;
    if (!member) return false;
    if (
      member.permissions?.has(PermissionFlagsBits.Administrator) ||
      member.permissions?.has(PermissionFlagsBits.ManageMessages)
    ) {
      return true;
    }
    return config.exemptRoleIds.some((roleId) =>
      member.roles?.cache?.has(roleId),
    );
  }

  async function onMessageCreate(message) {
    try {
      if (!message.guild || message.author?.bot || message.webhookId) return;
      if (
        config.guildIds.length > 0 &&
        !config.guildIds.includes(message.guild.id)
      ) {
        return;
      }
      // ログチャンネル自体の投稿は見ない（自分の Embed 等で自己検知しない）
      if (message.channel?.id === config.logChannelId) return;
      if (isExempt(message)) return;

      const member = message.member;
      const findings = detector.evaluate({
        guildId: message.guild.id,
        authorId: message.author.id,
        content: message.content ?? '',
        mentionCount:
          (message.mentions?.users?.size ?? 0) +
          (message.mentions?.roles?.size ?? 0),
        mentionsEveryone: Boolean(message.mentions?.everyone),
        joinedAt: member?.joinedTimestamp ?? null,
        verified: config.verifiedRoleId
          ? Boolean(member?.roles?.cache?.has(config.verifiedRoleId))
          : true,
        now: now(),
      });
      if (findings.length === 0) return;

      const labels = findings
        .map((f) => RULE_LABELS[f.rule] ?? f.rule)
        .join(' / ');
      console.log(
        `[automod] 検知: ${labels} user=${message.author.id} guild=${message.guild.id}`,
      );

      const embed = new EmbedBuilder()
        .setTitle(`🛡️ 自動モデレーション検知（検知のみ・処罰なし）`)
        .setColor(0xf5a623)
        .addFields(
          {
            name: 'ルール',
            value: findings.map((f) => `・${RULE_LABELS[f.rule] ?? f.rule}：${f.detail}`).join('\n'),
          },
          {
            name: '投稿者',
            value: `<@${message.author.id}>（${message.author.tag ?? message.author.id}）`,
            inline: true,
          },
          {
            name: 'チャンネル',
            value: `<#${message.channel.id}>`,
            inline: true,
          },
          {
            name: '内容',
            value: truncate(message.content || '（本文なし・添付のみ）', 500),
          },
        )
        .setTimestamp(new Date(now()));
      if (message.url) embed.setURL(message.url);

      const logChannel = await resolveLogChannel();
      await logChannel.send({ embeds: [embed] });
    } catch (err) {
      console.error('[automod] 検知処理でエラー:', err);
    }
  }

  return {
    start() {
      client.on('messageCreate', onMessageCreate);
      console.log(
        `[automod] 自動モデレーション（検知専用）を有効化しました（log channel ${config.logChannelId}）`,
      );
    },
    // テスト用に公開
    onMessageCreate,
  };
}
