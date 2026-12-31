"""ダッシュボード画面のHTML/CSS/JSテンプレート。

app.py から挙動不変で切り出したもの。Jinja文字列として
render_template_string に渡す。
"""

_BASE_CSS = """
  :root {
    color-scheme: light;
    --bg: #f2f3f7;
    --surface: #ffffff;
    --surface-2: #eef0f5;
    --text: #1c1e26;
    --muted: #5b6070;
    --border: #d8dbe4;
    --accent: #5865f2;
    --accent-hover: #4752c4;
    --accent-text: #ffffff;
    --danger: #c62828;
    --danger-border: #e3a3a3;
    --danger-bg: #fdf0f0;
    --ok-bg: #e6f4ea;
    --ok-text: #1e6b34;
    --ok-border: #a8d5b5;
    --err-bg: #fdecec;
    --err-text: #a31d1d;
    --err-border: #f0b4b4;
    --warn-bg: #fff4e0;
    --warn-text: #8a5a00;
    --warn-border: #ecc987;
    --chip-bg: #eceef4;
    --chip-text: #3c4152;
    --shadow: 0 1px 3px rgba(20, 22, 40, .08);
    --j-perfect: #0e9bb5;
    --j-great: #d63384;
    --j-good: #1e7fd9;
    --j-bad: #1d9e57;
    --j-miss: #7a7f8f;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      color-scheme: dark;
      --bg: #16171d;
      --surface: #21232d;
      --surface-2: #2a2d3a;
      --text: #eceef4;
      --muted: #a6abbd;
      --border: #383c4d;
      --accent: #6b78ff;
      --accent-hover: #7d89ff;
      --accent-text: #ffffff;
      --danger: #ff8a8a;
      --danger-border: #7a3b3b;
      --danger-bg: #37232a;
      --ok-bg: #1d3325;
      --ok-text: #8fd6a4;
      --ok-border: #2f5c3d;
      --err-bg: #3a2226;
      --err-text: #ffa3a3;
      --err-border: #6e353c;
      --warn-bg: #3a2f1a;
      --warn-text: #f2c979;
      --warn-border: #6b5526;
      --chip-bg: #2c2f3e;
      --chip-text: #c9cede;
      --shadow: 0 1px 3px rgba(0, 0, 0, .45);
      --j-perfect: #4fd8ee;
      --j-great: #ff7ab8;
      --j-good: #6db9f5;
      --j-bad: #5fd68f;
      --j-miss: #a6abbd;
    }
  }
  :root[data-theme="dark"] {
    color-scheme: dark;
    --bg: #16171d;
    --surface: #21232d;
    --surface-2: #2a2d3a;
    --text: #eceef4;
    --muted: #a6abbd;
    --border: #383c4d;
    --accent: #6b78ff;
    --accent-hover: #7d89ff;
    --accent-text: #ffffff;
    --danger: #ff8a8a;
    --danger-border: #7a3b3b;
    --danger-bg: #37232a;
    --ok-bg: #1d3325;
    --ok-text: #8fd6a4;
    --ok-border: #2f5c3d;
    --err-bg: #3a2226;
    --err-text: #ffa3a3;
    --err-border: #6e353c;
    --warn-bg: #3a2f1a;
    --warn-text: #f2c979;
    --warn-border: #6b5526;
    --chip-bg: #2c2f3e;
    --chip-text: #c9cede;
    --shadow: 0 1px 3px rgba(0, 0, 0, .45);
    --j-perfect: #4fd8ee;
    --j-great: #ff7ab8;
    --j-good: #6db9f5;
    --j-bad: #5fd68f;
    --j-miss: #a6abbd;
  }
  * { box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Hiragino Sans",
                 "Noto Sans JP", sans-serif;
    margin: 0; background: var(--bg); color: var(--text);
    line-height: 1.55; font-size: 15px;
  }
  a { color: var(--accent); }
  header {
    display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
    padding: 10px 16px; background: var(--surface);
    border-bottom: 1px solid var(--border);
    position: sticky; top: 0; z-index: 10;
  }
  header h1 { font-size: 17px; margin: 0; }
  header .spacer { margin-left: auto; display: flex; gap: 8px; align-items: center; }
  main { max-width: 920px; margin: 0 auto; padding: 16px 14px 40px; }
  h2.section { font-size: 16px; margin: 22px 0 10px; }
  .card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 14px; padding: 16px; margin-bottom: 14px;
    box-shadow: var(--shadow);
  }
  .card h2 { font-size: 15px; margin: 0 0 8px; }
  .card p { margin: 6px 0; }
  .login-card { max-width: 480px; margin: 48px auto 0; text-align: center;
                padding: 28px 22px; }
  .login-card .lead { color: var(--muted); margin-bottom: 18px; }
  .flash { padding: 10px 14px; border-radius: 10px; margin-bottom: 12px;
           background: var(--ok-bg); color: var(--ok-text);
           border: 1px solid var(--ok-border); }
  .flash.error { background: var(--err-bg); color: var(--err-text);
                 border-color: var(--err-border); }
  button {
    min-height: 42px; padding: 8px 16px; border-radius: 10px;
    border: 1px solid var(--border); background: var(--surface-2);
    color: var(--text); cursor: pointer; font-size: 14px; font-weight: 600;
  }
  button:hover { filter: brightness(1.04); }
  button.primary { background: var(--accent); color: var(--accent-text);
                   border-color: var(--accent); }
  button.primary:hover { background: var(--accent-hover); }
  button.danger { color: var(--danger); border-color: var(--danger-border);
                  background: var(--danger-bg); }
  button:disabled { opacity: .5; cursor: not-allowed; }
  button:focus-visible, a:focus-visible, input:focus-visible,
  select:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  #theme-toggle { min-height: 36px; padding: 5px 12px; font-size: 13px; }
  input, select {
    min-height: 40px; padding: 7px 10px; border: 1px solid var(--border);
    border-radius: 8px; font-size: 15px; background: var(--surface);
    color: var(--text); max-width: 100%;
  }
  input[type="radio"] { min-height: auto; accent-color: var(--accent); }
  .token-row { display: flex; gap: 8px; flex-wrap: wrap; }
  .token-row input { flex: 1 1 260px; }
  .entry-head { display: grid; grid-template-columns: 240px minmax(0, 1fr); gap: 16px; }
  .entry-head > div { min-width: 0; }
  .entry-head img {
    width: 240px; max-width: 100%; aspect-ratio: 16 / 9; object-fit: cover;
    border-radius: 10px; border: 1px solid var(--border); display: block;
  }
  .entry-title { font-size: 17px; font-weight: 700; display: flex;
                 gap: 8px; align-items: center; flex-wrap: wrap; }
  .meta { font-size: 13px; color: var(--muted); }
  .meta-row { margin-top: 4px; display: flex; gap: 6px; flex-wrap: wrap;
              align-items: center; }
  .chip {
    display: inline-block; padding: 2px 10px; border-radius: 999px;
    background: var(--chip-bg); color: var(--chip-text);
    font-size: 12px; font-weight: 600; border: 1px solid transparent;
  }
  .chip.sent { background: var(--ok-bg); color: var(--ok-text);
               border-color: var(--ok-border); }
  .chip.confirmed { background: var(--warn-bg); color: var(--warn-text);
                    border-color: var(--warn-border); }
  .chip.error { background: var(--err-bg); color: var(--err-text);
                border-color: var(--err-border); }
  .chip.expiry { background: var(--warn-bg); color: var(--warn-text);
                 border-color: var(--warn-border); }
  .diff {
    display: inline-block; padding: 2px 10px; border-radius: 6px;
    font-size: 12px; font-weight: 800; letter-spacing: .04em; color: #fff;
  }
  .diff-easy { background: #2e9e5b; }
  .diff-normal { background: #1e7fd9; }
  .diff-hard { background: #e08a00; }
  .diff-expert { background: #d63a3a; }
  .diff-master { background: #8e44c9; }
  .diff-append { background: linear-gradient(90deg, #b06ee8, #ef7ac0); }
  .diff-unknown { background: var(--chip-bg); color: var(--chip-text); }
  .counts-wrap { overflow-x: auto; margin-top: 10px; max-width: 100%; }
  table.counts { border-collapse: collapse; font-size: 13px;
                 font-variant-numeric: tabular-nums; }
  table.counts td, table.counts th {
    border: 1px solid var(--border); padding: 4px 10px; text-align: right;
    white-space: nowrap;
  }
  table.counts th { background: var(--surface-2); text-align: left;
                    font-weight: 700; }
  table.counts th.j-perfect { color: var(--j-perfect); }
  table.counts th.j-great { color: var(--j-great); }
  table.counts th.j-good { color: var(--j-good); }
  table.counts th.j-bad { color: var(--j-bad); }
  table.counts th.j-miss { color: var(--j-miss); }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px;
             align-items: center; }
  .correction { display: none; margin-top: 14px;
                border-top: 1px dashed var(--border); padding-top: 14px; }
  .correction.open { display: block; }
  .field { display: flex; gap: 8px; align-items: center; margin-bottom: 10px;
           flex-wrap: wrap; }
  .field > label { width: 64px; font-size: 13px; color: var(--muted);
                   font-weight: 600; }
  .field .song-input { flex: 1 1 220px; }
  .count-grid { display: flex; gap: 10px; flex-wrap: wrap; }
  .count-field { display: flex; flex-direction: column; gap: 2px; }
  .count-field span { font-size: 11px; font-weight: 800; letter-spacing: .03em; }
  .count-field .j-perfect { color: var(--j-perfect); }
  .count-field .j-great { color: var(--j-great); }
  .count-field .j-good { color: var(--j-good); }
  .count-field .j-bad { color: var(--j-bad); }
  .count-field .j-miss { color: var(--j-miss); }
  .count-input { width: 84px; }
  .player-option {
    display: flex; gap: 10px; align-items: center; cursor: pointer;
    border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 12px; margin-bottom: 8px; background: var(--surface);
  }
  .player-option:has(input:checked) {
    border-color: var(--accent);
    box-shadow: 0 0 0 1px var(--accent) inset;
    background: var(--surface-2);
  }
  .name-crop {
    display: block; height: 34px; max-width: 240px; object-fit: contain;
    object-position: left center; border-radius: 6px; margin-top: 4px;
    background: #565d7d;
  }
  table.counts .name-crop { height: 26px; max-width: 170px; }

  .api-key-new { margin-top: 10px; }
  .api-key-new .token-row input {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 13px;
  }
  .api-key-list { list-style: none; margin: 10px 0 0; padding: 0; }
  .api-key-item {
    display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
    border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 12px; margin-bottom: 8px; background: var(--surface);
  }
  .api-key-item .grow { flex: 1 1 220px; min-width: 0; }
  .api-key-prefix {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-weight: 700;
  }
  .api-key-item form { margin-left: auto; }
  .warn-note {
    background: var(--warn-bg); color: var(--warn-text);
    border: 1px solid var(--warn-border); border-radius: 10px;
    padding: 10px 14px; margin: 8px 0;
  }
  @media (max-width: 640px) {
    main { padding: 12px 10px 32px; }
    .card { padding: 13px; border-radius: 12px; }
    .entry-head { grid-template-columns: minmax(0, 1fr); gap: 10px; }
    table.counts { font-size: 12px; width: 100%; }
    table.counts td, table.counts th { padding: 4px 5px; }
    .entry-head img { width: 100%; }
    .actions button { flex: 1 1 auto; }
    .field > label { width: 100%; }
    .count-input { width: 72px; }
    header h1 { font-size: 15px; }
    .login-card { margin-top: 24px; }
  }
"""

