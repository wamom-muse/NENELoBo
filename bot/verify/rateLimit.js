/**
 * 新規依存なしの簡易インメモリ・レート制限（スライディングウィンドウ）。
 * キーは IP + DiscordユーザーID（ログイン済みの場合）。
 * 単一プロセス前提。複数インスタンスで共有はされない。
 * 旧 toS-Verify-Bot の rateLimit.js の移植。
 */
export function createRateLimiter({ windowMs, max, message }) {
  const hits = new Map(); // key -> number[]（リクエスト時刻）

  // 古いエントリの定期掃除
  const timer = setInterval(() => {
    const cutoff = Date.now() - windowMs;
    for (const [key, times] of hits) {
      const kept = times.filter((t) => t > cutoff);
      if (kept.length === 0) hits.delete(key);
      else hits.set(key, kept);
    }
  }, windowMs);
  timer.unref();

  return function rateLimit(req, res, next) {
    const userId = req.session && req.session.discordUser
      ? req.session.discordUser.id
      : 'anon';
    const key = `${req.ip}:${userId}`;
    const now = Date.now();
    const cutoff = now - windowMs;
    const times = (hits.get(key) || []).filter((t) => t > cutoff);

    if (times.length >= max) {
      hits.set(key, times);
      const retryAfterSec = Math.max(1, Math.ceil((times[0] + windowMs - now) / 1000));
      res.set('Retry-After', String(retryAfterSec));
      return res.status(429).send(message || 'リクエストが多すぎます。しばらくしてから再度お試しください。');
    }

    times.push(now);
    hits.set(key, times);
    next();
  };
}
