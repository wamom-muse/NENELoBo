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
export function buildRankingEmbed(title, data) {
  const { topText, topVoice, topTotal } = data;

  const formatList = (list, type) => {
    if (list.length === 0) return '［該当者なし］';
    return list.map((item, i) => {
      const field = type === 'text' ? 'diffT' : (type === 'voice' ? 'diffV' : 'diffTotal');
      // サーバー内での表示名取得を試みる（非同期処理は呼び出し側で行うため、ここではIDを表示）
      return `**${i + 1}.** <@${item.user_id}> : **+${item[field].toLocaleString()} XP**`;
    }).join('\n');
  };

  return {
    title: `🏆 ${title} 増加量ランキング`,
    color: 0x00AE86,
    fields: [
      { name: '💬 テキスト部門', value: formatList(topText, 'text'), inline: false },
      { name: '🎙️ ボイス部門', value: formatList(topVoice, 'voice'), inline: false },
      { name: '✨ 総合増加量部門', value: formatList(topTotal, 'total'), inline: false },
    ],
    timestamp: new Date(),
  };
}
