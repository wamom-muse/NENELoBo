// お知らせ連動アクション（投稿・放送局イベント作成）。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  GuildScheduledEventEntityType,
  GuildScheduledEventPrivacyLevel,
} from 'discord.js';
import {
  plainAnnouncementTitle,
} from './logic.js';

export function createAnnouncementActions(ctx) {
  const { client, nowFn, fetchChannel } = ctx;
  const dmToggleRow = (...args) => ctx.dmToggleRow(...args);
  const trackDmButtonMessage = (...args) => ctx.trackDmButtonMessage(...args);
  const clearDmButton = (...args) => ctx.clearDmButton(...args);

  function announcementPostText(announcement) {
    const title = plainAnnouncementTitle(announcement.title);
    return announcement.browseType === 'external' && announcement.path
      ? `[${title}](${announcement.path})`
      : title;
  }

  // ---- 連動アクション ----

  async function runAnnouncementPost(guildId, settings, announcement) {
    const channel = await fetchChannel(settings.announcement.channelId);
    if (!channel) throw new Error(`投稿先チャンネルが見つかりません: ${settings.announcement.channelId}`);
    const dmEnabled = settings.dm?.enabled !== false;
    const message = await channel.send({
      content: announcementPostText(announcement),
      components: dmEnabled ? [dmToggleRow()] : [],
      allowedMentions: { parse: [] },
    });
    if (dmEnabled) {
      await trackDmButtonMessage(
        guildId, settings.announcement.channelId, message, 'announcement');
    } else {
      await clearDmButton(guildId, settings.announcement.channelId);
    }
  }

  async function runBroadcast(guildId, settings, announcement, broadcast) {
    const jstYear = new Date(announcement.startAt + 9 * 60 * 60 * 1000)
      .getUTCFullYear();
    let startMs = Date.UTC(
      jstYear, broadcast.month - 1, broadcast.day,
      broadcast.hour - 9, broadcast.minute,
    );
    // 年末に翌年1月の放送が告知されると同年計算では約1年前になる。
    // お知らせ時刻より大きく過去なら翌年の放送として扱う
    if (startMs < announcement.startAt - 30 * 24 * 60 * 60 * 1000) {
      startMs = Date.UTC(
        jstYear + 1, broadcast.month - 1, broadcast.day,
        broadcast.hour - 9, broadcast.minute,
      );
    }
    if (startMs <= nowFn()) return null; // 過ぎた放送は作らない
    const guild = await client.guilds.fetch(guildId);
    // 作成後の投稿失敗で再試行してもイベントを重複作成しない
    const existing = await guild.scheduledEvents.fetch()
      .then((events) => [...events.values()].find((e) =>
        e.name === broadcast.name
        && e.scheduledStartTimestamp === startMs))
      .catch(() => null);
    const event = existing ?? await guild.scheduledEvents.create({
      name: broadcast.name,
      scheduledStartTime: new Date(startMs).toISOString(),
      scheduledEndTime: new Date(startMs + 60 * 60 * 1000).toISOString(),
      privacyLevel: GuildScheduledEventPrivacyLevel.GuildOnly,
      entityType: GuildScheduledEventEntityType.Voice,
      channel: settings.broadcast.voiceChannelId,
      description: '「プロセカ放送局」の生配信イベントです。',
    });
    if (settings.announcement.enabled && settings.announcement.channelId) {
      const channel = await fetchChannel(settings.announcement.channelId);
      if (channel) {
        const dmEnabled = settings.dm?.enabled !== false;
        const message = await channel.send({
          content: `📢 Discordイベントを作成しました！\n${event.url}`,
          components: dmEnabled ? [dmToggleRow()] : [],
          allowedMentions: { parse: [] },
        });
        if (dmEnabled) {
          await trackDmButtonMessage(
            guildId, settings.announcement.channelId, message, 'broadcast');
        } else {
          await clearDmButton(guildId, settings.announcement.channelId);
        }
      }
    }
    return event.url ?? null;
  }

  return { runAnnouncementPost, runBroadcast };
}
