// お知らせ連動設定・処理済みお知らせ・ランキング状態の永続化。
// temp-channels と同じ JSON 1ファイル＋原子書き込み方式。
// 書き手は bot 単体なので、設定と状態を1ファイルにまとめる。
import fs from 'node:fs';
import path from 'node:path';

export function defaultGuildSettings() {
  return {
    announcement: {
      enabled: false,
      channelId: null,
    },
    // お知らせDM通知。購読はユーザー単位のオプトインで既定OFF。
    // アクション自体は既定ON（購読者がいる場合に送る）。
    dm: { enabled: true },
    broadcast: { enabled: false, voiceChannelId: null },
    spoiler: {
      enabled: false,
      channelId: null,
      roleId: null,
      noticeChannelId: null,
    },
    mysekai: { enabled: false, channelId: null },
    ranking: { enabled: false, resultChannelId: null, boardChannelId: null },
    // 復刻チャレンジ。新曲チャレンジのチャンネル設定を共有する
    revival: { enabled: false },
    updatedBy: null,
    updatedAt: null,
  };
}

function parseIdList(value) {
  if (!value) return [];
  return String(value).split(',').map((id) => id.trim()).filter(Boolean);
}

function cleanId(value) {
  const id = String(value ?? '').trim();
  return id && id !== '0' ? id : null;
}

/**
 * 既存 .env（並行配列＋単一ギルド前提）から初期設定を作る。
 * 移行時の初期値はネタバレ自動更新OFF・マイセカイ自動投稿OFFで、
 * お知らせ投稿と放送局イベント作成は現行維持。ランキングは
 * 投稿先が未設定なので無効から始まる。
 */
export function migrateEnvSettings(env = process.env) {
  const guildIds = parseIdList(env.GUILD_ID);
  const channelIds = parseIdList(env.ANNOUNCEMENT_CHANNEL_ID);
  const eventChannelIds = parseIdList(env.EVENT_CHANNEL_ID);
  const guilds = {};

  const ensure = (guildId) => {
    if (!guilds[guildId]) guilds[guildId] = defaultGuildSettings();
    return guilds[guildId];
  };

  guildIds.forEach((guildId, i) => {
    const settings = ensure(guildId);
    const channelId = cleanId(channelIds[i]);
    settings.announcement = {
      enabled: Boolean(channelId),
      channelId,
    };
    // 旧 ANNOUNCEMENT_ROLE_IDS のメンション先は移行しない。
    // DM購読は本人のオプトインが前提で、ロール保持者を
    // 自動で宛先にはしない。
    settings.dm = { enabled: true };
    const voiceChannelId = cleanId(eventChannelIds[i]);
    settings.broadcast = {
      enabled: Boolean(voiceChannelId),
      voiceChannelId,
    };
  });

  const spoilerGuildId = cleanId(env.SPOILER_GUILD_ID);
  if (spoilerGuildId) {
    ensure(spoilerGuildId).spoiler = {
      enabled: false,
      channelId: cleanId(env.SPOILER_CHANNEL_ID),
      roleId: cleanId(env.SPOILER_ROLE_ID),
      noticeChannelId: cleanId(env.SPOILER_NOTICE_CHANNEL_ID),
    };
  }
  const mysekaiGuildId = cleanId(env.MYSEKAI_GUILD_ID);
  if (mysekaiGuildId) {
    ensure(mysekaiGuildId).mysekai = {
      enabled: false,
      channelId: cleanId(env.MYSEKAI_TITLE_CHANNEL),
    };
  }
  return guilds;
}

export function emptyState() {
  return {
    version: 1,
    initializedAt: null,
    // お知らせ取得カーソル（startAt のミリ秒）。処理が完了した
    // お知らせの startAt まで進める。
    cursorMs: null,
    // announcementId -> { title, startAt, actions: { guildId: { action: doneAt } },
    //                     completedAt }
    processed: {},
    // マスター未更新で解決できていない新曲トリガー
    pendingSongs: [],
    guilds: {},
    rankings: {},
    // rankingId -> { rankingId, guildId, channelId, messageId, lastHash, hasImage }
    // （旧集約ボードの `${guildId}:${channelId}` キーは初回更新時に引き継ぐ）
    boards: {},
    // guildId -> { userId: { enabled, updatedAt } }
    dmSubscriptions: {},
    // `${announcementId}:${guildId}` -> DM送信記録（再起動後の再開用）
    dmDeliveries: {},
    // messageId -> { playersHash, updatedAt }
    // イベント装飾を付け直し済みのリザルトカード内容ハッシュ。
    // 手入力修正で内容が変わったときだけ再判定するための記録
    cardDecorations: {},
    // `${guildId}:${channelId}` -> 購読ボタンが付いている最新投稿
    dmButtonMessages: {},
    // ボタン除去に失敗した旧投稿（次回に再試行する）
    dmButtonStale: [],
  };
}

