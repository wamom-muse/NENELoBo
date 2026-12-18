// 自動モデレーションの検知ロジック（Discord 非依存の純粋ロジック）。
//
// 検知専用（dry-run）：ここでは「怪しいかどうか」だけを判定し、
// 削除・タイムアウト等の処罰は行わない。Discord 標準 AutoMod が
// 単一メッセージ（キーワード・メンション数・既知スパム）を見るのに対し、
// こちらは標準では拾えない「時間軸」のパターンを見る：
// - 参加直後／未認証メンバーのリンク・招待リンク投稿
// - 同一文の連投（チャンネルをまたいでも数える）
// - 短時間の大量投稿
// - 複数メッセージに分けたメンション累計
// - @everyone / @here（権限が無ければ投稿できないため監査用）

const URL_PATTERN = /https?:\/\/[^\s<>()]+|www\.[^\s<>()]+/i;
const INVITE_PATTERN =
  /(?:discord\.gg|discord(?:app)?\.com\/invite|discord\.me)\/[^\s<>()]+/i;

export function normalizeContent(content) {
  return String(content ?? '')
    .toLowerCase()
    .replace(/\s+/g, ' ')
    .trim();
}

export function containsUrl(content) {
  return URL_PATTERN.test(String(content ?? ''));
}

export function containsInvite(content) {
  return INVITE_PATTERN.test(String(content ?? ''));
}

/**
 * ユーザーごとの直近投稿を保持して検知する。
 * 履歴はメモリ内のみ（再起動で消える。検知専用なので問題ない）。
 */
export function createDetector(config) {
  // key: `${guildId}:${authorId}` -> [{ at, normalized, mentions }]
  const history = new Map();
  // key: `${guildId}:${authorId}:${rule}` -> 最後に通知した時刻
  const lastAlertAt = new Map();

  function prune(now) {
    const maxWindowMs =
      Math.max(
        config.duplicateWindowSeconds,
        config.floodWindowSeconds,
        config.mentionWindowSeconds,
      ) * 1000;
    for (const [key, entries] of history) {
      const kept = entries.filter((e) => now - e.at <= maxWindowMs);
      if (kept.length === 0) history.delete(key);
      else history.set(key, kept);
    }
    const cooldownMs = config.alertCooldownSeconds * 1000;
    for (const [key, at] of lastAlertAt) {
      if (now - at > cooldownMs) lastAlertAt.delete(key);
    }
  }

  /**
   * @param {object} input
   * @param {string} input.guildId
   * @param {string} input.authorId
   * @param {string} input.content
   * @param {number} input.mentionCount ユーザー＋ロールのメンション数
   * @param {boolean} input.mentionsEveryone @everyone / @here を含むか
   * @param {number|null} input.joinedAt ギルド参加時刻（ms）。不明なら null
   * @param {boolean} input.verified 認証済みロールを持つか
   * @param {number} input.now 現在時刻（ms）
   * @returns {{rule: string, detail: string}[]} 検知結果（空なら問題なし）
   */
  function evaluate(input) {
    const now = input.now;
    prune(now);

    const findings = [];
    const key = `${input.guildId}:${input.authorId}`;
    const entries = history.get(key) ?? [];
    const normalized = normalizeContent(input.content);

    // --- リンク系（参加直後 / 未認証） ---
    const isNewMember =
      input.joinedAt != null &&
      now - input.joinedAt < config.newMemberHours * 60 * 60 * 1000;
    const isUnverified = Boolean(config.verifiedRoleId) && !input.verified;
    if (containsInvite(input.content) && (isNewMember || isUnverified)) {
      findings.push({
        rule: 'invite-link',
        detail: isNewMember
          ? `参加から${config.newMemberHours}時間以内の招待リンク投稿`
          : '未認証メンバーの招待リンク投稿',
      });
    } else if (containsUrl(input.content) && (isNewMember || isUnverified)) {
      findings.push({
        rule: 'new-member-link',
        detail: isNewMember
          ? `参加から${config.newMemberHours}時間以内のリンク投稿`
          : '未認証メンバーのリンク投稿',
      });
    }

    // --- @everyone / @here ---
    if (input.mentionsEveryone) {
      findings.push({
        rule: 'everyone-mention',
        detail: '@everyone / @here メンション',
      });
    }

    // --- 同一文連投 ---
    if (normalized) {
      const windowMs = config.duplicateWindowSeconds * 1000;
      const sameCount =
        entries.filter(
          (e) => e.normalized === normalized && now - e.at <= windowMs,
        ).length + 1;
      if (sameCount >= config.duplicateThreshold) {
        findings.push({
          rule: 'duplicate',
          detail: `${config.duplicateWindowSeconds}秒以内に同一文を${sameCount}回投稿`,
        });
      }
    }

    // --- 大量投稿 ---
    {
      const windowMs = config.floodWindowSeconds * 1000;
      const count =
        entries.filter((e) => now - e.at <= windowMs).length + 1;
      if (count >= config.floodThreshold) {
        findings.push({
          rule: 'flood',
          detail: `${config.floodWindowSeconds}秒以内に${count}件投稿`,
        });
      }
    }

    // --- メンション累計 ---
    if (input.mentionCount > 0) {
      const windowMs = config.mentionWindowSeconds * 1000;
      const total =
        entries
          .filter((e) => now - e.at <= windowMs)
          .reduce((sum, e) => sum + e.mentions, 0) + input.mentionCount;
      if (total >= config.mentionThreshold) {
        findings.push({
          rule: 'mention-flood',
          detail: `${config.mentionWindowSeconds}秒以内のメンション累計が${total}件`,
        });
      }
    }

    entries.push({ at: now, normalized, mentions: input.mentionCount });
    history.set(key, entries);

    // 同じユーザー・同じルールの連続通知を抑える（ログチャンネルの洪水防止）
    const cooldownMs = config.alertCooldownSeconds * 1000;
    return findings.filter((finding) => {
      const alertKey = `${key}:${finding.rule}`;
      const last = lastAlertAt.get(alertKey);
      if (last != null && now - last < cooldownMs) return false;
      lastAlertAt.set(alertKey, now);
      return true;
    });
  }

  return { evaluate };
}
