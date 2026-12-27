// お知らせ連動・新曲ランキングの純粋ロジック。
// Discord / ファイル / HTTP には依存せず、単体テストで仕様を固定する。

export const DIFFICULTIES = [
  'EASY', 'NORMAL', 'HARD', 'EXPERT', 'MASTER', 'APPEND',
];

export const DIFFICULTY_SHORT = {
  EASY: 'E',
  NORMAL: 'N',
  HARD: 'H',
  EXPERT: 'EX',
  MASTER: 'M',
  APPEND: 'APD',
};

export const ACTION_KEYS = [
  'announcement', 'dm', 'broadcast', 'spoiler', 'mysekai', 'ranking',
];

export const ACTION_LABELS = {
  announcement: 'お知らせ投稿',
  dm: 'お知らせDM通知',
  broadcast: '放送局Discordイベント作成',
  spoiler: 'ネタバレ自動更新',
  mysekai: 'マイセカイ区切り投稿',
  ranking: '新曲ランキング',
};

const COUNT_KEYS = ['perfect', 'great', 'good', 'bad', 'miss'];
const JST_OFFSET_MS = 9 * 60 * 60 * 1000;

// ---- お知らせタイトルの解析 ----

/** external お知らせの Markdown リンク表記を素のタイトルへ戻す。 */
export function plainAnnouncementTitle(title) {
  const text = String(title ?? '').trim();
  const m = /^\[(.+)\]\((https?:\/\/[^)]+)\)$/.exec(text);
  return m ? m[1].trim() : text;
}

/**
 * 楽曲「{任意の文字列}」追加！ から曲名を取り出す。
 * 曲名自体に「」を含む場合に備え、最後の 」追加！ までを曲名とする。
 */
export function parseSongAnnouncementTitle(title) {
  const text = plainAnnouncementTitle(title);
  const m = /^楽曲「(.+)」追加！$/.exec(text);
  if (!m) return null;
  const songTitle = m[1].trim();
  return songTitle ? songTitle : null;
}

export function parseBroadcastTitle(title) {
  const text = plainAnnouncementTitle(title);
  const m = /(\d+)月(\d+)日(\d+)時(\d+)分より「(プロセカ放送局[^」]+)」/.exec(text);
  if (!m) return null;
  return {
    month: Number(m[1]),
    day: Number(m[2]),
    hour: Number(m[3]),
    minute: Number(m[4]),
    name: m[5],
  };
}

export function parseEventTitle(title) {
  const m = /イベント「(.+?)」開催！/.exec(plainAnnouncementTitle(title));
  return m ? m[1] : null;
}

export function parseMysekaiTitle(title) {
  const m = /マイセカイ百景「(.+?)」開催！/.exec(plainAnnouncementTitle(title));
  return m ? m[1] : null;
}

// ---- 期間 ----

/**
 * 楽曲公開時刻を開始とし、開始日（JST）から数えて7日目の
 * 23:59:59.999 JST までを開催期間とする。
 */
export function rankingPeriod(publishedAtMs) {
  const startMs = Number(publishedAtMs);
  if (!Number.isFinite(startMs) || startMs <= 0) return null;
  const jst = new Date(startMs + JST_OFFSET_MS);
  const endMs = Date.UTC(
    jst.getUTCFullYear(),
    jst.getUTCMonth(),
    jst.getUTCDate() + 6,
    23, 59, 59, 999,
  ) - JST_OFFSET_MS;
  return { startMs, endMs };
}

export function formatJst(ms) {
  const d = new Date(Number(ms) + JST_OFFSET_MS);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getUTCFullYear()}/${pad(d.getUTCMonth() + 1)}/${pad(d.getUTCDate())} `
    + `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

// ---- 点数 ----

/** 既存の101%式。AP は 101.0000% になる。 */
export function achievementRate(counts, totalNotes) {
  const total = Number(totalNotes);
  if (!Number.isFinite(total) || total <= 0) return null;
  const perfect = Number(counts?.perfect);
  const great = Number(counts?.great);
  const good = Number(counts?.good);
  if (![perfect, great, good].every(Number.isFinite)) return null;
  return ((perfect * 100 + great * 75 + good * 50) / (total * 100)) * 101;
}

