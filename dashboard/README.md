# dashboard（リザルト確認・SEKAI rec連携）

投稿者本人が自分のリザルトを確認・修正し、確定したものだけを
本人の SEKAI rec 連携トークンで送信するための Web サービス。
`/nenelobo dashboard`（mini は `/dashboard`）コマンドが案内する `https://nenelobo.wamom.f5.si` で公開する。

## 仕組み

- Discord OAuth2（identify のみ）でログインし、自分の投稿だけが見える。
  投稿者帰属は bot / bot-mini が `.ocr.json` とカード状態に記録する
  `author_id` を使う。記録が無い過去分（30日以内）は、メッセージIDから
  Discord API で投稿者を特定してキャッシュする。
- 一覧は投稿から30日以内のものだけ。期限を過ぎると一覧から消える
  （教師データ画像・ラベル・送信状態自体は消えない）。
- 「正しく認識できています」→（マルチなら自分の行を選択）→
  「SEKAI recに送信しますか？」→送信。
  「認識できていません」→修正フォーム／「これはリザルトではありません」。
  メドレーは曲ごとに分けて確認・送信する。
- 修正内容はラベルJSONにも反映する（labeling-app API 経由を優先し、
  Discord カード再生成同期も効かせる。届かない場合は直接書く）。
- 送信は SEKAI rec の ingest API へ、確定値から合成した OCR テキスト風
  `full_text` を送る。判定ラベル前に余分な数値を入れるとパーサが崩れる
  実例があるため、合成は最小形に固定している（`sekai_rec.py` 参照）。
- `saved: true`（自己ベスト更新で保存）後は修正・再送をブロックする。
  `saved: false`（更新なし）は正常で、修正後の再送ができる。
- Discord のリザルトメッセージには、投稿者がトークン登録済みの場合のみ
  「プロセカレートへ送信」ボタンが付く。押すと本人だけに見える確認画面
  （マルチは行選択、メドレーは曲選択）が出て、そのまま送信できる。
  送信済み（`saved: true`）になるとボタンは「送信済み」で無効化される。
  bot / bot-mini は dashboard の内部API（`/internal/*`）を呼ぶだけで、
  送信ロジックとトークン復号は dashboard 側に集約している。

## セキュリティ

- labeling-app（認証なし）とは別サービス。公開ポートは既定で localhost
  バインドのみで、Cloudflare Tunnel 経由でだけ届く。
  cloudflared がコンテナで動く環境では Tunnel コンテナから localhost に
  届かないため、`.env` の `DASHBOARD_BIND` にホストの LAN IP を設定し、
  Tunnel の宛先も `http://<LAN IP>:53751` にする。その場合は LAN に
  開くので、ufw で LAN 内からのみ許可すること。
- SEKAI rec 連携トークンは暗号化して保存し、画面に再表示しない。
  暗号化鍵 `DASHBOARD_TOKEN_ENCRYPTION_KEY` が無いと登録を受け付けない。
- セッション cookie は Secure / HttpOnly / SameSite=Lax、状態変更は CSRF 対策付き。
- 内部API（`/internal/*`）は共有シークレット（`X-Internal-Secret`）必須で、
  Tunnel 経由の外部からは叩けない。シークレットは
  `DASHBOARD_INTERNAL_SECRET` があればそれを、無ければ
  `DASHBOARD_SESSION_SECRET` から HMAC で導出する（全コンテナが同じ
  `.env` を読むため追加設定は不要。どちらも無いと内部APIは無効になり、
  送信ボタンも付かない）。
- リザルト画像はログイン必須で本人の投稿分だけ配信する。

## 環境変数

| 変数 | 用途 |
|---|---|
| `DASHBOARD_PUBLIC_URL` | 公開URL（既定 `https://nenelobo.wamom.f5.si`） |
| `DASHBOARD_DISCORD_CLIENT_ID` | OAuth2 Client ID（未設定なら `CLIENT_ID`） |
| `DASHBOARD_DISCORD_CLIENT_SECRET` | OAuth2 Client Secret |
| `DASHBOARD_SESSION_SECRET` | セッション署名鍵（未設定だと再起動でログインが切れる） |
| `DASHBOARD_TOKEN_ENCRYPTION_KEY` | トークン暗号化鍵（Fernet 鍵。未設定だと登録無効） |
| `DASHBOARD_BIND` | バインド先 IP（既定 `127.0.0.1`。cloudflared がコンテナなら LAN IP） |
| `DASHBOARD_INTERNAL_SECRET` | 内部APIの共有シークレット（任意。未設定なら `DASHBOARD_SESSION_SECRET` から導出） |
| `DASHBOARD_INTERNAL_URL` | bot / bot-mini が内部APIを叩く先（既定 `http://dashboard:53751`） |
| `DISCORD_TOKEN` / `MINI_DISCORD_TOKEN` | 過去投稿の投稿者特定に使う bot トークン |
| `LABELING_APP_URL` | ラベル反映先（既定 `http://labeling-app:53750`） |
| `DASHBOARD_DEV_LOGIN` | `1` で開発用ログイン有効（本番では付けない） |
| `BEST_LEDGER_PATH` | 自己ベスト台帳の保存先（既定は状態DBと同じディレクトリの `best-ledger.json`） |
| `BEST_LEDGER_MAX_AGE_SECONDS` | 台帳の鮮度（既定3600。過ぎたら裏で全走査再構築） |
| `BEST_LEDGER_AUTOBUILD` | `0` で台帳の自動再構築を止める |
| `BEST_LEDGER_AUTOBUILD_DELAY_SECONDS` | 起動から初回再構築までの待ち（既定60） |
| `BEST_LEDGER_CULTIVATION_BATCH` | 帰属キャッシュ育成の1バッチ件数（既定20。投稿者不明・旧チャンネルのギルド不明を裏で少しずつ特定する） |
| `BEST_LEDGER_CULTIVATION_INTERVAL_SECONDS` | 育成バッチの間隔秒（既定30） |
| `BEST_LEDGER_CULTIVATION_CALL_DELAY_SECONDS` | 育成のAPI呼び出し間隔秒（既定0.5） |
| `RANKING_GUILDS_PATH` | ランキング有効ギルド許可リストの保存先（既定は状態DBと同じディレクトリの `ranking-guilds.json`。bot が同期する） |
| `USER_DIRECTORY_PATH` | ユーザー一覧（表示名・在籍状態）の保存先（既定は状態DBと同じディレクトリの `user-directory.json`。bot が同期する） |

Discord 開発者ポータルで OAuth2 の redirect URI に
`<DASHBOARD_PUBLIC_URL>/auth/callback` を登録すること。

鍵の生成は venv 無しで openssl だけでできる
（Fernet 鍵は32バイト乱数の URL-safe Base64）:

```bash
openssl rand -hex 32                          # DASHBOARD_SESSION_SECRET
openssl rand -base64 32 | tr '+/' '-_'        # DASHBOARD_TOKEN_ENCRYPTION_KEY
```

## ローカル確認

```bash
cd dashboard
python3 -m venv /tmp/dash-venv && /tmp/dash-venv/bin/pip install -r requirements.txt
DATA_DIR=/tmp/dash-data DASHBOARD_DEV_LOGIN=1 \
  DASHBOARD_TOKEN_ENCRYPTION_KEY=$(openssl rand -base64 32 | tr '+/' '-_') \
  /tmp/dash-venv/bin/python app.py
# http://127.0.0.1:53751/dev-login?user_id=<DiscordユーザーID> でログイン
```

テスト: `python -m unittest test_dashboard test_api_keys test_best_ledger`（Discord OAuth と SEKAI rec 実送信はモック）。
