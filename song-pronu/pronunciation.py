import json
import os
import re
import threading
import time
import unicodedata
from collections import Counter

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify

load_dotenv()
app = Flask(__name__)
is_processing = False

API_URL = os.getenv("SEKAI_UNIQUE_API_URL")
API_KEY = os.getenv("SEKAI_UNIQUE_API_KEY")

BASE_PATH = "/app/assets"
MUSIC_JSON = os.path.join(BASE_PATH, "musics.json")
ARTISTS_JSON = os.path.join(BASE_PATH, "musicArtists.json")
# music_skip.json は削除曲用。削除曲（アサガオの散る頃に、どんな結末がお望みだい？等）は
# マスターデータに通常の曲として残り、limitedTimeMusics.json にも載らないため、
# ここで手動除外する。期間限定曲の除外は limitedTimeMusics.json 側で行う。
SKIP_JSON = os.path.join(BASE_PATH, "music_skip.json")
LIMITED_TIME_JSON = os.path.join(BASE_PATH, "limitedTimeMusics.json")
OUTPUT_JSON = os.path.join(BASE_PATH, "song_pronunciation.json")


def limited_time_excluded_ids(entries, now_ms):
    """公開期間外の期間限定曲の musicId 集合を返す。

    entries は limitedTimeMusics.json の中身（startAt / endAt は epoch ミリ秒）。
    同じ曲に複数の公開期間がある場合は、どれか1つでも期間内なら除外しない。
    形式が壊れたエントリは無視する（壊れたデータで曲を落とさない）。
    """
    periods_by_music = {}
    if not isinstance(entries, list):
        return set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        music_id = entry.get("musicId")
        start_at = entry.get("startAt")
        end_at = entry.get("endAt")
        if not isinstance(music_id, int):
            continue
        if not isinstance(start_at, (int, float)) or not isinstance(
            end_at, (int, float)
        ):
            continue
        periods_by_music.setdefault(music_id, []).append((start_at, end_at))

    excluded = set()
    for music_id, periods in periods_by_music.items():
        if not any(start_at <= now_ms <= end_at for start_at, end_at in periods):
            excluded.add(music_id)
    return excluded


