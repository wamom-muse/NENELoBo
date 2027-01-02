# 運用メモ（NENELoBo-live）

サーバー本番環境の更新手順。構成の全体像は構造マップ参照。

## 構成

- サーバー上の配置: `~/NENELoBo-live`
- compose はリポジトリの `docker-compose.prod.yml` を使う
- イメージは GitHub Actions が main への push で GHCR にビルド＆push する（`:latest` とコミット sha タグ）
- サーバー側ではビルドしない

## 通常の更新（コードを変えたとき）

1. PR を main にマージし、CI のビルドが終わるのを待つ
2. サーバーで実行:

```bash
cd ~/NENELoBo-live
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml up -d
```

3. 確認:

```bash
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml logs --tail 50 bot
```

サービスを1つだけ更新したいときは `pull bot` / `up -d bot` のようにサービス名を指定できる。

## compose 自体を変えたとき

リポジトリ側で PR を作ってマージしたあと、サーバーで `git pull` してから通常の更新手順を行う。

## ロールバック

GHCR にはコミット sha タグのイメージも残っている。戻したい版の sha が分かれば、compose の `image:` を `ghcr.io/wamom-question/nenelobo/<service>:<sha>` に書き換えて `up -d` すればその版に戻せる。

## 注意

- labeling-app（:53750）は直接公開しない。compose では 127.0.0.1
  バインド＋ `LABELING_REQUIRE_AUTH=1`（dashboard の署名付きヘッダー
  必須）にしてあり、公開経路は dashboard 配下の `/labeling/` 中継のみ。
  鯖民ロール保持者は優先キューのラベル入力と「リザルトでない」申告
  （取り消し可）ができ、ラベル削除・対象外移動・エクスポート・
  精度評価はオーナー（.env の `LABELING_OWNER_ID`、無ければ既存の `TTS_OWNER_ID`）のみ。
  ロール確認は Bot トークンでギルドメンバーを引き、結果を
  セッションに約10分キャッシュする（剥奪の反映は最大その分遅れる）。
  Discord 同期は既存メッセージの編集のみで、新規投稿はしない。
  変更履歴は `data/labeling/audit.jsonl`、申告は
  `data/labeling/not-result.json` に残る。貢献件数は level 機能の
  定期ランキング発表（日間/週間/月間/年間）に「🏷️ ラベリング部門」
  として載る（前回発表時刻からの期間、ユーザー×画像のユニーク件数、
  オーナー除外。前回発表時刻は level データディレクトリの
  `labeling-ranking-state.json` に保持）。
- anchor-playground（:53753）は直撮りアンカー検出の公開試作。
  compose では 127.0.0.1 バインドで、公開経路は dashboard 配下の
  `/playground/` 中継のみ（認証なし、検索避け）。モデルは
  `/mnt/hdd1/services/nenelobo-anchor-models` に読み取り専用マウントし、
  失敗事例の任意提出は `/mnt/hdd1/services/nenelobo-anchor-submissions`
  に保存される。シークレット（.env）は渡さない。モデル配置手順と
  制限は `anchor-playground/README.md` 参照。
- dashboard（:53751）は Discord ログイン必須の公開用サービス。
  compose では既定で localhost バインドのみにしてあり、公開は Cloudflare
  Tunnel 経由だけにする。cloudflared がコンテナで動く環境では Tunnel
  コンテナから localhost に届かないため、`.env` の `DASHBOARD_BIND` に
  ホストの LAN IP を設定し、Tunnel の宛先も `http://<LAN IP>:53751` に
  する。その場合は LAN に開くので、ufw で LAN 内からのみ許可すること。

## ダッシュボード（リザルト確認・SEKAI rec連携）の初回設定

1. Discord 開発者ポータルで、Bot のアプリケーションに OAuth2 redirect URI
   `https://nenelobo.wamom.f5.si/auth/callback` を登録し、Client Secret を控える。
