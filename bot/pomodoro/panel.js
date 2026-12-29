// /pomodoro パネルの純粋ロジック（ボタン有効/無効・トグル状態の
// customId エンコード・モーダル入力パース）。
//
// コマンドはサブコマンドなしの単一 /pomodoro で、実行すると
// ephemeral パネルが出る。パネル状態（音・ステータス表示のトグル）は
// サーバー側に持たず、ボタンの customId にエンコードして持ち回る。
// customId の名前空間はセッションEmbedのボタン（pomodoro:<action>:<vcId>）
// と分けて pomodoro-panel: / pomodoro-panel-modal: を使う。

export const PANEL_PREFIX = 'pomodoro-panel';
export const PANEL_MODAL_PREFIX = 'pomodoro-panel-modal';
// 一時VC入室時の公開ダッシュボード用。対象VCを特定するため vcId を含む:
// pomodoro-dash:<action>:<vcId>:<sound>:<statusMode>
export const DASHBOARD_PREFIX = 'pomodoro-dash';
export const DASHBOARD_MODAL_PREFIX = 'pomodoro-dash-modal';

// パネルのトグル既定値: 音は鳩時計、ステータス表示はギルド設定に従う。
export const DEFAULT_PANEL_PREFS = { sound: 'cuckoo', statusMode: 'guild' };

const SOUND_VALUES = ['cuckoo', 'none'];
const STATUS_MODES = ['guild', 'on', 'off'];

export const PANEL_ACTIONS = [
  'start',
  'custom',
  'pause',
  'resume',
  'skip',
  'stop',
  'refresh',
  'config',
  'back',
  'toggle-sound',
  'toggle-status',
  'config-toggle',
  'config-toggle-auto',
  'config-edit',
  'config-reset',
];

export const DASHBOARD_ACTIONS = [
  'start',
  'custom',
  'dismiss',
  'toggle-sound',
  'toggle-status',
];

// トグル状態を正規化する（壊れた値は既定へ落とす）。
export function normalizePanelPrefs(prefs = {}) {
  return {
    sound: SOUND_VALUES.includes(prefs.sound)
      ? prefs.sound
      : DEFAULT_PANEL_PREFS.sound,
    statusMode: STATUS_MODES.includes(prefs.statusMode)
      ? prefs.statusMode
      : DEFAULT_PANEL_PREFS.statusMode,
  };
}

export function encodePanelCustomId(action, prefs) {
  const { sound, statusMode } = normalizePanelPrefs(prefs);
  return `${PANEL_PREFIX}:${action}:${sound}:${statusMode}`;
}

export function encodePanelModalCustomId(kind, prefs) {
  const { sound, statusMode } = normalizePanelPrefs(prefs);
  return `${PANEL_MODAL_PREFIX}:${kind}:${sound}:${statusMode}`;
}

/**
 * パネルの customId を解釈する。パネル用でなければ null。
 * 戻り値 { action, prefs }（モーダルは action に kind が入る）。
 */
export function decodePanelCustomId(customId) {
  const parts = String(customId ?? '').split(':');
  if (parts.length !== 4) return null;
  const [prefix, action, sound, statusMode] = parts;
  if (prefix !== PANEL_PREFIX && prefix !== PANEL_MODAL_PREFIX) return null;
  if (!action) return null;
  return { action, prefs: normalizePanelPrefs({ sound, statusMode }) };
}

export function encodeDashboardCustomId(action, voiceChannelId, prefs) {
  const { sound, statusMode } = normalizePanelPrefs(prefs);
  return `${DASHBOARD_PREFIX}:${action}:${voiceChannelId}:${sound}:${statusMode}`;
}

export function encodeDashboardModalCustomId(voiceChannelId, prefs) {
  const { sound, statusMode } = normalizePanelPrefs(prefs);
  return `${DASHBOARD_MODAL_PREFIX}:custom:${voiceChannelId}:${sound}:${statusMode}`;
}

/**
 * ダッシュボードの customId を解釈する。ダッシュボード用でなければ null。
 * 戻り値 { action, voiceChannelId, prefs }（モーダルは action='custom'）。
 */
export function decodeDashboardCustomId(customId) {
  const parts = String(customId ?? '').split(':');
  if (parts.length !== 5) return null;
  const [prefix, action, voiceChannelId, sound, statusMode] = parts;
  if (prefix !== DASHBOARD_PREFIX && prefix !== DASHBOARD_MODAL_PREFIX) {
    return null;
  }
  if (!DASHBOARD_ACTIONS.includes(action) || !voiceChannelId) return null;
  return {
    action,
    voiceChannelId,
    prefs: normalizePanelPrefs({ sound, statusMode }),
  };
}

