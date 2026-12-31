/**
 * ==============================================================================
 * 経験値・レベル計算ロジックモジュール (logic.js)
 * ==============================================================================
 * 旧 discord-level-bot の logic.js の移植。係数類は
 * <LEVEL_DATA_DIR>/config/logic.json から読み込む（config/logic.example.json 参照）。
 * 設定ファイルが無い・壊れている場合は、下記のデフォルト値で動作する。
 *
 * 1. レベル曲線 (`calcLevelInfo`)
 *    レベル n に必要な累計XPを二次式 S(n) = a*n^2 + b*n + c で定義し、
 *    解の公式で現在のレベルを O(1) で逆算する。
 * 2. テキストXP (`calculateTextXp`)
 *    文字数に対する対数モデル × 前回発言からの経過時間による係数。
 *    連投時は係数が小さくなり、スパム的な稼ぎを抑制する。
 * 3. ボイスXPレート (`calculateVoiceXpRate`)
 *    自身のミュート/デフ状態と、同室メンバーの状態から秒間レートを決める。
 * ==============================================================================
 */
import fs from 'node:fs';

// デフォルト値（config/logic.json が無い場合のフォールバック。
// 運用に合わせて config/logic.json で上書きすること）
const DEFAULT_CONFIG = {
  levelCurve: {
    quadratic: 10,
    linear: 10,
    constant: -20,
  },
  textXp: {
    charCoefficient: 10,
    cooldownSeconds: 60,
    spamThresholdSeconds: 1,
    minMultiplier: 0.01,
    // メディア（添付・スタンプ）投稿の最低文字数換算。0 で無効。
    mediaMinimumContentLength: 0,
  },
  voiceXp: {
    intervalSeconds: 60,
    rates: {
      deaf: 0,
      muted: 1,
      alone: 1,
      listener: 2,
      speaker: 5,
    },
  },
  // ポモドーロ完遂EXP（集中滞在1分あたり）。既定0で無効。
  // 本番の値は config/logic.json 側でだけ設定する
  // （係数を公開リポジトリの既定値・exampleに入れない方針）。
  pomodoroXp: {
    xpPerFocusMinute: 0,
  },
  // 新曲チャレンジEXP（対象曲リザルトの難易度ごとの初投稿と、
  // 全難易度投稿ボーナス）。既定0で無効。本番の値は
  // config/logic.json 側でだけ設定する（pomodoroXp と同じ方針）。
  newSongXp: {
    xpPerDifficulty: 0,
    allDifficultiesBonusXp: 0,
  },
};

function isFiniteNumber(v) {
  return typeof v === 'number' && Number.isFinite(v);
}

// 設定ファイルの値を検証しつつデフォルトへマージする。
// 数値でない項目はデフォルトのままにする。
function mergeConfig(base, override) {
  if (!override || typeof override !== 'object') return base;
  for (const [key, value] of Object.entries(override)) {
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      if (base[key] && typeof base[key] === 'object') {
        mergeConfig(base[key], value);
      }
    } else if (isFiniteNumber(value) && key in base) {
      base[key] = value;
    }
  }
  return base;
}

