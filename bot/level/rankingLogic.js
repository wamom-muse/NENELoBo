/**
 * ==============================================================================
 * 🏆 ランキング集計・Embed生成モジュール (rankingLogic.js)
 * ==============================================================================
 * 旧 discord-level-bot の rankingLogic.js の移植（純粋関数のみ）。
 * 定期ランキングタスクの「差分抽出」と Discord 投稿用 Embed の構築を担う。
 * ==============================================================================
 */
/**
 * ランキングcronは Asia/Tokyo（JST）基準で照合する。
 * 旧レベルBotはJSTのホストで動いていたが、NENELoBoのコンテナは
 * TZ未指定でUTCのため、ローカル時刻で照合すると投稿が9時間ずれる。
 * 日本に夏時間は無いので UTC+9 の固定オフセットで正確に表せる。
 * コンテナ全体のTZは他機能への影響が読めないため変更しない。
 */
const JST_OFFSET_MS = 9 * 60 * 60 * 1000;

/** Date を JST の年月日時分曜日へ分解する（month 1-12、dayOfWeek 0=日）。 */
export function jstParts(date) {
  const shifted = new Date(date.getTime() + JST_OFFSET_MS);
  return {
    year: shifted.getUTCFullYear(),
    month: shifted.getUTCMonth() + 1,
    date: shifted.getUTCDate(),
    dayOfWeek: shifted.getUTCDay(),
    hour: shifted.getUTCHours(),
    minute: shifted.getUTCMinutes(),
  };
}

function cronFieldMatches(value, actual) {
  return value === '*' || value === actual;
}

/** parseCron 済み設定が、指定時刻のJSTで一致するか。 */
export function cronMatchesJst(parsedCron, date) {
  if (!parsedCron) return false;
  const p = jstParts(date);
  return cronFieldMatches(parsedCron.minute, p.minute)
    && cronFieldMatches(parsedCron.hour, p.hour)
    && cronFieldMatches(parsedCron.day, p.date)
    && cronFieldMatches(parsedCron.month, p.month)
    && cronFieldMatches(parsedCron.dayOfWeek, p.dayOfWeek);
}

/**
 * 次にcronへ一致する時刻（from より後、分単位）を返す。
 * 年1回でも見つかるよう400日先まで日単位で探す。一致しなければ null。
 */
export function nextCronRunJst(parsedCron, from) {
  if (!parsedCron) return null;
  const startMinuteMs = Math.floor(from.getTime() / 60000) * 60000 + 60000;
  for (let dayOffset = 0; dayOffset <= 400; dayOffset += 1) {
    const dayStartMs = startMinuteMs + dayOffset * 24 * 60 * 60 * 1000;
    // その日のJST日付が day/month/dayOfWeek に合うか先に見る
    const dayParts = jstParts(new Date(dayStartMs));
    // 日をまたぐ候補は翌日側の周回で拾うため、ここでは開始日の
    // 日付で判定し、時刻候補は同日JSTの範囲に限る
    const jstMidnightMs = Date.UTC(
      dayParts.year, dayParts.month - 1, dayParts.date) - JST_OFFSET_MS;
    const probe = jstParts(new Date(jstMidnightMs));
    if (!cronFieldMatches(parsedCron.day, probe.date)
        || !cronFieldMatches(parsedCron.month, probe.month)
        || !cronFieldMatches(parsedCron.dayOfWeek, probe.dayOfWeek)) {
      continue;
    }
    for (let minuteOfDay = 0; minuteOfDay < 24 * 60; minuteOfDay += 1) {
      const hour = Math.floor(minuteOfDay / 60);
      const minute = minuteOfDay % 60;
      if (!cronFieldMatches(parsedCron.hour, hour)
          || !cronFieldMatches(parsedCron.minute, minute)) {
        continue;
      }
      const candidateMs = jstMidnightMs + minuteOfDay * 60000;
      if (candidateMs >= startMinuteMs) return new Date(candidateMs);
    }
  }
  return null;
}

/** ランキング設定（または id/table/title 文字列）が年間かどうか。 */
export function isYearlyRanking(cfgOrName) {
  const name = typeof cfgOrName === 'string'
    ? cfgOrName
    : [cfgOrName?.id, cfgOrName?.table, cfgOrName?.title]
      .filter(Boolean).join(' ');
  const lower = String(name || '').toLowerCase();
  return lower.includes('yearly') || lower.includes('annual')
    || lower.includes('年間');
}

/**
 * ランキング種別（daily / weekly / monthly / yearly / null）。
 * 新曲チャレンジ部門は月間・年間だけに登場させる判定に使う。
 */
export function rankingPeriodKind(cfgOrName) {
  const name = typeof cfgOrName === 'string'
    ? cfgOrName
    : [cfgOrName?.id, cfgOrName?.table, cfgOrName?.title]
      .filter(Boolean).join(' ');
  const lower = String(name || '').toLowerCase();
  if (lower.includes('yearly') || lower.includes('annual')
    || lower.includes('年間')) return 'yearly';
  if (lower.includes('monthly') || lower.includes('month')
    || lower.includes('月間')) return 'monthly';
  if (lower.includes('weekly') || lower.includes('week')
    || lower.includes('週間')) return 'weekly';
  if (lower.includes('daily') || lower.includes('day')
    || lower.includes('日間')) return 'daily';
  return null;
}