def load_limited_time_excluded_ids(path=LIMITED_TIME_JSON, now_ms=None):
    """limitedTimeMusics.json を読み、公開期間外の曲ID集合を返す。

    ファイルが無い・読めない場合は警告を出して空集合を返す
    （期間限定除外なしで従来通り生成を続ける）。
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if not os.path.exists(path):
        print(f"Warning: {path} not found. Limited-time exclusion is disabled.")
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            entries = json.load(f)
    except Exception as e:
        print(f"Warning: Failed to load limited-time musics: {e}")
        return set()
    return limited_time_excluded_ids(entries, now_ms)


def build_intermediate_data(music_data, artist_data, limited_excluded_ids=None):
    # --- スキップリストの読み込み ---
    skip_ids = set()
    if os.path.exists(SKIP_JSON):
        try:
            with open(SKIP_JSON, "r", encoding="utf-8") as f:
                skip_ids = set(json.load(f))
        except Exception as e:
            print(f"Warning: Failed to load skip list: {e}")

    # --- 期間限定曲のうち公開期間外のものを除外 ---
    if limited_excluded_ids is None:
        limited_excluded_ids = load_limited_time_excluded_ids()

    # アーティスト検索用の辞書
    artists_by_id = {a["id"]: a["pronunciation"] for a in artist_data}
    artists_by_name = {a["name"]: a["pronunciation"] for a in artist_data}

    intermediate_list = []
    excluded_limited = []

    for music in music_data:
        # --- スキップ判定 ---
        if music.get("id") in skip_ids:
            continue
        if music.get("id") in limited_excluded_ids:
            excluded_limited.append(music)
            continue

        creator_pron = artists_by_id.get(music.get("creatorArtistId"), "")
        lyricist_pron = artists_by_name.get(music.get("lyricist"), "")
        composer_pron = artists_by_name.get(music.get("composer"), "")
        arranger_pron = artists_by_name.get(music.get("arranger"), "")

        obj = {
            "id": music.get("id"),
            "title": music.get("title"),
            "songPronunciation": music.get("pronunciation", ""),
            "creatorArtistPronunciation": creator_pron,
            "lyricistPronunciation": lyricist_pron,
            "composerPronunciation": composer_pron,
            "arrangerPronunciation": arranger_pron,
        }
        intermediate_list.append(obj)

    if excluded_limited:
        titles = ", ".join(
            f"{m.get('id')}:{m.get('title')}" for m in excluded_limited
        )
        print(
            f"Excluded {len(excluded_limited)} limited-time songs "
            f"outside their release period: {titles}"
        )

    return intermediate_list


def katakana_to_hiragana(text: str) -> str:
    """
    カタカナをひらがなに正規化する。
    """
    if not text:
        return ""

    text = unicodedata.normalize("NFC", text)

    # 基本的なカタカナからひらがなへのマッピング
    # ァ(30A1)〜ヶ(30F6) までの全対応リスト（計算で生成しても良いが、ここでは確実性を重視）
    katakana = "アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヰヱヲンガギグゲゴザジズゼゾダヂヅデドバビブベボパピプペポァィゥェォッャュョヮヴヵヶー"
    hiragana = "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわゐゑをんがぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽぁぃぅぇぉっゃゅょゎゔゕゖー"

    mapping = str.maketrans(katakana, hiragana)

    # 濁点・半濁点の結合文字（が、ぱ等）が個別に来るケースも考慮し、
    # 最終的に文字コード計算をフォールバックとして残すか、そのまま返す
    return text.translate(mapping)


# 小書き文字。フリック入力では小文字化がすぐ打てるため、フレーズ内に
# 含まれるものも先頭に来るもの（「ゃるる」等）も除外しない。
# プロセカの曲検索では小書き文字始まりでもヒットする（確認済み）。
SMALL_KANA = "ぁぃぅぇぉっゃゅょゎゕゖ"


def is_valid_phrase(phrase: str) -> bool:
    """
    フレーズが許可された「打ちやすいひらがな」（小書き文字を含む）と
    「ー」のみで構成されているか判定。
    """
    if not phrase:
        return False

    # 許可する文字のホワイトリスト（清音、濁音、半濁音、小書き文字、および「ー」）
    allowed_chars = set(
        "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをんがぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽー"
        + SMALL_KANA
    )

    # フレーズ内の全文字がホワイトリストに含まれているか確認
    return all(char in allowed_chars for char in phrase)


def generate_phrases(text: str, n: int) -> list[str]:
    """
    1文字ずつスライドしてn文字のハッシュを抽出。
    小書き文字を含むフレーズも候補にする（フリック入力では小文字化が
    すぐ打てるため）。記号が含まれるものと、先頭が「ー」のものは
    この段階で除外する。
    """
    if not text or len(text) < n:
        return []

    # ひらがなに正規化
    text = katakana_to_hiragana(text)

    phrases = []

    # モーラ結合をせず、単純に1文字ずつスライド
    for i in range(len(text) - n + 1):
        window = text[i : i + n]

        # 1. 先頭が「ー」のフレーズはスキップ（プロセカの曲検索では
        #    「ー」始まりはヒットしない。小書き文字始まりはヒットする
        #    ため、そちらは候補に残す）
        if window[0] == "ー":
            continue

        # 2. 有効な文字種（ひらがな・小書き文字・ー）以外が含まれていたらスキップ
        if not is_valid_phrase(window):
            continue

        phrases.append(window)

    return phrases


def get_song_all_hashes(song, n):
    """特定の曲の全項目から指定されたn文字のハッシュを抽出"""
    target_keys = [
        "songPronunciation",
        "creatorArtistPronunciation",
        "lyricistPronunciation",
        "composerPronunciation",
        "arrangerPronunciation",
    ]
    raw_hashes = []
    for key in target_keys:
        # split_into_morae を介さず直接呼ぶ
        raw_hashes.extend(generate_phrases(song.get(key, ""), n))

    return list(dict.fromkeys(raw_hashes))


def upload_to_spreadsheet(data):
    # トークンとデータをラップする
    payload = {"token": API_KEY, "payload": data}

    try:
        # タイムアウトを設定してハングアップを防止
        response = requests.post(API_URL, json=payload, timeout=30)
        if response.status_code == 200 and response.text == "Success":
            print("Successfully uploaded to Spreadsheet.")
        else:
            print(f"Upload failed: {response.text} (Status: {response.status_code})")
    except Exception as e:
        print(f"Error during upload: {e}")


def main():
    print(f"--- [Phase 1] Loading JSON files from {BASE_PATH} ---")
    if not os.path.exists(MUSIC_JSON):
        print(f"Error: {MUSIC_JSON} not found.")
        return

    try:
        # ファイルサイズを先にチェックしてログに出す
        m_size = os.path.getsize(MUSIC_JSON) / (1024 * 1024)
        a_size = os.path.getsize(ARTISTS_JSON) / (1024 * 1024)
        print(f"DEBUG: MUSIC_JSON size: {m_size:.2f} MB")
        print(f"DEBUG: ARTISTS_JSON size: {a_size:.2f} MB")

        print("DEBUG: Calling json.load(MUSIC_JSON)...")
        with open(MUSIC_JSON, "r", encoding="utf-8") as f:
            music_data = json.load(f)

        print("DEBUG: Calling json.load(ARTISTS_JSON)...")
        with open(ARTISTS_JSON, "r", encoding="utf-8") as f:
            artist_data = json.load(f)

        print(
            f"Successfully loaded {len(music_data)} musics and {len(artist_data)} artists."
        )
    except Exception as e:
        print(f"Error during JSON loading: {e}")
        return

    print("--- [Phase 2] Building intermediate data (Applying Skip List) ---")
    intermediate_data = build_intermediate_data(music_data, artist_data)
    print(f"Intermediate data built. Total songs to process: {len(intermediate_data)}")

    print("--- [Phase 3] Running hash generation system (n=2 to 6) ---")
    # 進行状況が見えるように、この関数内でログを出すようにします
    final_data = run_hash_generation_system(intermediate_data)
    print(f"Hash generation completed for {len(final_data)} songs.")

    print(f"--- [Phase 4] Writing output to {OUTPUT_JSON} ---")
    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(final_data, f, indent=2, ensure_ascii=False)

    print("--- [Phase 5] Uploading to Google Spreadsheet ---")
    upload_to_spreadsheet(final_data)


def is_pure_hiragana(phrase: str) -> bool:
    """濁点・半濁点（および『ゔ』）を含まない、完全な清音のみか判定"""
    # 濁点・半濁点が付く可能性のある範囲を除外した正規表現
    # ゔ(U+3094), が〜ぼ(U+304c-307bの隔字), ぱ〜ぽ(U+307d-307fの隔字) などをチェック
    # 簡易的には「濁点・半濁点文字」のセットに含まれないかを確認
    impure_chars = "ゔがぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽ"
    return not any(char in impure_chars for char in phrase)


def phrase_priority_key(phrase: str):
    """同じ文字数の候補同士の優先順位（小さいほど優先）。

    1. 小書き文字の数が少ないもの
    2. 先頭が小書き文字でないもの

    同点の場合は呼び出し側の安定ソートで出現順を保つ。
    """
    small_count = sum(1 for char in phrase if char in SMALL_KANA)
    starts_with_small = bool(phrase) and phrase[0] in SMALL_KANA
    return (small_count, starts_with_small)


def run_hash_generation_system(intermediate_data):
    print("Step 1: Counting all possible phrases...")
    all_possible_hashes = []
    for song in intermediate_data:
        for n in [2, 3, 4, 5, 6]:
            hashes = get_song_all_hashes(song, n)
            all_possible_hashes.extend(hashes)

    global_counts = Counter(all_possible_hashes)

    print("Step 2: Determining unique phrases with Pure-Hiragana priority...")
    for i, song in enumerate(intermediate_data):
        found = False
        for n in [2, 3, 4, 5, 6]:
            current_hashes = get_song_all_hashes(song, n)
            unique_phrases = [h for h in current_hashes if global_counts[h] == 1]

            if unique_phrases:
                pure_phrases = [h for h in unique_phrases if is_pure_hiragana(h)]

                if pure_phrases:
                    # 清音のみの候補があるなら、それだけを採用
                    candidates = pure_phrases
                else:
                    # 全候補に濁点があるなら、仕方ないのでそのまま採用
                    candidates = unique_phrases

                # 先頭（search_phrases[0]）が打ちやすいものになるよう、
                # 小書き文字の少なさ → 先頭が小書き文字でない順に並べる。
                # 安定ソートなので同点は出現順のまま。
                song["search_phrases"] = sorted(
                    candidates, key=phrase_priority_key
                )

                song["phrases_count"] = n
                found = True
                break

        if not found:
            song["search_phrases"] = [song.get("songPronunciation", "UNKNOWN")]
            song["phrases_count"] = 6

        if (i + 1) % 100 == 0:
            print(f"  Finalized {i + 1} songs...")

    return intermediate_data


@app.route("/update", methods=["POST", "GET"])
def trigger_update():
    global is_processing

    if is_processing:
        return jsonify({"status": "error", "message": "Already processing"}), 429

    thread = threading.Thread(target=run_process)
    thread.start()

    return jsonify({"status": "success", "message": "Update triggered"}), 202


def run_process():
    global is_processing
    is_processing = True
    try:
        print("--- Starting Update Process ---")
        main()
        print("--- Update Process Completed ---")
    except Exception as e:
        print(f"--- Process Failed: {e} ---")
    finally:
        is_processing = False


if __name__ == "__main__":
    threading.Thread(target=run_process).start()
    app.run(host="0.0.0.0", port=53749)
