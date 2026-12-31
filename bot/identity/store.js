// アカウント統合の連携状態保存（JSONファイル1つ）。
//
// links: サブアカウントID -> { primaryId, linkedAt }
// 代表（primary）自身はキーに入らない。未連携アカウントは
// 「自分自身が代表」として扱うため、行が無いことが通常状態。
// 書き込みは一時ファイル経由の rename で原子的に行う
// （temp-channels の store と同じ作法）。
import fs from 'node:fs';
import path from 'node:path';

export function emptyIdentityState() {
  return { version: 1, links: {} };
}

function sanitizeLinks(raw) {
  const links = {};
  if (!raw || typeof raw !== 'object') return links;
  for (const [subId, entry] of Object.entries(raw)) {
    const primaryId = entry?.primaryId != null ? String(entry.primaryId) : '';
    if (!subId || !primaryId || String(subId) === primaryId) continue;
    links[String(subId)] = {
      primaryId,
      linkedAt: entry?.linkedAt ?? null,
    };
  }
  return links;
}

export class IdentityStore {
  constructor(dataDir) {
    this.dataDir = dataDir;
    this.filePath = path.join(dataDir, 'state.json');
    this.state = emptyIdentityState();
  }

  load() {
    fs.mkdirSync(this.dataDir, { recursive: true });
    if (!fs.existsSync(this.filePath)) {
      this.state = emptyIdentityState();
      return this.state;
    }
    try {
      const parsed = JSON.parse(fs.readFileSync(this.filePath, 'utf8'));
      this.state = { version: 1, links: sanitizeLinks(parsed?.links) };
    } catch (err) {
      // 壊れた状態ファイルで本体を落とさない。退避して空から始める。
      const backup = `${this.filePath}.broken-${Date.now()}`;
      console.error(
        `[identity] 状態ファイルが読めないため ${backup} へ退避して初期化します:`,
        err,
      );
      try {
        fs.renameSync(this.filePath, backup);
      } catch {
        /* 退避できなくても続行する */
      }
      this.state = emptyIdentityState();
    }
    return this.state;
  }

  save() {
    fs.mkdirSync(this.dataDir, { recursive: true });
    const tmpPath = `${this.filePath}.tmp-${process.pid}`;
    fs.writeFileSync(tmpPath, JSON.stringify(this.state, null, 2));
    fs.renameSync(tmpPath, this.filePath);
  }
}
