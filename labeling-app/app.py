import json
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request, send_from_directory

from evaluation import evaluate_pairs, load_pairs, replay_pairs
from discord_edit import sync_card_state_edit, sync_message
import label_format

app = Flask(__name__)

DATA_DIR = Path(os.environ.get("LABELING_DATA_DIR", "/app/data/labeling"))
IMAGES_DIR = DATA_DIR / "images"
DISCARDED_DIR = DATA_DIR / "discarded"
DIFFICULTIES_JSON = Path(
    os.environ.get("MUSIC_DIFFICULTIES_JSON", "/app/assets/musicDifficulties.json")
)
MUSICS_JSON = Path(os.environ.get("MUSICS_JSON", "/app/assets/musics.json"))
PORT = int(os.environ.get("LABELING_PORT", "53750"))
RESULT_CALC_URL = os.environ.get("RESULT_CALC_URL", "http://python-result-calc:53744/ocr")
REPLAY_MAX = 50

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
DIFFICULTIES = list(label_format.DIFFICULTIES)
JST = timezone(timedelta(hours=9))

IMAGES_DIR.mkdir(parents=True, exist_ok=True)
DISCARDED_DIR.mkdir(parents=True, exist_ok=True)


def list_images():
    items = []
    for p in sorted(IMAGES_DIR.iterdir()):
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
            sidecar = p.with_suffix(p.suffix + ".json")
            item = {
                "name": p.name,
                "labeled": sidecar.exists(),
                "has_prediction": prediction_path(p.name).exists(),
                "size": p.stat().st_size,
            }
            if item["labeled"]:
                try:
                    with open(sidecar, encoding="utf-8") as f:
                        item["source"] = json.load(f).get("source", "manual")
                except Exception:
                    item["source"] = "manual"
            items.append(item)
    return items


def sidecar_path(name: str) -> Path:
    return IMAGES_DIR / (name + ".json")


def prediction_path(name: str) -> Path:
    # bot が OCR 結果を保存するサイドカー（<画像名>.ocr.json）
    return IMAGES_DIR / (name + ".ocr.json")


def load_prediction(name: str):
    p = prediction_path(name)
    if not p.exists():
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def total_notes_map():
    # 旧形式ラベル・旧予測の難易度逆引き用（曲名 -> {難易度: 総ノーツ数}）
    return label_format.load_total_notes_map_cached(
        MUSICS_JSON, DIFFICULTIES_JSON)


def safe_image_path(name: str) -> Path | None:
    # パストラバーサル防止: ファイル名のみ許可
    if name != Path(name).name:
        return None
    p = IMAGES_DIR / name
    if p.suffix.lower() not in IMAGE_EXTS or not p.is_file():
        return None
    return p


@app.route("/")
def index():
    return render_template_string(INDEX_HTML)


@app.route("/api/images")
def api_images():
    items = list_images()
    labeled = sum(1 for i in items if i["labeled"])
    return jsonify({"total": len(items), "labeled": labeled, "images": items})


