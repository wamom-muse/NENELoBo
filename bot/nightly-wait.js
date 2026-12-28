// 深夜メンテ枠（既定 03:00-06:00 JST）の「ちょっと待ってね」表示判定。
// bot / bot-mini は別イメージのため同内容を各サービスに置く。
// 通常処理は止めず、深夜枠中で本番キューに待ちが出そうなときだけ保険表示する。

export const WAIT_MESSAGE = 'ちょっと待ってね、深夜メンテ中だよ。少ししたら結果を返すね。';

function hourEnv(env, name, fallback) {
  const value = Number.parseInt(env?.[name] ?? '', 10);
  return Number.isInteger(value) && value >= 0 && value <= 23 ? value : fallback;
}

// "HH:MM" を 0時からの分数へ。不正なら null。
function timeEnv(env, name) {
  const match = /^(\d{1,2}):(\d{2})$/.exec(String(env?.[name] ?? '').trim());
  if (!match) return null;
  const hour = Number(match[1]);
  const minute = Number(match[2]);
  return hour <= 23 && minute <= 59 ? hour * 60 + minute : null;
}

// 窓は 0時からの分数で返す。HH:MM 形式が *_HOUR より優先。
export function maintenanceWindow(env = process.env) {
  let start = timeEnv(env, 'NIGHTLY_MAINTENANCE_START')
    ?? hourEnv(env, 'NIGHTLY_MAINTENANCE_START_HOUR', 3) * 60;
  let end = timeEnv(env, 'NIGHTLY_MAINTENANCE_END')
    ?? hourEnv(env, 'NIGHTLY_MAINTENANCE_END_HOUR', 6) * 60;
  if (start >= end) ({ start, end } = { start: 3 * 60, end: 6 * 60 });
  return { start, end };
}

export function jstMinutes(now = new Date()) {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Tokyo', hour: 'numeric', minute: 'numeric', hourCycle: 'h23',
  }).formatToParts(now);
  const hour = Number(parts.find((p) => p.type === 'hour')?.value);
  const minute = Number(parts.find((p) => p.type === 'minute')?.value);
  return hour * 60 + minute;
}

export function inNightlyWindow(now = new Date(), env = process.env) {
  const { start, end } = maintenanceWindow(env);
  const minutes = jstMinutes(now);
  return start <= minutes && minutes < end;
}

export function queueIsWaiting(healthz) {
  const queue = healthz?.queue;
  if (!queue || typeof queue !== 'object') return false;
  const waiting = (Number(queue.waiting_high) || 0) + (Number(queue.waiting_low) || 0);
  if (waiting > 0) return true;
  const running = Number(queue.running) || 0;
  const limit = Number(queue.adaptive?.effective_limit ?? queue.max_concurrent) || 0;
  return limit > 0 && running >= limit;
}

export function shouldShowWait({ now = new Date(), healthz = null, env = process.env } = {}) {
  return inNightlyWindow(now, env) && queueIsWaiting(healthz);
}

export function healthzUrl(ocrApiUrl) {
  return String(ocrApiUrl).replace(/\/ocr\/?$/, '/healthz');
}

/**
 * 深夜枠中でキュー待ちが見えたら send(WAIT_MESSAGE) を1回だけ呼ぶ。
 * healthz が読めない・送信失敗でも本処理は止めない（false を返す）。
 */
export async function maybeShowNightlyWait({
  ocrApiUrl, send, fetchImpl = fetch, headers = {}, now = new Date(), env = process.env,
} = {}) {
  try {
    if (!inNightlyWindow(now, env)) return false;
    const ac = new AbortController();
    const timer = setTimeout(() => ac.abort(), 2000);
    let healthz = null;
    try {
      const res = await fetchImpl(healthzUrl(ocrApiUrl), { headers, signal: ac.signal });
      if (res?.ok) healthz = await res.json();
    } finally {
      clearTimeout(timer);
    }
    if (!shouldShowWait({ now, healthz, env })) return false;
    await send(WAIT_MESSAGE);
    return true;
  } catch {
    return false;
  }
}
