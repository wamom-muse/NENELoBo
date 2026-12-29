// ポモドーロの状態保存（JSONファイル1つ）。
//
// temp-channels/store.js と同じ方式: 一時ファイル経由の rename で
// 原子的に書き、壊れたファイルは退避して初期化する（本体を落とさない）。
// 保存先はデータボリューム内 pomodoro/state.json（config.js が解決）。
import fs from 'node:fs';
import path from 'node:path';

export function emptyState() {
  return {
    version: 1,
    // `${guildId}:${voiceChannelId}` -> セッション（logic.js の形）
    sessions: {},
    // guildId -> ギルド設定の上書き分
    // { channelStatus?: boolean, autoDashboard?: boolean,
    //   texts?: { work?: string, ... } }
    // 既定値は channel-status.js の resolveGuildSettings が埋める。
    settings: {},
    // `${guildId}:${voiceChannelId}` -> 一時VC入室時ダッシュボードの状態
    // { guildId, voiceChannelId, textChannelId, messageId, suppressed, prefs }
    // messageId が null でも「やらない」抑制やトグル状態の保持に使う。
    // 部屋が空になる・部屋が消えるとエントリごと消える。
    dashboards: {},
  };
}

export class PomodoroStore {
  constructor(dataDir) {
    this.dataDir = dataDir;
    this.filePath = path.join(dataDir, 'state.json');
    this.state = emptyState();
  }

  load() {
    fs.mkdirSync(this.dataDir, { recursive: true });
    if (!fs.existsSync(this.filePath)) {
      this.state = emptyState();
      return this.state;
    }
    try {
      const parsed = JSON.parse(fs.readFileSync(this.filePath, 'utf8'));
      this.state = { ...emptyState(), ...parsed };
      if (!this.state.sessions || typeof this.state.sessions !== 'object') {
        this.state.sessions = {};
      }
      // settings は後付け項目。無い旧stateでも空から始める（後方互換）。
      if (!this.state.settings || typeof this.state.settings !== 'object') {
        this.state.settings = {};
      }
      // dashboards も後付け項目（入室時ダッシュボード）。同じく後方互換。
      if (!this.state.dashboards || typeof this.state.dashboards !== 'object') {
        this.state.dashboards = {};
      }
    } catch (err) {
      // 壊れた状態ファイルで本体を落とさない。退避して空から始める。
      const backup = `${this.filePath}.broken-${Date.now()}`;
      console.error(
        `[pomodoro] 状態ファイルが読めないため ${backup} へ退避して初期化します:`,
        err,
      );
      try {
        fs.renameSync(this.filePath, backup);
      } catch {
        /* 退避できなくても続行する */
      }
      this.state = emptyState();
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