2. サーバーの `.env` に追記する（テンプレートは `[.env].txt` の末尾）:
   `DASHBOARD_DISCORD_CLIENT_SECRET`、`DASHBOARD_SESSION_SECRET`（ランダムな長い文字列）、
   `DASHBOARD_TOKEN_ENCRYPTION_KEY`（Fernet 鍵。未設定だと連携トークン登録が無効になる）。
   鍵は venv 無しで openssl だけで生成できる
   （Fernet 鍵は32バイト乱数の URL-safe Base64）:

   ```bash
   printf 'DASHBOARD_SESSION_SECRET=%s\n' "$(openssl rand -hex 32)" >> .env
   printf 'DASHBOARD_TOKEN_ENCRYPTION_KEY=%s\n' "$(openssl rand -base64 32 | tr '+/' '-_')" >> .env
   ```

   cloudflared がコンテナで動く環境では、あわせて `DASHBOARD_BIND` に
   ホストの LAN IP を設定する（未設定なら 127.0.0.1 バインド）。
   LAN に開くので ufw で LAN 内からのみ許可すること。
3. Cloudflare Tunnel に公開ホスト名 `nenelobo.wamom.f5.si` を追加する。
   宛先は `DASHBOARD_BIND` 未設定なら `http://localhost:53751`、
   LAN IP を設定した場合は `http://<LAN IP>:53751`。
4. CI のビルド完了を待ってから反映する:

```bash
cd ~/NENELoBo-live
bash ./update.sh bot bot-mini dashboard
```

5. Discord で `/nenelobo dashboard`（mini の場合は `/dashboard`）を実行し、リンクからログインできること、
   自分のリザルトが一覧に出ることを確認する。

トークン登録済みのユーザーが投稿したリザルトには「プロセカレートへ送信」
ボタンが付き、ダッシュボードを開かずに確認・送信できる（マルチは行選択、
メドレーは曲選択）。bot / bot-mini は dashboard の内部APIを呼ぶ形で、
共有シークレットは `DASHBOARD_SESSION_SECRET` から導出されるため
追加の `.env` 設定は不要。反映時は bot・bot-mini・dashboard・labeling-app
（カード再生成時のボタン付け直し）の更新が要る。

## 認証（verify、旧 toS-Verify-Bot の統合）

サーバー参加者向けの Web 認証（Discord OAuth2 ログイン → 選択式クイズ →
Cloudflare Turnstile → 認証ロール付与）。旧 toS-Verify-Bot を本体 Bot
プロセスへ統合したもので、`bot/verify/` にある。

- `VERIFY_*` 環境変数が未設定なら無効で、従来通り起動する。
  一部だけ設定すると不足分を警告ログに出して無効化される（本体は落ちない）。
- 有効化条件（必須）: `VERIFY_GUILD_ID`、`VERIFY_VERIFIED_ROLE_ID`、
  `VERIFY_UNVERIFIED_ROLE_ID`、`VERIFY_SESSION_SECRET`、
  `VERIFY_TURNSTILE_SITE_KEY`、`VERIFY_TURNSTILE_SECRET_KEY`、`VERIFY_BASE_URL`、
  および OAuth クライアント（`CLIENT_ID` と
  `DASHBOARD_DISCORD_CLIENT_SECRET` を流用可。明示するなら
  `VERIFY_DISCORD_CLIENT_ID` / `VERIFY_DISCORD_CLIENT_SECRET`）。
  一覧と既定値は `[.env].txt` の末尾を参照。
- Discord 側の前提: 開発者ポータルで SERVER MEMBERS INTENT を有効化し、
  Bot のロールを認証済み/非認証ロールより上位に置く。
  OAuth2 Redirects に `<VERIFY_BASE_URL>/auth/discord/callback` を登録する。
- データ配置: 既定で共有データボリューム内の
  `/app/data/verify/data.sqlite`（メンバー状態とセッション。スキーマは
  旧 auth-Bot と同一）と `/app/data/verify/questions.json`
  （正解入りのため git には入れない。サンプルは
  `bot/verify/questions.example.json`）。
  パスは `VERIFY_DB_PATH` / `VERIFY_QUESTIONS_PATH` で変更できる。
