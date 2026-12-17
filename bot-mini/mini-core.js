/**
 * bot-mini 外部公開向けの純ロジック。
 *
 * discord.js に依存しない形で切り出してあるので、node:test でそのまま
 * テストできる。コマンド登録ペイロードも素の JSON で組み立てる
 * （integration_types / contexts は discord.js のビルダー経由だと
 * バージョン差で落ちるため、Discord API の生の形で書く）。
 *
 * Discord API の定数（2026-12-16 時点の公式ドキュメントで確認）:
 * - ApplicationIntegrationType: 0 = GUILD_INSTALL, 1 = USER_INSTALL
 * - InteractionContextType: 0 = GUILD, 1 = BOT_DM, 2 = PRIVATE_CHANNEL
 * - ApplicationCommandType: 1 = CHAT_INPUT, 3 = MESSAGE（コンテキストメニュー）
 * - ApplicationCommandOptionType: 1 = SUB_COMMAND, 7 = CHANNEL, 11 = ATTACHMENT
 * - ChannelType: 0 = GUILD_TEXT, 5 = GUILD_ANNOUNCEMENT
 * - PermissionFlagsBits.ManageGuild = 1 << 5
 */
import { promises as fs } from 'fs';
import path from 'path';

export const INTEGRATION_GUILD = 0;
export const INTEGRATION_USER = 1;
export const CONTEXT_GUILD = 0;
export const CONTEXT_BOT_DM = 1;
export const CONTEXT_PRIVATE_CHANNEL = 2;

const MANAGE_GUILD = String(1 << 5);

/** どこでも使える（ギルド／ユーザーインストール、サーバー／DM／グループDM）設定。 */
const EVERYWHERE = {
  integration_types: [INTEGRATION_GUILD, INTEGRATION_USER],
  contexts: [CONTEXT_GUILD, CONTEXT_BOT_DM, CONTEXT_PRIVATE_CHANNEL],
};

/**
 * グローバルコマンド登録ペイロード。
 * REST の PUT で丸ごと上書きされるので、ここから消したコマンド
 * （旧 report）は Discord 側の一覧からも消える。
 */
export function buildCommands() {
  return [
    {
      name: 'calc',
      description: 'リザルト画像をOCRしてスコア・達成率を計算します',
      type: 1,
      options: [
        {
          name: 'image',
          description: 'リザルト画面のスクリーンショット',
          type: 11,
          required: true,
        },
      ],
      ...EVERYWHERE,
    },
    {
      name: 'リザルトを計算',
      type: 3,
      ...EVERYWHERE,
    },
    {
      name: 'watch',
      description: '画像が投稿されたら自動でリザルト計算するチャンネルを設定します',
      type: 1,
      // サーバー管理権限を持つ人だけに表示・実行させる
      default_member_permissions: MANAGE_GUILD,
      integration_types: [INTEGRATION_GUILD],
      contexts: [CONTEXT_GUILD],
      options: [
        {
          name: 'set',
          description: 'このサーバーの自動計算チャンネルを設定します（1サーバー1つ）',
          type: 1,
          options: [
            {
              name: 'channel',
              description: '自動計算するチャンネル（省略時は実行したチャンネル）',
              type: 7,
              channel_types: [0, 5],
              required: false,
            },
          ],
        },
        {
          name: 'remove',
          description: '自動計算チャンネルの設定を解除します',
          type: 1,
        },
        {
          name: 'status',
          description: '自動計算チャンネルの設定状況を表示します',
          type: 1,
        },
      ],
    },
    {
      name: 'dashboard',
      description: 'リザルト確認・SEKAI rec連携ダッシュボードのリンクを返します',
      type: 1,
      ...EVERYWHERE,
    },
    {
      name: 'ping',
      description: 'Botと各バックエンドの疎通状況を返します',
      type: 1,
      ...EVERYWHERE,
    },
    {
      name: 'help',
      description: 'このBotの使い方',
      type: 1,
      ...EVERYWHERE,
    },
  ];
}

/** 秒数を「2分」「90秒」のような表示にする。 */
export function formatIntervalSeconds(seconds) {
  const s = Math.max(1, Math.round(seconds));
  return s % 60 === 0 ? `${s / 60}分` : `${s}秒`;
}

