// 自動モデレーション（automod）の設定解決。
//
// 第一段階は「検知専用（dry-run）」：削除・タイムアウト等の処罰はせず、
// 怪しい投稿をログチャンネルへ流すだけ。誤検知の実データが貯まってから
// 処罰を足すかどうか判断する（docs/automod.md 参照）。
//
// AUTOMOD_LOG_CHANNEL_ID が未設定なら無効で、従来通り起動する。
// AUTOMOD_ENABLED=0 でも無効化できる。

function parseBoolean(value, defaultValue) {
  if (value == null || value === '') return defaultValue;
  return !['0', 'false', 'no', 'off'].includes(String(value).trim().toLowerCase());
}

function parseIdList(value) {
  if (!value) return [];
  return String(value)
    .split(',')
    .map((id) => id.trim())
    .filter(Boolean);
}

function parsePositiveInt(value, defaultValue) {
  const n = Number.parseInt(value ?? '', 10);
  return Number.isFinite(n) && n > 0 ? n : defaultValue;
}

export function resolveAutomodConfig(env = process.env) {
  const config = {
    // 検知ログの投稿先。未設定なら機能自体が無効。
    logChannelId: env.AUTOMOD_LOG_CHANNEL_ID || '',
    // 対象ギルドを絞る場合のみ（カンマ区切り。未指定なら参加中の全ギルド）。
    guildIds: parseIdList(env.AUTOMOD_GUILD_IDS),
    // 検知対象から外すロール（モデレーター等。カンマ区切り）。
    // 管理者・メッセージ管理権限を持つメンバーは常に除外される。
    exemptRoleIds: parseIdList(env.AUTOMOD_EXEMPT_ROLE_IDS),
    // 認証済みロール。指定すると、このロールを持たないメンバーの
    // リンク投稿を検知する（未指定ならリンク検知は参加直後だけ）。
    verifiedRoleId: env.AUTOMOD_VERIFIED_ROLE_ID || '',
    // 「参加直後」とみなす時間（時間単位、既定24）。
    newMemberHours: parsePositiveInt(env.AUTOMOD_NEW_MEMBER_HOURS, 24),
    // 同一文連投：この秒数以内に同じ内容がこの回数以上で検知。
    duplicateWindowSeconds: parsePositiveInt(env.AUTOMOD_DUPLICATE_WINDOW_SECONDS, 60),
    duplicateThreshold: parsePositiveInt(env.AUTOMOD_DUPLICATE_THRESHOLD, 3),
    // 大量投稿：この秒数以内にこの件数以上で検知。
    floodWindowSeconds: parsePositiveInt(env.AUTOMOD_FLOOD_WINDOW_SECONDS, 10),
    floodThreshold: parsePositiveInt(env.AUTOMOD_FLOOD_THRESHOLD, 6),
    // メンション累計：この秒数以内のメンション総数がこの数以上で検知。
    // 単一メッセージのメンション数は Discord 標準 AutoMod が見るため、
    // ここでは複数メッセージに分けたメンション荒らしを拾う。
    mentionWindowSeconds: parsePositiveInt(env.AUTOMOD_MENTION_WINDOW_SECONDS, 60),
    mentionThreshold: parsePositiveInt(env.AUTOMOD_MENTION_THRESHOLD, 10),
    // 同じユーザー・同じルールの再通知を抑える時間（秒、既定300）。
    alertCooldownSeconds: parsePositiveInt(env.AUTOMOD_ALERT_COOLDOWN_SECONDS, 300),
  };

  if (!parseBoolean(env.AUTOMOD_ENABLED, true)) {
    return { enabled: false, reason: 'disabled-by-env', config };
  }
  if (!config.logChannelId) {
    return { enabled: false, reason: 'not-configured', config };
  }
  return { enabled: true, reason: null, config };
}