export function isAp(counts, totalNotes) {
  return Number(counts?.perfect) === Number(totalNotes)
    && COUNT_KEYS.slice(1).every((k) => Number(counts?.[k]) === 0);
}

export function isFc(counts) {
  return Number(counts?.bad) === 0 && Number(counts?.miss) === 0;
}

/** 難易度1つ分の点数。達成率 + AP 2点 / APでないFC 1点。 */
export function difficultyPoints(counts, totalNotes) {
  const rate = achievementRate(counts, totalNotes);
  if (rate == null) return null;
  const ap = isAp(counts, totalNotes);
  const fc = isFc(counts);
  return {
    rate,
    ap,
    fc,
    points: rate + (ap ? 2 : fc ? 1 : 0),
  };
}

export function maxPoints(difficultyCount) {
  return difficultyCount * 103;
}

// ---- エントリー判定と集計 ----

function toMs(value) {
  if (typeof value === 'number') return value;
  const ms = Date.parse(value ?? '');
  return Number.isFinite(ms) ? ms : null;
}

/**
 * エントリに紐付く投稿記録（現在＋履歴）から、ランキング対象に
 * 一致する最も早い記録を選ぶ。同じ画像の再投稿で記録が最新へ
 * 上書きされても、期間内の最初の投稿で判定できるようにするため。
 */
export function effectiveRecord(entry, ranking) {
  const records = Array.isArray(entry?.records) && entry.records.length
    ? entry.records
    : [entry];
  const matched = [];
  for (const record of records) {
    if (!record || record.bot === 'mini') continue;
    const postedMs = toMs(record.posted_at ?? record.postedAt);
    if (postedMs == null) continue;
    if (postedMs < ranking.startMs || postedMs > ranking.endMs) continue;
    if (String(record.channel_id ?? '') !== String(ranking.channelId)) continue;
    // 旧記録は guild_id が欠けることがある。チャンネル一致を正とし、
    // guild_id がある場合だけ不一致を弾く。
    if (record.guild_id && String(record.guild_id) !== String(ranking.guildId)) {
      continue;
    }
    if (!record.author_id) continue;
    matched.push({ ...record, postedMs });
  }
  matched.sort((a, b) => a.postedMs - b.postedMs);
  return matched[0] ?? null;
}

function isExcluded(entry, record, exclusions) {
  if (!exclusions) return false;
  const keys = exclusions.keys ?? [];
  const messageIds = exclusions.messageIds ?? [];
  if (entry?.key && keys.includes(entry.key)) return true;
  const ids = [
    record?.original_message_id,
    record?.message_id,
    entry?.original_message_id,
    entry?.message_id,
  ].filter(Boolean).map(String);
  return ids.some((id) => messageIds.map(String).includes(id));
}

/**
 * dashboard 統一エントリ1件をランキング候補へ変換する。
 * 対象外なら null。対象形式はソロ / メドレー内のソロのみで、
 * 対戦リザルトも1人結果として solo / medley に現れる。
 */
export function rankingCandidate(entry, ranking, exclusions = null) {
  if (!entry || !['solo', 'medley'].includes(entry.kind)) return null;
  if (!Array.isArray(entry.players) || entry.players.length !== 1) return null;
  if (entry.song_title !== ranking.songTitle) return null;
  const record = effectiveRecord(entry, ranking);
  if (!record) return null;
  if (isExcluded(entry, record, exclusions)) return null;

  const player = entry.players[0];
  const difficulty = String(player?.difficulty ?? '').toUpperCase();
  const diffInfo = ranking.difficulties?.[difficulty];
  if (!diffInfo || !Number.isInteger(diffInfo.totalNotes)) return null;

  const counts = {};
  for (const key of COUNT_KEYS) {
    const value = player?.[key];
    if (!Number.isInteger(value) || value < 0) return null;
    counts[key] = value;
  }
  const total = COUNT_KEYS.reduce((sum, k) => sum + counts[k], 0);
  if (total !== diffInfo.totalNotes) return null;

  const scored = difficultyPoints(counts, diffInfo.totalNotes);
  if (!scored) return null;
  return {
    key: entry.key ?? null,
    imageName: entry.image_name ?? null,
    userId: String(record.author_id),
    difficulty,
    counts,
    ...scored,
    postedMs: record.postedMs,
    originalMessageId: record.original_message_id ?? null,
    messageId: record.message_id ?? null,
  };
}