export function createLogic(configPath) {
  let config = structuredClone(DEFAULT_CONFIG);

  function reloadConfig() {
    try {
      const raw = fs.readFileSync(configPath, 'utf8');
      config = mergeConfig(structuredClone(DEFAULT_CONFIG), JSON.parse(raw));
    } catch (err) {
      // 設定が無い・壊れている場合はデフォルト値で動作する
      config = structuredClone(DEFAULT_CONFIG);
    }
    return config;
  }

  reloadConfig();

  // レベル n に必要な累計XP
  function totalXpForLevel(n) {
    const { quadratic: a, linear: b, constant: c } = config.levelCurve;
    return a * n * n + b * n + c;
  }

  function calcLevelInfo(xp) {
    const { quadratic: a, linear: b, constant: c } = config.levelCurve;

    const level1Base = totalXpForLevel(1);
    const level2Base = totalXpForLevel(2);
    if (xp < level2Base) {
      return { lvl: 1, base: level1Base, nextReq: level2Base - level1Base };
    }

    // 二次方程式 a*n^2 + b*n + (c - xp) = 0 の解の公式により現在のレベル n を算出
    const n = Math.floor((-b + Math.sqrt(b * b - 4 * a * (c - xp))) / (2 * a));

    const base = totalXpForLevel(n);
    const nextReq = totalXpForLevel(n + 1) - base;

    return { lvl: n, base, nextReq };
  }

  function calculateTextXp(contentLength, lastMessageTime, now = Date.now(), options = {}) {
    const {
      charCoefficient,
      cooldownSeconds,
      spamThresholdSeconds,
      minMultiplier,
      mediaMinimumContentLength,
    } = config.textXp;
    const diffSeconds = (now - lastMessageTime) / 1000;

    // --- 1. 時間係数の算出 ---
    let timeMultiplier = Math.min(diffSeconds / cooldownSeconds, 1.0);
    if (diffSeconds < spamThresholdSeconds) timeMultiplier = minMultiplier;

    // --- 2. 文字数ポイントの算出 ---
    // メディア投稿は設定が有効な場合だけ最低文字数換算を適用する
    // （画像・スタンプだけの投稿が文字数0でXPゼロになるのを防ぐ）。
    const effectiveLength =
      options.hasMedia && mediaMinimumContentLength > 0
        ? Math.max(contentLength, mediaMinimumContentLength)
        : contentLength;
    const charPoints = charCoefficient * Math.log10(effectiveLength + 1);

    // --- 3. 最終経験値 ---
    return Math.round(charPoints * timeMultiplier);
  }

  // excludeUserIds はアカウント統合の連携アカウント。同一人物の
  // 別アカウントは「周囲の人間」に数えない（メイン+サブだけのVCを
  // ぼっち判定にするため）。
  function calculateVoiceXpRate(member, excludeUserIds = []) {
    const { intervalSeconds, rates } = config.voiceXp;
    const perSecond = (xpPerInterval) => xpPerInterval / intervalSeconds;

    const channel = member.voice.channel;
    if (!channel) return 0;

    const excluded = new Set([...excludeUserIds].map(String));
    // 1. 周囲の「人間」の状態を取得（Botは人数に数えない）
    const others = channel.members.filter(
      (m) => !m.user.bot && m.id !== member.id && !excluded.has(String(m.id)),
    );

    // 2. 人間が自分1人だけ（他はBotだけ）なら、ミュート/デフ状態に
    //    かかわらずぼっち判定を優先する
    if (others.size === 0) {
      return perSecond(rates.alone);
    }

    // 3. 自身の無効化状態のチェック
    if (member.voice.selfDeaf || member.voice.deaf) return perSecond(rates.deaf);
    if (member.voice.selfMute || member.voice.mute) return perSecond(rates.muted);

    const hasActiveListener = others.some(
      (m) => !m.voice.selfDeaf && !m.voice.deaf,
    );
    const hasActiveSpeaker = others.some(
      (m) =>
        !m.voice.selfDeaf && !m.voice.deaf && !m.voice.selfMute && !m.voice.mute,
    );

    if (hasActiveSpeaker) return perSecond(rates.speaker);
    if (hasActiveListener) return perSecond(rates.listener);

    return perSecond(rates.alone);
  }

  // ポモドーロ完遂EXPのレート（集中滞在1分あたり）。
  // 未設定・0・負数は無効として扱う。
  function pomodoroXpPerFocusMinute() {
    const rate = config.pomodoroXp?.xpPerFocusMinute;
    return isFiniteNumber(rate) && rate > 0 ? rate : 0;
  }

  // 集中滞在秒数 → 完遂EXP（端数切り捨て。レート0なら常に0）。
  function calculatePomodoroXp(focusSeconds) {
    const rate = pomodoroXpPerFocusMinute();
    if (rate <= 0 || !isFiniteNumber(focusSeconds) || focusSeconds <= 0) {
      return 0;
    }
    return Math.floor((focusSeconds / 60) * rate);
  }

  // 新曲チャレンジEXPの金額。未設定・0・負数は無効として扱う。
  function newSongXpRates() {
    const per = config.newSongXp?.xpPerDifficulty;
    const bonus = config.newSongXp?.allDifficultiesBonusXp;
    return {
      xpPerDifficulty: isFiniteNumber(per) && per > 0 ? per : 0,
      allDifficultiesBonusXp:
        isFiniteNumber(bonus) && bonus > 0 ? bonus : 0,
    };
  }

  return {
    calcLevelInfo,
    calculateTextXp,
    calculateVoiceXpRate,
    pomodoroXpPerFocusMinute,
    calculatePomodoroXp,
    newSongXpRates,
    reloadConfig,
  };
}
