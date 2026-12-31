// お知らせ連動・新曲チャレンジの純粋ロジック。
// Discord / ファイル / HTTP には依存せず、単体テストで仕様を固定する。
import { createHash } from 'node:crypto';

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

// イベント名。ユーザーに見える名称はここで管理する。
export const EVENT_NAME = '新曲チャレンジ';
export const REVIVAL_EVENT_NAME = '復刻チャレンジ';

// カード・ボード描画のリビジョン。描画側（python-result-calc）の
// 見た目が変わって既存投稿を描き直したいときに上げる。
// ボードの内容ハッシュとカード装飾の判定ハッシュに含めることで、
// 内容が同じでも次回更新で再描画される。
// 2: 記号フォールバックフォント（♣等の豆腐修正）
export const CARD_RENDER_REVISION = 2;

/** ランキング種別。旧stateの記録は kind 無し＝新曲として扱う。 */
export function rankingKind(ranking) {
  return ranking?.kind === 'revival' ? 'revival' : 'new';
}

export function eventNameOf(ranking) {
  return rankingKind(ranking) === 'revival'
    ? REVIVAL_EVENT_NAME : EVENT_NAME;
}

export const ACTION_KEYS = [
  'announcement', 'dm', 'broadcast', 'spoiler', 'mysekai', 'ranking',
  'revival',
];

export const ACTION_LABELS = {
  announcement: 'お知らせ投稿',
  dm: 'お知らせDM通知',
  broadcast: '放送局Discordイベント作成',
  spoiler: 'ネタバレ自動更新',
  mysekai: 'マイセカイ区切り投稿',
  ranking: EVENT_NAME,
  revival: REVIVAL_EVENT_NAME,
};

const COUNT_KEYS = ['perfect', 'great', 'good', 'bad', 'miss'];
const JST_OFFSET_MS = 9 * 60 * 60 * 1000;

/**
 * 脱退済み・未知ユーザーの表示名。ユーザーIDから安定して決まる
 * 短いハッシュ付き（ID末尾そのままは使わない）。
 * dashboard 側 best_ledger.fallback_display_name と一致させる。
 */
export function fallbackDisplayName(userId) {
  const digest = createHash('sha256')
    .update(String(userId), 'utf8')
    .digest('hex');
  return `セカイの住人#${digest.slice(0, 4)}`;
}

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

export const REVIVAL_INTERVAL_MS = 7 * 24 * 60 * 60 * 1000;

/**
 * 次回復刻の開始予定時刻。
 * 最後の新曲追加から7日後が初回で、その後に復刻が始まっていれば
 * 前回復刻開始+7日が次回。復刻開始後に新曲が来たら基準は
 * その新曲追加へ戻る（復刻自体で基準を更新しない）。
 * 最後の新曲追加が分からない間は null（勝手に始めない）。
 */