/**
 * 候補をユーザー×難易度の自己ベストへ畳み、順位付けする。
 * 同点は同順位（dense ranking）で、到達順に並べる。
 * 全難易度APは満点なので全員1位になり、達成順に積み上がる。
 */
export function aggregateRanking(entries, ranking, exclusions = null) {
  const seenImages = new Set();
  const byUser = new Map();

  const candidates = (entries ?? [])
    .map((entry) => rankingCandidate(entry, ranking, exclusions))
    .filter(Boolean)
    .sort((a, b) => a.postedMs - b.postedMs);

  for (const candidate of candidates) {
    const dedupeKey = candidate.imageName || candidate.key;
    if (dedupeKey) {
      if (seenImages.has(dedupeKey)) continue;
      seenImages.add(dedupeKey);
    }
    let user = byUser.get(candidate.userId);
    if (!user) {
      user = { userId: candidate.userId, best: {} };
      byUser.set(candidate.userId, user);
    }
    const current = user.best[candidate.difficulty];
    if (!current || candidate.points > current.points + 1e-9) {
      user.best[candidate.difficulty] = candidate;
    }
    // 同点の自己ベストは早い投稿を残す（到達順を安定させる）
  }

  const rows = [...byUser.values()].map((user) => {
    const bestList = Object.values(user.best);
    const points = bestList.reduce((sum, c) => sum + c.points, 0);
    return {
      userId: user.userId,
      best: user.best,
      points,
      apCount: bestList.filter((c) => c.ap).length,
      fcCount: bestList.filter((c) => c.fc && !c.ap).length,
      postedCount: bestList.length,
      reachedMs: Math.max(...bestList.map((c) => c.postedMs)),
    };
  });

  rows.sort((a, b) => {
    if (Math.abs(b.points - a.points) > 1e-9) return b.points - a.points;
    if (a.reachedMs !== b.reachedMs) return a.reachedMs - b.reachedMs;
    return a.userId.localeCompare(b.userId);
  });

  let rank = 0;
  let previousPoints = null;
  for (const row of rows) {
    if (previousPoints == null || Math.abs(row.points - previousPoints) > 1e-9) {
      rank += 1;
      previousPoints = row.points;
    }
    row.rank = rank;
  }
  return rows;
}

// ---- 表示 ----

function breakdownText(row, ranking) {
  return DIFFICULTIES
    .filter((d) => ranking.difficulties?.[d])
    .map((d) => {
      const best = row.best[d];
      const label = DIFFICULTY_SHORT[d];
      if (!best) return `${label}:—`;
      if (best.ap) return `${label}:AP`;
      if (best.fc) return `${label}:FC`;
      return `${label}:${best.rate.toFixed(1)}`;
    })
    .join(' ');
}

/**
 * ランキング投稿の本文。Discord の2000文字制限に収めるため
 * 上位20人まで表示し、残りは人数だけ示す。
 */
export function formatRankingMessage(ranking, rows, phase = 'active') {
  const difficultyCount = DIFFICULTIES
    .filter((d) => ranking.difficulties?.[d]).length;
  const deadline = `${formatJst(ranking.endMs)} JST`;
  const lines = [];
  if (phase === 'final') {
    lines.push(`🏁 新曲ランキング終了「${ranking.songTitle}」`);
  } else if (phase === 'reminder') {
    lines.push(`⏰ 新曲ランキング残り1日「${ranking.songTitle}」`);
  } else {
    lines.push(`🎵 新曲ランキング開催「${ranking.songTitle}」`);
  }
  lines.push(
    phase === 'final'
      ? `期限 ${deadline} までの最終結果だよ。`
      : `${deadline} までに、このチャンネルへ「${ranking.songTitle}」のリザルトを投稿しよう！`,
  );
  lines.push(
    `難易度ごとの自己ベスト達成率の合計＋AP×2点＋FC×1点（${maxPoints(difficultyCount)}点満点）。`
    + 'ソロ・メドレー内のソロ・対戦リザルトが対象で、全難易度APは全員1位だよ。',
  );
  lines.push('');
  if (!rows.length) {
    lines.push('まだエントリーがないよ。最初の投稿を待ってるね。');
  } else {
    for (const row of rows.slice(0, 20)) {
      lines.push(
        `${row.rank}位 <@${row.userId}> ${row.points.toFixed(2)}点`
        + `（AP×${row.apCount} FC×${row.fcCount}） ${breakdownText(row, ranking)}`,
      );
    }
    if (rows.length > 20) {
      lines.push(`…ほか${rows.length - 20}人`);
    }
  }
  let text = lines.join('\n');
  if (text.length > 1950) {
    text = `${text.slice(0, 1940)}\n…`;
  }
  return text;
}

