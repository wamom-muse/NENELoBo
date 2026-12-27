import {
  spoilerChannelId, spoilerRoleId, spoilerGuildId, spoilerNoticeChannelId,
  mysekai_guildId, mysekai_titleChannelId
} from './config.js';

// 手動コマンド（/event set・mysekai）は従来通り .env の宛先を使う。
// お知らせ連動の自動実行は、サーバーごとの設定宛先を target で渡す。

export async function resetSpoilerRoleAndChannel(client, eventName, target = null) {
  const guildId = target?.guildId ?? spoilerGuildId;
  const noticeChannelId = target?.noticeChannelId ?? spoilerNoticeChannelId;
  const channelId = target?.channelId ?? spoilerChannelId;
  const roleId = target?.roleId ?? spoilerRoleId;

  const guild = await client.guilds.fetch(guildId);
  const spoilerNoticeChannel = noticeChannelId
    ? guild.channels.cache.get(noticeChannelId)
    : null;
  const spoilerChannel = channelId
    ? guild.channels.cache.get(channelId)
    : null;
  const role = roleId ? guild.roles.cache.get(roleId) : null;

  if (spoilerNoticeChannel) {
    await spoilerNoticeChannel.send("ネタバレロールをリセットします");
  }

  if (role) {
    const membersWithRole = role.members;
    await Promise.all(membersWithRole.map(m => m.roles.remove(role)));
  }

  if (spoilerNoticeChannel) {
    await spoilerNoticeChannel.send("ネタバレチャンネルを更新します");
  }
  if (spoilerChannel) {
    await spoilerChannel.send(`--- ${eventName} ---`);
    await spoilerChannel.setName(`❗｜ネタバレ-${eventName}`);
  }

  if (spoilerNoticeChannel) {
    await spoilerNoticeChannel.send("ネタバレロールを更新します");
  }
  if (role) {
    await role.setName(`${eventName}-ネタバレOK`);
  }

  if (spoilerNoticeChannel) {
    await spoilerNoticeChannel.send(`ネタバレチャンネル・ロールの更新が完了しました。\n「${eventName}」のイベントストーリーを完読した方は再度ロールをつけてください`);
  }
}

export async function setMysekaiChannel(client, eventName, target = null) {
  const guildId = target?.guildId ?? mysekai_guildId;
  const channelId = target?.channelId ?? mysekai_titleChannelId;

  const guild = await client.guilds.fetch(guildId);
  const channel = channelId ? guild.channels.cache.get(channelId) : null;

  if (channel) {
    await channel.send(`--- ${eventName} ---`);
  }
}