@app.route("/images/<name>")
def serve_image(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    return send_from_directory(IMAGES_DIR, name)


@app.route("/api/titles")
def api_titles():
    # 曲名候補のみ返す（レベルは保存も表示もしないため levels は返さない）
    titles = []
    try:
        with open(MUSICS_JSON, encoding="utf-8") as f:
            musics = json.load(f)
        titles = [s["title"] for s in musics if s.get("title")]
    except Exception:
        titles = []
    return jsonify({"titles": titles})


@app.route("/api/predictions/<name>")
def get_prediction(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    pred = load_prediction(name)
    if pred is None:
        return jsonify({"has_prediction": False})
    # 旧予測（song_level 入り・難易度コピー）も新形式で返す
    pred = label_format.normalize_prediction(pred, total_notes_map())
    return jsonify({"has_prediction": True, "prediction": pred})


@app.route("/api/labels/<name>", methods=["GET"])
def get_label(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    sc = sidecar_path(name)
    if not sc.exists():
        return jsonify({"labeled": False})
    with open(sc, encoding="utf-8") as f:
        label = json.load(f)
    # 旧形式ラベルは正規化して返す（複数人は判定合計から逆引き、
    # できなければ difficulty=null。level は捨てる）
    label = label_format.normalize_label(label, total_notes_map())
    return jsonify({"labeled": True, "label": label})


@app.route("/api/labels/<name>", methods=["POST"])
def save_label(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    body = request.get_json(force=True)

    players_in = body.get("players")
    if not isinstance(players_in, list) or not (1 <= len(players_in) <= 5):
        return jsonify({"error": "players は1〜5件で指定してください"}), 400

    players = []
    for p in players_in:
        if not isinstance(p, dict):
            return jsonify({"error": "players の各行はオブジェクトで指定してください"}), 400
        # 難易度はプレイヤーごと。有効値か null/空（不明）のみ受け付ける
        raw_difficulty = p.get("difficulty")
        if raw_difficulty is None or str(raw_difficulty).strip() == "":
            difficulty = None
        else:
            difficulty = label_format.normalize_difficulty(raw_difficulty)
            if difficulty is None:
                return jsonify({"error": "difficulty が不正です"}), 400
        row = {"difficulty": difficulty}
        for key in ("perfect", "great", "good", "bad", "miss"):
            try:
                v = int(p.get(key))
            except (TypeError, ValueError):
                return jsonify({"error": f"{key} が数値ではありません"}), 400
            if v < 0:
                return jsonify({"error": f"{key} が負数です"}), 400
            row[key] = v
        players.append(row)

    # トップレベルの difficulty / level は受け取っても書かない
    # （難易度はプレイヤーごと、レベルは保存しない）
    label = {
        "image": name,
        "song_title": str(body.get("song_title", "")).strip(),
        "players": players,
        "labeled_at": datetime.now(JST).isoformat(timespec="seconds"),
        # ocr-confirmed = OCR 予測をそのまま確定 / manual = 人間が入力・修正
        "source": body.get("source") if body.get("source") in ("ocr-confirmed", "manual") else "manual",
    }
    # 機械の予測をラベルと一緒に保存し、予測 vs 正解で精度を測れるようにする
    # （旧形式の予測は新形式に揃えて保存する）
    pred = load_prediction(name)
    if pred is not None:
        label["prediction"] = label_format.normalize_prediction(
            pred, total_notes_map())
    with open(sidecar_path(name), "w", encoding="utf-8") as f:
        json.dump(label, f, ensure_ascii=False, indent=2)
    # Discord の認識結果メッセージにも修正を反映する（失敗しても保存は成立）
    discord_status = sync_message(pred, label, image_name=name)
    return jsonify({"ok": True, "label": label, "discord_edit": discord_status})


@app.route("/api/labels/<name>", methods=["DELETE"])
def delete_label(name):
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    sc = sidecar_path(name)
    if sc.exists():
        sc.unlink()
    # ラベルが消えたら Discord のメッセージも元の予測表示に戻す
    discord_status = sync_message(load_prediction(name), None,
                                  image_name=name)
    return jsonify({"ok": True, "discord_edit": discord_status})


@app.route("/api/sync-card-state/<message_id>", methods=["POST"])
def sync_card_state(message_id):
    """card-state だけがあるエントリ（dashboard）の編集を Discord へ反映する。

    画像・予測が無いエントリでも、card-state の channel_id / players を
    使ってカードを再生成できる。labeling-app の他APIと同じく認証なし
    （docker ネットワーク内・LAN 前提の既存構成に合わせる）。
    body: {song_title, players: [{difficulty, 判定...}],
           image_name?, medley_index?}
    """
    if not message_id.isdigit():
        return jsonify({"ok": False,
                        "discord_edit": "failed: message_id が不正です"}), 400
    body = request.get_json(force=True, silent=True) or {}
    players_in = body.get("players")
    if not isinstance(players_in, list) or not (1 <= len(players_in) <= 5):
        return jsonify({"ok": False,
                        "discord_edit": "failed: players は1〜5件で"
                                        "指定してください"}), 400
    players = []
    for row in players_in:
        if not isinstance(row, dict):
            return jsonify({"ok": False,
                            "discord_edit": "failed: players の各行は"
                                            "オブジェクトで指定してください"}), 400
        raw_difficulty = row.get("difficulty")
        if raw_difficulty is None or str(raw_difficulty).strip() == "":
            difficulty = None
        else:
            difficulty = label_format.normalize_difficulty(raw_difficulty)
            if difficulty is None:
                return jsonify({"ok": False,
                                "discord_edit": "failed: difficulty が"
                                                "不正です"}), 400
        player = {"difficulty": difficulty}
        for key in ("perfect", "great", "good", "bad", "miss"):
            try:
                value = int(row.get(key))
            except (TypeError, ValueError):
                return jsonify({"ok": False,
                                "discord_edit": f"failed: {key} が数値では"
                                                "ありません"}), 400
            if value < 0:
                return jsonify({"ok": False,
                                "discord_edit": f"failed: {key} が負数です"}), 400
            player[key] = value
        players.append(player)
    medley_index = body.get("medley_index")
    if medley_index is not None and not isinstance(medley_index, int):
        return jsonify({"ok": False,
                        "discord_edit": "failed: medley_index が不正です"}), 400
    status = sync_card_state_edit(
        message_id,
        str(body.get("song_title", "")).strip(),
        players,
        image_name=body.get("image_name"),
        medley_index=medley_index,
    )
    http_status = 404 if "card-state が見つかりません" in status else 200
    return jsonify({"ok": status == "ok", "discord_edit": status}), http_status


@app.route("/api/export")
def export():
    out = []
    for item in list_images():
        if item["labeled"]:
            with open(sidecar_path(item["name"]), encoding="utf-8") as f:
                out.append(label_format.normalize_label(
                    json.load(f), total_notes_map()))
    return jsonify({"count": len(out), "labels": out})


def _safe_path_in(directory, name):
    if name != Path(name).name:
        return None
    p = directory / name
    if p.suffix.lower() not in IMAGE_EXTS or not p.is_file():
        return None
    return p


def _move_image_files(name, src, dst):
    # 画像本体とサイドカー（ラベル・予測）を一緒に移動する
    dst.mkdir(parents=True, exist_ok=True)
    for fname in (name, name + ".json", name + ".ocr.json"):
        s = src / fname
        if s.exists():
            s.rename(dst / fname)


@app.route("/api/discarded")
def api_discarded():
    items = []
    if DISCARDED_DIR.exists():
        for p in sorted(DISCARDED_DIR.iterdir()):
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                items.append({"name": p.name})
    return jsonify({"count": len(items), "images": items})


@app.route("/discarded-images/<name>")
def serve_discarded_image(name):
    if _safe_path_in(DISCARDED_DIR, name) is None:
        return jsonify({"error": "not found"}), 404
    return send_from_directory(DISCARDED_DIR, name)


@app.route("/api/discard/<name>", methods=["POST"])
def api_discard(name):
    # リザルト画面ではない画像を対象外へ（ファイルは discarded/ に残り、戻せる）
    if safe_image_path(name) is None:
        return jsonify({"error": "not found"}), 404
    _move_image_files(name, IMAGES_DIR, DISCARDED_DIR)
    return jsonify({"ok": True})


@app.route("/api/restore/<name>", methods=["POST"])
def api_restore(name):
    if _safe_path_in(DISCARDED_DIR, name) is None:
        return jsonify({"error": "not found"}), 404
    if (IMAGES_DIR / name).exists():
        return jsonify({"error": "同名の画像が既にあります"}), 409
    _move_image_files(name, DISCARDED_DIR, IMAGES_DIR)
    return jsonify({"ok": True})


@app.route("/api/evaluate")
def api_evaluate():
    # 保存済みの予測（投稿時点の OCR 結果）とラベルの突き合わせ
    return jsonify(evaluate_pairs(load_pairs(IMAGES_DIR, total_notes_map())))


def select_replay_pairs(pairs, limit):
    """リプレイ対象を選ぶ。手入力ラベル（人間の正解）を優先し、
    余った枠を「予測で確定」の新しい順で埋める。

    予測で確定したラベルは旧コードの予測そのものなので、回帰確認には
    なるが情報量は手入力より低い。ラベルが増えても上限で止まらないよう、
    エラーではなく選別で対応する。
    """
    def labeled_at(pair):
        return str(pair["label"].get("labeled_at") or pair["image"])

    manual = [p for p in pairs if p["label"].get("source") != "ocr-confirmed"]
    confirmed = [p for p in pairs if p["label"].get("source") == "ocr-confirmed"]
    manual.sort(key=labeled_at, reverse=True)
    confirmed.sort(key=labeled_at, reverse=True)
    selected = manual[:limit]
    if len(selected) < limit:
        selected += confirmed[: limit - len(selected)]
    return selected


@app.route("/api/evaluate/replay", methods=["POST"])
def api_evaluate_replay():
    # ラベル画像を現在の result-calc に送り直して計測（改修の前後比較用）
    pairs = load_pairs(IMAGES_DIR, total_notes_map())
    if not pairs:
        return jsonify({"error": "ラベルがまだありません"}), 400
    body = request.get_json(silent=True) or {}
    try:
        limit = int(body.get("limit", REPLAY_MAX))
    except (TypeError, ValueError):
        limit = REPLAY_MAX
    limit = max(1, min(limit, 500))
    selected = select_replay_pairs(pairs, limit)
    try:
        replayed = replay_pairs(IMAGES_DIR, selected, RESULT_CALC_URL)
    except Exception as e:
        return jsonify({"error": f"result-calc への接続に失敗しました: {e}"}), 502
    result = evaluate_pairs(replayed)
    result["mode"] = "replay"
    result["replay"] = {
        "total_labels": len(pairs),
        "selected": len(selected),
        "manual_selected": sum(
            1 for p in selected if p["label"].get("source") != "ocr-confirmed"
        ),
        "confirmed_selected": sum(
            1 for p in selected if p["label"].get("source") == "ocr-confirmed"
        ),
        "skipped": len(pairs) - len(selected),
    }
    return jsonify(result)


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>教師データ入力 - NENELoBo</title>
<style>
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    font-family: sans-serif; margin: 0; background: #f6f6f8; color: #222;
    display: flex; flex-direction: column; height: 100dvh; overflow: hidden;
  }
  header {
    display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
    padding: 8px 14px; background: #fff; border-bottom: 1px solid #ddd;
  }
  header h1 { font-size: 16px; margin: 0; white-space: nowrap; }
  #progress { font-weight: bold; font-size: 13px; white-space: nowrap; }
  #stats { font-size: 12px; color: #444; flex: 1; min-width: 200px; }
  .replay-controls { display: flex; gap: 6px; align-items: center; }
  .replay-controls select { padding: 5px; font-size: 13px; }
  .layout { flex: 1; min-height: 0; display: flex; gap: 10px; padding: 10px; }
  #list {
    width: 252px; flex-shrink: 0; overflow-y: auto; background: #fff;
    border-radius: 8px; padding: 6px 8px;
  }
  #list h2 { font-size: 13px; margin: 8px 4px 4px; color: #555; }
  .thumb { display: flex; gap: 8px; align-items: center; padding: 4px; border-radius: 6px; cursor: pointer; }
  .thumb:hover { background: #eef; }
  .thumb.selected { background: #dde8ff; }
  .thumb img { width: 56px; height: 34px; object-fit: cover; border-radius: 4px; flex-shrink: 0; }
  .thumb .nm { font-size: 10px; word-break: break-all; color: #555; }
  #main {
    flex: 1; min-width: 0; background: #fff; border-radius: 8px;
    display: flex; flex-direction: column; overflow: hidden;
  }
  #empty { padding: 24px; color: #777; }
  #editor { flex: 1; min-height: 0; display: flex; flex-direction: column; }
  #imageWrap {
    flex: 1; min-height: 0; background: #23232e; display: flex;
    align-items: center; justify-content: center; position: relative;
  }
  #view { max-width: 100%; max-height: 100%; object-fit: contain; cursor: zoom-in; }
  #fname {
    position: absolute; left: 8px; bottom: 6px; font-size: 11px; color: #fff;
    background: rgba(0,0,0,.55); padding: 2px 8px; border-radius: 4px;
  }
  #zoomHint {
    position: absolute; right: 8px; bottom: 6px; font-size: 11px; color: #ddd;
    background: rgba(0,0,0,.45); padding: 2px 8px; border-radius: 4px;
  }
  #form { padding: 10px 14px 12px; border-top: 1px solid #e3e3e8; }
  .row { display: flex; gap: 10px; align-items: flex-end; flex-wrap: wrap; }
  .field { display: flex; flex-direction: column; gap: 3px; }
  .field.grow { flex: 2; min-width: 180px; }
  .field label { font-size: 12px; font-weight: bold; color: #444; }
  input[type=text], select {
    padding: 7px 8px; font-size: 15px; border: 1px solid #bbb; border-radius: 5px;
  }
  .field input, .field select { width: 100%; }
  table { border-collapse: collapse; }
  th, td { border: 1px solid #ccc; padding: 2px 3px; font-size: 12px; text-align: center; }
  th { background: #f0f0f4; font-weight: bold; }
  td select { min-width: 98px; padding: 5px 2px; font-size: 13px; border: none; background: transparent; }
  td input { width: 62px; padding: 5px 4px; font-size: 15px; text-align: right; border: none; }
  button { padding: 9px 16px; font-size: 14px; border: none; border-radius: 6px; cursor: pointer; }
  #save { background: #3b6fe0; color: #fff; }
  #confirm { background: #0a7d2c; color: #fff; }
  #confirm:disabled { background: #9db8a4; cursor: default; }
  .badge { display: inline-block; font-size: 10px; font-weight: bold; padding: 1px 6px; border-radius: 8px; margin-top: 2px; }
  .badge.pred { background: #fff3cd; color: #7a5b00; }
  .badge.conf { background: #d3f2dc; color: #0a7d2c; }
  #hint { font-size: 12px; color: #7a5b00; }
  .sub { background: #e5e5ea; color: #222; font-size: 12px; padding: 6px 10px; }
  #msg { font-size: 13px; color: #0a7d2c; font-weight: bold; }
  #overlay {
    position: fixed; inset: 0; background: rgba(10,10,16,.94); z-index: 50;
    display: none; align-items: center; justify-content: center; cursor: zoom-out;
  }
  #overlay img { max-width: 100%; max-height: 100%; object-fit: contain; }
  @media (max-width: 760px) {
    .layout { flex-direction: column; }
    #list { width: auto; max-height: 168px; }
    #imageWrap { min-height: 30dvh; }
    td input { width: 52px; }
  }
</style>
</head>
<body>
<header>
  <h1>教師データ入力</h1>
  <div id="progress">読み込み中…</div>
  <div id="stats"></div>
  <div class="replay-controls">
    <select id="replayLimit" title="リプレイ件数（手入力ラベル優先）">
      <option value="50" selected>50件・手入力優先</option>
      <option value="100">100件・手入力優先</option>
      <option value="500">全件</option>
    </select>
    <button class="sub" id="replay" type="button">現在のコードで再計測（リプレイ）</button>
  </div>
</header>
<div class="layout">
  <div id="list">
    <h2>未入力</h2>
    <div id="pending"></div>
    <h2>入力済み</h2>
    <div id="done"></div>
    <h2>対象外</h2>
    <div id="discarded"></div>
  </div>
  <div id="main">
    <div id="empty">左のリストから画像を選んでね</div>
    <div id="editor" style="display:none">
      <div id="imageWrap">
        <img id="view" alt="">
        <div id="fname"></div>
        <div id="zoomHint">クリックで拡大</div>
      </div>
      <div id="form">
        <div class="row">
          <div class="field grow">
            <label>曲名</label>
            <input type="text" id="song_title" list="titles" placeholder="曲名">
            <datalist id="titles"></datalist>
          </div>
          <div class="field">
            <label>判定数（難易度はプレイヤーごと）</label>
            <table id="players">
              <thead><tr><th>Player</th><th>難易度</th><th>PERFECT</th><th>GREAT</th><th>GOOD</th><th>BAD</th><th>MISS</th><th></th></tr></thead>
              <tbody></tbody>
            </table>
          </div>
          <button class="sub" id="addPlayer" type="button">＋ プレイヤー追加</button>
        </div>
        <div class="row" style="margin-top:10px; align-items:center;">
          <button id="confirm" type="button" style="display:none">✓ 予測のまま確定</button>
          <button id="save" type="button">保存して次へ</button>
          <button class="sub" id="unlabel" type="button">ラベルを消す</button>
          <button class="sub" id="discard" type="button">リザルトじゃない（対象外）</button>
          <span id="hint" style="display:none"></span>
          <span id="msg"></span>
        </div>
      </div>
    </div>
  </div>
</div>
<div id="overlay"><img id="overlayImg" alt=""></div>
<script>
let current = null;
const KEYS = ['perfect','great','good','bad','miss'];
const DIFFS = ['EASY','NORMAL','HARD','EXPERT','MASTER','APPEND'];
let prefilled = false;

function badge(i) {
  if (i.labeled && i.source === 'ocr-confirmed') return '<span class="badge conf">予測で確定</span>';
  if (!i.labeled && i.has_prediction) return '<span class="badge pred">予測あり</span>';
  return '';
}

async function loadTitles() {
  const data = await (await fetch('/api/titles')).json();
  const titles = Array.isArray(data) ? data : (data.titles || []);
  document.getElementById('titles').innerHTML = titles.map(t => `<option value="${t.replace(/"/g,'&quot;')}">`).join('');
}
async function refresh() {
  const data = await (await fetch('/api/images')).json();
  document.getElementById('progress').textContent = `進捗: ${data.labeled} / ${data.total} 件 入力済み`;
  const mk = (items) => items.map(i => `
    <div class="thumb ${i.name===current?'selected':''}" data-name="${i.name}">
      <img src="/images/${encodeURIComponent(i.name)}" loading="lazy">
      <div><div class="nm">${i.name}</div>${badge(i)}</div>
    </div>`).join('') || '<div class="nm">（なし）</div>';
  document.getElementById('pending').innerHTML = mk(data.images.filter(i => !i.labeled));
  document.getElementById('done').innerHTML = mk(data.images.filter(i => i.labeled));
  document.querySelectorAll('.thumb').forEach(el => el.onclick = () => select(el.dataset.name));
  const disc = await (await fetch('/api/discarded')).json();
  document.getElementById('discarded').innerHTML = disc.images.map(i => `
    <div class="thumb">
      <img src="/discarded-images/${encodeURIComponent(i.name)}" loading="lazy">
      <div><div class="nm">${i.name}</div>
      <button class="sub" data-restore="${i.name}" type="button">戻す</button></div>
    </div>`).join('') || '<div class="nm">（なし）</div>';
  document.querySelectorAll('[data-restore]').forEach(b => b.onclick = async () => {
    await fetch('/api/restore/' + encodeURIComponent(b.dataset.restore), { method: 'POST' });
    refresh();
  });
  loadStats();
  return data;
}
function addPlayerRow(values = {}) {
  const tbody = document.querySelector('#players tbody');
  if (tbody.rows.length >= 5) return;
  const tr = document.createElement('tr');
  // 難易度はプレイヤーごと。不明（切断・逆引き不能）は空欄で保存され null になる
  const current = String(values.difficulty ?? values.song_difficulty ?? '').toUpperCase();
  const options = ['<option value="">不明</option>']
    .concat(DIFFS.map(d => `<option value="${d}"${d === current ? ' selected' : ''}>${d}</option>`))
    .join('');
  tr.innerHTML = `<td>P${tbody.rows.length+1}</td>` +
    `<td><select data-k="difficulty">${options}</select></td>` +
    KEYS.map(k => `<td><input type="number" min="0" data-k="${k}" value="${values[k] ?? ''}"></td>`).join('') +
    `<td><button class="sub" type="button">✕</button></td>`;
  tr.querySelector('button').onclick = () => { tr.remove(); renumber(); };
  tbody.appendChild(tr);
}
function renumber() {
  document.querySelectorAll('#players tbody tr').forEach((tr, i) => tr.cells[0].textContent = 'P' + (i+1));
}
async function select(name) {
  current = name;
  prefilled = false;
  document.getElementById('empty').style.display = 'none';
  document.getElementById('editor').style.display = 'flex';
  document.getElementById('view').src = '/images/' + encodeURIComponent(name);
  document.getElementById('fname').textContent = name;
  document.getElementById('msg').textContent = '';
  const confirmBtn = document.getElementById('confirm');
  const hint = document.getElementById('hint');
  confirmBtn.style.display = 'none';
  hint.style.display = 'none';
  const res = await (await fetch('/api/labels/' + encodeURIComponent(name))).json();
  const tbody = document.querySelector('#players tbody');
  tbody.innerHTML = '';
  if (res.labeled) {
    document.getElementById('song_title').value = res.label.song_title || '';
    (res.label.players || [{}]).forEach(p => addPlayerRow(p));
  } else {
    document.getElementById('song_title').value = '';
    const pr = await (await fetch('/api/predictions/' + encodeURIComponent(name))).json();
    const results = (pr.has_prediction && pr.prediction && Array.isArray(pr.prediction.results)) ? pr.prediction.results : [];
    if (results.length > 0) {
      const first = results[0];
      if (first.song_title) document.getElementById('song_title').value = first.song_title;
      // 難易度は各行の song_difficulty をそのままプリフィルする
      results.slice(0, 5).forEach(p => addPlayerRow(p));
      prefilled = true;
      confirmBtn.style.display = 'inline-block';
      confirmBtn.disabled = false;
      hint.style.display = 'inline';
      hint.textContent = '予測を入力済み。合っていたら「予測のまま確定」、違ったら直して「保存して次へ」。';
    } else {
      addPlayerRow();
    }
  }
  await refresh();
}
document.getElementById('editor').addEventListener('input', () => {
  if (prefilled) document.getElementById('confirm').disabled = true;
});
document.getElementById('addPlayer').onclick = () => addPlayerRow();
// 画像クリックで全画面拡大（細部確認用）、もう一度クリックで戻る
const overlay = document.getElementById('overlay');
document.getElementById('view').onclick = () => {
  document.getElementById('overlayImg').src = document.getElementById('view').src;
  overlay.style.display = 'flex';
};
overlay.onclick = () => { overlay.style.display = 'none'; };
async function submit(source) {
  const players = [...document.querySelectorAll('#players tbody tr')].map(tr => {
    const o = {};
    tr.querySelectorAll('input').forEach(inp => o[inp.dataset.k] = inp.value === '' ? 0 : Number(inp.value));
    const diff = tr.querySelector('select[data-k="difficulty"]').value;
    o.difficulty = diff === '' ? null : diff;
    return o;
  });
  const body = {
    song_title: document.getElementById('song_title').value,
    players,
    source
  };
  const r = await fetch('/api/labels/' + encodeURIComponent(current), {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  });
  const j = await r.json();
  if (!r.ok) { document.getElementById('msg').textContent = 'エラー: ' + (j.error || r.status); return; }
  let msg = '保存したよ';
  if (j.discord_edit === 'ok') msg += '（Discord のメッセージも更新したよ）';
  else if (j.discord_edit && j.discord_edit.startsWith('ok')) msg += '（Discord のメッセージは更新したけど注意あり: ' + j.discord_edit + '）';
  else if (j.discord_edit) msg += '（Discord のメッセージは更新できてないよ: ' + j.discord_edit + '）';
  document.getElementById('msg').textContent = msg;
  const data = await refresh();
  const next = data.images.find(i => !i.labeled);
  if (next) select(next.name);
}
document.getElementById('save').onclick = () => submit('manual');
document.getElementById('confirm').onclick = () => submit('ocr-confirmed');
document.getElementById('unlabel').onclick = async () => {
  const r = await fetch('/api/labels/' + encodeURIComponent(current), { method: 'DELETE' });
  const j = await r.json();
  await select(current);
  if (j.discord_edit === 'ok') document.getElementById('msg').textContent = 'ラベルを消して、Discord のメッセージも元の表示に戻したよ';
  else if (j.discord_edit) document.getElementById('msg').textContent = 'ラベルは消したけど、Discord のメッセージは戻せてないよ: ' + j.discord_edit;
};
document.getElementById('discard').onclick = async () => {
  await fetch('/api/discard/' + encodeURIComponent(current), { method: 'POST' });
  const data = await refresh();
  const next = data.images.find(i => !i.labeled) || data.images[0];
  if (next) select(next.name);
};
function fmtRate(x) { return x.rate === null ? 'n/a' : (x.rate * 100).toFixed(1) + '%'; }
function renderStats(m, label) {
  const c = m.counts;
  const counts = ['perfect','great','good','bad','miss'].map(k => `${k.toUpperCase()} ${fmtRate(c[k])}`).join(' / ');
  let text =
    `<b>精度（${label}・評価 ${m.evaluated} 件）</b>: 完全一致 ${fmtRate(m.images_full_match)}` +
    ` / 曲名 ${fmtRate(m.title)}（null ${m.title.null_predictions}件）` +
    ` / 難易度 ${fmtRate(m.difficulty)}（プレイヤー単位・予測null ${m.difficulty.null_predictions}人` +
    `・真値不明 ${m.difficulty.unknown_truth}人・カバー率 ${fmtRate(m.difficulty.coverage)}）` +
    ` / 判定数 ${counts}` +
    (m.without_prediction ? ` / 予測なしのラベル ${m.without_prediction} 件` : '');
  if (m.replay && m.replay.skipped > 0) {
    text += `（全${m.replay.total_labels}件中 手入力${m.replay.manual_selected}件＋予測確定${m.replay.confirmed_selected}件を選別）`;
  }
  document.getElementById('stats').innerHTML = text;
}
async function loadStats() {
  try {
    const m = await (await fetch('/api/evaluate')).json();
    renderStats(m, '保存済み予測');
  } catch (e) { /* 精度表示は補助機能なので失敗しても無視 */ }
}
document.getElementById('replay').onclick = async () => {
  const btn = document.getElementById('replay');
  btn.disabled = true;
  btn.textContent = '計測中…（画像1件ごとに数秒かかります）';
  try {
    const limit = Number(document.getElementById('replayLimit').value);
    const r = await fetch('/api/evaluate/replay', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ limit })
    });
    const m = await r.json();
    if (!r.ok) { alert('エラー: ' + (m.error || r.status)); return; }
    renderStats(m, 'リプレイ・現在のコード');
  } finally {
    btn.disabled = false;
    btn.textContent = '現在のコードで再計測（リプレイ）';
  }
};
loadTitles();
refresh();
loadStats();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
