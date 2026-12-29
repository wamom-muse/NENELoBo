/**
 * 画像ハッシュによる OCR キャッシュ。
 *
 * 同一画像の再投稿で OCR と教師データへの重複保存を省くための索引。
 * 元画像と保存用変換後（PNG→ロスレスWebP等）の両方の sha256 を
 * キーにする。既存教師データには元ハッシュが無いため、保存ファイル
 * のハッシュでも引けるようにする。
 *
 * 索引は教師データと同じディレクトリの hash-index.json に永続化し、
 * bot が単一ライターになる。無い・壊れている場合は画像ディレクトリ
 * を走査して再構築する（その間はキャッシュミス扱いで通常処理）。
 *
 * OCR 世代（epoch）: OCR ロジックを改善したら OCR_CACHE_EPOCH を
 * 上げると、古い世代の予測キャッシュが一斉に無効化される。
 * 人間ラベルがある画像は世代によらずラベル値を返す。
 */
import { createHash } from 'node:crypto';
import { promises as fs } from 'node:fs';
import path from 'node:path';

export const HASH_INDEX_FILE = 'hash-index.json';
const IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp']);
const COUNT_KEYS = ['perfect', 'great', 'good', 'bad', 'miss'];

export function sha256Hex(buffer) {
  return createHash('sha256').update(buffer).digest('hex');
}

async function writeFileAtomic(filePath, data) {
  const tmp = `${filePath}.tmp-${process.pid}`;
  await fs.writeFile(tmp, data);
  await fs.rename(tmp, filePath);
}

/**
 * 人間ラベル（新形式 {song_title, players:[{difficulty, perfect, ...}]}）
 * を予測形式 {api_version, results:[...]} へ変換する。
 * 旧形式（トップレベル difficulty）は1人の場合だけ引き継ぐ。
 * 変換できない場合は null。
 */
export function labelToPrediction(label) {
  if (!label || typeof label !== 'object' || !Array.isArray(label.players)
      || label.players.length === 0) {
    return null;
  }
  const results = [];
  for (let i = 0; i < label.players.length; i += 1) {
    const row = label.players[i];
    if (!row || typeof row !== 'object') return null;
    const counts = {};
    for (const key of COUNT_KEYS) {
      const value = Number(row[key]);
      if (!Number.isInteger(value) || value < 0) return null;
      counts[key] = value;
    }
    const difficulty = row.difficulty
      ?? (label.players.length === 1 ? label.difficulty : null)
      ?? null;
    results.push({
      player: i + 1,
      song_title: label.song_title ?? null,
      song_difficulty: difficulty ? String(difficulty).toUpperCase() : null,
      // 創作譜面フラグはラベル（手動）＋予測由来の確定を引き継ぐ。
      // 確定分は手動でofficialへ変えてもランキング除外が解けない。
      ...(label.chart_type ? { chart_type: label.chart_type } : {}),
      ...(label.custom_chart_confirmed
        ? { custom_chart_confirmed: true } : {}),
      ...counts,
      score: counts.perfect * 3 + counts.great * 2 + counts.good,
    });
  }
  return { api_version: '1', results, cached: true, cache_source: 'label' };
}

/** 予測サイドカーから、呼び出し側へ返してよい部分だけを取り出す。 */
export function predictionFromSidecar(record) {
  if (!record || !Array.isArray(record.results)) return null;
  return {
    api_version: record.api_version ?? '1',
    results: record.results,
    cached: true,
    cache_source: 'prediction',
  };
}

/**
 * サイドカーの discord フィールドを新しい返信情報で更新し、
 * 旧情報は discord_history へ退避する（ラベル修正で編集されるのは
 * 最新の返信のみ。履歴は将来の全件同期用に残す）。
 */
export function updateDiscordRecord(record, discord) {
  const previous = record.discord;
  if (previous && previous.message_id
      && previous.message_id !== discord.message_id) {
    const history = Array.isArray(record.discord_history)
      ? record.discord_history
      : [];
    if (!history.some((h) => h.message_id === previous.message_id)) {
      history.push(previous);
    }
    record.discord_history = history;
  }
  record.discord = discord;
  return record;
}

