"""ラベル・予測・カード状態の新形式（難易度はプレイヤーごと）への正規化。

確定仕様:
- 曲名は共通、難易度はプレイヤーごと。切断者・逆引き不能は difficulty=null。
- レベルの認識・保存は廃止。レベルは表示・送信のときに曲名×難易度から
  マスターデータで引く（描画側の担当）。ここでは保存物から level /
  song_level を取り除く。
- 新ラベル形式:
  {song_title, players: [{difficulty, perfect, great, good, bad, miss}],
   labeled_at, source, prediction?}
  トップレベルの difficulty / level は書かない。
- 認識予測 results[] 各行: song_title / song_difficulty（null 可）、
  song_level なし。
- カード payload players[]: song_title / song_difficulty、song_level なし。

旧形式の読み替え規則（normalize_* が担う）:
- 旧ラベル 1 人: トップ難易度をそのプレイヤーへ移す。
- 旧ラベル複数人: トップ難易度は全員に配らず、判定合計がマスターデータの
  総ノーツ数と一意に一致した人だけ難易度を埋め、残りは null。
- 旧予測・旧カード状態（team）で全員（切断者を除く 2 人以上）に同じ
  難易度がコピーされている場合: 判定合計から個別に逆引きし直す。
  判定合計 0（切断者）は null。
- 既にプレイヤーごとに難易度が入っている新形式はそのまま（冪等）。
"""
import copy
import json
import os
from pathlib import Path

DIFFICULTIES = ("EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND")
COUNT_KEYS = ("perfect", "great", "good", "bad", "miss")

DEFAULT_ASSETS_DIR = "/app/assets"


def normalize_difficulty(value):
    """有効な難易度文字列なら大文字で、それ以外（null・空・不正）は None。"""
    if value is None:
        return None
    s = str(value).strip().upper()
    return s if s in DIFFICULTIES else None


# 画面種別はソロ／マルチ／ランクマの3区分＋不明。
# medley は複数画像を1投稿にまとめる投稿形式であり画面種別ではない
# （各画像はソロ画面）。投稿形式そのものは discord.format 等に残す。
SCREEN_TYPES = ("single", "multi", "versus", "unknown")
CHART_TYPES = ("official", "custom", "unknown")


def normalize_screen_type(value):
    """画面種別を single/multi/versus/unknown へ寄せる。

    旧 manifest・旧 run JSON の medley や single_blur_fallback のような
    派生値、投稿形式（medley-card / team-card 等）も受け付ける。
    """
    if value is None:
        return "unknown"
    text = str(value).strip().lower()
    if text.startswith(("single", "medley")):
        return "single"
    if text.startswith(("multi", "team")):
        return "multi"
    if text.startswith("versus"):
        return "versus"
    return "unknown"


def normalize_chart_type(value):
    """譜面種別を official/custom/unknown へ寄せる。無ければ unknown。"""
    if value is None:
        return "unknown"
    text = str(value).strip().lower()
    if text.startswith("official"):
        return "official"
    if text.startswith("custom"):
        return "custom"
    return "unknown"


def has_versus_signal(container):
    """dict 内にランクマ（versus）判定の記録があるか。

    trace 本体・保存予測・ラベルのどれを渡してもよい形で、
    screen_type / performance.layout / versus_check 陽性を見る。
    versus_check は performance 直下と trace 経由の両方を受ける。
    """
    if not isinstance(container, dict):
        return False
    if normalize_screen_type(container.get("screen_type")) == "versus":
        return True
    performance = container.get("performance")
    if isinstance(performance, dict):
        if str(performance.get("layout") or "").strip().lower() == "versus":
            return True
        versus_check = performance.get("versus_check")
        if isinstance(versus_check, dict) and versus_check.get("path") in (
                "scaled_positive", "fallback_positive"):
            return True
    trace = container.get("trace")
    if isinstance(trace, dict) and trace is not container:
        return has_versus_signal(trace)
    return False


def counts_total(row):
    """判定カウントの合計。5 項目すべて整数として読めなければ None。"""
    if not isinstance(row, dict):
        return None
    total = 0
    for key in COUNT_KEYS:
        v = row.get(key)
        if isinstance(v, bool):
            return None
        try:
            total += int(v)
        except (TypeError, ValueError):
            return None
    return total