// ---- ランキングボード集約 ----

export function difficultyCountOf(ranking) {
  return DIFFICULTIES.filter((d) => ranking.difficulties?.[d]).length;
}

export function allApCount(rows, ranking) {
  const count = difficultyCountOf(ranking);
  return (rows ?? []).filter((row) => row.apCount >= count).length;
}

/**
 * 開催中ランキング群からボード描画 payload を作る。
 * items: [{ ranking, rows }]、displayNames: Map<userId, string>
 * 期限の近い順に最大8曲、1曲だけなら上位10人、複数曲なら各上位3人。
 */
export function buildBoardPayload(items, displayNames = new Map()) {
  const sorted = [...(items ?? [])]
    .sort((a, b) => a.ranking.endMs - b.ranking.endMs
      || a.ranking.songTitle.localeCompare(b.ranking.songTitle));
  const shown = sorted.slice(0, 8);
  const rowLimit = shown.length <= 1 ? 10 : 3;
  return {
    type: 'ranking-board',
    omitted_songs: Math.max(0, sorted.length - shown.length),
    songs: shown.map(({ ranking, rows }) => ({
      title: ranking.songTitle,
      deadline: `${formatJst(ranking.endMs)} JST`,
      participants: rows.length,
      all_ap_count: allApCount(rows, ranking),
      max_points: maxPoints(difficultyCountOf(ranking)),
      jacket: ranking.jacket ?? null,
      rows: rows.slice(0, rowLimit).map((row) => ({
        rank: row.rank,
        name: displayNames.get(row.userId) ?? '参加者',
        points: Number(row.points.toFixed(2)),
        ap_count: row.apCount,
        fc_count: row.fcCount,
        breakdown: breakdownText(row, ranking),
      })),
    })),
  };
}

/** ボード投稿本文（画像ありの短い版）。 */
export function formatBoardContent(items) {
  const sorted = [...(items ?? [])]
    .sort((a, b) => a.ranking.endMs - b.ranking.endMs);
  if (!sorted.length) {
    return '🎵 新曲ランキングボード\n'
      + '開催中のランキングはないよ。新曲が追加されたら、'
      + 'このチャンネルへリザルトを投稿しよう！';
  }
  const next = sorted[0].ranking;
  return `🎵 新曲ランキングボード（開催中${sorted.length}曲）\n`
    + `次の期限は「${next.songTitle}」${formatJst(next.endMs)} JST だよ。\n`
    + 'あとこれを投稿しよう！ このチャンネルへ対象曲のリザルトを投稿すると'
    + '自動でエントリーされるよ（ソロ・メドレー内のソロ・対戦リザルト）。';
}