function normalizeGuildSettings(raw) {
  const base = defaultGuildSettings();
  if (!raw || typeof raw !== 'object') return base;
  for (const key of ['announcement', 'dm', 'broadcast', 'spoiler', 'mysekai', 'ranking', 'revival']) {
    if (raw[key] && typeof raw[key] === 'object') {
      base[key] = { ...base[key], ...raw[key] };
      base[key].enabled = base[key].enabled === true;
    }
  }
  // 旧設定の announcement.mention は無視して落とす
  delete base.announcement.mention;
  // 旧設定の ranking.channelId は、リザルトとボードの両方に
  // 同じチャンネルが設定されていたものとして移行する
  const legacyRankingChannelId = cleanId(base.ranking.channelId);
  base.ranking.resultChannelId = cleanId(base.ranking.resultChannelId)
    ?? legacyRankingChannelId;
  base.ranking.boardChannelId = cleanId(base.ranking.boardChannelId)
    ?? legacyRankingChannelId;
  delete base.ranking.channelId;
  // 復刻設定が無い旧stateは、新曲チャレンジONのギルドでONへ移行する。
  // 開始判定は最後の新曲追加から引くため、移行直後に勝手には始まらない
  if (!raw.revival || typeof raw.revival !== 'object') {
    base.revival.enabled = base.ranking.enabled === true;
  }
  base.updatedBy = raw.updatedBy ?? null;
  base.updatedAt = raw.updatedAt ?? null;
  return base;
}

/** アクションを有効化できるか。宛先が無いままONにしないための判定。 */
export function canEnableAction(settings, action) {
  switch (action) {
    case 'announcement':
      return settings.announcement.channelId
        ? { ok: true }
        : { ok: false, reason: 'お知らせ投稿先チャンネルが未設定だよ' };
    case 'dm':
      return { ok: true };
    case 'broadcast':
      return settings.broadcast.voiceChannelId
        ? { ok: true }
        : { ok: false, reason: '放送局イベントの開催VCが未設定だよ' };
    case 'spoiler':
      return settings.spoiler.channelId && settings.spoiler.roleId
        ? { ok: true }
        : { ok: false, reason: 'ネタバレチャンネルとロールが未設定だよ' };
    case 'mysekai':
      return settings.mysekai.channelId
        ? { ok: true }
        : { ok: false, reason: 'マイセカイ投稿先チャンネルが未設定だよ' };
    case 'revival': {
      if (!settings.ranking.enabled) {
        return { ok: false, reason: '先に新曲チャレンジをONにしてね' };
      }
      const missing = [];
      if (!settings.ranking.resultChannelId) missing.push('リザルトチャンネル');
      if (!settings.ranking.boardChannelId) missing.push('ボードチャンネル');
      return missing.length
        ? { ok: false, reason: `${missing.join('と')}が未設定だよ` }
        : { ok: true };
    }
    case 'ranking': {
      const missing = [];
      if (!settings.ranking.resultChannelId) missing.push('リザルトチャンネル');
      if (!settings.ranking.boardChannelId) missing.push('ボードチャンネル');
      return missing.length
        ? { ok: false, reason: `${missing.join('と')}が未設定だよ` }
        : { ok: true };
    }
    default:
      return { ok: false, reason: '不明なアクションだよ' };
  }
}

export class AnnouncementRankingStore {
  constructor(dataDir, { env = process.env, logger = console } = {}) {
    this.dataDir = dataDir;
    this.filePath = path.join(dataDir, 'state.json');
    this.env = env;
    this.logger = logger;
    this.state = emptyState();
    this.loaded = false;
  }

