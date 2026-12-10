import {
  spoilerChannelId, spoilerRoleId, spoilerGuildId, spoilerNoticeChannelId,
  mysekai_guildId, mysekai_titleChannelId
} from './config.js';

export async function resetSpoilerRoleAndChannel(client, eventName) {
  const guild = await client.guilds.fetch(spoilerGuildId);
  const spoilerNoticeChannel = guild.channels.cache.get(spoilerNoticeChannelId);
  const spoilerChannel = guild.channels.cache.get(spoilerChannelId);
  const role = guild.roles.cache.get(spoilerRoleId);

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

export async function setMysekaiChannel(client, eventName) {
  const mysekai_eventName = eventName;

  const mysekai_guild = await client.guilds.fetch(mysekai_guildId);
  const mysekai_titleChannel = mysekai_guild.channels.cache.get(mysekai_titleChannelId);

  if (mysekai_titleChannel) {
    await mysekai_titleChannel.send(`--- ${mysekai_eventName} ---`);
  }
}