/** 画像描画に失敗したときのテキスト版ボード。 */
export function formatBoardFallback(items) {
  const sorted = [...(items ?? [])]
    .sort((a, b) => a.ranking.endMs - b.ranking.endMs);
  if (!sorted.length) return formatBoardContent(items);
  const lines = [formatBoardContent(items), ''];
  const rowLimit = sorted.length <= 1 ? 10 : 3;
  for (const { ranking, rows } of sorted.slice(0, 8)) {
    lines.push(
      `「${ranking.songTitle}」期限 ${formatJst(ranking.endMs)} JST`
      + `／参加者${rows.length}人／全AP ${allApCount(rows, ranking)}人`,
    );
    if (!rows.length) {
      lines.push('　まだエントリーがないよ。');
    }
    for (const row of rows.slice(0, rowLimit)) {
      lines.push(
        `　${row.rank}位 <@${row.userId}> ${row.points.toFixed(2)}点`
        + `（AP×${row.apCount} FC×${row.fcCount}）`,
      );
    }
  }
  if (sorted.length > 8) lines.push(`…ほか${sorted.length - 8}曲開催中`);
  let text = lines.join('\n');
  if (text.length > 1950) text = `${text.slice(0, 1940)}\n…`;
  return text;
}

/** ボード添付画像の alt text（要約）。 */
export function boardDescription(items) {
  const sorted = [...(items ?? [])]
    .sort((a, b) => a.ranking.endMs - b.ranking.endMs);
  if (!sorted.length) return '新曲ランキングボード: 開催中のランキングはありません';
  const parts = sorted.slice(0, 8).map(({ ranking, rows }) => {
    const top = rows[0]
      ? `1位${rows[0].points.toFixed(2)}点`
      : 'エントリーなし';
    return `「${ranking.songTitle}」期限${formatJst(ranking.endMs)} JST `
      + `参加者${rows.length}人 全AP ${allApCount(rows, ranking)}人 ${top}`;
  });
  let text = `新曲ランキングボード: ${parts.join(' / ')}`;
  if (sorted.length > 8) text += ` / ほか${sorted.length - 8}曲`;
  return text.length > 1024 ? `${text.slice(0, 1023)}…` : text;
}

/** 新曲開始の短い通知（複数曲同時開始は1投稿へ集約）。 */
export function formatStartNotice(rankings, boardUrl = null) {
  const lines = rankings.map((ranking) => (
    `🎵 新曲「${ranking.songTitle}」追加！ `
    + `${formatJst(ranking.endMs)} JST までに、このチャンネルへ`
    + 'リザルトを投稿しよう！'
  ));
  lines.push(
    '難易度ごとの自己ベスト達成率の合計＋AP×2点＋FC×1点で競うよ。'
    + '全難易度APは全員1位だよ。',
  );
  if (boardUrl) lines.push(`現在の順位はこちら: ${boardUrl}`);
  return lines.join('\n');
}

/** 残り1日リマインド（同期限の複数曲は1投稿へ集約）。 */
export function formatReminderNotice(rankings, boardUrl = null) {
  const lines = rankings.map((ranking) => (
    `⏰ 「${ranking.songTitle}」のランキングは残り1日だよ`
    + `（期限 ${formatJst(ranking.endMs)} JST）。`
  ));
  lines.push('あとこれを投稿しよう！ このチャンネルへリザルトを投稿してね。');
  if (boardUrl) lines.push(`現在の順位はこちら: ${boardUrl}`);
  return lines.join('\n');
}

/** 「自分の順位」ボタンへの本人だけの返信。 */
export function formatMyRank(items, userId) {
  const sorted = [...(items ?? [])]
    .sort((a, b) => a.ranking.endMs - b.ranking.endMs);
  if (!sorted.length) return '開催中のランキングはないよ。';
  const lines = ['🎵 あなたの順位'];
  for (const { ranking, rows } of sorted) {
    const row = rows.find((r) => r.userId === String(userId));
    if (!row) {
      lines.push(
        `「${ranking.songTitle}」: 未参加だよ。`
        + `${formatJst(ranking.endMs)} JST までにリザルトを投稿しよう！`,
      );
      continue;
    }
    const missing = DIFFICULTIES
      .filter((d) => ranking.difficulties?.[d] && !row.best[d]);
    lines.push(
      `「${ranking.songTitle}」: ${row.rank}位 ${row.points.toFixed(2)}点`
      + `（AP×${row.apCount} FC×${row.fcCount}） ${breakdownText(row, ranking)}`
      + (missing.length ? `／未投稿: ${missing.join(', ')}` : '／全難易度投稿済み'),
    );
  }
  let text = lines.join('\n');
  if (text.length > 1950) text = `${text.slice(0, 1940)}\n…`;
  return text;
}
