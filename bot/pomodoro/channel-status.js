// VCチャンネルステータス（ボイスチャンネルのステータス文面）連携。
//
// Discord API: PUT /channels/{channel_id}/voice-status
// body { status: string | null }（最大500字、nullでクリア）。
// 必要権限は SET_VOICE_CHANNEL_STATUS (1<<48)。設定するユーザーが
// そのVCに接続していない場合は MANAGE_CHANNELS も必要で、
// NENELoBo 本体はVC未接続なので両方要る。
//
// discord.js のバージョン差に依存しないよう、専用メソッドではなく
// client.rest.put へ文字列ルートで叩き、権限ビットも BigInt 定数で
// 判定する（実測: discord.js 14.28.1 には PermissionFlagsBits.
// SetVoiceChannelStatus と Routes.channelVoiceStatus があるが、
// package.json の指定は ^14.7.1 系なので古い解決でも壊れない形にする）。
//
// 失敗しても例外は投げない。タイマー本体を壊さず、結果だけ返す。

export const SET_VOICE_CHANNEL_STATUS = 1n << 48n;
export const MANAGE_CHANNELS = 1n << 4n;
export const ADMINISTRATOR = 1n << 3n;

export const REQUIRED_PERMISSIONS = [
  {
    bit: SET_VOICE_CHANNEL_STATUS,
    name: 'チャンネルステータスの設定',
    code: 'SET_VOICE_CHANNEL_STATUS',
  },
  {
    bit: MANAGE_CHANNELS,
    name: 'チャンネルの管理',
    code: 'MANAGE_CHANNELS',
  },
];

// フェーズ別ステータス文面の既定値。{cycle} {cycles} {minutes} を置換する。
export const DEFAULT_STATUS_TEXTS = {
  work: '🍅 集中中 {cycle}/{cycles}',
  break: '☕ 休憩中',
  long_break: '🌙 長休憩中',
  paused: '⏸ 一時停止中',
};

export const STATUS_TEXT_KEYS = Object.keys(DEFAULT_STATUS_TEXTS);
export const STATUS_TEXT_MAX_LENGTH = 100;

// 既定に戻す指定として受け付ける文字列（空文字・空白のみも同じ扱い）。
export const STATUS_TEXT_RESET_VALUES = ['', 'default'];

export const DEFAULT_GUILD_SETTINGS = {
  channelStatus: true,
  // 一時VCへ最初の人が入ったときのダッシュボード自動表示（既定ON）
  autoDashboard: true,
  texts: { ...DEFAULT_STATUS_TEXTS },
};

/**
 * 保存済みギルド設定（上書き分だけの形でもよい）を既定値で埋めて返す。
 * 壊れた値（型違い・長すぎる文面・未知キー）は既定へ落とす。
 */
export function resolveGuildSettings(raw) {
  const settings = {
    channelStatus: DEFAULT_GUILD_SETTINGS.channelStatus,
    autoDashboard: DEFAULT_GUILD_SETTINGS.autoDashboard,
    texts: { ...DEFAULT_STATUS_TEXTS },
  };
  if (!raw || typeof raw !== 'object') return settings;
  if (typeof raw.channelStatus === 'boolean') {
    settings.channelStatus = raw.channelStatus;
  }
  if (typeof raw.autoDashboard === 'boolean') {
    settings.autoDashboard = raw.autoDashboard;
  }
  if (raw.texts && typeof raw.texts === 'object') {
    for (const key of STATUS_TEXT_KEYS) {
      const value = raw.texts[key];
      if (
        typeof value === 'string' &&
        value.trim() !== '' &&
        [...value].length <= STATUS_TEXT_MAX_LENGTH
      ) {
        settings.texts[key] = value;
      }
    }
  }
  return settings;
}

/**
 * パネル設定の入力を検証する。
 * input: { channelStatus, autoDashboard, workText, breakText,
 *          longBreakText, pausedText }
 * 未指定（null/undefined）は変更なし。文面の空文字・空白のみ・"default"
 * は「既定に戻す」として texts[key] = null にする。
 * 戻り値 { ok, errors, changes: { channelStatus?, autoDashboard?,
 *          texts: {key: string|null} } }
 */