def load_total_notes_map(musics_path, difficulties_path):
    """musics.json / musicDifficulties.json から 曲名 -> {難易度: 総ノーツ数}。

    読めない場合は空 dict（逆引きはすべて null になる）。
    """
    total_map = {}
    try:
        with open(musics_path, encoding="utf-8") as f:
            musics = json.load(f)
        title_by_id = {
            m["id"]: m["title"]
            for m in musics
            if isinstance(m, dict) and m.get("title")
        }
        with open(difficulties_path, encoding="utf-8") as f:
            diffs = json.load(f)
        for d in diffs:
            if not isinstance(d, dict):
                continue
            title = title_by_id.get(d.get("musicId"))
            difficulty = normalize_difficulty(d.get("musicDifficulty"))
            notes = d.get("totalNoteCount")
            if title and difficulty and isinstance(notes, int) and notes > 0:
                total_map.setdefault(title, {})[difficulty] = notes
    except Exception:
        return {}
    return total_map


def master_paths(assets_dir=None):
    """マスターデータのパス。(musics, musicDifficulties) を返す。

    assets_dir 指定時はその配下、無ければ環境変数 MUSICS_JSON /
    MUSIC_DIFFICULTIES_JSON、最後に既定 /app/assets 配下。
    """
    if assets_dir:
        base = Path(assets_dir)
        return base / "musics.json", base / "musicDifficulties.json"
    musics = os.environ.get("MUSICS_JSON")
    diffs = os.environ.get("MUSIC_DIFFICULTIES_JSON")
    base = Path(os.environ.get("ASSETS_DIR", DEFAULT_ASSETS_DIR))
    return (
        Path(musics) if musics else base / "musics.json",
        Path(diffs) if diffs else base / "musicDifficulties.json",
    )


_map_cache = {}


def load_total_notes_map_cached(musics_path, difficulties_path):
    """総ノーツ数表を mtime キャッシュ付きで読む。"""
    musics_path, difficulties_path = Path(musics_path), Path(difficulties_path)
    try:
        stamp = (
            str(musics_path), musics_path.stat().st_mtime,
            str(difficulties_path), difficulties_path.stat().st_mtime,
        )
    except OSError:
        return {}
    if stamp not in _map_cache:
        _map_cache.clear()
        _map_cache[stamp] = load_total_notes_map(
            musics_path, difficulties_path)
    return _map_cache[stamp]


def default_total_notes_map(assets_dir=None):
    """既定パス（環境変数 or /app/assets）の総ノーツ数表。mtime でキャッシュ。"""
    musics_path, diffs_path = master_paths(assets_dir)
    return load_total_notes_map_cached(musics_path, diffs_path)


def derive_difficulty(total_notes_map, song_title, total):
    """曲名と判定合計から難易度を逆引きする。一意に決まらなければ None。

    合計 0（切断者）は常に None。
    """
    if not song_title or not total:
        return None
    matched = [
        difficulty
        for difficulty, notes in (total_notes_map or {}).get(song_title, {}).items()
        if notes == total
    ]
    return matched[0] if len(matched) == 1 else None


def _new_stats():
    return {
        # 旧形式 1 人でトップ難易度を移した人数
        "single_migrated": 0,
        # 複数人で判定合計から逆引きできた人数
        "derived": 0,
        # 複数人で逆引きできず null のまま残した人数
        "unknown_left": 0,
        # 削除した level / song_level の件数
        "level_removed": 0,
    }


def _convert_players(rows, song_title, top_difficulty, total_notes_map, stats):
    """旧形式プレイヤー行（difficulty キー無し）を新形式行へ変換する。

    rows は dict のリスト前提。difficulty キーを持つ行は新形式として
    そのまま（正規化のみ）通す。戻り値は新しい行リスト。
    """
    multi = len(rows) > 1
    converted = []
    for row in rows:
        if not isinstance(row, dict):
            converted.append(row)
            continue
        new_row = {}
        if "difficulty" in row:
            new_row["difficulty"] = normalize_difficulty(row.get("difficulty"))
        elif not multi:
            difficulty = normalize_difficulty(top_difficulty)
            new_row["difficulty"] = difficulty
            if difficulty is not None:
                stats["single_migrated"] += 1
        else:
            difficulty = derive_difficulty(
                total_notes_map, song_title, counts_total(row))
            new_row["difficulty"] = difficulty
            if difficulty is not None:
                stats["derived"] += 1
            else:
                stats["unknown_left"] += 1
        for key, value in row.items():
            if key in ("difficulty", "level", "song_level"):
                if key != "difficulty":
                    stats["level_removed"] += 1
                continue
            new_row[key] = value
        converted.append(new_row)
    return converted