- Web サーバーは既定ポート 53752。compose では
  `${VERIFY_BIND:-127.0.0.1}:53752:53752` で公開する
  （dashboard の `DASHBOARD_BIND` と同じ方式）。

### 旧 auth-Bot からの移行手順

旧と新を同時稼働させると参加イベントが二重に走りウェルカムメッセージが
2通出るため、切替は次の順で行う（認証が止まるのは数分）。

1. 旧 auth-Bot を停止する。
2. 旧 `db/data.sqlite`（`-wal` / `-shm` があれば一緒に）と
   `data/questions.json` を `nenelobo-data/verify/` へコピーする。
3. `.env` に `VERIFY_*` を追記する。`VERIFY_SESSION_SECRET` は旧
   `SESSION_SECRET` と同じ値にすると進行中セッションが引き継がれる。
   cloudflared がコンテナで動く環境では `VERIFY_BIND` に LAN IP も設定する。
4. CI のビルド完了を待って `bash ./update.sh bot` で反映し、
   ログに `[verify] 認証機能を有効化しました` が出ることを確認する。
5. Cloudflare Tunnel の認証用ホスト名の宛先を 53752 へ変更する。
6. テストアカウントで参加 → ウェルカム → OAuth → クイズ → Turnstile →
   ロール付与を通しで確認する。
7. 問題なければ旧 auth アプリをサーバーから外してトークンをリセットし、
   旧デプロイ先をアーカイブする。

## 一時チャンネル（チケット / 一時VC）

Ticket Tool 相当の相談チケットと、PartyBeast 相当の一時ボイスチャンネルを
本体 Bot（`bot/temp-channels/`）に統合したもの。既定で有効で、設定は
Discord 上の管理者コマンドで行う（`.env` の追加設定は不要。
止めたいときだけ `TEMP_CHANNELS_ENABLED=0`）。

前提: Bot のロールに「チャンネルの管理」と、個人部屋モードでは
「メンバーを移動」権限が要る。コマンドはギルドコマンドとして即時登録され、
レベル機能のコマンドとは共有レジストリ（`bot/guild-commands.js`）で
和集合を登録するので、互いを消し合わない。状態（パネル・開いている
チケット・入口設定・生成済み一時VC）は共有データボリューム内の
`/app/data/temp-channels/state.json` に保存され、再起動後も引き継がれる。

### チケット

1. 管理者が `/ticket panel` でパネルを投稿する。オプションで投稿先、
   チケット用カテゴリ、担当ロール（未指定なら管理者のみ）、
   記録用チャンネル、文面、同時オープン上限を指定できる。
   記録用チャンネルは相談内容が残るので、見られる人を絞っておくこと。
2. メンバーがパネルのボタンを押すと、本人と管理者（+担当ロール）だけが
   見られる専用チャンネル `ticket-<名前>-0001` が作られる。
   同じパネルで上限を超えては開けない。
3. 担当は「担当する」ボタン、追加・削除は `/ticket add` / `/ticket remove`。
4. クローズ（ボタン or `/ticket close`）で記録（最大1000件の
   トランスクリプト）を記録用チャンネルと作成者DMへ送ってから
   チャンネルを削除する。記録を送れない場合はチャンネルを残す。
5. `/ticket status` でパネルと開いているチケットの一覧が見られる。
   パネルを消したいときはパネルメッセージ自体を削除すればよい
   （記録は起動時整合で掃除される）。

### 一時VC

入口ごとに2つのモードを選べる。設定は管理者の `/temp-voice setup`。

- **個人部屋（owner）**: 入口VCに入ると「{表示名}の部屋」が作られて
  本人が移動する。所有者は `/temp-voice rename` / `lock` / `unlock` /
  `limit` / `owner`（所有権の譲渡）で操作できる。所有者が抜けたら
  残った人に所有権が移り、全員抜けると猶予（既定5秒）後に部屋ごと消える。
- **増設（overflow）**: 入口VC（VC1）はそのまま使い、人が入ったら
  空きのVC2を用意する。VC2も埋まればVC3、という具合に常に空きが
  1つある状態を保ち、誰もいなくなれば増設分は全部消える。
  部屋名は入口名の末尾数字を差し替える（`name_template` の `{n}` でも指定可）。

