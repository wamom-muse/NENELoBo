/**
 * ==============================================================================
 * 🏆 ランキング集計・Embed生成モジュール (rankingLogic.js)
 * ==============================================================================
 * 旧 discord-level-bot の rankingLogic.js の移植（純粋関数のみ）。
 * 定期ランキングタスクの「差分抽出」と Discord 投稿用 Embed の構築を担う。
 * ==============================================================================
 */
export function aggregateRanking(currentSnap, lastCache) {
  // 1. 前回値を高速に検索するためのMap化
  const lastMap = new Map();
  lastCache.forEach((u) => lastMap.set(u.user_id, u));

  // 2. 増加量の算出
  const results = currentSnap.map((curr) => {
    const last = lastMap.get(curr.user_id) || { last_t_xp: 0, last_v_xp: 0 };

    const diffT = Math.max(0, curr.t_xp - last.last_t_xp);
    const diffV = Math.max(0, curr.v_xp - last.last_v_xp);
    const diffTotal = diffT + diffV;

    return {
      user_id: curr.user_id,
      diffT,
      diffV,
      diffTotal,
      currentTXp: curr.t_xp,
      currentVXp: curr.v_xp,
    };
  });

  // 3. 各カテゴリーでソートして上位5名を抽出
  // ※増加量が 0 のユーザーはランキングから除外するフィルターを適用
  const topText = [...results].filter((r) => r.diffT > 0).sort((a, b) => b.diffT - a.diffT).slice(0, 5);
  const topVoice = [...results].filter((r) => r.diffV > 0).sort((a, b) => b.diffV - a.diffV).slice(0, 5);
  const topTotal = [...results].filter((r) => r.diffTotal > 0).sort((a, b) => b.diffTotal - a.diffTotal).slice(0, 5);

  return { topText, topVoice, topTotal };
}

/**
 * Discord投稿用の埋め込み（Embed）を生成する
 */
export function buildRankingEmbed(title, data, labelingTop = null) {
  const { topText, topVoice, topTotal } = data;

  const formatList = (list, type) => {
    if (list.length === 0) return '［該当者なし］';
    return list.map((item, i) => {
      const field = type === 'text' ? 'diffT' : (type === 'voice' ? 'diffV' : 'diffTotal');
      // サーバー内での表示名取得を試みる（非同期処理は呼び出し側で行うため、ここではIDを表示）
      return `**${i + 1}.** <@${item.user_id}> : **+${item[field].toLocaleString()} XP**`;
    }).join('\n');
  };

  const fields = [
    { name: '💬 テキスト部門', value: formatList(topText, 'text'), inline: false },
    { name: '🎙️ ボイス部門', value: formatList(topVoice, 'voice'), inline: false },
    { name: '✨ 総合増加量部門', value: formatList(topTotal, 'total'), inline: false },
  ];
  if (Array.isArray(labelingTop)) {
    fields.push({
      name: '🏷️ ラベリング部門',
      value: labelingTop.length === 0
        ? '［該当者なし］'
        : labelingTop.map((item, i) =>
          `**${i + 1}.** <@${item.user_id}> : **${item.count.toLocaleString()}件**`,
        ).join('\n'),
      inline: false,
    });
  }

  return {
    title: `🏆 ${title} 増加量ランキング`,
    color: 0x00AE86,
    fields,
    timestamp: new Date(),
  };
}

/**
 * ラベリング部門の集計期間（日数）をランキング種別から決める。
 * 前回発表時刻が記録されていない初回だけ使う遡及窓。
 */
export function labelingWindowDays(tableOrId) {
  const name = String(tableOrId || '').toLowerCase();
  if (name.includes('daily') || name.includes('day')) return 1;
  if (name.includes('weekly') || name.includes('week')) return 7;
  if (name.includes('monthly') || name.includes('month')) return 31;
  if (name.includes('yearly') || name.includes('year')
      || name.includes('annual')) return 366;
  return 7;
}

/** 監査ログ（JSONL）をパースする。壊れた行は読み飛ばす。 */
export function parseAuditLog(text) {
  const records = [];
  for (const line of String(text || '').split('\n')) {
    if (!line.trim()) continue;
    try {
      const record = JSON.parse(line);
      if (record && typeof record === 'object') records.push(record);
    } catch {
      // 壊れた行は無視する（発表自体は止めない）
    }
  }
  return records;
}

/**
 * ラベリング部門の集計（純粋関数）。
 *
 * 監査ログの label_save のみを対象に、ユーザー×画像のユニーク件数で
 * 数える（同じ画像の繰り返し保存で稼げない）。owner / internal の
 * 保存は除外する。期間は (since, until]。
 */
export function aggregateLabelingRanking(records, { since, until, limit = 5 } = {}) {
  const sinceMs = since instanceof Date ? since.getTime() : new Date(since).getTime();
  const untilMs = until instanceof Date ? until.getTime() : new Date(until).getTime();
  const imagesByUser = new Map();
  for (const record of records || []) {
    if (!record || record.action !== 'label_save') continue;
    if (record.role === 'owner' || record.role === 'internal') continue;
    const userId = record.user_id ? String(record.user_id) : '';
    const image = record.image ? String(record.image) : '';
    if (!userId || !image) continue;
    const atMs = new Date(record.at).getTime();
    if (!Number.isFinite(atMs) || atMs <= sinceMs || atMs > untilMs) continue;
    if (!imagesByUser.has(userId)) imagesByUser.set(userId, new Set());
    imagesByUser.get(userId).add(image);
  }
  return [...imagesByUser.entries()]
    .map(([user_id, images]) => ({ user_id, count: images.size }))
    .filter((r) => r.count > 0)
    .sort((a, b) => b.count - a.count || a.user_id.localeCompare(b.user_id))
    .slice(0, limit);
}
