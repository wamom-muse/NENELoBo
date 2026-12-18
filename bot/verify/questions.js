// クイズ問題の読み込み・出題。旧 toS-Verify-Bot の questions.js の移植。
// questions.json は正解を含むためリポジトリには入れず、データボリューム側に置く
// （サンプルは questions.example.json）。
import fs from 'node:fs';

export function createQuestions(questionsPath) {
  function loadQuestions() {
    try {
      const rawData = fs.readFileSync(questionsPath, 'utf8');
      const questions = JSON.parse(rawData);

      const seenIds = new Set();
      const seenContents = new Set();
      const sanitized = [];

      for (let i = 0; i < questions.length; i++) {
        const q = questions[i];
        const baseId = q.id || `q_${i + 1}`;

        // 1. 完全重複のチェック（問題文・選択肢・正解インデックスがすべて同じならスキップ）
        const contentKey = `${q.question}_${JSON.stringify(q.choices)}_${q.answerIndex}`;
        if (seenContents.has(contentKey)) {
          console.warn(`[questions] 完全重複のためスキップしました: "${q.question}"`);
          continue;
        }
        seenContents.add(contentKey);

        // 2. ID重複の自動補正（中身は違うのにIDが被っている場合、末尾に _1, _2 を付与）
        let uniqueId = baseId;
        let counter = 1;
        while (seenIds.has(uniqueId)) {
          uniqueId = `${baseId}_${counter}`;
          counter++;
        }

        if (uniqueId !== baseId) {
          console.warn(`[questions] ID重複を自動補正しました: ${baseId} -> ${uniqueId}`);
        }

        seenIds.add(uniqueId);
        sanitized.push({
          ...q,
          id: uniqueId,
        });
      }

      return sanitized;
    } catch (err) {
      console.error('[questions] JSONの読み込み失敗:', err.message);
      return [];
    }
  }

  function pickRandomQuestions(n) {
    const questions = loadQuestions();
    const shuffled = [...questions];
    for (let i = shuffled.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [shuffled[i], shuffled[j]] = [shuffled[j], shuffled[i]];
    }
    return shuffled.slice(0, Math.min(n, shuffled.length));
  }

  function getQuestionsByIds(ids) {
    const questions = loadQuestions();
    return ids.map((id) => questions.find((q) => q.id === id)).filter(Boolean);
  }

  return { loadQuestions, pickRandomQuestions, getQuestionsByIds };
}

/**
 * 選択肢をシャッフルする。
 * 戻り値 order は「表示位置 -> 元の選択肢インデックス」の配列で、
 * サーバー側（セッション）でのみ保持し、正解位置をクライアントに漏らさない。
 */
export function shuffleChoices(question) {
  const order = question.choices.map((_, i) => i);
  for (let i = order.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [order[i], order[j]] = [order[j], order[i]];
  }
  return {
    choices: order.map((i) => question.choices[i]),
    order,
  };
}

/**
 * シャッフル後の表示位置で提出された回答が正解か判定する。
 */
export function isCorrectAnswer(question, order, submittedPosition) {
  if (!Array.isArray(order)) return false;
  const pos = Number(submittedPosition);
  if (!Number.isInteger(pos) || pos < 0 || pos >= order.length) return false;
  return order[pos] === question.answerIndex;
}