/** /help の本文（コマンド追加時はここも揃える）。 */
export function helpLines(dashboardUrl, rateIntervalSeconds = 120) {
  return [
    '**NENELoBo mini の使い方**',
    'プロセカのリザルト画面を送ると、スコアと達成率を計算して返します。',
    '',
    '・このBotへの**DMに画像を送る**',
    '・サーバーで **@メンション＋画像** を投稿する',
    '・`/calc` で画像を添付する（ユーザーインストールすればBot未導入のサーバーやDMでも使えます）',
    '・画像のメッセージを右クリック（長押し）→ アプリ → **「リザルトを計算」**',
    '・サーバー管理者は `/watch set` で、投稿された画像をすべて自動計算するチャンネルを1つ設定できます',
    '',
    '`/dashboard` … 認識結果の確認・修正とSEKAI rec連携',
    '`/ping` … 疎通状況',
    '`/help` … この説明',
    '※ 送られた画像は、認識精度の向上のために保存されます。',
    `※ 計算は1人${formatIntervalSeconds(rateIntervalSeconds)}に1回までです（混雑やエラーで処理されなかった分は数えません）。`,
    ...(dashboardUrl ? ['', `ダッシュボード: ${dashboardUrl}`] : []),
  ];
}

/**
 * スライディングウィンドウ方式のレートリミッタ。
 * key ごとに直近 windowMs 内の実行時刻を持ち、上限を超えたら
 * 次に実行できるまでの待ち時間を返す。
 */
export class RateLimiter {
  constructor({ limit, windowMs }) {
    this.limit = Math.max(1, limit);
    this.windowMs = Math.max(1000, windowMs);
    this.hits = new Map();
  }

  /**
   * 実行してよければ記録して { ok: true, at }、駄目なら { ok: false, retryAfterMs }。
   * 処理が実行されなかった場合は refund(key, at) で記録を取り消せる。
   */
  check(key, now = Date.now()) {
    const cutoff = now - this.windowMs;
    const list = (this.hits.get(key) || []).filter((t) => t > cutoff);
    if (list.length >= this.limit) {
      this.hits.set(key, list);
      return { ok: false, retryAfterMs: list[0] + this.windowMs - now };
    }
    list.push(now);
    this.hits.set(key, list);
    return { ok: true, retryAfterMs: 0, at: now };
  }

  /** check で記録した1回分を取り消す（混雑・エラーで未処理だった場合用）。 */
  refund(key, at) {
    const list = this.hits.get(key);
    if (!list) return;
    const idx = list.indexOf(at);
    if (idx === -1) return;
    list.splice(idx, 1);
    if (list.length === 0) this.hits.delete(key);
    else this.hits.set(key, list);
  }

  /** 古いキーを掃除する（長時間稼働で Map が膨らまないように）。 */
  prune(now = Date.now()) {
    const cutoff = now - this.windowMs;
    for (const [key, list] of this.hits) {
      const kept = list.filter((t) => t > cutoff);
      if (kept.length === 0) this.hits.delete(key);
      else this.hits.set(key, kept);
    }
  }
}

/**
 * 自動OCRチャンネルの永続ストア。
 * 持つのは guild_id / channel_id / last_ocr_at の3つだけ（肥大化防止）。
 * ファイルは共有データボリューム上に置き、アトミックに書き換える。
 */
export class WatchStore {
  constructor(filePath) {
    this.filePath = filePath;
    this.records = new Map();
    this.loaded = false;
    this.writeChain = Promise.resolve();
  }

  async load() {
    try {
      const raw = await fs.readFile(this.filePath, 'utf8');
      const parsed = JSON.parse(raw);
      const list = Array.isArray(parsed) ? parsed : parsed?.records;
      this.records = new Map();
      for (const r of Array.isArray(list) ? list : []) {
        if (r?.guild_id && r?.channel_id) {
          this.records.set(String(r.guild_id), {
            guild_id: String(r.guild_id),
            channel_id: String(r.channel_id),
            last_ocr_at: r.last_ocr_at || null,
          });
        }
      }
    } catch (e) {
      if (e.code !== 'ENOENT') {
        console.error('watchストアの読み込みに失敗（空で開始）:', e);
      }
      this.records = new Map();
    }
    this.loaded = true;
    return this;
  }

  get(guildId) {
    return this.records.get(String(guildId)) || null;
  }

  list() {
    return [...this.records.values()];
  }