export function validateConfigInput(input = {}) {
  const errors = [];
  const changes = { texts: {} };

  if (input.channelStatus != null) {
    if (typeof input.channelStatus !== 'boolean') {
      errors.push('ステータス表示は true / false で指定してね');
    } else {
      changes.channelStatus = input.channelStatus;
    }
  }

  if (input.autoDashboard != null) {
    if (typeof input.autoDashboard !== 'boolean') {
      errors.push('入室時の自動表示は true / false で指定してね');
    } else {
      changes.autoDashboard = input.autoDashboard;
    }
  }

  const fields = [
    ['workText', 'work', '集中中の文面'],
    ['breakText', 'break', '休憩中の文面'],
    ['longBreakText', 'long_break', '長休憩中の文面'],
    ['pausedText', 'paused', '一時停止中の文面'],
  ];
  for (const [inputKey, textKey, label] of fields) {
    const value = input[inputKey];
    if (value == null) continue;
    if (typeof value !== 'string') {
      errors.push(`${label} は文字列で指定してね`);
      continue;
    }
    const trimmed = value.trim();
    if (STATUS_TEXT_RESET_VALUES.includes(trimmed.toLowerCase())) {
      changes.texts[textKey] = null; // 既定に戻す
      continue;
    }
    if ([...trimmed].length > STATUS_TEXT_MAX_LENGTH) {
      errors.push(`${label} は ${STATUS_TEXT_MAX_LENGTH}字までだよ`);
      continue;
    }
    changes.texts[textKey] = trimmed;
  }

  if (errors.length > 0) return { ok: false, errors, changes: null };
  const hasChanges =
    changes.channelStatus !== undefined ||
    changes.autoDashboard !== undefined ||
    Object.keys(changes.texts).length > 0;
  return { ok: true, errors: [], changes, hasChanges };
}

// テンプレートの {cycle} {cycles} {minutes} を置換する。
// minutes はそのフェーズの分数（一時停止中は止めているフェーズの分数）。
export function renderStatusText(template, session) {
  const minutes = {
    work: session.workMinutes,
    break: session.breakMinutes,
    long_break: session.longBreakMinutes,
  }[session.phase];
  return String(template)
    .replaceAll('{cycle}', String(session.cycle))
    .replaceAll('{cycles}', String(session.cycles))
    .replaceAll('{minutes}', String(minutes ?? ''));
}

// セッションの現在状態に対応するステータス文面。
export function statusTextForSession(session, settings) {
  const key = session.paused ? 'paused' : session.phase;
  const template = settings?.texts?.[key] ?? DEFAULT_STATUS_TEXTS[key];
  return renderStatusText(template, session);
}

function toBitfield(value) {
  if (value == null) return null;
  if (typeof value === 'bigint') return value;
  if (typeof value === 'number' && Number.isFinite(value)) return BigInt(value);
  if (typeof value === 'string' && /^\d+$/.test(value)) return BigInt(value);
  // discord.js PermissionsBitField は .bitfield に bigint を持つ
  if (typeof value === 'object' && 'bitfield' in value) {
    return toBitfield(value.bitfield);
  }
  return null;
}

/**
 * Botの権限ビットフィールドから、ステータス設定に不足している権限を返す。
 * bitfield が判定できない形なら null（不明。警告は出さずAPI結果に任せる）。
 * Administrator があれば全権限ありとして不足なし。
 */
export function missingStatusPermissions(bitfieldValue) {
  const bitfield = toBitfield(bitfieldValue);
  if (bitfield == null) return null;
  if ((bitfield & ADMINISTRATOR) === ADMINISTRATOR) return [];
  return REQUIRED_PERMISSIONS.filter(
    ({ bit }) => (bitfield & bit) !== bit,
  );
}

/**
 * ステータス設定クライアント。set(id, text) / set(id, null) でクリア。
 * 例外は投げず { ok, status } を返す。restPut はテスト差し替え用。
 */
export function createChannelStatusClient(client, deps = {}) {
  const logger = deps.logger ?? console;
  const restPut =
    deps.restPut ??
    ((route, options) => {
      if (typeof client?.rest?.put !== 'function') {
        throw new Error('client.rest.put が使えません');
      }
      return client.rest.put(route, options);
    });

  return {
    async set(voiceChannelId, status) {
      if (!voiceChannelId) return { ok: false, status: 'no_channel' };
      try {
        await restPut(`/channels/${voiceChannelId}/voice-status`, {
          body: { status: status ?? null },
        });
        return { ok: true, status: status == null ? 'cleared' : 'set' };
      } catch (err) {
        logger.warn?.(
          `[pomodoro] VCステータスの${status == null ? 'クリア' : '設定'}に失敗 ` +
            `(channel=${voiceChannelId}):`,
          err?.message ?? err,
        );
        return { ok: false, status: 'api_error', error: err };
      }
    },
  };
}