  /**
   * 状態を読み込む。ファイルが無ければ .env から初期設定を移行し、
   * カーソルは initialCursorMs（過去のお知らせを一斉実行しないため
   * 呼び出し側で「今」近辺に決める）から始める。
   */
  load({ initialCursorMs = Date.now() } = {}) {
    fs.mkdirSync(this.dataDir, { recursive: true });
    if (!fs.existsSync(this.filePath)) {
      this.state = emptyState();
      this.state.guilds = migrateEnvSettings(this.env);
      this.state.initializedAt = new Date().toISOString();
      this.state.cursorMs = initialCursorMs;
      this.loaded = true;
      this.save();
      return this.state;
    }
    try {
      const parsed = JSON.parse(fs.readFileSync(this.filePath, 'utf8'));
      this.state = { ...emptyState(), ...parsed };
      if (!this.state.processed || typeof this.state.processed !== 'object') {
        this.state.processed = {};
      }
      if (!Array.isArray(this.state.pendingSongs)) this.state.pendingSongs = [];
      if (!this.state.rankings || typeof this.state.rankings !== 'object') {
        this.state.rankings = {};
      }
      if (!this.state.boards || typeof this.state.boards !== 'object') {
        this.state.boards = {};
      }
      if (!this.state.dmSubscriptions
          || typeof this.state.dmSubscriptions !== 'object') {
        this.state.dmSubscriptions = {};
      }
      if (!this.state.dmDeliveries
          || typeof this.state.dmDeliveries !== 'object') {
        this.state.dmDeliveries = {};
      }
      if (!this.state.cardDecorations
          || typeof this.state.cardDecorations !== 'object') {
        this.state.cardDecorations = {};
      }
      if (!this.state.dmButtonMessages
          || typeof this.state.dmButtonMessages !== 'object') {
        this.state.dmButtonMessages = {};
      }
      if (!Array.isArray(this.state.dmButtonStale)) {
        this.state.dmButtonStale = [];
      }
      const guilds = {};
      for (const [guildId, raw] of Object.entries(this.state.guilds ?? {})) {
        guilds[guildId] = normalizeGuildSettings(raw);
      }
      this.state.guilds = guilds;
      if (typeof this.state.cursorMs !== 'number') {
        this.state.cursorMs = initialCursorMs;
      }
    } catch (err) {
      const backup = `${this.filePath}.broken-${Date.now()}`;
      this.logger.error(
        `[announcement-ranking] 状態ファイルが読めないため ${backup} へ退避して初期化します:`,
        err,
      );
      try {
        fs.renameSync(this.filePath, backup);
      } catch {
        /* 退避できなくても続行する */
      }
      this.state = emptyState();
      this.state.guilds = migrateEnvSettings(this.env);
      this.state.initializedAt = new Date().toISOString();
      this.state.cursorMs = initialCursorMs;
    }
    this.loaded = true;
    return this.state;
  }

  save() {
    fs.mkdirSync(this.dataDir, { recursive: true });
    const tmpPath = `${this.filePath}.tmp-${process.pid}`;
    fs.writeFileSync(tmpPath, JSON.stringify(this.state, null, 2));
    fs.renameSync(tmpPath, this.filePath);
  }

  /** ギルド設定を返す。無ければ .env 移行分／既定値で作って保存する。 */
  guildSettings(guildId) {
    const id = String(guildId);
    if (!this.state.guilds[id]) {
      const migrated = migrateEnvSettings(this.env);
      this.state.guilds[id] = migrated[id] ?? defaultGuildSettings();
      this.save();
    }
    return this.state.guilds[id];
  }

  updateGuildSettings(guildId, updater, updatedBy = null) {
    const settings = this.guildSettings(guildId);
    updater(settings);
    settings.updatedBy = updatedBy;
    settings.updatedAt = new Date().toISOString();
    this.save();
    return settings;
  }

  /** DM購読状態。未登録はOFF（オプトイン前提）。 */
  isDmSubscribed(guildId, userId) {
    return this.state.dmSubscriptions?.[String(guildId)]?.[String(userId)]
      ?.enabled === true;
  }

  setDmSubscription(guildId, userId, enabled) {
    const gid = String(guildId);
    const uid = String(userId);
    this.state.dmSubscriptions ??= {};
    this.state.dmSubscriptions[gid] ??= {};
    this.state.dmSubscriptions[gid][uid] = {
      enabled: Boolean(enabled),
      updatedAt: new Date().toISOString(),
    };
    this.save();
    return Boolean(enabled);
  }

  dmSubscribers(guildId) {
    const entries = this.state.dmSubscriptions?.[String(guildId)] ?? {};
    return Object.entries(entries)
      .filter(([, v]) => v?.enabled === true)
      .map(([userId]) => userId);
  }
}