_THEME_JS = """
<script>
(function () {
  var saved = null;
  try { saved = localStorage.getItem('nenelobo-theme'); } catch (e) {}
  if (saved === 'light' || saved === 'dark') {
    document.documentElement.dataset.theme = saved;
  }
})();
function currentThemeMode() {
  try { return localStorage.getItem('nenelobo-theme') || 'auto'; }
  catch (e) { return 'auto'; }
}
function renderThemeToggle() {
  var btn = document.getElementById('theme-toggle');
  if (!btn) return;
  var labels = { auto: 'テーマ: 自動', light: 'テーマ: ライト', dark: 'テーマ: ダーク' };
  btn.textContent = labels[currentThemeMode()] || labels.auto;
}
function cycleTheme() {
  var order = ['auto', 'light', 'dark'];
  var next = order[(order.indexOf(currentThemeMode()) + 1) % order.length];
  try {
    if (next === 'auto') localStorage.removeItem('nenelobo-theme');
    else localStorage.setItem('nenelobo-theme', next);
  } catch (e) {}
  if (next === 'auto') delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = next;
  renderThemeToggle();
}
document.addEventListener('DOMContentLoaded', renderThemeToggle);
</script>
"""

_THEME_TOGGLE = '<button type="button" id="theme-toggle" onclick="cycleTheme()">テーマ: 自動</button>'