CHART_TYPES = ("official", "custom", "unknown")
CHART_TYPE_SOURCES = ("auto", "manual")


def normalize_chart_type(value):
    if isinstance(value, str) and value.strip().lower() in CHART_TYPES:
        return value.strip().lower()
    return "unknown"


def normalize_chart_type_source(value):
    """譜面種別の由来を auto / manual へ正規化する。該当しなければ None。"""
    if isinstance(value, str):
        s = value.strip().lower()
        if s in CHART_TYPE_SOURCES:
            return s
    return None


def normalize_label(label, total_notes_map=None):
    """ラベルを新形式へ正規化したコピーを返す（入力は変更しない）。

    埋め込まれた prediction も新形式（song_level 除去・マルチ逆引き）に
    揃える。dict でなければそのまま返す。
    """
    normalized, _stats = convert_label(label, total_notes_map)
    return normalized


def convert_label(label, total_notes_map=None):
    """normalize_label の統計付き版。(新ラベル, stats) を返す。"""
    stats = _new_stats()
    if not isinstance(label, dict):
        return label, stats
    total_notes_map = total_notes_map or {}
    new_label = {}
    for key, value in label.items():
        if key in ("difficulty", "level", "players", "prediction"):
            if key == "level":
                stats["level_removed"] += 1
            continue
        new_label[key] = copy.deepcopy(value)
    if "chart_type" in new_label:
        new_label["chart_type"] = normalize_chart_type(
            new_label["chart_type"])
    if "chart_type_source" in new_label:
        cts = normalize_chart_type_source(new_label["chart_type_source"])
        if cts is not None:
            new_label["chart_type_source"] = cts
        else:
            new_label.pop("chart_type_source", None)
    rows = label.get("players")
    if isinstance(rows, list):
        new_label["players"] = _convert_players(
            rows, label.get("song_title"), label.get("difficulty"),
            total_notes_map, stats)
    elif "players" in label:
        new_label["players"] = copy.deepcopy(rows)
    prediction = label.get("prediction")
    if isinstance(prediction, dict):
        new_prediction, pred_stats = convert_prediction(
            prediction, total_notes_map)
        new_label["prediction"] = new_prediction
        for key in stats:
            stats[key] += pred_stats[key]
    elif "prediction" in label:
        new_label["prediction"] = copy.deepcopy(prediction)
    return new_label, stats


def _is_copied_difficulty(rows):
    """全員（切断者を除く 2 人以上）に同じ難易度がコピーされた旧形式か。

    旧予測・旧カード状態はマルチでも 1 つの難易度を全行にコピーしていた。
    新形式で全員たまたま同じ難易度の場合も真になるが、その場合は
    判定合計からの逆引きで同じ難易度に戻る（合計が合わない行は null）。
    """
    if len(rows) < 2:
        return False
    difficulties = [
        normalize_difficulty(row.get("song_difficulty"))
        for row in rows if isinstance(row, dict)
    ]
    known = [d for d in difficulties if d is not None]
    return len(known) >= 2 and len(set(known)) == 1


def _convert_result_rows(rows, total_notes_map, stats, fallback_title=None):
    """予測 results[] / カード players[] の行を新形式へ変換する。"""
    copied = _is_copied_difficulty(rows)
    converted = []
    for row in rows:
        if not isinstance(row, dict):
            converted.append(row)
            continue
        new_row = {}
        for key, value in row.items():
            if key == "song_level":
                stats["level_removed"] += 1
                continue
            new_row[key] = copy.deepcopy(value)
        if copied:
            title = row.get("song_title") or fallback_title
            difficulty = derive_difficulty(
                total_notes_map, title, counts_total(row))
            new_row["song_difficulty"] = difficulty
            if difficulty is not None:
                stats["derived"] += 1
            else:
                stats["unknown_left"] += 1
        elif "song_difficulty" in new_row:
            new_row["song_difficulty"] = normalize_difficulty(
                new_row["song_difficulty"])
        converted.append(new_row)
    return converted