入れる人は `access` で選べる。既定は入口VCの権限設定を引き継ぐので、
認証済みロールだけ入れる入口の隣に作ってもそのロールが入れる。
`access: 指定ロールだけ`（`allowed_role` 必須）で明示もでき、
`全員` / `所有者だけ` も選べる。`staff_role` を付けると担当ロールは
鍵付きでも入れて部屋の操作もできる。`bitrate`（kbps）で音質も指定できる。
設定を変えて setup し直すと、既存の部屋にも反映される。

どちらのモードでも、既定で聞き専用のテキストチャンネルがセットで
作られる（スマホでVC内チャットが開きづらい対策）。見られる人は
既定でVC参加者だけ（入ると見えるようになり、抜けると見えなくなる）。
`text_visibility: VCに入れる人全員` にすれば access の対象全員に見え、
`paired_text: false` で無効。

### アカウント統合（/link）

メイン垢とサブ垢を「1人」として扱う連携。メイン垢で `/link start`
して出たコード（10分有効・1回限り）をサブ垢で `/link confirm` すると
確定する。両方のアカウントを操作できる本人だけが連携できる。
`/link status` で状態確認、解除は管理者の `/link unlink` のみ。

連携すると、一時VCではどのアカウントで入っても聞き専テキストを
全アカウントで見られ、個人部屋の所有者操作もどのアカウントからでも
できる（部屋は1人1つ）。レベルEXPはメイン垢の行へ集約され、
連携時点の既存EXPは部門ごとに大きい方を残す（合算しない）。
同時に両アカウントがVCにいてもボイスEXPは1人分だけ。
解除するとEXPはメイン側に残り、サブ側は0から再スタートになる。
連携状態は共有データボリューム内の `/app/data/identity/state.json`
に保存され、止めたいときは `IDENTITY_ENABLED=0`。

### TTS-Bot 連携（聞き専テキストの自動読み上げ）

TTS-Bot の内部APIと連携すると、一時VCに人が入った時点で対応する
聞き専テキストの読み上げが自動で始まり、全員抜ける／部屋が消えると
止まる。入口VC（VC1）→その聞き専、増設VC（VC2）→その聞き専、
個人部屋→その聞き専、という対応で、複数VC同時は TTS-Bot の子Botが
担当する。聞き専なし（`paired_text: false`）の部屋は対象外。
手動 `/join` で始めた読み上げは連携の開始・停止では上書き・切断しない。

TTS 本体は compose の `tts-bot` サービスとして同居し、`bot` は
`depends_on: condition: service_healthy` で TTS 内部APIの healthz が
通るまで起動を待つ（起動順を考えなくてよい）。内部API URL は compose
側で `http://tts-bot:50036` に固定済みで、LAN IP・ufw 手順は不要。
シークレットは NENELoBo の `.env` 一本（`TTS_INTERNAL_API_SECRET`）で
両サービスへ渡る。未設定だと tts-bot が unhealthy のまま `bot` も
起動しないので、同居構成では必須。

TTS 固有の設定も同じ `.env` に `TTS_` プレフィックスで書く
（`TTS_DISCORD_TOKEN`、`TTS_COEIROINK_BASE_URL` は既存ブリッジポート
経由の `http://<ホストの LAN IP>:50035`、`TTS_ROOT_USER_IDS`、
`TTS_CHILD_TOKEN_ENCRYPTION_KEY` など。詳細は `[.env].txt`）。
データは既存の `~/SimpleTTSBot/data`・`voice_cache`・`Extra` を
そのままマウントする。systemd 版からの移行手順・更新手順・GHCR
パッケージの公開範囲は TTS-Bot リポジトリの `docs/docker.md`。