/**
 * 新曲チャレンジ部門の集計（純粋関数）。
 * 付与記録 [{ user_id, xp }] をユーザーごとに合計し、
 * 獲得EXP順に上位を返す。同点は user_id 順で安定させる。
 */
export function aggregateNewSongRanking(grants, { limit = 5 } = {}) {
  const byUser = new Map();
  for (const grant of grants ?? []) {
    const userId = grant?.user_id ? String(grant.user_id) : '';
    const xp = Number(grant?.xp);
    if (!userId || !Number.isFinite(xp) || xp <= 0) continue;
    byUser.set(userId, (byUser.get(userId) ?? 0) + xp);
  }
  return [...byUser.entries()]
    .map(([user_id, xp]) => ({ user_id, xp }))
    .sort((a, b) => b.xp - a.xp || a.user_id.localeCompare(b.user_id))
    .slice(0, limit);
}

export function aggregateRanking(currentSnap, lastCache, { limit = 5 } = {}) {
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

  // 3. 各カテゴリーでソートして上位を抽出（通常5名、年間豪華版は10名）
  // ※増加量が 0 のユーザーはランキングから除外するフィルターを適用
  const topText = [...results].filter((r) => r.diffT > 0).sort((a, b) => b.diffT - a.diffT).slice(0, limit);
  const topVoice = [...results].filter((r) => r.diffV > 0).sort((a, b) => b.diffV - a.diffV).slice(0, limit);
  const topTotal = [...results].filter((r) => r.diffTotal > 0).sort((a, b) => b.diffTotal - a.diffTotal).slice(0, limit);

  // 年間豪華版の冒頭表示用: サーバー全体の増加合計と参加人数
  const totalDiff = results.reduce((sum, r) => sum + r.diffTotal, 0);
  const participantCount = results.filter((r) => r.diffTotal > 0).length;

  return { topText, topVoice, topTotal, totalDiff, participantCount };
}

/**
 * Discord投稿用の埋め込み（Embed）を生成する。
 * options.deluxe（年間豪華版）では上位10名・メダル・MVP・全体合計を
 * 金色Embedで表示する。他種別は従来通り上位5名の通常表示。
 * 文字数は10名×4部門でも field 1024字・合計6000字に収まる
 * （メンション約22字＋増加量で1行約45字、部門あたり約450字）。
 */
export function buildRankingEmbed(title, data, labelingTop = null, options = {}) {
  const { topText, topVoice, topTotal } = data;
  const deluxe = Boolean(options.deluxe);
  const medals = ['🥇', '🥈', '🥉'];
  const rankPrefix = (i) => (deluxe && medals[i] ? medals[i] : `**${i + 1}.**`);

  const formatList = (list, type) => {
    if (list.length === 0) return '［該当者なし］';
    return list.map((item, i) => {
      const field = type === 'text' ? 'diffT' : (type === 'voice' ? 'diffV' : 'diffTotal');
      // サーバー内での表示名取得を試みる（非同期処理は呼び出し側で行うため、ここではIDを表示）
      return `${rankPrefix(i)} <@${item.user_id}> : **+${item[field].toLocaleString()} XP**`;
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
          `${rankPrefix(i)} <@${item.user_id}> : **${item.count.toLocaleString()}件**`,
        ).join('\n'),
      inline: false,
    });
  }
  // 新曲チャレンジ部門（月間・年間だけ呼び出し側が渡す）
  if (Array.isArray(options.newSongTop)) {
    const newSongTop = options.newSongTop;
    fields.push({
      name: '🎵 新曲チャレンジ部門',
      value: newSongTop.length === 0
        ? '［該当者なし］'
        : newSongTop.map((item, i) =>
          `${rankPrefix(i)} <@${item.user_id}> : **+${item.xp.toLocaleString()} XP**`,
        ).join('\n'),
      inline: false,
    });
  }

  if (!deluxe) {
    return {
      title: `🏆 ${title} 増加量ランキング`,
      color: 0x00AE86,
      fields,
      timestamp: new Date(),
    };
  }

  const announcedAt = options.announcedAt instanceof Date
    ? options.announcedAt : new Date();
  const year = options.year ?? jstParts(announcedAt).year;
  const totalDiff = data.totalDiff
    ?? topTotal.reduce((sum, r) => sum + r.diffTotal, 0);
  const participantCount = data.participantCount ?? topTotal.length;
  const mvp = topTotal[0];
  const description = [
    mvp
      ? `## 👑 MVP <@${mvp.user_id}>\n**+${mvp.diffTotal.toLocaleString()} XP**`
      : '## 👑 MVP ［該当者なし］',
    '',
    `📊 サーバー全体の年間増加量: **+${totalDiff.toLocaleString()} XP**`
      + `（参加 ${participantCount.toLocaleString()}人）`,
  ].join('\n');

  return {
    title: `👑 ${year}年 年間増加量ランキング`,
    description,
    color: 0xFFD700,
    fields,
    footer: { text: '今年もお疲れさま！来年もよろしくね' },
    timestamp: announcedAt,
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
