// 一時チャンネル機能の状態保存（JSONファイル1つ）。
//
// パネル設定・開いているチケット・一時VCの入口設定と生成済みチャンネルを
// ここに持つ。Bot 再起動後も「どのチャンネルが一時チャンネルか」を
// 復元できるようにするためで、Discord 側のチャンネル名には依存しない。
// 書き込みは一時ファイル経由の rename で原子的に行う。
import fs from 'node:fs';
import path from 'node:path';

export function emptyState() {
  return {
    version: 1,
    // panelId -> { guildId, channelId, messageId, categoryId, staffRoleId,
    //              logChannelId, maxOpenPerUser, namePrefix, createdBy, createdAt }
    panels: {},
    // channelId -> { guildId, panelId, number, openerId, staffRoleId,
    //                logChannelId, participants[], claimedBy, createdAt }
    tickets: {},
    // triggerChannelId -> { guildId, mode: 'owner'|'overflow', categoryId,
    //   access: 'inherit'|'role'|'everyone'|'private', allowedRoleId,
    //   staffRoleId, pairedText, textVisibility: 'participants'|'everyone',
    //   nameTemplate, userLimit, maxRooms, bitrate, accessVersion,
    //   baseTextChannelId, createdBy, createdAt }
    voiceSetups: {},
    // voiceChannelId -> { guildId, setupTriggerId, mode, ownerId, number,
    //                     textChannelId, locked, accessVersion, createdAt }
    tempVoices: {},
    // guildId -> { ticket: 次のチケット番号 }
    counters: {},
  };
}

export class TempChannelsStore {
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
      for (const key of ['panels', 'tickets', 'voiceSetups', 'tempVoices', 'counters']) {
        if (!this.state[key] || typeof this.state[key] !== 'object') {
          this.state[key] = {};
        }
      }
    } catch (err) {
      // 壊れた状態ファイルで本体を落とさない。退避して空から始める。
      const backup = `${this.filePath}.broken-${Date.now()}`;
      console.error(
        `[temp-channels] 状態ファイルが読めないため ${backup} へ退避して初期化します:`,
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