// 音トグル: 鳩時計 ⇄ なし
export function toggleSoundPref(prefs) {
  const normalized = normalizePanelPrefs(prefs);
  return {
    ...normalized,
    sound: normalized.sound === 'cuckoo' ? 'none' : 'cuckoo',
  };
}

// ステータス表示トグル: ギルド設定に従う → ON → OFF → ギルド設定…
export function toggleStatusPref(prefs) {
  const normalized = normalizePanelPrefs(prefs);
  const next = { guild: 'on', on: 'off', off: 'guild' }[normalized.statusMode];
  return { ...normalized, statusMode: next };
}

// トグル状態を開始オプションへ変換する。
// statusMode 'guild' は channelStatus: null（ギルド設定に従う）。
export function prefsToStartInput(prefs) {
  const { sound, statusMode } = normalizePanelPrefs(prefs);
  return {
    sound,
    channelStatus:
      statusMode === 'guild' ? null : statusMode === 'on',
  };
}

export const STATUS_MODE_LABELS = {
  guild: 'ギルド設定に従う',
  on: '表示する',
  off: '表示しない',
};

/**
 * パネルのボタン有効/無効マトリクス。
 * state: 'none'（セッションなし）| 'running' | 'paused' | 'no-voice'
 * （実行者がVCにいない）。戻り値は action -> 有効か。
 */
export function panelButtonStates(state) {
  const hasSession = state === 'running' || state === 'paused';
  return {
    start: state === 'none',
    custom: state === 'none',
    pause: state === 'running',
    resume: state === 'paused',
    skip: hasSession,
    stop: hasSession,
    refresh: true,
    config: true,
    // トグルは開始時に適用するものなので、セッション中は触らせない
    'toggle-sound': !hasSession,
    'toggle-status': !hasSession,
  };
}

// セッションと実行者のVCからパネル状態を決める。
export function panelStateOf(session, actorVoiceChannelId) {
  if (!actorVoiceChannelId) return 'no-voice';
  if (!session) return 'none';
  return session.paused ? 'paused' : 'running';
}

// カスタム開始モーダルの欄定義（初期値は既定オプション）。
export const CUSTOM_START_FIELDS = [
  { id: 'work', key: 'workMinutes', label: '集中（分）一般は5以上' },
  { id: 'break', key: 'breakMinutes', label: '休憩（分）一般は3以上' },
  { id: 'long_break', key: 'longBreakMinutes', label: '長休憩（分）一般は3以上' },
  { id: 'cycles', key: 'cycles', label: 'サイクル数 一般は4まで' },
  { id: 'volume', key: 'volumePercent', label: '音量%（5〜30）' },
];

/**
 * カスタム開始モーダルの文字列入力を数値へパースする。
 * 空欄は未指定（既定値）として扱う。整数でない入力はエラー。
 * 範囲・一般ユーザー制限の検証は validateStartOptions 側で行う。
 * 戻り値 { ok, input, errors }（input は validateStartOptions へ渡す形）。
 */
export function parseCustomStartInput(values = {}) {
  const input = {};
  const errors = [];
  for (const { id, key, label } of CUSTOM_START_FIELDS) {
    const raw = values[id];
    if (raw == null || String(raw).trim() === '') continue;
    const text = String(raw).trim();
    if (!/^-?\d+$/.test(text)) {
      errors.push(`${label} は整数で入力してね（「${text}」は数値じゃないよ）`);
      continue;
    }
    input[key] = Number.parseInt(text, 10);
  }
  if (errors.length > 0) return { ok: false, input: null, errors };
  return { ok: true, input, errors: [] };
}

// 設定文面モーダルの欄定義（validateConfigInput の入力キーに対応）。
export const CONFIG_TEXT_FIELDS = [
  { id: 'work_text', key: 'workText', label: '集中中の文面', settingsKey: 'work' },
  { id: 'break_text', key: 'breakText', label: '休憩中の文面', settingsKey: 'break' },
  {
    id: 'long_break_text',
    key: 'longBreakText',
    label: '長休憩中の文面',
    settingsKey: 'long_break',
  },
  {
    id: 'paused_text',
    key: 'pausedText',
    label: '一時停止中の文面',
    settingsKey: 'paused',
  },
];