def convert_prediction(prediction, total_notes_map=None):
    """予測（.ocr.json）を新形式へ。(新予測, stats) を返す。"""
    stats = _new_stats()
    if not isinstance(prediction, dict):
        return prediction, stats
    total_notes_map = total_notes_map or {}
    new_prediction = {}
    for key, value in prediction.items():
        if key == "results":
            continue
        new_prediction[key] = copy.deepcopy(value)
    rows = prediction.get("results")
    if isinstance(rows, list):
        fallback_title = None
        for row in rows:
            if isinstance(row, dict) and row.get("song_title"):
                fallback_title = row["song_title"]
                break
        new_prediction["results"] = _convert_result_rows(
            rows, total_notes_map, stats, fallback_title=fallback_title)
    elif "results" in prediction:
        new_prediction["results"] = copy.deepcopy(rows)
    return new_prediction, stats


def normalize_prediction(prediction, total_notes_map=None):
    normalized, _stats = convert_prediction(prediction, total_notes_map)
    return normalized


def convert_card_state(state, total_notes_map=None):
    """カード状態（payload＋付帯情報）を新形式へ。(新状態, stats) を返す。

    team（または type 不明の複数人）で難易度が全員同一コピーの場合は
    判定合計から個別逆引きする。medley は曲ごとに難易度が決まっている
    ので song_level 除去のみ。single も除去のみ。
    """
    stats = _new_stats()
    if not isinstance(state, dict):
        return state, stats
    total_notes_map = total_notes_map or {}
    new_state = {}
    for key, value in state.items():
        if key == "players":
            continue
        new_state[key] = copy.deepcopy(value)
    rows = state.get("players")
    if isinstance(rows, list):
        if state.get("type") == "medley":
            converted = []
            for row in rows:
                if not isinstance(row, dict):
                    converted.append(row)
                    continue
                new_row = {}
                for key, value in row.items():
                    if key == "song_level":
                        stats["level_removed"] += 1
                        continue
                    new_row[key] = copy.deepcopy(value)
                if "song_difficulty" in new_row:
                    new_row["song_difficulty"] = normalize_difficulty(
                        new_row["song_difficulty"])
                converted.append(new_row)
            new_state["players"] = converted
        else:
            fallback_title = None
            for row in rows:
                if isinstance(row, dict) and row.get("song_title"):
                    fallback_title = row["song_title"]
                    break
            new_state["players"] = _convert_result_rows(
                rows, total_notes_map, stats, fallback_title=fallback_title)
    elif "players" in state:
        new_state["players"] = copy.deepcopy(rows)
    return new_state, stats


def normalize_card_state(state, total_notes_map=None):
    normalized, _stats = convert_card_state(state, total_notes_map)
    return normalized


def convert_corrected(corrected, total_notes_map=None):
    """dashboard の corrected_json を新形式へ。(新形式, stats) を返す。

    旧形式 {song_title, difficulty, level, players} を
    {song_title, players: [{difficulty, ...}]} にする。ラベルと同じ規則。
    """
    stats = _new_stats()
    if not isinstance(corrected, dict):
        return corrected, stats
    total_notes_map = total_notes_map or {}
    new_corrected = {}
    for key, value in corrected.items():
        if key in ("difficulty", "level", "players"):
            if key == "level":
                stats["level_removed"] += 1
            continue
        new_corrected[key] = copy.deepcopy(value)
    rows = corrected.get("players")
    if isinstance(rows, list):
        new_corrected["players"] = _convert_players(
            rows, corrected.get("song_title"), corrected.get("difficulty"),
            total_notes_map, stats)
    elif "players" in corrected:
        new_corrected["players"] = copy.deepcopy(rows)
    return new_corrected, stats


def strip_song_level(payload):
    """カード payload のコピーから players[].song_level を取り除く。

    旧カード状態をそのまま再描画に渡す経路（掃除・遡り調査）用。
    """
    if not isinstance(payload, dict):
        return payload
    new_payload = dict(payload)
    rows = payload.get("players")
    if isinstance(rows, list):
        new_payload["players"] = [
            {k: v for k, v in row.items() if k != "song_level"}
            if isinstance(row, dict) else row
            for row in rows
        ]
    return new_payload


def label_player_difficulty(label, row):
    """ラベルの 1 行分の難易度（新旧両形式）。決められなければ None。

    旧形式複数人はトップ難易度を配らないため None（逆引きは
    normalize_label にマスターデータを渡した場合のみ）。
    """
    if isinstance(row, dict) and "difficulty" in row:
        return normalize_difficulty(row.get("difficulty"))
    rows = label.get("players") if isinstance(label, dict) else None
    if isinstance(rows, list) and len(rows) == 1:
        return normalize_difficulty(label.get("difficulty"))
    return None