export function revivalDueMs({ lastNewSongMs, lastRevivalStartMs } = {}) {
  const lastNew = Number(lastNewSongMs);
  if (!Number.isFinite(lastNew) || lastNew <= 0) return null;
  const lastRevival = Number(lastRevivalStartMs);
  if (Number.isFinite(lastRevival) && lastRevival >= lastNew) {
    return lastRevival + REVIVAL_INTERVAL_MS;
  }
  return lastNew + REVIVAL_INTERVAL_MS;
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

/**
 * 難易度ごとの枠（満点）。譜面レベル^1.5 ÷ 4 で、難しい曲ほど
 * 満点が高くなる（正規化しない）。レベル不明なら null。
 */
export function difficultyCap(level) {
  const value = Number(level);
  if (!Number.isFinite(value) || value <= 0) return null;
  return (value ** 1.5) / 4;
}

function clamp01(value) {
  return Math.min(1, Math.max(0, value));
}

/**
 * 枠内の割合。APは100%、FCは達成率98%→75%・101%→95%の線形補間、
 * クリア（FCでない）は達成率95%→15%・101%→25%の線形補間。
 * FCで大いに戦え、クリアは戦力にならない帯設計。
 */
export function bandRatio(rate, ap, fc) {
  if (ap) return 1;
  if (fc) return 0.75 + 0.20 * clamp01((rate - 98) / 3);
  return 0.15 + 0.10 * clamp01((rate - 95) / 6);
}

/** 難易度1つ分の点数。枠（譜面レベル^1.5÷4）× 帯の割合。 */
export function difficultyPoints(counts, totalNotes, level) {
  const rate = achievementRate(counts, totalNotes);
  const cap = difficultyCap(level);
  if (rate == null || cap == null) return null;
  const ap = isAp(counts, totalNotes);
  const fc = isFc(counts);
  return {
    rate,
    ap,
    fc,
    cap,
    points: cap * bandRatio(rate, ap, fc),
  };
}

/** 曲の満点。各難易度の枠の合計（APPENDがあればその枠も加える）。 */
export function maxPoints(ranking) {
  return DIFFICULTIES.reduce((sum, d) => {
    const info = ranking?.difficulties?.[d];
    if (!info) return sum;
    return sum + (difficultyCap(info.level) ?? 0);
  }, 0);
}

/** 点数方式の説明文（投稿本文で共通に使う）。 */
export const SCORING_TEXT = '点数は譜面レベルで決まる難易度ごとの枠に、'
  + 'AP100%・FC75〜95%・クリア15〜25%を掛けた合計だよ。'
  + '全難易度APは全員1位だよ。';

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
    if (String(record.channel_id ?? '') !== String(ranking.resultChannelId ?? ranking.channelId)) continue;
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

/**
 * 判定数と難易度を確定する。難易度が不明（手入力で曲名だけ直した等）
 * でも、判定合計が総ノーツ数と一意に一致すればその難易度として扱う。
 * 難易度が入っている場合は合計不一致を救済しない（誤入力を弾く）。
 */
function resolveCountsAndDifficulty(player, ranking, rawDifficulty) {
  const counts = {};
  for (const key of COUNT_KEYS) {
    const value = player?.[key];
    if (!Number.isInteger(value) || value < 0) return null;
    counts[key] = value;
  }
  const total = COUNT_KEYS.reduce((sum, k) => sum + counts[k], 0);
  const difficulty = String(rawDifficulty ?? '').toUpperCase();
  if (DIFFICULTIES.includes(difficulty)) {
    const diffInfo = ranking.difficulties?.[difficulty];
    if (!diffInfo || diffInfo.totalNotes !== total) return null;
    return {
      counts, difficulty, totalNotes: diffInfo.totalNotes,
      level: diffInfo.level,
    };
  }
  const matched = DIFFICULTIES.filter(
    (d) => ranking.difficulties?.[d]?.totalNotes === total);
  if (matched.length !== 1) return null;
  return {
    counts, difficulty: matched[0], totalNotes: total,
    level: ranking.difficulties[matched[0]].level,
  };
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
/**
 * 創作譜面か。マーカー確定（custom_chart_confirmed）は手動で
 * officialへ付け替えても除外が解けない。手動customも除外する。
 * 総ノーツ不一致だけの suspected はここでは除外しない
 * （判定合計一致の要件で別途弾かれる）。
 */
export function isCustomChart(...holders) {
  return holders.some((h) => h && (
    h.custom_chart_confirmed === true || h.chart_type === 'custom'));
}

export function rankingCandidate(entry, ranking, exclusions = null) {
  if (!entry || !['solo', 'medley'].includes(entry.kind)) return null;
  if (isCustomChart(entry, entry.players?.[0])) return null;
  if (!Array.isArray(entry.players) || entry.players.length !== 1) return null;
  if (entry.song_title !== ranking.songTitle) return null;
  const record = effectiveRecord(entry, ranking);
  if (!record) return null;
  if (isExcluded(entry, record, exclusions)) return null;

  const player = entry.players[0];
  const resolved = resolveCountsAndDifficulty(
    player, ranking, player?.difficulty);
  if (!resolved) return null;
  const { counts, difficulty } = resolved;

  const scored = difficultyPoints(counts, resolved.totalNotes, resolved.level);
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
 * 自己ベスト台帳の行を復刻の初期順位候補へ変換する。
 * 期間開始前の記録だけを対象にし（期間中の投稿は通常集計が正）、
 * 判定合計・難易度・管理者除外を通常候補と同じ条件で検証する。
 * 台帳は旧リザルトチャンネル分も含むためチャンネルは問わない
 * （ギルドの絞り込みは dashboard 側の許可リストと参照条件が担う）。
 */
export function ledgerCandidate(row, ranking, exclusions = null) {
  if (!row || row.song_title !== ranking.songTitle) return null;
  if (row.guild_id && String(row.guild_id) !== String(ranking.guildId)) {
    return null;
  }
  if (!row.user_id) return null;
  const postedMs = toMs(row.posted_at ?? row.postedAt);
  if (postedMs == null || postedMs >= ranking.startMs) return null;
  const fakeEntry = {
    key: row.entry_key ?? null,
    original_message_id: row.original_message_id ?? null,
    message_id: row.message_id ?? null,
  };
  if (isExcluded(fakeEntry, row, exclusions)) return null;
  const resolved = resolveCountsAndDifficulty(
    row, ranking, row.difficulty);
  if (!resolved) return null;
  const scored = difficultyPoints(
    resolved.counts, resolved.totalNotes, resolved.level);
  if (!scored) return null;
  return {
    key: row.entry_key ?? null,
    imageName: row.image_name ?? null,
    userId: String(row.user_id),
    difficulty: resolved.difficulty,
    counts: resolved.counts,
    ...scored,
    postedMs,
    originalMessageId: row.original_message_id ?? null,
    messageId: row.message_id ?? null,
    fromLedger: true,
  };
}

/**
 * 候補をユーザー×難易度の自己ベストへ畳み、順位付けする。
 * 同点は同順位（dense ranking）で、到達順に並べる。
 * 全難易度APは満点なので全員1位になり、達成順に積み上がる。
 * ledgerRows を渡すと過去ベストが初期順位として入り、期間中の
 * 投稿が上回った難易度だけ更新される（悪い記録で下がらない）。
 */
export function aggregateRanking(
  entries, ranking, exclusions = null, ledgerRows = null,
) {
  const seenImages = new Set();
  const byUser = new Map();

  const candidates = [
    ...(entries ?? [])
      .map((entry) => rankingCandidate(entry, ranking, exclusions)),
    ...(ledgerRows ?? [])
      .map((row) => ledgerCandidate(row, ranking, exclusions)),
  ]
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
      user = { userId: candidate.userId, best: {}, postedDifficulties: new Set() };
      byUser.set(candidate.userId, user);
    }
    // 期間中に実際に投稿された難易度（台帳の過去ベストは除く）。
    // 新曲チャレンジEXPの付与判定に使う。自己ベストでなくても
    // 投稿自体が対象なら数える。
    if (!candidate.fromLedger) {
      user.postedDifficulties.add(candidate.difficulty);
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
      postedDifficulties: [...user.postedDifficulties],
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
      return `${label}:${best.rate.toFixed(4)}`;
    })
    .join(' ');
}

/**
 * ランキング投稿の本文。Discord の2000文字制限に収めるため
 * 上位20人まで表示し、残りは人数だけ示す。
 */
export function formatRankingMessage(ranking, rows, phase = 'active') {
  const deadline = `${formatJst(ranking.endMs)} JST`;
  const lines = [];
  if (phase === 'final') {
    lines.push(`🏁 ${eventNameOf(ranking)}終了「${ranking.songTitle}」`);
  } else if (phase === 'reminder') {
    lines.push(`⏰ ${eventNameOf(ranking)}残り1日「${ranking.songTitle}」`);
  } else {
    lines.push(`🎵 ${eventNameOf(ranking)}開催「${ranking.songTitle}」`);
  }
  lines.push(
    phase === 'final'
      ? `期限 ${deadline} までの最終結果だよ。`
      : `${deadline} までに、このチャンネルへ「${ranking.songTitle}」のリザルトを投稿しよう！`,
  );
  lines.push(
    `${SCORING_TEXT}（${maxPoints(ranking).toFixed(1)}点満点）`
    + 'ソロ・メドレー内のソロ・対戦リザルトが対象だよ。',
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
 * 積み上げ横棒グラフ用の難易度別セグメント。
 * 点数の正は集計側（difficultyPoints）に置き、描画側へは
 * 難易度ごとの獲得点数と状態だけを渡す。未投稿は points 0。
 */
export function difficultySegments(row, ranking) {
  return DIFFICULTIES
    .filter((d) => ranking.difficulties?.[d])
    .map((difficulty) => {
      const cap = difficultyCap(ranking.difficulties[difficulty].level) ?? 0;
      const best = row?.best?.[difficulty];
      if (!best) {
        return {
          difficulty, points: 0, cap: Number(cap.toFixed(2)),
          status: 'missing', rate: null,
        };
      }
      return {
        difficulty,
        points: Number(best.points.toFixed(2)),
        cap: Number(cap.toFixed(2)),
        status: best.ap ? 'ap' : best.fc ? 'fc' : 'posted',
        rate: Number(best.rate.toFixed(4)),
      };
    });
}

/**
 * ボードに表示する行の振り分け。
 * 1〜3位は大きい行（積み上げバー付き）、4〜5位は小さい行。
 * 同順位が多い場合（全APの1位が複数など）は大きい行を最大6行まで
 * 増やし、それ以上は人数要約へ回す。小さい行は最大2行。
 */
export function boardDisplayRows(rows) {
  const list = rows ?? [];
  const large = list.filter((row) => row.rank <= 3).slice(0, 6);
  const shown = new Set(large);
  const small = list
    .filter((row) => !shown.has(row) && row.rank <= 5)
    .slice(0, 2);
  return { large, small, omitted: list.length - large.length - small.length };
}

/** 期限までの残り表示。終了後は「終了」。 */
export function remainingLabel(endMs, nowMs) {
  const diff = Number(endMs) - Number(nowMs);
  if (!Number.isFinite(diff)) return '';
  if (diff < 0) return '終了';
  const hours = Math.ceil(diff / (60 * 60 * 1000));
  if (hours <= 24) return `あと${Math.max(hours, 1)}時間`;
  return `あと${Math.ceil(diff / (24 * 60 * 60 * 1000))}日`;
}

function boardRowPayload(row, ranking, displayNames, size) {
  return {
    rank: row.rank,
    name: displayNames.get(row.userId) ?? '参加者',
    points: Number(row.points.toFixed(2)),
    ap_count: row.apCount,
    fc_count: row.fcCount,
    breakdown: breakdownText(row, ranking),
    size,
    segments: difficultySegments(row, ranking),
  };
}

function boardSongPayload(ranking, rows, displayNames, { phase, nowMs }) {
  const { large, small, omitted } = boardDisplayRows(rows);
  return {
    title: ranking.songTitle,
    kind: rankingKind(ranking),
    deadline: `${formatJst(ranking.endMs)} JST`,
    remaining: phase === 'final' ? '終了' : remainingLabel(ranking.endMs, nowMs),
    phase,
    participants: rows.length,
    all_ap_count: allApCount(rows, ranking),
    max_points: Number(maxPoints(ranking).toFixed(2)),
    jacket: ranking.jacket ?? null,
    omitted_rows: omitted,
    rows: [
      ...large.map((row) => boardRowPayload(row, ranking, displayNames, 'large')),
      ...small.map((row) => boardRowPayload(row, ranking, displayNames, 'small')),
    ],
  };
}

/**
 * 1曲分のボード描画 payload を作る（1曲1ボード）。
 * items: [{ ranking, rows }]（通常は1件）、displayNames: Map<userId, string>
 * 上位5位まで（1〜3位は大きい行＋積み上げバー、4〜5位は小さい行）。
 * options.phase='final' で最終結果用（開催中バッジなし）になる。
 */
export function buildBoardPayload(items, displayNames = new Map(), options = {}) {
  const phase = options.phase === 'final' ? 'final' : 'active';
  const nowMs = options.nowMs ?? Date.now();
  const sorted = [...(items ?? [])]
    .sort((a, b) => a.ranking.endMs - b.ranking.endMs
      || a.ranking.songTitle.localeCompare(b.ranking.songTitle));
  const shown = sorted.slice(0, 8);
  return {
    type: 'ranking-board',
    mode: 'board',
    event_name: shown.length ? eventNameOf(shown[0].ranking) : EVENT_NAME,
    omitted_songs: Math.max(0, sorted.length - shown.length),
    songs: shown.map(({ ranking, rows }) => boardSongPayload(
      ranking, rows, displayNames, { phase, nowMs })),
  };
}

/**
 * 「自分の順位」画像の描画 payload。
 * ボードの曲について、自分の行（未参加なら空のバー）を1行だけ持つ。
 */
export function buildMyRankPayload(items, userId, displayName, options = {}) {
  const nowMs = options.nowMs ?? Date.now();
  const sorted = [...(items ?? [])]
    .sort((a, b) => a.ranking.endMs - b.ranking.endMs
      || a.ranking.songTitle.localeCompare(b.ranking.songTitle));
  const shown = sorted.slice(0, 8);
  return {
    type: 'ranking-board',
    mode: 'my-rank',
    event_name: shown.length ? eventNameOf(shown[0].ranking) : EVENT_NAME,
    omitted_songs: Math.max(0, sorted.length - shown.length),
    songs: shown.map(({ ranking, rows }) => {
      const row = rows.find((r) => r.userId === String(userId)) ?? null;
      const missing = DIFFICULTIES
        .filter((d) => ranking.difficulties?.[d] && !row?.best?.[d]);
      return {
        title: ranking.songTitle,
        kind: rankingKind(ranking),
        deadline: `${formatJst(ranking.endMs)} JST`,
        remaining: remainingLabel(ranking.endMs, nowMs),
        phase: 'active',
        participants: rows.length,
        all_ap_count: allApCount(rows, ranking),
        max_points: Number(maxPoints(ranking).toFixed(2)),
        jacket: ranking.jacket ?? null,
        omitted_rows: 0,
        missing,
        rows: [{
          rank: row?.rank ?? null,
          name: displayName || 'あなた',
          points: row ? Number(row.points.toFixed(2)) : 0,
          ap_count: row?.apCount ?? 0,
          fc_count: row?.fcCount ?? 0,
          breakdown: row ? breakdownText(row, ranking) : '',
          size: 'large',
          segments: difficultySegments(row, ranking),
        }],
      };
    }),
  };
}

/** 1曲分ボード投稿本文（画像ありの短い版）。開始通知を兼ねる。 */
export function formatSongBoardContent(ranking, phase = 'active') {
  if (phase === 'final') {
    return `🏁 ${eventNameOf(ranking)}終了「${ranking.songTitle}」\n`
      + '最終結果だよ。参加してくれてありがとう！';
  }
  const pastNote = rankingKind(ranking) === 'revival'
    ? '過去の自己ベストが初期順位に入ってるよ。' : '';
  return `🎵 ${eventNameOf(ranking)}「${ranking.songTitle}」\n`
    + `${formatJst(ranking.endMs)} JST までに、このチャンネルへ`
    + `リザルトを投稿しよう！${pastNote}\n`
    + `${SCORING_TEXT}（ソロ・メドレー内のソロ・対戦リザルト対象）`;
}

/** ボード投稿本文（互換用。items の先頭曲の本文を返す）。 */
export function formatBoardContent(items) {
  const sorted = [...(items ?? [])]
    .sort((a, b) => a.ranking.endMs - b.ranking.endMs);
  if (!sorted.length) {
    return `🎵 ${EVENT_NAME}\n`
      + '開催中のランキングはないよ。新曲が追加されたら、'
      + 'このチャンネルへリザルトを投稿しよう！';
  }
  return formatSongBoardContent(sorted[0].ranking);
}

/** 画像描画に失敗したときのテキスト版ボード。 */
export function formatBoardFallback(items) {
  const sorted = [...(items ?? [])]
    .sort((a, b) => a.ranking.endMs - b.ranking.endMs);
  if (!sorted.length) return formatBoardContent(items);
  const lines = [formatBoardContent(items), ''];
  for (const { ranking, rows } of sorted.slice(0, 8)) {
    lines.push(
      `「${ranking.songTitle}」期限 ${formatJst(ranking.endMs)} JST`
      + `／参加者${rows.length}人／全AP ${allApCount(rows, ranking)}人`,
    );
    if (!rows.length) {
      lines.push('　まだエントリーがないよ。');
    }
    const { large, small, omitted } = boardDisplayRows(rows);
    for (const row of [...large, ...small]) {
      lines.push(
        `　${row.rank}位 <@${row.userId}> ${row.points.toFixed(2)}点`
        + `（AP×${row.apCount} FC×${row.fcCount}）`,
      );
    }
    if (omitted > 0) lines.push(`　ほか${omitted}人`);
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
  if (!sorted.length) return `${EVENT_NAME}: 開催中のランキングはありません`;
  const parts = sorted.slice(0, 8).map(({ ranking, rows }) => {
    const top = rows[0]
      ? `1位${rows[0].points.toFixed(2)}点`
      : 'エントリーなし';
    return `${eventNameOf(ranking)}「${ranking.songTitle}」期限${formatJst(ranking.endMs)} JST `
      + `参加者${rows.length}人 全AP ${allApCount(rows, ranking)}人 ${top}`;
  });
  let text = parts.join(' / ');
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
    SCORING_TEXT,
  );
  if (boardUrl) lines.push(`現在の順位はこちら: ${boardUrl}`);
  return lines.join('\n');
}

/** 残り1日リマインド（同期限の複数曲は1投稿へ集約し、各ボードへリンク）。 */
export function formatReminderNotice(entries, boardUrl = null) {
  const lines = entries.map((entry) => {
    const ranking = entry.ranking ?? entry;
    const url = entry.boardUrl ?? boardUrl;
    return `⏰ 「${ranking.songTitle}」の${eventNameOf(ranking)}は残り1日だよ`
      + `（期限 ${formatJst(ranking.endMs)} JST）。`
      + (url ? ` 現在の順位はこちら: ${url}` : '');
  });
  lines.push('あとこれを投稿しよう！ このチャンネルへリザルトを投稿してね。');
  return lines.join('\n');
}

/**
 * 終了時にまとめて出すEXP獲得お知らせ。獲得者がいなければ空配列。
 * Discord の2000文字制限を超える場合は分割し、各投稿で
 * メンションするユーザーIDも一緒に返す。
 * summary: [{ userId, xp, difficultyCount, bonus }]（獲得EXP降順）
 */
export function formatNewSongXpNotice(ranking, summary) {
  const rows = (summary ?? []).filter((row) => row?.xp >= 1);
  if (!rows.length) return [];
  const header = `🎵 ${eventNameOf(ranking)}EXP獲得「${ranking.songTitle}」`;
  const chunks = [];
  let lines = [header];
  let userIds = [];
  const flush = () => {
    chunks.push({ content: lines.join('\n'), userIds });
    lines = [];
    userIds = [];
  };
  for (const row of rows) {
    const detail = row.bonus
      ? '全難易度ボーナス込み'
      : `${row.difficultyCount}難易度分`;
    const line = `<@${row.userId}> **${row.xp.toLocaleString()}EXP**（${detail}）`;
    if ([...lines, line].join('\n').length > 1950 && userIds.length) {
      flush();
    }
    lines.push(line);
    userIds.push(String(row.userId));
  }
  if (userIds.length) flush();
  return chunks;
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

// ---- イベント仕様リザルトカード ----

/**
 * OCR直後の1人結果（ソロ／メドレー内の1曲）が開催中ランキングの
 * エントリー対象になるか判定し、対象なら候補を返す。
 * 曲名・難易度が特定でき、判定合計が総ノーツ数と一致するときだけ対象。
 * チーム結果は呼び出し側で除外する（投稿者の行を特定できないため）。
 */
export function eventCandidateForPlayer(player, ranking, postedMs) {
  if (!player || player.song_title !== ranking.songTitle) return null;
  if (isCustomChart(player)) return null;
  const resolved = resolveCountsAndDifficulty(
    player, ranking, player.song_difficulty);
  if (!resolved) return null;
  const { counts, difficulty } = resolved;
  const scored = difficultyPoints(counts, resolved.totalNotes, resolved.level);
  if (!scored) return null;
  return { difficulty, counts, ...scored, postedMs };
}

/**
 * 集計済み rows へ投稿直後の候補を仮反映し、順位を付け直す。
 * dashboard 取り込み前でもカードへ現在の順位を出すための暫定集計で、
 * ボード側の正式集計（dashboard統一エントリ）とは独立している。
 * 戻り値: { rows, row, improved }（improved は自己ベスト更新した難易度）
 */
export function applyEventCandidates(rows, userId, candidates) {
  const cloned = (rows ?? []).map((row) => ({
    ...row,
    best: { ...row.best },
  }));
  let row = cloned.find((r) => r.userId === String(userId));
  if (!row) {
    row = { userId: String(userId), best: {} };
    cloned.push(row);
  }
  const improved = [];
  for (const candidate of candidates ?? []) {
    const current = row.best[candidate.difficulty];
    if (!current || candidate.points > current.points + 1e-9) {
      row.best[candidate.difficulty] = candidate;
      improved.push(candidate.difficulty);
    }
  }
  for (const r of cloned) {
    const bestList = Object.values(r.best);
    r.points = bestList.reduce((sum, c) => sum + c.points, 0);
    r.apCount = bestList.filter((c) => c.ap).length;
    r.fcCount = bestList.filter((c) => c.fc && !c.ap).length;
    r.postedCount = bestList.length;
    r.reachedMs = bestList.length
      ? Math.max(...bestList.map((c) => c.postedMs ?? 0))
      : 0;
  }
  cloned.sort((a, b) => {
    if (Math.abs(b.points - a.points) > 1e-9) return b.points - a.points;
    if (a.reachedMs !== b.reachedMs) return a.reachedMs - b.reachedMs;
    return a.userId.localeCompare(b.userId);
  });
  let rank = 0;
  let previousPoints = null;
  for (const r of cloned) {
    if (previousPoints == null || Math.abs(r.points - previousPoints) > 1e-9) {
      rank += 1;
      previousPoints = r.points;
    }
    r.rank = rank;
  }
  return { rows: cloned, row, improved };
}

/**
 * イベント仕様カードの装飾 payload（1曲分）。
 * provisional は dashboard 集計が取れずキャッシュ／候補のみで
 * 順位を出した暫定表示であることを示す。
 */
export function buildEventSongDecoration(
  ranking, row, { improved = [], provisional = false, nowMs = Date.now() } = {},
) {
  const missing = DIFFICULTIES
    .filter((d) => ranking.difficulties?.[d] && !row?.best?.[d]);
  return {
    title: ranking.songTitle,
    kind: rankingKind(ranking),
    deadline: `${formatJst(ranking.endMs)} JST`,
    remaining: remainingLabel(ranking.endMs, nowMs),
    rank: row?.rank ?? null,
    points: row ? Number(row.points.toFixed(2)) : 0,
    ap_count: row?.apCount ?? 0,
    fc_count: row?.fcCount ?? 0,
    max_points: Number(maxPoints(ranking).toFixed(2)),
    segments: difficultySegments(row, ranking),
    missing,
    improved,
    provisional: Boolean(provisional),
  };
}