Bump読み上げ通知も同居構成で完結する。`bot` の BumpNotice が
compose ネットワーク内の `http://tts-bot:50030/bump`（既定。
`.env` の `TO_TTS_BOT_IP` で上書き可）へ POST し、認証ヘッダー
`X-Bump-Secret` には `.env` の `TTS_BUMP_SERVER_SECRET` が自動で
付く。受信側（tts-bot の BumpServer）にも compose が同じ値を渡す
ので、シークレットはこの `.env` 一本で済み、送信側の別途設定は
不要。使う場合は `TTS_BUMP_SERVER_ENABLED=true` と
`TTS_BUMP_SERVER_SECRET`（ランダム文字列）を書く。未設定/false
なら BumpServer は待ち受けず通知も届かない。BumpServer のポートは
ホストへ公開していない（コンテナ間だけ）。

更新の注意: `bash ./update.sh bot` では TTS は再起動しない。TTS だけ
更新するときはイメージ pull ＋ `tts-bot` 再作成のみ。全体 `up -d`
（引数なし）は TTS も再作成して読み上げが切れるので、普段はサービス名を
指定すること。
VCが消えると聞き専テキストも一緒に削除されるので、大事な話は残らない
前提で使うこと。

`/temp-voice status` で設定と稼働中の部屋、`/temp-voice disable` で
入口設定の解除ができる（使用中の部屋は空になった時点で片付く）。

## ポモドーロ（VC単位の共有タイマー）

VCに入って `/pomodoro` を実行すると自分だけに見えるパネルが出るので、
ボタンで開始・一時停止・再開・スキップ・終了・設定を選ぶ（既定:
集中25分/休憩5分/長休憩15分×4サイクル。分数・サイクル数・音量は
カスタム開始のフォーム、音とステータス表示はパネルのトグルで変更可。
ステータス表示の文面などギルド設定はパネルの「設定」から、変更は
サーバー管理権限を持つ人だけ）。同じVCでは1つだけ動き、操作は
同じVCのメンバーだけ、終了は開始者・管理者もできる。表示は Embed
1枚を編集し続け、フェーズ切替時だけテキストへ通知を投稿する。

一時VCの生成部屋（個人部屋・増設部屋）へ最初の人が入ると、聞き専
テキスト（無ければVCのテキストチャット）へ開始ダッシュボードが
自動で出る（既定ON、パネルの「設定」でギルドごとにOFF可）。
「やらない」で消すと部屋が空になるまで出ず、全サイクル完了時は
在室中なら再表示される。入口VC・通常VCでは出ない。

フェーズ切替の鳩時計音は TTS-Bot 内部API
（`POST /internal/tts/announce`、既存の `TTS_INTERNAL_API_*` を再利用）
へ依頼する。TTS-Bot がそのVCに入っているときだけ鳴り、いなければ
開始時に警告を出してテキスト通知だけで動く（自動入室はしない）。
状態は共有データボリューム内の `/app/data/pomodoro/state.json` に
保存され、再起動後も復元される。止めたいときは `POMODORO_ENABLED=0`、
対象ギルドを絞るときは `POMODORO_GUILD_IDS`。

全サイクル完遂時は、集中滞在が全集中時間の半分以上で、休憩通知の
「🙋 いるよ」チェックインが機会の半分以上だった人へボイスEXPを
付与できる（途中終了では付与しない）。レートはレベル機能の
`logic.json` の `pomodoroXp.xpPerFocusMinute`（集中滞在1分あたり）
で管理し、既定0では無効でチェックインボタンも出ない。有効化は
本番 `logic.json` へ値を入れて `/level-reload`（または再起動）。

## 画像カードの掃除（ボタン・状態・メッセージIDの手放し）

ラベル確定から30日経過した1人リザルトと、作成から30日経過した
チーム／メドレーのカードは、101%表示中なら100%に戻したうえで
切替ボタンを外し、カード状態ファイルと .ocr.json のメッセージID記録を
手放す（手放し後はラベル修正のDiscord反映と101%切替はできない）。
未確定のものは対象外。

labeling-app コンテナ内で実行する（既定は dry-run）:

```bash
docker compose -f docker-compose.prod.yml exec labeling-app python cleanup_cards.py            # dry-run
docker compose -f docker-compose.prod.yml exec labeling-app python cleanup_cards.py --execute  # 実行
```

