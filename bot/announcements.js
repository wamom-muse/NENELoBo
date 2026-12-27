// お知らせ連動の実装は announcement-ranking/ へ移した。
// 旧来の無条件実行（投稿・放送局イベント・ネタバレ・マイセカイ）は
// サーバーごとの設定で選べる形になり、新曲チャレンジも同じ
// サービスが担当する。このファイルは互換用の薄い入口だけ残す。
export function startAnnouncementScheduler(client, service) {
  service?.start();
}