LOGIN_HTML = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
""" + _THEME_JS + """<title>NENELoBo ダッシュボード</title><style>""" + _BASE_CSS + """</style></head>
<body><header><h1>NENELoBo ダッシュボード</h1><span class="spacer">""" + _THEME_TOGGLE + """</span></header>
<main>
{% for f in flashes %}<div class="flash {{ f.kind }}">{{ f.message }}</div>{% endfor %}
<div class="card login-card">
  <p class="lead">自分が投稿したリザルトを確認・修正して、SEKAI rec へ送信するためのページです。</p>
  {% if oauth_ready %}
  <p><a href="{{ url_for('login') }}"><button class="primary">Discordでログイン</button></a></p>
  {% else %}
  <p>Discordログインの設定が未完了です。管理者に連絡してください。</p>
  {% endif %}
  {% if dev_login %}<p class="meta">開発用ログインが有効です（本番では無効にしてください）。</p>{% endif %}
</div>
</main></body></html>"""

INDEX_HTML = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
""" + _THEME_JS + """<title>NENELoBo ダッシュボード</title><style>""" + _BASE_CSS + """</style></head>
<body>
<header>
  <h1>NENELoBo ダッシュボード</h1>
  <span class="meta">{{ user.username }} さん</span>
  <a href="/labeling/">教師データ入力</a>
  <span class="spacer">""" + _THEME_TOGGLE + """
  <form method="post" action="{{ url_for('logout') }}">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    <button type="submit">ログアウト</button>
  </form></span>
</header>
<main>
{% for f in flashes %}<div class="flash {{ f.kind }}">{{ f.message }}</div>{% endfor %}

<div class="card">
  <h2>SEKAI rec 連携トークン</h2>
  {% if not token_cipher_ready %}
  <p>サーバー側の暗号化鍵が未設定のため、トークン登録は現在無効です。管理者に連絡してください。</p>
  {% elif has_token %}
  <p>登録済みです（トークンは再表示されません）。正しいかどうかは初回送信時に確認されます。</p>
  <form method="post" action="{{ url_for('delete_token') }}"
        onsubmit="return confirm('連携トークンを削除しますか？')">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    <button type="submit" class="danger">トークンを削除</button>
  </form>
  {% else %}
  <p>SEKAI rec の連携トークンを登録してください。暗号化して保存し、再表示はしません。</p>
  <form method="post" action="{{ url_for('save_token') }}" class="token-row">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    <input type="password" name="token" autocomplete="off" required
           placeholder="連携トークン">
    <button type="submit" class="primary">保存</button>
  </form>
  {% endif %}
</div>


<div class="card">
  <h2>公開APIキー（nenelobo-calc）</h2>
  <p>リザルト認識APIを自分のBotやスクリプトから使うためのキーです。
  発行したキーを <code>X-API-Key</code> ヘッダーに付けて
  <code>https://nenelobo-calc.wamom.f5.si/ocr</code> へ送ってください。
  レート制限は同時1件・15秒に1回・1日200回までです。</p>
  {% if not operator_key_set %}
  <p class="warn-note">注意: サーバー側の運用者キー（OCR_API_KEY）が未設定です。
  このままキーを発行するとAPI認証が必須になり、内部Botが止まる可能性があります。
  管理者が設定を終えるまで発行は控えてください。</p>
  {% endif %}
  {% if new_api_key %}
  <div class="api-key-new">
    <p><strong>発行したキー（この画面でのみ表示されます）</strong></p>
    <div class="token-row">
      <input type="text" id="new-api-key" readonly value="{{ new_api_key }}"
             onclick="this.select()">
      <button type="button" class="primary" onclick="copyApiKey(this)">コピー</button>
    </div>
    <p class="meta">単体bot-miniで使う場合は .env に
    <code>OCR_API_KEY=&lt;このキー&gt;</code> と入れてください。</p>
  </div>
  {% endif %}
  {% if api_keys %}
  <ul class="api-key-list">
    {% for key in api_keys %}
    <li class="api-key-item">
      <span class="grow">
        <span class="api-key-prefix">{{ key.prefix }}…</span>
        {% if key.label %}<span>{{ key.label }}</span>{% endif %}<br>
        <span class="meta">作成 {{ key.created_at_text }} /
        最終利用 {{ key.last_used_at_text }} / 利用 {{ key.use_count }}回</span>
      </span>
      <form method="post" action="{{ url_for('delete_api_key', key_id=key.id) }}"
            onsubmit="return confirm('このAPIキーを失効させますか？即時に使えなくなります。')">
        <input type="hidden" name="csrf_token" value="{{ csrf }}">
        <button type="submit" class="danger">失効</button>
      </form>
    </li>
    {% endfor %}
  </ul>
  {% else %}
  <p class="meta">まだキーはありません。</p>
  {% endif %}
  {% if api_keys|length < api_key_max %}
  <form method="post" action="{{ url_for('issue_api_key') }}" class="token-row">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    <input type="text" name="label" maxlength="40" autocomplete="off"
           placeholder="名前ラベル（任意、例: 自宅bot-mini）">
    <button type="submit" class="primary">APIキーを発行</button>
  </form>
  <p class="meta">キーは{{ api_key_max }}つまで発行できます。平文は発行時に一度だけ表示されます。</p>
  {% else %}
  <p class="meta">キーは{{ api_key_max }}つまでです。新しいキーが要る場合は古いものを失効させてください。</p>
  {% endif %}
</div>

<h2 class="section">あなたのリザルト（投稿から30日以内）</h2>
{% if not entries %}
<div class="card"><p>表示できるリザルトがありません。Discordにリザルト画像を投稿するとここに並びます。</p></div>
{% endif %}
{% for entry in entries %}
{% set state = entry.state or {} %}
{% set locked = entry.status == 'sent' and state.get('sent_saved') %}
<div class="card">
  <div class="entry-head">
    {% if entry.image_name %}
    <img src="{{ url_for('entry_image', key=entry.key) }}" alt="リザルト画像">
    {% endif %}
    <div>
      <div class="entry-title">
        <span>{{ entry.song_title or '曲名不明' }}</span>
      </div>
      <div class="meta meta-row">
        <span>{{ entry.posted_at_text }}</span>
        <span>{% if entry.kind == 'multi' %}マルチ{% elif entry.kind == 'medley' %}メドレー（曲別）{% else %}ソロ{% endif %}</span>
        {% if entry.days_left <= 3 %}<span class="chip expiry">あと{{ entry.days_left }}日で一覧から削除</span>{% else %}<span>あと{{ entry.days_left }}日で一覧から削除</span>{% endif %}
        {% if entry.discord_url %}<a href="{{ entry.discord_url }}" target="_blank" rel="noopener">Discordの投稿</a>{% endif %}
      </div>
      <div class="meta-row">
        {% if entry.status == 'sent' and state.get('sent_saved') %}
          <span class="chip sent">送信済み・記録更新</span>
        {% elif entry.status == 'sent' %}
          <span class="chip sent">送信済み・更新なし</span>
        {% elif entry.status == 'confirmed' %}
          <span class="chip confirmed">確定済み・未送信</span>
        {% elif entry.status == 'send_error' %}
          <span class="chip error">送信エラー: {{ state.get('last_error') }}</span>
        {% elif entry.status == 'not_result' %}
          <span class="chip">リザルトではない</span>
        {% else %}
          <span class="chip">未確認</span>
        {% endif %}
        {% if entry.has_label %}<span class="chip">ラベル確定済み</span>{% endif %}
        {% if entry.custom_chart_confirmed %}<span class="chip">創作譜面（自動検知・ランキング対象外）</span>{% elif entry.chart_type == 'custom' %}<span class="chip">創作譜面</span>{% elif entry.chart_type == 'official' %}<span class="chip">公式譜面</span>{% endif %}
      </div>
      <div class="counts-wrap"><table class="counts">
        <tr><th></th><th>難易度</th>{% for k in count_keys %}<th class="j-{{ k }}">{{ k.upper() }}</th>{% endfor %}</tr>
        {% for player in entry.players %}
        <tr>
          <th>{{ loop.index }}人目{% if player.name %} {{ player.name }}{% endif %}{% if player.disconnected %}（切断）{% endif %}
            {% if player.name_image_base64 %}<img class="name-crop" alt="{{ loop.index }}人目の名前" src="{{ url_for('entry_name_image', key=entry.key, player_index=loop.index0) }}">{% endif %}</th>
          <td>{% if player.difficulty %}<span class="diff diff-{{ player.difficulty|lower }}">{{ player.difficulty }}{% if player.level %} Lv.{{ player.level }}{% endif %}</span>{% else %}<span class="diff diff-unknown">難易度不明</span>{% endif %}</td>
          {% for k in count_keys %}<td>{{ player[k] if player[k] is not none else '?' }}</td>{% endfor %}
        </tr>
        {% endfor %}
      </table></div>
    </div>
  </div>

  {% if entry.status != 'not_result' %}
  <div class="actions">
    {% if locked %}
    <span class="meta">送信済み（記録更新）のため変更できません。</span>
    {% else %}
    <form method="post" action="{{ url_for('confirm_correct', key=entry.key) }}">
      <input type="hidden" name="csrf_token" value="{{ csrf }}">
      <button type="submit" class="primary">正しく認識できています</button>
    </form>
    <button type="button" onclick="toggleCorrection(this)">認識できていません</button>
    {% if entry.status in ('confirmed', 'send_error', 'sent') %}
    <a href="{{ url_for('confirm_page', key=entry.key) }}"><button type="button">送信確認へ</button></a>
    {% endif %}
    {% endif %}
  </div>

  {% if not locked %}
  <div class="correction">
    <form method="post" action="{{ url_for('correct', key=entry.key) }}">
      <input type="hidden" name="csrf_token" value="{{ csrf }}">
      <div class="field"><label>曲名</label>
        <input type="text" name="song_title" list="song-titles" required
               class="song-input" value="{{ entry.song_title or '' }}">
      </div>
      <div class="field"><label>譜面種別</label>
        <select name="chart_type" aria-label="譜面種別">
          <option value="unknown" {% if entry.chart_type not in ('official', 'custom') %}selected{% endif %}>不明</option>
          <option value="official" {% if entry.chart_type == 'official' %}selected{% endif %}>公式譜面</option>
          <option value="custom" {% if entry.chart_type == 'custom' %}selected{% endif %}>創作譜面</option>
        </select>
        {% if entry.custom_chart_confirmed %}<span class="meta">自動検知で創作譜面確定のため、公式に変えてもランキング対象外のままです</span>{% endif %}
      </div>
      {% for player in entry.players %}
      {% set pi = loop.index0 %}
      <div class="field">
        <label>{{ player.name or ('Player_' ~ loop.index) }}</label>
        <input type="hidden" name="p{{ pi }}_name" value="{{ player.name or '' }}">
        <select name="p{{ pi }}_difficulty" aria-label="{{ loop.index }}人目の難易度">
          <option value="" {% if not player.difficulty %}selected{% endif %}>難易度不明</option>
          {% for d in difficulties %}
          <option value="{{ d }}" {% if player.difficulty == d %}selected{% endif %}>{{ d }}</option>
          {% endfor %}
        </select>
        <span class="count-grid">
        {% for k in count_keys %}
        <span class="count-field"><span class="j-{{ k }}">{{ k.upper() }}</span>
        <input type="number" name="p{{ pi }}_{{ k }}" min="0" required class="count-input"
               value="{{ player[k] if player[k] is not none else '' }}"></span>
        {% endfor %}
        </span>
      </div>
      {% endfor %}
      <div class="actions">
        <button type="submit" class="primary">修正</button>
      </div>
    </form>
    <form method="post" action="{{ url_for('not_result', key=entry.key) }}"
          onsubmit="return confirm('リザルトではないものとして一覧から外しますか？')"
          class="actions">
      <input type="hidden" name="csrf_token" value="{{ csrf }}">
      <button type="submit" class="danger">これはリザルトではありません</button>
    </form>
  </div>
  {% endif %}
  {% endif %}
</div>
{% endfor %}
<datalist id="song-titles">
  {% for title in titles %}<option value="{{ title }}">{% endfor %}
</datalist>
</main>
<script>
function copyApiKey(button) {
  const input = document.getElementById('new-api-key');
  if (!input) return;
  input.select();
  const done = () => { button.textContent = 'コピーしました'; };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(input.value).then(done, () => {
      document.execCommand('copy'); done();
    });
  } else {
    document.execCommand('copy'); done();
  }
}
function toggleCorrection(button) {
  const card = button.closest('.card');
  const panel = card.querySelector('.correction');
  if (panel) panel.classList.toggle('open');
}
</script>
</body></html>"""