1日1回の定期実行はサーバー側 cron で回す想定（設置は別途）。

## 過去カードの遡り調査・再描画

チーム／メドレーの旧カード（横長化前）は、カード状態ファイルと
候補チャンネルの履歴照合で特定できる分（確定マッチ）を再描画できる。
状態に無い投稿は候補として、返信参照先の元投稿の添付枚数と、
教師データ（.ocr.json の recognized_at）が元投稿〜候補投稿+60秒の
窓に厳密一致するかで復元判定する（添付1枚・教師データ1件・2人以上
ならチーム、添付n枚・教師データn件・各1人ならメドレー。ラベルが
あればラベル優先）。曖昧な候補は復元不可として理由が表示され、
編集対象にならない。

labeling-app コンテナ内で実行する（既定は dry-run）:

```bash
docker compose -f docker-compose.prod.yml exec labeling-app python scan_old_cards.py                      # dry-run（調査・復元判定と一覧）
docker compose -f docker-compose.prod.yml exec labeling-app python scan_old_cards.py --execute            # 確定マッチ分だけ再描画
docker compose -f docker-compose.prod.yml exec labeling-app python scan_old_cards.py --execute-candidates # 復元できた候補分だけ再描画
```

--execute と --execute-candidates は両方指定もできる。候補を再描画
した場合はカード状態ファイルが新規保存されるので、以降は101%切替や
掃除スクリプトの対象になる。

候補チャンネルは .ocr.json の記録から自動で集める。足りない場合は
`--channel <チャンネルID>`（複数可）か環境変数 `OLD_CARD_CHANNEL_IDS`
（カンマ区切り）で追加する。履歴取得は `--max-pages`（既定3ページ＝
チャンネルごと最大300件）で調整できる。

## リザルトチャンネル履歴の件数調査

教師データ拡充（過去のリザルト画像の大量取得）を検討するための
事前調査。画像はダウンロードせず、メッセージのメタデータだけを
遡って集計する（月別の投稿数・人間の画像枚数・容量・形式・
アスペクト比と、ダウンロード容量と OCR 所要時間の概算）。
投稿者名やメッセージ本文は出力しない。

bot コンテナ内で実行する（`DISCORD_TOKEN` と
`OCR_ALWAYS_CHANNEL_ID` を .env から読む。Bot に「チャンネルを
見る」「メッセージ履歴を読む」権限が必要）:

```bash
docker compose -f docker-compose.prod.yml exec bot node count-result-history.js
docker compose -f docker-compose.prod.yml exec bot node count-result-history.js --since all --json
```

既定では `OCR_ALWAYS_CHANNEL_ID` の先頭チャンネルを3年前まで遡る。
`--channel <id>` で対象変更、`--since YYYY-MM-DD|all` と
`--until YYYY-MM-DD` で期間指定、`--max-messages N` で上限、
`--delay-ms N` でページ間の待ち時間（既定200ms）を調整できる。
途中で失敗した場合は、それまでの集計を出して終了する。

### 過去画像の取得＋OCRバッチ

件数調査で規模を確認したら、`backfill-result-history.js` で
人間の画像だけを取得し、低優先度（`X-Nenelobo-Source:
labeling-app`）で OCR を回して、曲名null・難易度null・整合性NGの
割合を月別・アスペクト比別・形式別に集計する。保存先は既定で
`/app/data/backfill`（`manifest.json` と `images/`。
labeling-app の教師データとは分ける）。保存形式は教師データと
揃えてあり、ファイル名は投稿日時＋メッセージID＋添付ID、PNG は
ロスレスWebPに変換して小さい場合のみWebPで保存（JPEG/WebPは
そのまま）、予測は画像の隣に `<画像名>.ocr.json` サイドカーで
置く。選んだ分をそのまま `labeling/images` へ移せば教師データ
としてラベリングできる。サイドカーの有無がチェックポイントに
なるので、途中で止めても同じコマンドの再実行で続きから処理
できる。署名付き添付URLは保存せず、再開時はメッセージを
取り直して新しいURLを得る。

