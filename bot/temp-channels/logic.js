// 一時チャンネル機能の純粋ロジック（Discord オブジェクトに依存しない部分）。

/** テキストチャンネル名として使える形に整える（小文字・ハイフン区切り）。 */
export function sanitizeTextChannelName(name, fallback = 'channel') {
  const sanitized = String(name ?? '')
    .toLowerCase()
    .replace(/\s+/g, '-')
    .replace(/[^\p{L}\p{N}_-]+/gu, '')
    .replace(/-+/g, '-')
    .replace(/^[-_]+|[-_]+$/g, '')
    .slice(0, 90)
    .replace(/[-_]+$/g, '');
  return sanitized || fallback;
}

/** ボイスチャンネル名（空白や記号を残せる）を長さだけ整える。 */
export function sanitizeVoiceChannelName(name, fallback = 'ボイスチャンネル') {
  const trimmed = String(name ?? '').trim().slice(0, 100).trim();
  return trimmed || fallback;
}

/** {user} {n} などのプレースホルダを置き換える。 */
export function renderTemplate(template, vars) {
  return String(template ?? '').replace(/\{(\w+)\}/g, (match, key) =>
    key in vars ? String(vars[key]) : match,
  );
}

/**
 * overflow モードの増設チャンネル名。
 * テンプレートに {n} があればそれを使い、無ければ入口名の末尾の数字を
 * 差し替える（VC1 -> VC2）。数字が無ければ末尾に番号を付ける。
 */
export function overflowChannelName(baseName, n, template = null) {
  if (template && template.includes('{n}')) {
    return sanitizeVoiceChannelName(renderTemplate(template, { n, base: baseName }));
  }
  const base = String(baseName ?? 'VC').trim();
  if (/\d+\s*$/.test(base)) {
    return sanitizeVoiceChannelName(base.replace(/\d+\s*$/, String(n)));
  }
  return sanitizeVoiceChannelName(`${base} ${n}`);
}

/** 使用中の番号集合から、2以上の最小の空き番号を返す。 */
export function nextOverflowNumber(usedNumbers) {
  const used = new Set(usedNumbers);
  let n = 2;
  while (used.has(n)) n += 1;
  return n;
}

/** チケットチャンネル名。例: ticket-wamom-0001 */
export function ticketChannelName(prefix, username, number) {
  const safePrefix = sanitizeTextChannelName(prefix || 'ticket', 'ticket');
  const safeUser = sanitizeTextChannelName(username, 'user').slice(0, 40);
  const suffix = String(number).padStart(4, '0');
  return sanitizeTextChannelName(`${safePrefix}-${safeUser}-${suffix}`, 'ticket');
}

/** 一時VCに付ける聞き専テキストチャンネル名。 */
export function pairedTextChannelName(voiceName) {
  return sanitizeTextChannelName(`${voiceName}-chat`, 'voice-chat');
}

/**
 * チケットの記録（トランスクリプト）をプレーンテキストにする。
 * messages は古い順。添付ファイルはURLを残す（実体はDiscord側の保持期限に依存）。
 */
export function formatTranscript({ ticket, channelName, closedBy, reason, messages }) {
  const lines = [
    `チケット #${ticket.number}（#${channelName}）`,
    `作成者: ${ticket.openerTag ?? ticket.openerId} (${ticket.openerId})`,
    `作成日時: ${ticket.createdAt}`,
    `クローズ: ${closedBy?.tag ?? closedBy?.id ?? '不明'} (${closedBy?.id ?? '-'})`,
  ];
  if (reason) lines.push(`理由: ${reason}`);
  lines.push('', '---');
  for (const message of messages) {
    const time = message.createdAt instanceof Date
      ? message.createdAt.toISOString()
      : new Date(message.createdAt).toISOString();
    const author = message.authorTag ?? message.authorId ?? '不明';
    const content = (message.content ?? '').trim();
    lines.push(`[${time}] ${author}: ${content || '（本文なし）'}`);
    for (const url of message.attachmentUrls ?? []) {
      lines.push(`  添付: ${url}`);
    }
    for (const embed of message.embeds ?? []) {
      const parts = [embed.title, embed.description].filter(Boolean);
      if (parts.length) lines.push(`  埋め込み: ${parts.join(' / ')}`);
    }
  }
  return lines.join('\n') + '\n';
}