CONFIRM_HTML = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
""" + _THEME_JS + """<title>送信確認 - NENELoBo ダッシュボード</title><style>""" + _BASE_CSS + """</style></head>
<body>
<header><h1>NENELoBo ダッシュボード</h1>
<span class="meta">{{ user.username }} さん</span>
<span class="spacer">""" + _THEME_TOGGLE + """</span></header>
<main>
{% for f in flashes %}<div class="flash {{ f.kind }}">{{ f.message }}</div>{% endfor %}
<div class="card">
  <div class="entry-title"><span>{{ entry.song_title or '曲名不明' }}</span></div>
  <div class="counts-wrap"><table class="counts">
    <tr><th></th><th>難易度</th>{% for k in count_keys %}<th class="j-{{ k }}">{{ k.upper() }}</th>{% endfor %}</tr>
    {% for player in entry.players %}
    <tr><th>{{ loop.index }}人目{% if player.name %} {{ player.name }}{% endif %}{% if player.disconnected %}（切断）{% endif %}
      {% if player.name_image_base64 %}<img class="name-crop" alt="{{ loop.index }}人目の名前" src="{{ url_for('entry_name_image', key=entry.key, player_index=loop.index0) }}">{% endif %}</th>
      <td>{% if player.difficulty %}<span class="diff diff-{{ player.difficulty|lower }}">{{ player.difficulty }}{% if player.level %} Lv.{{ player.level }}{% endif %}</span>{% else %}<span class="diff diff-unknown">難易度不明</span>{% endif %}</td>
      {% for k in count_keys %}<td>{{ player[k] if player[k] is not none else '?' }}</td>{% endfor %}
    </tr>
    {% endfor %}
  </table></div>
  {% if not has_token %}
  <p>SEKAI rec 連携トークンが未登録です。先に一覧画面で登録してください。</p>
  {% endif %}
  <form method="post" action="{{ url_for('send', key=entry.key) }}">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    {% if entry.kind == 'multi' %}
    <p><strong>あなたはどれですか？</strong></p>
    {% for player in entry.players %}
    <label class="player-option">
      <input type="radio" name="player_index" value="{{ loop.index0 }}" required
             {% if (entry.state or {}).get('selected_player') == loop.index0 %}checked{% endif %}>
      <span><strong>{{ loop.index }}人目{% if player.name %} {{ player.name }}{% endif %}{% if player.disconnected %}（切断）{% endif %}</strong>
      {% if player.difficulty %}<span class="diff diff-{{ player.difficulty|lower }}">{{ player.difficulty }}{% if player.level %} Lv.{{ player.level }}{% endif %}</span>{% else %}<span class="diff diff-unknown">難易度不明（送信不可）</span>{% endif %}
      {% if player.name_image_base64 %}<img class="name-crop" alt="{{ loop.index }}人目の名前" src="{{ url_for('entry_name_image', key=entry.key, player_index=loop.index0) }}">{% endif %}<br>
      <span class="meta">{% for k in count_keys %}{{ k.upper() }} {{ player[k] }}{% if not loop.last %} / {% endif %}{% endfor %}</span></span>
    </label>
    {% endfor %}
    {% else %}
    <input type="hidden" name="player_index" value="0">
    {% if not entry.players[0].difficulty %}
    <p>難易度が不明のため送信できません。一覧に戻って「認識できていません」から難易度を修正してください。</p>
    {% endif %}
    {% endif %}
    <p><strong>SEKAI recに送信しますか？</strong></p>
    <p class="meta">送信後の取り消し・修正はできません。自己ベスト更新でない場合は保存されません（正常です）。</p>
    <div class="actions">
      <button type="submit" class="primary" {% if not has_token %}disabled{% endif %}>送信する</button>
      <a href="{{ url_for('index') }}"><button type="button">戻る</button></a>
    </div>
  </form>
</div>
</main></body></html>"""

