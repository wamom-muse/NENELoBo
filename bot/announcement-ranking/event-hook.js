// リザルトカードのイベント仕様装飾フック。
//
// ocr.js（リザルト投稿の受付）と announcement-ranking サービス
// （開催中ランキングの集計）を循環importなしで繋ぐための登録口。
// サービス起動時に provider を登録し、未登録の間（初期化失敗・
// 起動直後）は装飾なしの従来カードになる。
//
// provider: async ({ guildId, channelId, userId, postedMs, kind, players })
//   => 装飾 payload（{ name, songs: [...] }）または null
// kind は 'single' | 'medley'。チーム・DM・bot-mini は対象外で
// 呼び出し側／provider 側の両方で弾く。

let provider = null;

export function setEventDecorationProvider(fn) {
  provider = typeof fn === 'function' ? fn : null;
}

export function getEventDecorationProvider() {
  return provider;
}

/** 登録中の provider が fn 本人のときだけ解除する（stop時の後片付け）。 */
export function clearEventDecorationProvider(fn) {
  if (provider === fn) provider = null;
}
