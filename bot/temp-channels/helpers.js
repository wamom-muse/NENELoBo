// 一時チャンネル機能の共通ヘルパー。
// service.js から挙動不変で切り出したモジュール。
import { PermissionFlagsBits } from 'discord.js';

const P = PermissionFlagsBits;

// 聞き専テキストで参加者に許可する権限（access / voice-rooms 共用）
export const TEXT_ACCESS_FLAGS = [
  P.ViewChannel,
  P.SendMessages,
  P.ReadMessageHistory,
  P.AttachFiles,
  P.EmbedLinks,
];

export function collectionValues(collection) {
  if (!collection) return [];
  if (Array.isArray(collection)) return collection;
  if (typeof collection.values === 'function') return [...collection.values()];
  return [];
}

export function humanMembers(channel) {
  return collectionValues(channel?.members).filter((member) => !member.user?.bot);
}

export function hasRole(member, roleId) {
  if (!member || !roleId) return false;
  const cache = member.roles?.cache;
  if (cache && typeof cache.has === 'function') return cache.has(roleId);
  return false;
}

export function isChannelAdmin(member) {
  return Boolean(
    member?.permissions?.has?.(P.Administrator) ||
      member?.permissions?.has?.(P.ManageChannels),
  );
}

export function memberLabel(member) {
  return member?.displayName || member?.user?.username || member?.id || '不明';
}