export function createHashCache({ dir, epoch = '1', logger = console } = {}) {
  let entries = new Map(); // sha256 -> {imageName, kind, epoch, recognizedAt}
  let loadPromise = null;
  let saveChain = Promise.resolve();

  const indexPath = () => path.join(dir, HASH_INDEX_FILE);

  async function rebuild() {
    const rebuilt = new Map();
    let names = [];
    try {
      names = await fs.readdir(dir);
    } catch {
      return rebuilt;
    }
    for (const name of names) {
      if (!IMAGE_EXTS.has(path.extname(name).toLowerCase())) continue;
      // 保存ファイル自体のハッシュ
      let savedHash;
      try {
        const data = await fs.readFile(path.join(dir, name));
        savedHash = sha256Hex(data);
        rebuilt.set(savedHash, {
          imageName: name, kind: 'saved', epoch, recognizedAt: null,
        });
      } catch {
        continue;
      }
      // サイドカーに記録された元ハッシュ・世代
      try {
        const record = JSON.parse(
          await fs.readFile(path.join(dir, `${name}.ocr.json`), 'utf8'),
        );
        const originalHash = record.sha256_original
          ?? record.backfill?.sha256Original;
        if (originalHash) {
          rebuilt.set(originalHash, {
            imageName: name,
            kind: 'original',
            epoch: record.ocr_epoch ?? epoch,
            recognizedAt: record.recognized_at ?? null,
          });
        }
        if (record.ocr_epoch) rebuilt.get(savedHash).epoch = record.ocr_epoch;
        if (record.recognized_at) {
          rebuilt.get(savedHash).recognizedAt = record.recognized_at;
        }
      } catch {
        // サイドカーが無い画像も、保存ハッシュだけで引ける
      }
    }
    return rebuilt;
  }

  async function load() {
    try {
      const parsed = JSON.parse(await fs.readFile(indexPath(), 'utf8'));
      if (parsed && typeof parsed.entries === 'object' && parsed.entries) {
        entries = new Map(Object.entries(parsed.entries));
        return;
      }
      throw new Error('hash index format invalid');
    } catch (error) {
      if (error.code !== 'ENOENT') {
        logger.error('ハッシュ索引の読み込みに失敗、再構築します:', error.message);
      }
      entries = await rebuild();
      await save().catch((e) => logger.error('ハッシュ索引の保存に失敗:', e));
    }
  }

  function ensureLoaded() {
    if (!loadPromise) loadPromise = load();
    return loadPromise;
  }

  async function save() {
    const payload = JSON.stringify({
      version: 1,
      updatedAt: new Date().toISOString(),
      entries: Object.fromEntries(entries),
    }, null, 2);
    // 並行保存で索引ファイルが壊れないよう直列化する
    saveChain = saveChain.then(async () => {
      await fs.mkdir(dir, { recursive: true });
      await writeFileAtomic(indexPath(), payload);
    });
    return saveChain;
  }

  return {
    epoch,
    /** 索引の読み込みを開始する（待たずに呼んでよい）。 */
    warmup() {
      ensureLoaded().catch((e) => logger.error('ハッシュ索引の初期化に失敗:', e));
    },
    /**
     * ハッシュ群のどれかが索引にあればエントリを返す。
     * 索引が未ロードの間は待たずに null（fail-open）。
     */
    async lookup(hashes) {
      if (!loadPromise) ensureLoaded().catch(() => {});
      // ロード完了を少しだけ待つ。初回再構築で数GB読む間は
      // 通常処理へ落とす（次回以降は索引ファイルから即ロード）
      const loaded = await Promise.race([
        loadPromise.then(() => true).catch(() => false),
        new Promise((resolve) => setTimeout(() => resolve(false), 2000)),
      ]);
      if (!loaded) return null;
      for (const hash of hashes) {
        if (hash && entries.has(hash)) return entries.get(hash);
      }
      return null;
    },
    /** 保存・OCR完了後に索引へ登録する。 */
    async remember({ hashes, imageName, recognizedAt = null }) {
      await ensureLoaded().catch(() => {});
      for (const { hash, kind } of hashes) {
        if (!hash) continue;
        entries.set(hash, { imageName, kind, epoch, recognizedAt });
      }
      await save().catch((e) => logger.error('ハッシュ索引の保存に失敗:', e));
    },
    /** テスト・診断用に現在の索引サイズを返す。 */
    async size() {
      await ensureLoaded().catch(() => {});
      return entries.size;
    },
  };
}