```bash
# 試しに50枚だけ
docker compose -f docker-compose.prod.yml exec bot node backfill-result-history.js --limit 50
# 全件（夜間など空いている時間に。2026-12-22調査では2748枚・OCR概算2.7〜3.8時間）
docker compose -f docker-compose.prod.yml exec bot node backfill-result-history.js
# 集計だけ見直す（Discordログインなし）
docker compose -f docker-compose.prod.yml exec bot node backfill-result-history.js --report-only
```

`--order newest|oldest`（処理順、既定は新しい順。途中停止しても
直近分から揃う）、`--collect-only`（manifest作成のみ）、`--download-only`、
`--ocr-only`（取得済み画像へのOCRのみ）、`--concurrency N`
（既定2）、`--refresh-manifest`（履歴を取り直す）、
`--out-dir DIR`、`--since` / `--until` / `--channel` が使える。
OCR の 429/503 は `retry_after` を尊重して再試行する。
メンバー投稿画像の取得になるため、実行前にサーバーで告知し、
削除希望に対応できるようにしておくこと。

取得済み画像の教師データへの昇格は `promote_backfill.py`
（labeling-app コンテナ内）で行う。予測サイドカーが書かれた
OCR完了分だけを、失敗ケース（曲名null・難易度null・結果なし・
エラー行）と判定数補正ありを優先して、新しい順に
`labeling/images` へコピーする（移動ではないのでバックフィルの
再開判定には影響しない）。既存教師データ・チャンネル間の重複は
sha256 で除外する。OCR 実行中でも完了分から昇格できるため、
全件OCRと並行してラベリングを始められる。反映は
`bash ./update.sh labeling-app` のみでよく、bot の更新は不要
（bot を更新すると実行中のバックフィル exec が止まる）。

```bash
# 件数確認だけ（dry-run）
docker compose -f docker-compose.prod.yml exec labeling-app python promote_backfill.py
# 200件まで昇格（繰り返し実行で追加分だけ進む）
docker compose -f docker-compose.prod.yml exec labeling-app python promote_backfill.py --execute --limit 200
```

`--include-ok N` で整合性OKもサンプルとして含められる。
曲名・難易度が合っていても判定数がずれる場合があるため、
全件を教師データにする場合は `--tiers 0,1,2` で整合性OKも
昇格対象にできる（キューの優先順位は失敗ケースが先）。
昇格はコピーであり、元画像の削除は OCR 全完了後に
`promote_backfill.py --cleanup`（dry-run）→
`--cleanup --execute` で行う。OCR 実行中に消すと再開判定が
壊れて再取得・再OCRになるため、掃除は最後にまとめて行う。

## 画像ハッシュキャッシュ

通常のリザルト送信で、過去に OCR 済みの同一画像が再投稿された
場合は、OCR と教師データへの重複保存を省いてキャッシュ済み予測を
返す。人間ラベルが確定している画像は、予測ではなくラベル値を
返す。索引は教師データと同じディレクトリの `hash-index.json`
（bot が単一ライター。無い・壊れている場合は画像走査で再構築し、
その間は通常処理に落ちる）。元画像と保存用変換後の両方の
sha256 で引くため、既存教師データやバックフィル分も対象になる。

OCR ロジックを改善したら、.env の `OCR_CACHE_EPOCH` の値を上げて
bot を再作成すると、古い世代の予測キャッシュが無効化される
（ラベル値は世代によらず返る）。debug 実行はキャッシュを迂回し、
サイドカーも上書きしない。結果なし・エラー行の予測もキャッシュ
する。ラベル修正で編集される Discord メッセージは最新の返信のみ
で、旧情報はサイドカーの `discord_history` に退避される。

## bot-mini の外部公開

bot-mini は外部サーバーへ招待して使ってもらう想定の軽量版。
入口は4つ: DMへの画像送信、メンション＋画像、`/calc`（添付）、
メッセージのコンテキストメニュー「リザルトを計算」。
サーバー管理者は `/watch set` で、投稿画像をすべて自動計算する
チャンネルを1サーバー1つ設定できる（解除 `/watch remove`、確認 `/watch status`）。

