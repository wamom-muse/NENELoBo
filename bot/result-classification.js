/**
 * 複数枚添付されたリザルト画像の表示形式判定（純ロジック）。
 *
 * 判定表:
 * - 有効な結果が1枚もない           -> failed
 * - 1枚でも複数人（マルチ）の結果   -> team（有効分を全員集約）
 * - 全て1人結果で2枚以上            -> medley（曲別＋合計）
 * - 全て1人結果で1枚だけ            -> single
 *
 * リザルトでない画像・認識失敗・混雑（busy）の画像は「除いた画像」
 * として数え、有効分だけで判定する。以前は失敗画像が1枚混ざると
 * メドレー判定が外れて複数人（対戦）扱いになっていたが、その
 * フォールバックは廃止した（2026-12-17 本人許可）。
 *
 * 対戦画面（WIN/LOSE）は python-result-calc 側で投稿者の1人結果として
 * 返るので、複数枚まとめればそのままメドレーになる。
 */
export function classifyOCRResults(ocrResults) {
  const validImages = []; // { imageIndex, players: [{ imageIndex, playerIndex, ... }] }
  const skippedImageIndexes = [];
  const errors = [];
  let skippedCount = 0;

  (ocrResults || []).forEach((result, imageIndex) => {
    if (!result || !Array.isArray(result.results)) {
      errors.push({ imageIndex, type: 'no_results', message: 'APIレスポンスが無効です' });
      skippedCount += 1;
      skippedImageIndexes.push(imageIndex);
      return;
    }
    const players = [];
    result.results.forEach((player, playerIndex) => {
      if (player.error) {
        errors.push({ imageIndex, playerIndex, type: 'player_error', message: player.error });
      } else {
        players.push({ imageIndex, playerIndex, ...player });
      }
    });
    if (players.length === 0) {
      skippedCount += 1;
      skippedImageIndexes.push(imageIndex);
      return;
    }
    validImages.push({ imageIndex, players });
  });

  const base = {
    validImageIndexes: validImages.map(v => v.imageIndex),
    skippedImageIndexes,
    skippedCount,
    errors,
  };

  if (validImages.length === 0) {
    return { kind: 'failed', players: [], ...base };
  }
  if (validImages.some(v => v.players.length >= 2)) {
    return { kind: 'team', players: validImages.flatMap(v => v.players), ...base };
  }
  const players = validImages.map(v => v.players[0]);
  if (players.length >= 2) {
    return { kind: 'medley', players, ...base };
  }
  return { kind: 'single', players, ...base };
}

/** 除いた画像があるときの本文注記。無ければ空文字。 */
export function skippedImagesNote(skippedCount) {
  if (!skippedCount) return '';
  return `（リザルトとして読めなかった画像${skippedCount}枚を除いて計算しています）`;
}
