"""難易度の確定とマスターデータ参照（result_calc / card_render 共通）。

確定仕様（マルチ難易度プレイヤー別化）:
- 曲名は共通、難易度はプレイヤーごと。切断者・逆引き不能は None。
- レベルの認識・保存はしない。表示・送信のときに曲名×難易度から
  マスターデータ（musics.json + musicDifficulties.json）で引く。
- マルチでは画面上部の難易度ラベルを全員にコピーせず、各プレイヤーの
  判定合計（総ノーツ数）から個別に逆引きする。
- 1人リザルトは難易度ラベル OCR を優先し、読めなければ総ノーツ数で
  逆引きする（従来の優先順位）。

easyocr 等の重い依存を持たないので単体テストできる
（test_difficulty_resolve.py）。
"""

import json
import logging
import os

# マスターデータ置き場。本番は /app/assets（assetdata-downloader が用意）。
# テストやローカル確認では環境変数で差し替えられる。
ASSETS_DIR_ENV = "RESULT_CALC_ASSETS_DIR"
DEFAULT_ASSETS_DIR = "/app/assets"

# ディレクトリごとのキャッシュ（プロセス生存中は読み直さない。従来通り）
_level_map_cache = {}
_total_notes_map_cache = {}
_first_phrase_map_cache = {}


def assets_dir():
    return os.environ.get(ASSETS_DIR_ENV) or DEFAULT_ASSETS_DIR


def _load_master_difficulties(directory):
    """(曲名, 難易度大文字, playLevel, totalNoteCount, isPlus) のリスト。

    読めなければ空リスト（呼び出し側は「引けない」として扱う）。
    """
    try:
        with open(os.path.join(directory, "musics.json"), encoding="utf-8") as f:
            musics = json.load(f)
        title_by_id = {m["id"]: m["title"] for m in musics if m.get("title")}
        with open(
            os.path.join(directory, "musicDifficulties.json"), encoding="utf-8"
        ) as f:
            diffs = json.load(f)
    except Exception as e:
        logging.warning(f"マスターデータの読み込みに失敗 ({directory}): {e}")
        return []
    entries = []
    for d in diffs:
        title = title_by_id.get(d.get("musicId"))
        difficulty = d.get("musicDifficulty")
        if title and difficulty:
            entries.append(
                (title, str(difficulty).upper(),
                 d.get("playLevel"), d.get("totalNoteCount"),
                 d.get("isPlus") is True)
            )
    return entries


def load_level_map(directory=None):
    """(曲名, 難易度) -> 表示用レベルの表。isPlus なら「29+」文字列。

    レベル表示は描画時にここから引く。数値として使う箇所は無い
    （点数計算は dashboard / bot 側が数値の playLevel で行う）。
    """
    directory = directory or assets_dir()
    if directory not in _level_map_cache:
        level_map = {
            (title, difficulty): (
                f"{play_level}+" if is_plus else play_level)
            for title, difficulty, play_level, _, is_plus
            in _load_master_difficulties(directory)
            if play_level is not None
        }
        logging.info(f"レベル表を読み込んだ: {len(level_map)} 件 ({directory})")
        _level_map_cache[directory] = level_map
    return _level_map_cache[directory]


def load_total_notes_map(directory=None):
    """曲名 -> {難易度: 総ノーツ数} の表。難易度の逆引きに使う。"""
    directory = directory or assets_dir()
    if directory not in _total_notes_map_cache:
        total_map = {}
        for title, difficulty, _, total_notes, _ in (
                _load_master_difficulties(directory)):
            if total_notes:
                total_map.setdefault(title, {})[difficulty] = total_notes
        logging.info(f"総ノーツ数表を読み込んだ: {len(total_map)} 件 ({directory})")
        _total_notes_map_cache[directory] = total_map
    return _total_notes_map_cache[directory]