  /** 設定（上書き）。last_ocr_at は設定時刻で初期化し、設定直後に退出しないようにする。 */
  async set(guildId, channelId, now = new Date()) {
    const record = {
      guild_id: String(guildId),
      channel_id: String(channelId),
      last_ocr_at: now.toISOString(),
    };
    this.records.set(record.guild_id, record);
    await this.save();
    return record;
  }

  async remove(guildId) {
    const existed = this.records.delete(String(guildId));
    if (existed) await this.save();
    return existed;
  }

  /** OCR処理した時刻を更新する。レコードが無い／別チャンネルなら何もしない。 */
  async touch(guildId, channelId, now = new Date()) {
    const record = this.get(guildId);
    if (!record || record.channel_id !== String(channelId)) return false;
    record.last_ocr_at = now.toISOString();
    await this.save();
    return true;
  }

  save() {
    // 並行保存でファイルが壊れないよう直列化する
    this.writeChain = this.writeChain.then(async () => {
      const dir = path.dirname(this.filePath);
      await fs.mkdir(dir, { recursive: true });
      const tmp = `${this.filePath}.tmp-${process.pid}`;
      const body = JSON.stringify({ records: this.list() }, null, 2);
      await fs.writeFile(tmp, body);
      await fs.rename(tmp, this.filePath);
    }).catch((e) => {
      console.error('watchストアの保存に失敗:', e);
    });
    return this.writeChain;
  }
}

/**
 * 自動退出の判定。
 * - exempt なギルドは常に keep
 * - last_ocr_at から leaveAfterMs 以上経過 → leave
 * - 退出まで warnBeforeMs 以内 → warn（予告を1回送るため）
 * - last_ocr_at が無い／不正 → keep（誤退出を避ける）
 */
export function decideAutoLeave(record, nowMs, { leaveAfterMs, warnBeforeMs, exemptGuildIds }) {
  if (!record) return 'keep';
  if (exemptGuildIds?.has(String(record.guild_id))) return 'keep';
  const last = Date.parse(record.last_ocr_at || '');
  if (!Number.isFinite(last)) return 'keep';
  const age = nowMs - last;
  if (age >= leaveAfterMs) return 'leave';
  if (age >= leaveAfterMs - warnBeforeMs) return 'warn';
  return 'keep';
}

/** 環境変数から正の整数を読む。不正・未設定なら fallback。 */
export function intEnv(env, name, fallback) {
  const n = Number.parseInt(env?.[name] ?? '', 10);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

/** カンマ区切りのギルドIDリスト（退出免除用）。 */
export function parseIdList(raw) {
  return new Set(
    String(raw || '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean),
  );
}

/**
 * バックエンド1件の疎通チェック。
 * 表示用に返すのはサービス名・可否・応答ms・キュー件数だけで、
 * URLやホスト名は含めない（外部公開向け）。
 */
export async function checkBackend(name, url, { fetchImpl, timeoutMs = 3000, headers } = {}) {
  const started = Date.now();
  try {
    const res = await fetchImpl(url, {
      signal: AbortSignal.timeout(timeoutMs),
      ...(headers ? { headers } : {}),
    });
    const ms = Date.now() - started;
    let queue = null;
    try {
      const data = await res.clone().json();
      if (data && typeof data === 'object' && data.queue) queue = data.queue;
    } catch { /* JSONでなければキュー情報なし */ }
    return { name, ok: Boolean(res.ok), ms, queue };
  } catch {
    return { name, ok: false, ms: Date.now() - started, queue: null };
  }
}

/** /ping の表示行を組み立てる。内部URL・ポートは一切含めない。 */
export function formatPingLines({ gatewayMs, backends }) {
  const lines = [
    `Discord ゲートウェイ: ${Number.isFinite(gatewayMs) && gatewayMs >= 0 ? `${Math.round(gatewayMs)}ms` : '計測中'}`,
  ];
  for (const b of backends) {
    let line = `${b.name}: ${b.ok ? `✅ ${b.ms}ms` : '❌ 応答なし'}`;
    if (b.ok && b.queue) {
      const waiting = (b.queue.waiting_high || 0) + (b.queue.waiting_low || 0);
      line += `（OCR 実行中 ${b.queue.running || 0} / 待ち ${waiting}）`;
    }
    lines.push(line);
  }
  return lines;
}