### 開発者ポータルの設定（手作業）

コード側は対応済みだが、以下は Discord 開発者ポータルでの設定が要る。

1. mini のアプリケーション → **Installation** タブで、
   **Guild Install** と **User Install** の両方を有効にする。
   User Install を有効にすると、mini が入っていないサーバーや DM でも
   `/calc`・「リザルトを計算」・`/help` 等がユーザーインストール経由で使える。
   既定のインストール設定（Default Install Settings）では
   Guild Install に `bot` と `applications.commands` スコープ、
   Bot の権限は「メッセージを送信」「埋め込みリンク」「ファイルを添付」
   「メッセージ履歴を読む」程度で足りる（管理権限は不要）。
2. **Bot** タブで **Message Content Intent** が有効なことを確認する
   （メンション判定・DM・watch チャンネルの画像検知に必要。従来通り）。
   サーバー数が増えて Privileged Intent の審査対象（100サーバー）になる場合は
   別途申請が要る。
3. 招待リンクは Installation タブの Install Link を使う。

### 自動退出とレート制限

- watch 設定は共有データボリュームの `mini-watch-channels.json` に
  guild_id / channel_id / last_ocr_at の3項目だけ保存する。
- 最後に OCR してから `MINI_AUTO_LEAVE_DAYS`（既定7日）経つと、
  1日前に watch チャンネルへ予告してから自動退出し、設定も削除する。
  自分のサーバーなど退出させたくないギルドは
  `MINI_LEAVE_EXEMPT_GUILD_IDS`（カンマ区切り）に入れること。
- watch 未設定のまま放置されたサーバーからの退出は既定ではしない。
  有効にする場合は `MINI_AUTO_LEAVE_UNCONFIGURED_DAYS` に日数を入れる
  （メンション運用だけの自分のサーバーがある場合は免除リスト必須）。
- レート制限はユーザー単位で1回/`MINI_RATE_INTERVAL_SECONDS`
  （既定120秒。プロセカの曲自体が2分以上かかるため）。
  watch チャンネルは複数人が同時に遊ぶ想定で、ギルド単位でも
  `MINI_WATCH_RATE_LIMIT_PER_MINUTE`（既定12/分）を併用する。
  混雑・エラーで処理されなかった分はカウントを戻すので、
  その場合はすぐ送り直せる（認識失敗はOCRが回っているので数える）。

### OCR 優先キュー

python-result-calc の `/ocr` は同時実行数を絞り（`OCR_MAX_CONCURRENT`、
既定2）、bot 本体由来（`X-Nenelobo-Source: bot`）を優先して
bot-mini / labeling-app リプレイ等を後回しにする。低優先も
`OCR_AGING_SECONDS`（既定60秒）待てば昇格するので飢餓にはならない。
待ち行列（`OCR_QUEUE_MAX`、既定20）や待ち時間
（`OCR_QUEUE_WAIT_SECONDS`、既定110秒）を超えたら 503 を返し、
bot / bot-mini は「混雑中」と表示する。キューの状態は
`/healthz` と bot-mini の `/ping` で見える。

注意: 高優先は運用者キー（`.env` の `OCR_API_KEY`）で認証された
bot 本体由来のリクエストだけ。ダッシュボード発行のユーザーキーと
匿名は、ヘッダーを詐称しても低優先のまま。ユーザーキーを1つでも
発行すると認証必須になるため、発行を始める前に必ず運用者キーを
設定して一括反映すること（手順と仕様は docs/api.md）。
また公開経路の :80 プロキシは
GET を遮断しているため、公開URLでは `GET /`・`GET /healthz` が
使えない。プロキシ側で GET を許可すると使えるようになる。

### 反映

```bash
cd ~/NENELoBo-live
bash ./update.sh bot bot-mini python-result-calc labeling-app
```

（CI のビルド完了を待ってから。コマンド一覧は bot-mini 起動時に
グローバル登録を上書きするので、旧 `report` はその時点で消える。）