def load_first_phrase_map(directory=None):
    """曲名 -> first_phrase（search_phrases の先頭）の表。

    song-pronu が生成する song_pronunciation.json（スプレッドシートへ
    送信しているのと同じデータ）の各曲 search_phrases[0] を使う。
    ユニークフレーズが見つからなかった曲は search_phrases に読み全文が
    入るフォールバック仕様なので、6文字を超える読み全文はフレーズでは
    ないものとして除く。ファイルが無ければ空表（表示なしで従来通り）。
    """
    directory = directory or assets_dir()
    if directory not in _first_phrase_map_cache:
        phrase_map = {}
        try:
            with open(
                os.path.join(directory, "song_pronunciation.json"),
                encoding="utf-8",
            ) as f:
                songs = json.load(f)
            for song in songs:
                title = song.get("title")
                phrases = song.get("search_phrases") or []
                if not title or not phrases:
                    continue
                phrase = phrases[0]
                if not isinstance(phrase, str) or not phrase:
                    continue
                if (
                    song.get("phrases_count") == 6
                    and phrase == song.get("songPronunciation")
                    and len(phrase) > 6
                ):
                    continue
                phrase_map[title] = phrase
        except Exception as e:
            logging.warning(f"フレーズ表の読み込みに失敗 ({directory}): {e}")
        logging.info(f"フレーズ表を読み込んだ: {len(phrase_map)} 件 ({directory})")
        _first_phrase_map_cache[directory] = phrase_map
    return _first_phrase_map_cache[directory]


def derive_difficulty_by_total_notes(title, total_notes, total_notes_map):
    """曲名と判定カウント合計から難易度を逆引きする。

    一意に決まらなければ None。合計 0（切断）や不明（None）も None。
    """
    if not title or not total_notes:
        return None
    matched = [
        difficulty
        for difficulty, notes in total_notes_map.get(title, {}).items()
        if notes == total_notes
    ]
    return matched[0] if len(matched) == 1 else None


DIFFICULTY_LABELS = {
    "EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND",
}


def select_label_difficulty(primary, candidates):
    """画面難易度ラベルを選ぶ。

    全文OCRで読めた primary を優先する。読めていない場合は、曲情報
    ブロック下半分などで見つけた候補のうち最も確度の高いものを使う。
    異なる難易度候補が拮抗する場合は誤判定より None を優先する。
    """
    if primary and str(primary).upper() in DIFFICULTY_LABELS:
        return str(primary).upper()
    best_by_difficulty = {}
    for candidate in candidates or []:
        if not isinstance(candidate, dict):
            continue
        difficulty = str(candidate.get("difficulty") or "").upper()
        if difficulty not in DIFFICULTY_LABELS:
            continue
        confidence = candidate.get("confidence")
        if not isinstance(confidence, (int, float)) or isinstance(
                confidence, bool):
            confidence = 0.0
        best_by_difficulty[difficulty] = max(
            float(confidence), best_by_difficulty.get(difficulty, -1.0))
    if not best_by_difficulty:
        return None
    ranked = sorted(
        best_by_difficulty.items(), key=lambda item: item[1], reverse=True)
    if len(ranked) > 1 and ranked[0][1] - ranked[1][1] <= 0.05:
        return None
    return ranked[0][0]


def resolve_difficulties(title, player_totals, total_notes_map, *,
                         is_multi, label_difficulty=None):
    """プレイヤーごとの難易度を確定して player_totals と同じ長さで返す。

    player_totals: 各プレイヤーの判定合計。認識失敗行は None。
    is_multi: ラベル領域が複数（マルチ）かどうか。
    label_difficulty: 画面上部の難易度ラベル OCR 結果（読めなければ None）。

    マルチでは上部ラベルは誰の難易度か分からないので使わず、全員を
    総ノーツ数で個別に逆引きする（切断・逆引き不能は None）。
    1人ではラベルを優先し、読めていなければ総ノーツ数で逆引きする。
    """
    if is_multi:
        return [
            derive_difficulty_by_total_notes(title, total, total_notes_map)
            for total in player_totals
        ]
    if label_difficulty:
        return [label_difficulty for _ in player_totals]
    return [
        derive_difficulty_by_total_notes(title, total, total_notes_map)
        for total in player_totals
    ]


def custom_chart_suspected(title, difficulty, total_notes, total_notes_map):
    """カスタム譜面の疑いがあるか。

    曲名がマスターデータにあり、判定合計が正（切断でない）の場合に:
    - 難易度がその曲に存在しない（例: APPEND が無い曲の APPEND 表示）
    - 難易度はあるが判定合計が公式総ノーツ数と合わない
    - 難易度不明（マルチ逆引き不能）で、合計がどの難易度の
      総ノーツ数とも合わない
    のいずれかなら True。曲名不明・合計0・マスター未読込では False
    （判断材料が無いだけなので疑いにしない）。
    """
    if not title or not total_notes:
        return False
    chart = total_notes_map.get(title)
    if not chart:
        return False
    if difficulty:
        return chart.get(str(difficulty).upper()) != total_notes
    return total_notes not in chart.values()
