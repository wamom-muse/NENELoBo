// レベル（level）機能用ロガー。旧 discord-level-bot の logger.js の移植で、
// 本体ログと混ざっても分かるよう [level] プレフィックスを付ける。
const LOG_LEVELS = {
  DEBUG: 0,
  INFO: 1,
  WARN: 2,
  ERROR: 3,
};

// デフォルトは INFO
let currentLevel = LOG_LEVELS.INFO;

export const logger = {
  setLevel(levelName) {
    if (LOG_LEVELS[levelName] !== undefined) {
      currentLevel = LOG_LEVELS[levelName];
    }
  },

  debug(msg, ...args) {
    if (currentLevel <= LOG_LEVELS.DEBUG) {
      console.debug(`[level][DEBUG] ${msg}`, ...args);
    }
  },
  info(msg, ...args) {
    if (currentLevel <= LOG_LEVELS.INFO) {
      console.info(`[level][INFO] ${msg}`, ...args);
    }
  },
  warn(msg, ...args) {
    if (currentLevel <= LOG_LEVELS.WARN) {
      console.warn(`[level][WARN] ${msg}`, ...args);
    }
  },
  error(msg, ...args) {
    if (currentLevel <= LOG_LEVELS.ERROR) {
      console.error(`[level][ERROR] ${msg}`, ...args);
    }
  },
};
