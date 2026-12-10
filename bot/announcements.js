import fetch from 'node-fetch';
import { GuildScheduledEventEntityType, GuildScheduledEventPrivacyLevel } from 'discord.js';
import {
  ANNOUNCEMENT_API, channelIds, guildIds, eventChannelIds, roleIds,
  spoilerChannelId, spoilerRoleId, spoilerGuildId, spoilerNoticeChannelId,
  mysekai_guildId, mysekai_titleChannelId
} from './config.js';

let latestAnnouncementText = null;

// お知らせ送信を毎分スケジューリング
export function startAnnouncementScheduler(client) {
  // お知らせ送信を毎分スケジューリング
  const now = new Date();
  const delay = ((60 - now.getSeconds() + 1) % 60) * 1000;
  setTimeout(() => {
    setInterval(async () => {
      const now = new Date();
      const minutes = now.getMinutes();
      const shouldFetch =
        minutes === 0 ||
        minutes === 1 ||
        minutes === 30 ||
        minutes === 31 ||
        minutes % 5 === 0;

      if (shouldFetch) {
        const text = await fetchAnnouncementText();
        if (text) {
          latestAnnouncementText = text;
        }
      }

      if (latestAnnouncementText) {
        await handleAnnouncementText(client, latestAnnouncementText);
        latestAnnouncementText = null;
      }
    }, 60 * 1000);
  }, delay);
}

export async function fetchAnnouncementText() {
  try {
    const response = await fetch(ANNOUNCEMENT_API);
    // ここでHTTPステータス確認
    if (!response.ok) {
      console.error(`API HTTPエラー: ${response.status}`);
      return null;
    }

    const text = await response.text();

    // 無意味な場合は null を返す
    if (!text || text.trim() === "新しいお知らせはありません。") {
      return null;
    }

    return text;
  } catch (error) {
    console.error(`API 接続エラー: ${error.message}`);
    return null;
  }
}

export async function handleAnnouncementText(client, text) {
  if (!text) return;

  for (let i = 0; i < channelIds.length; i++) {
    const channelId = channelIds[i];
    const channel = client.channels.cache.get(channelId);
    if (!channel) {
      console.error(`チャンネルが見つかりません: ${channelId}`);
      continue;
    }

    // 対応するロールIDを取得
    const roleId = roleIds[i] || '0'; // デフォルトで無効なID
    const mention = roleId !== '0' ? `<@&${roleId}>` : '@here';

    // 通常メッセージ送信
    await channel.send(`${text}\n\n${mention}`);
  }

  const match = text.match(/(\d+)月(\d+)日(\d+)時(\d+)分より「(プロセカ放送局[^」]+)」/);
  let name, utcStart, utcEnd;
  if (match) {
    const [, month, day, hour, minute, title] = match;
    name = title; // イベント名
    const year = new Date().getFullYear();
    const startDate = new Date(Date.UTC(year, parseInt(month) - 1, parseInt(day), parseInt(hour) - 9, parseInt(minute)));
    utcStart = startDate.toISOString();
    const endDate = new Date(startDate.getTime() + 60 * 60 * 1000);
    utcEnd = endDate.toISOString();

    for (let i = 0; i < guildIds.length; i++) {
      const guildId = guildIds[i];
      if (client.guilds.cache.has(guildId)) {
        const guild = await client.guilds.fetch(guildId);
        const eventChannelId = eventChannelIds[i];
        if (!eventChannelId) {
          console.warn(`⚠️ GUILD_ID=${guildId} に対応するEVENT_CHANNEL_IDが見つかりません。スキップします。`);
          continue;
        }
        const event = await guild.scheduledEvents.create({
          name,
          scheduledStartTime: utcStart,
          scheduledEndTime: utcEnd,
          privacyLevel: GuildScheduledEventPrivacyLevel.GuildOnly,
          entityType: GuildScheduledEventEntityType.Voice,
          channel: eventChannelId,
          description: '「プロセカ放送局」の生配信イベントです。',
        });

        const channelId = channelIds[i];
        const channel = client.channels.cache.get(channelId);
        if (channel) {
          const roleId = roleIds[i] || '0';
          const mention = roleId !== '0' ? `<@&${roleId}>` : '@here';
          await channel.send(`📢 Discordイベントを作成しました！\n${event.url}\n\n${mention}`);
        }

        console.log(`✅ Discordイベント「${name}」を作成しました。`);
      }
    }
  }

  // イベント開催で特定ロールをリセット
  const eventMatch = text.match(/イベント「(.+?)」開催！/);
  if (eventMatch) {
    const eventName = eventMatch[1];

    const guild = await client.guilds.fetch(spoilerGuildId);
    const spoilerNoticeChannel = guild.channels.cache.get(spoilerNoticeChannelId);
    const spoilerChannel = guild.channels.cache.get(spoilerChannelId);
    const role = guild.roles.cache.get(spoilerRoleId);

    if (spoilerNoticeChannel) {
      await spoilerNoticeChannel.send("ネタバレロールをリセットします");
    }

    if (role) {
      // 全メンバーを取得し、ロール所持者のみロールを剥奪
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


  // マイセカイ百景コンテスント開催で特定ロールをリセット
  const mysekai_eventMatch = text.match(/マイセカイ百景「(.+?)」開催！/);
  if (mysekai_eventMatch) {
    const mysekai_eventName = mysekai_eventMatch[1];

    const mysekai_guild = await client.guilds.fetch(mysekai_guildId);
    const mysekai_titleChannel = mysekai_guild.channels.cache.get(mysekai_titleChannelId);

    if (mysekai_titleChannel) {
      await mysekai_titleChannel.send(`--- ${mysekai_eventName} ---`);
    }
  }
}
