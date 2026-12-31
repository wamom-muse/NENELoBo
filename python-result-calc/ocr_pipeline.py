"""リザルト画像の認識パイプライン本体。

result_calc.py の /ocr エンドポイントから優先キューの実行枠の中で
呼ばれる。曲名・ジャケット・判定数・難易度の特定と応答組み立てを行う。
"""
import base64
import logging
import math
import os
import re

import cv2
from flask import jsonify

from count_correction import (
    choose_counts,
    merge_label_positions,
    pair_label_positions,
)
from custom_chart_marker import apply_chart_type
from difficulty_resolve import (
    custom_chart_suspected,
    load_total_notes_map,
    resolve_difficulties,
    select_label_difficulty,
)
from api_guard import API_VERSION
from blur_fallback import draw_labels, handle_blur_fallback
from jacket_match import analyze_song_by_jacket
from name_extract import extract_player_name
from ocr_counts import (
    FIXED_PREPROCESS_PARAMS,
    detect_label_positions_easyocr,
    extract_all_label_positions,
    extract_counts_candidates_detailed,
    extract_counts_lenient,
    extract_score_with_easyocr,
    preprocess_image_for_ocr,
    try_tesseract_counts,
)
from ocr_readers import get_easyocr_reader, get_jp_en_reader
from ocr_speedup import cap_counts_resize_ratio
from song_title import analyze_song_title
from title_fallback import (
    apply_wide_fallback_screen_guard,
    is_portrait_image,
    maybe_run_title_fallback,
    portrait_fallback_timing,
    run_portrait_title_fallback,
    run_title_wide_fallback,
)
from trace_attach import (
    _attach_trace,
    _detect_chart_marker,
    _difficulty_trace,
    _master_charts_for_titles,
    _trace_counts_candidates,
    _trace_jacket,
    _trace_title_fallback,
)
from trace_logic import (
    MAX_COUNTS_CANDIDATES_PER_PLAYER,
    MAX_OCR_TOKENS,
    MAX_TOKEN_TEXT_LENGTH,
    TraceCollector,
    arbitrate_title_candidates,
    jacket_frame_song_block_crop_start,
    normalized_box,
    normalized_xywh,
    should_skip_song_block_ocr,
    timing_collector_context,
    timing_ocr_call,
    validate_ocr_title_total_notes,
)
from versus_screen import handle_versus_screen, is_versus_screen


def _ocr_process(img, debug, trace=False, image_sha256=None,
                 queue_wait_ms=None, image_decode_ms=None):
    """OCR 本体。優先キューの実行枠の中で呼ばれる。

    trace=True は運用者キー＋OCR_ALLOW_TRACE=1 のときだけ endpoint が
    渡す。トレース生成は最終結果を変えず、失敗しても通常応答を返す。
    計測 collector は trace 有効時だけ作り、contextvar 経由で下位の
    OCR 呼び出しにも紐付ける（公開経路では計測自体を行わない）。
    """
    original_h, original_w = img.shape[:2]
    collector = None
    trace_init_error = None
    if trace:
        try:
            collector = TraceCollector(
                image_sha256=image_sha256,
                width=original_w,
                height=original_h,
                config_extra={
                    "fixed_preprocess_params": FIXED_PREPROCESS_PARAMS,
                },
                assets_dir=os.environ.get(
                    "RESULT_CALC_ASSETS_DIR", "/app/assets"),
            )
            collector.set_request_timing(
                queue_wait_ms=queue_wait_ms,
                image_decode_ms=image_decode_ms)
        except Exception as e:
            logging.warning(f"トレース初期化に失敗: {e}")
            trace_init_error = {
                "code": "trace_generation_failed",
                "type": type(e).__name__,
            }
            collector = None
    with timing_collector_context(collector):
        return _ocr_process_inner(
            img, debug, collector, trace_init_error)


def _ocr_process_inner(img, debug, collector, trace_init_error):
    original_h, original_w = img.shape[:2]
    original_img = img
    # 創作譜面マーカー（難易度ピル内ロゴ＋下部バー）。全応答経路で
    # 同じ判定を使うため分岐前に原画像で判定する。検知失敗は
    # unknown になるだけで曲名・難易度・判定数の経路は変えない。
    chart_marker = _detect_chart_marker(original_img, collector)
    # 対戦リザルト画面（WIN/LOSE ヘッダー）は専用経路で処理する。
    # 標準経路に流すと相手側の数値を投稿者のものとして返してしまう。
    versus = False
    if collector is not None:
        with collector.stage("versus_screen_check"):
            versus = is_versus_screen(img)
    else:
        versus = is_versus_screen(img)
    if versus:
        try:
            if collector is not None:
                with collector.stage("versus_screen"):
                    versus_result = handle_versus_screen(
                        img, trace=collector)
            else:
                versus_result = handle_versus_screen(img)
        except Exception as e:
            logging.warning(f"対戦画面処理で例外: {e}")
            if collector is not None:
                collector.error("versus_screen", e)
            versus_result = {"results": []}
        if versus_result is not None:
            versus_result["api_version"] = API_VERSION
            apply_chart_type(versus_result, chart_marker)
            _attach_trace(
                versus_result, collector,
                versus_result.get("results") or [],
                screen_type="versus", layout="versus",
                player_count=len(versus_result.get("results") or []))
            if trace_init_error:
                versus_result["trace_error"] = trace_init_error
            return jsonify(versus_result)
    # ジャケット照合（曲名の最優先ソース。失敗しても OCR にフォールバック）
    jacket_title = None
    jacket_analysis = None
    try:
        if collector is not None:
            with collector.stage("jacket"):
                jacket_analysis = analyze_song_by_jacket(img)
        else:
            jacket_analysis = analyze_song_by_jacket(img)
        jacket_title = jacket_analysis["selected"]
        if collector is not None:
            collector.set("jacket", _trace_jacket(
                jacket_analysis, original_w, original_h))
    except Exception as e:
        logging.warning(f"ジャケット照合で例外: {e}")
        if collector is not None:
            collector.error("jacket", e)

    song_h, song_w = img.shape[:2]
    song_1left = img[:, : song_w // 2]
    song_2h_left = song_1left.shape[0]
    song_3top_block = song_1left[: song_2h_left // 6, :]
    song_block_initial_box = (
        0, 0, song_3top_block.shape[1], song_3top_block.shape[0])
    song_4h_top_block = song_3top_block.shape[0]
    song_5top_under_block = song_3top_block[song_4h_top_block // 2 :, :]
    song_block_x_offset = 0

    labels = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]
    reader = get_easyocr_reader()

    def _read_song_block_labels():
        # 難易度ラベルは EasyOCR en で読む。tesseract 先行（#172）は
        # 採用率ほぼ0で overhead だけ乗ったため撤去した（v8実測:
        # 呼び出し約2回/件、中央値533ms→638ms）。
        # 戻り値は (ラベル, x_left, confidence 0-1, 下半分座標の box)。
        with timing_ocr_call(
                "en", "song_block_label",
                shape=song_5top_under_block.shape):
            results = reader.readtext(song_5top_under_block)
        entries = []
        for bbox, text, conf in results:
            text_up = text.upper()
            if text_up in labels:
                # bbox = [ [x1,y1], [x2,y2], [x3,y3], [x4,y4] ]
                xs = [p[0] for p in bbox]
                ys = [p[1] for p in bbox]
                entries.append((
                    text_up, min(xs), conf,
                    (min(xs), min(ys), max(xs), max(ys))))
        return entries

    def _lower_label_candidate(text_up, conf, box):
        x0, y0, x1, y1 = box
        return {
            "difficulty": text_up,
            "confidence": conf,
            "source": "song_block_lower_half",
            "box": normalized_box(
                (x0, y0 + song_4h_top_block // 2,
                 x1, y1 + song_4h_top_block // 2),
                original_w, original_h),
        }

    # ジャケット very strong でなく枠位置が信頼できる場合は、曲
    # ブロックの切り抜きを枠右端で代替して下半分ラベルOCRを省略
    # する（全文OCRで難易度ラベルを落とした場合だけ後段で
    # フォールバックする）。very strong・portrait・枠不明では
    # 従来通りラベルOCRを実行する。
    frame_crop_start = jacket_frame_song_block_crop_start(
        jacket_title=jacket_title,
        jacket_candidates=(
            jacket_analysis["candidates"] if jacket_analysis else []),
        jacket_crop_info=(
            jacket_analysis.get("crop") if jacket_analysis else None),
        image_width=original_w,
        image_height=original_h,
        is_portrait=is_portrait_image(original_img),
    )
    if frame_crop_start is not None:
        label_entries = []
        song_block_x_offset = frame_crop_start
        song_3top_block = song_3top_block[:, frame_crop_start:]
        if collector is not None:
            # 省略した事実だけを残す。曲名・OCR本文は記録しない。
            collector.flag(
                "song_block_label_ocr_skip_jacket_frame",
                executed=True, adopted=True)
    elif collector is not None:
        with collector.stage("song_block_label_ocr"):
            label_entries = _read_song_block_labels()
    else:
        label_entries = _read_song_block_labels()

    found = []
    # 下半分ラベル候補は全文OCR省略の判定と、省略時の難易度確定に
    # 使うため trace 有効時以外も作る。ただし difficulty_label_
    # candidates（trace記録と通常時の難易度選択用）は従来通り
    # trace 有効時だけにし、通常経路の挙動は変えない。
    lower_label_candidates = []
    for text_up, x_left, conf, box in label_entries:
        found.append((text_up, x_left, conf))
        lower_label_candidates.append(
            _lower_label_candidate(text_up, conf, box))
    difficulty_label_candidates = (
        list(lower_label_candidates) if collector is not None else [])

    # 最も確度の高いラベルを取る
    if found:
        found.sort(key=lambda x: x[2], reverse=True)
        label, x_local, conf = found[0]

        # song_5top_under_block の原点が song_3top_block 由来であることを反映
        # song_3top_block は song_1left の [0 : song_2h_left//6, :]
        # song_1left は img の [:, :song_w//2]
        x_global = x_local - 50  # 左半分の中での X → 元画像でも同じ

        # x_local を基準に song_3top_block を右端まで切り抜く
        # （負の x_global は従来通り Python slice の意味を保つ）
        slice_start, _slice_stop, _slice_step = slice(
            x_global, None).indices(song_3top_block.shape[1])
        song_block_x_offset = slice_start
        song_3top_block = song_3top_block[:, x_global:]

    # ジャケットが very strong 帯（distance<=6 かつ margin>=12）では
    # 仲裁で曲名OCRの強弱によらずジャケットが勝ち、最終曲名は
    # 変わらない。下半分ラベル候補から難易度も一意に決まる
    # 非portrait の場合だけ、曲ブロック全文OCRを省略する。
    # 省略時は results_full=[] となり、other_texts 空・
    # title_analysis/ocr_title は None、仲裁は single_source で
    # ジャケット選択、曲名があるため広域フォールバックも発火しない。
    skip_song_block_ocr = should_skip_song_block_ocr(
        jacket_title=jacket_title,
        jacket_candidates=(
            jacket_analysis["candidates"] if jacket_analysis else []),
        is_portrait=is_portrait_image(original_img),
        label_difficulty=select_label_difficulty(
            None, lower_label_candidates),
    )
    if skip_song_block_ocr:
        results_full = []
        logging.info(
            "ジャケット照合がvery strongのため曲ブロック全文OCRを省略")
        if collector is not None:
            # 省略した事実だけを残す。曲名・OCR本文は記録しない。
            collector.flag(
                "song_block_ocr_skip_jacket_very_strong",
                executed=True, adopted=True)
    else:
        # 日本語 + 英語モードで song_3top_block を OCR し、難易度ラベルと
        # 曲名を抽出する（レベル数字は認識しない。レベルは表示・送信時に
        # マスターデータから引く）
        reader_jp_en = get_jp_en_reader()
        if collector is not None:
            with collector.stage("song_block_ocr"):
                with timing_ocr_call(
                        "jp_en", "song_block_title",
                        shape=song_3top_block.shape):
                    results_full = reader_jp_en.readtext(song_3top_block)
        else:
            results_full = reader_jp_en.readtext(song_3top_block)

    target_labels = ["EASY", "NORMAL", "HARD", "EXPERT", "MASTER", "APPEND"]

    difficulty_info = None
    other_texts = []
    song_block_tokens = []

    for bbox, text, conf in results_full:
        y_center = sum(p[1] for p in bbox) / 4
        text_up = text.upper()
        if collector is not None:
            # 曲情報ブロック内のトークンだけを残す。プレイヤー名領域は
            # ここには含めない。長すぎる文字列は切り捨てを明示する。
            token_text = str(text)[:MAX_TOKEN_TEXT_LENGTH]
            xs = [p[0] + song_block_x_offset for p in bbox]
            ys = [p[1] for p in bbox]
            song_block_tokens.append({
                "text": token_text,
                "confidence": conf,
                "box": normalized_box(
                    (min(xs), min(ys), max(xs), max(ys)),
                    original_w, original_h),
                "truncated": len(str(text)) > MAX_TOKEN_TEXT_LENGTH,
            })

        if text_up in target_labels:
            difficulty_info = (text_up, y_center, bbox)
            if collector is not None:
                xs = [p[0] + song_block_x_offset for p in bbox]
                ys = [p[1] for p in bbox]
                difficulty_label_candidates.append({
                    "difficulty": text_up,
                    "confidence": conf,
                    "source": "song_block_full",
                    "box": normalized_box(
                        (min(xs), min(ys), max(xs), max(ys)),
                        original_w, original_h),
                })
        elif not re.fullmatch(r"\d+(\.\d+)?", text.strip()):
            # 数字だけのテキスト（レベル表示等）は曲名候補から外す
            other_texts.append((text.strip(), y_center, bbox))

    # 画面上部の難易度ラベル。1人リザルトではこれを優先するが、マルチでは
    # 誰の難易度か分からないので使わず、プレイヤーごとに総ノーツ数で
    # 逆引きする（判定読み取り後の resolve_difficulties で確定）。
    label_difficulty = None
    song_title = None
    target = None

    # 枠切り抜きで下半分ラベルOCRを省略した場合、全文OCRで難易度
    # ラベルを落としたときだけラベルOCRへフォールバックして候補を
    # 補う（難易度の救済経路は従来通り残す）。
    label_fallback_candidates = []
    if frame_crop_start is not None and difficulty_info is None:
        if collector is not None:
            with collector.stage("song_block_label_ocr"):
                fallback_entries = _read_song_block_labels()
        else:
            fallback_entries = _read_song_block_labels()
        label_fallback_candidates = [
            _lower_label_candidate(text_up, conf, box)
            for text_up, _x_left, conf, box in fallback_entries
        ]
        lower_label_candidates.extend(label_fallback_candidates)
        if collector is not None:
            difficulty_label_candidates.extend(label_fallback_candidates)
            collector.flag(
                "song_block_label_ocr_fallback_after_frame_crop",
                executed=True,
                adopted=bool(label_fallback_candidates))

    # 全文OCRでラベルを落としても、下半分OCRの候補が一意に強ければ使う。
    # マルチでは resolve_difficulties がラベルを使わないため影響しない。
    # 全文OCR省略時は difficulty_info が無いので下半分候補を直接渡す
    # （trace無効時は difficulty_label_candidates が空のため）。
    # フォールバック候補は trace 無効時も難易度選択に使う（trace
    # 有効時は difficulty_label_candidates 側へ入っている）。
    label_difficulty = select_label_difficulty(
        difficulty_info[0] if difficulty_info else None,
        lower_label_candidates if skip_song_block_ocr
        else difficulty_label_candidates + (
            [] if collector is not None else label_fallback_candidates),
    )
    if difficulty_info:
        _, diff_y, _ = difficulty_info

        # 曲名候補は難易度と最も y が遠いもの
        if other_texts:
            other_texts.sort(key=lambda x: abs(x[1] - diff_y), reverse=True)
            target = other_texts[0][0]

    else:
        label, x_local, x_global = None, None, None
        # 難易度ラベルが読めなくても、曲名だけでも判定を試みる
        if other_texts:
            target = max(other_texts, key=lambda x: len(x[0]))[0]

    # 曲名判定（ユニークフレーズ → 読み → Levenshtein 閾値付き）
    title_analysis = None
    if other_texts:
        if collector is not None:
            with collector.stage("title_match"):
                title_analysis = analyze_song_title(
                    target, [t for (t, _, _) in other_texts])
        else:
            title_analysis = analyze_song_title(
                target, [t for (t, _, _) in other_texts])
        song_title = title_analysis["selected"]
    ocr_title = song_title

    # 通常singleの競合だけ共同仲裁する。portrait追加フォールバックと
    # multi広域条件は変えない（multi確定時は従来優先へ戻す）。
    # medleyはcalc側でsingleと区別できないため同じ扱い。
    primary_arbitration = None
    if not is_portrait_image(original_img):
        _arb_started = (
            collector.begin_stage("title_arbitration")
            if collector is not None else None)
        primary_arbitration = arbitrate_title_candidates(
            jacket_title=jacket_title,
            jacket_candidates=(
                jacket_analysis["candidates"] if jacket_analysis else []),
            ocr_title=ocr_title,
            ocr_reason=(
                title_analysis["reason"] if title_analysis else None),
            ocr_candidates=(
                title_analysis["candidates"] if title_analysis else []),
        )
        song_title = primary_arbitration["selected"]
        if collector is not None:
            collector.end_stage("title_arbitration", _arb_started)
    elif jacket_title:
        song_title = jacket_title

    # Phase 3: 通常経路で曲名が取れなかった場合だけ、上部帯を
    # 広く探す。曲名が取れている画像の結果・仲裁・処理時間は変えない。
    # 誤判定の上書きもしない。multi かどうかはラベル領域検出後に
    # 分かるため、広域ジャケットの最終仲裁もその時点で確定する。
    primary_title_analysis = title_analysis

    def _run_title_fallback():
        return run_title_wide_fallback(
            img,
            analyze_jacket=analyze_song_by_jacket,
            analyze_title=analyze_song_title,
            reader_factory=get_jp_en_reader,
            existing_label_difficulty=label_difficulty,
            existing_title_analysis=primary_title_analysis,
        )

    arbitration_conflict = bool(
        primary_arbitration and primary_arbitration.get("conflict"))
    try:
        if arbitration_conflict:
            # 競合でnullに倒した場合は広域探索で蒸し返さない。
            title_fallback = {
                "executed": False,
                "reason": "arbitration_conflict",
                "selected": song_title,
                "jacket_title": jacket_title,
                "ocr_title": ocr_title,
                "jacket_analysis": None,
                "title_analysis": None,
                "label_difficulty": label_difficulty,
                "difficulty_label_candidates": [],
                "trace": {"executed": False,
                          "reason": "arbitration_conflict"},
            }
        elif collector is not None and not song_title:
            with collector.stage("title_wide_fallback"):
                title_fallback = maybe_run_title_fallback(
                    song_title, _run_title_fallback)
        else:
            title_fallback = maybe_run_title_fallback(
                song_title, _run_title_fallback)
    except Exception as e:
        logging.warning(f"曲名広域フォールバックで例外: {e}")
        if collector is not None:
            collector.error("title_wide_fallback", e)
        title_fallback = {
            "executed": True,
            "reason": "primary_title_null",
            "selected": None,
            "jacket_title": None,
            "ocr_title": None,
            "jacket_analysis": None,
            "title_analysis": None,
            "label_difficulty": label_difficulty,
            "difficulty_label_candidates": [],
            "trace": {
                "executed": True,
                "reason": "primary_title_null",
                "errors": [{
                    "stage": "title_wide_fallback",
                    "type": type(e).__name__,
                }],
            },
        }

    if title_fallback.get("executed"):
        if title_fallback.get("jacket_analysis") is not None:
            jacket_analysis = title_fallback["jacket_analysis"]
            jacket_title = title_fallback.get("jacket_title")
        if title_fallback.get("title_analysis") is not None:
            title_analysis = title_fallback["title_analysis"]
            ocr_title = title_fallback.get("ocr_title")
        if not label_difficulty:
            label_difficulty = title_fallback.get("label_difficulty")
        for candidate in title_fallback.get(
                "difficulty_label_candidates") or []:
            item = dict(candidate)
            if item.get("box"):
                item["box"] = normalized_box(
                    item["box"], original_w, original_h)
            difficulty_label_candidates.append(item)
        song_title = jacket_title or ocr_title
        if collector is not None:
            ocr_trace = (
                (title_fallback.get("trace") or {}).get("ocr") or {})
            if ocr_trace.get("search_box"):
                collector.update("regions", {
                    "wide_title_ocr": normalized_box(
                        ocr_trace["search_box"], original_w, original_h),
                })

    if collector is not None:
        song_block_box = (
            song_block_x_offset, 0,
            song_block_x_offset + song_3top_block.shape[1],
            song_3top_block.shape[0])
        collector.update("regions", {
            "song_block_initial": normalized_box(
                song_block_initial_box, original_w, original_h),
            "song_block": normalized_box(
                song_block_box, original_w, original_h),
        })
        capped_tokens = collector.cap(
            "song_block_tokens", song_block_tokens, MAX_OCR_TOKENS)

    # 画像のアスペクト比を調整して中央切り抜き
    _resize_started = (
        collector.begin_stage("image_normalize_resize")
        if collector is not None else None)
    h, w = img.shape[:2]
    center_crop_box = [0, 0, w, h]
    target_w = int(5 / 3 * h)
    target_h = int(3 / 5 * w)
    if w > target_w:
        # 幅が広すぎる場合、中央から target_w の幅で切り抜き
        x_start = (w - target_w) // 2
        img = img[:, x_start : x_start + target_w]
        center_crop_box[0] = x_start
        center_crop_box[2] = x_start + target_w
        w = target_w
    if h > target_h:
        # 高さが高すぎる場合、中央から target_h の高さで切り抜き
        y_start = (h - target_h) // 2
        img = img[y_start : y_start + target_h, :]
        center_crop_box[1] = y_start
        center_crop_box[3] = y_start + target_h
        h = target_h
    if collector is not None:
        collector.update("regions", {
            "center_crop": normalized_box(
                tuple(center_crop_box), original_w, original_h),
            "normalized_size": [1800, 1080],
        })
    # 1800x1080にリサイズ
    img = cv2.resize(img, (1800, 1080), interpolation=cv2.INTER_AREA)
    processed_img = img.copy()
    if collector is not None:
        collector.end_stage("image_normalize_resize", _resize_started)
    label_regions = []
    logging.info("perfect/miss 抽出処理開始")
    label_detection_started = (
        collector.begin_stage("label_detection")
        if collector is not None else None)
    all_perfect_positions, all_miss_positions = (
        extract_all_label_positions(processed_img))
    # マルチなのに5人分に満たない場合、切断プレイヤーの薄いラベルを
    # tesseract が落とした可能性があるため EasyOCR で補完する
    # （切断者がカードから消えるのを防ぐ）
    label_pairs = pair_label_positions(
        all_perfect_positions, all_miss_positions)
    if 2 <= len(label_pairs) < 5:
        try:
            if collector is not None:
                with collector.stage("label_detection_easyocr_supplement"):
                    extra_perfect, extra_miss = (
                        detect_label_positions_easyocr(img))
            else:
                extra_perfect, extra_miss = (
                    detect_label_positions_easyocr(img))
            if collector is not None:
                collector.flag(
                    "label_easyocr_supplement", executed=True,
                    adopted=False)
            merged_perfect = merge_label_positions(
                all_perfect_positions, extra_perfect)
            merged_miss = merge_label_positions(
                all_miss_positions, extra_miss)
            supplemented = pair_label_positions(merged_perfect, merged_miss)
            if len(supplemented) > len(label_pairs):
                if collector is not None:
                    collector.flag(
                        "label_easyocr_supplement", executed=True,
                        adopted=True)
                logging.info(
                    f"ラベル領域を EasyOCR で補完: "
                    f"{len(label_pairs)} -> {len(supplemented)}")
                all_perfect_positions = merged_perfect
                all_miss_positions = merged_miss
                label_pairs = supplemented
        except Exception as e:
            logging.warning(f"ラベル領域の補完に失敗: {e}")
    # 名前切り抜きに PERFECT/MISS の位置が要るので、領域と対で保持する
    region_entries = []
    for perfect_pos, miss_pos in label_pairs:
        x_perfect, y_perfect, _, _ = perfect_pos
        _, y_miss, _, h_miss = miss_pos
        base_length = (y_miss + h_miss) - y_perfect
        square_width = int(base_length * 1.3)
        square_height = int(base_length * 1.2)
        x_label = max(0, x_perfect - int(base_length * 0.1))
        y_label = max(0, y_perfect - int(base_length * 0.1))
        region_entries.append(
            ((x_label, y_label, square_width, square_height),
             perfect_pos, miss_pos))
    region_entries.sort(key=lambda e: e[0][0])
    label_regions = [e[0] for e in region_entries]
    if collector is not None:
        collector.end_stage("label_detection", label_detection_started)
        collector.update("regions", {
            "perfect_labels": [
                normalized_xywh(pos, 1800, 1080)
                for pos in all_perfect_positions],
            "miss_labels": [
                normalized_xywh(pos, 1800, 1080)
                for pos in all_miss_positions],
            "player_regions": [
                normalized_xywh(region, 1800, 1080)
                for region in label_regions],
            "label_pair_count": len(label_pairs),
            "label_detection_failure_reason": (
                None if label_regions else "no_label_regions"),
        })
    logging.info(
        f"抽出された perfect/miss の数: {len(all_perfect_positions)} / {len(all_miss_positions)}"
    )
    logging.info(f"生成されたラベル領域数: {len(label_regions)}")
    if not label_regions:
        logging.warning("ラベル領域が 0 件だったためスコア認識処理をスキップします")
    all_player_scores = []
    single_counts_pool = []
    single_counts_corrected = False
    player_number = 1
    summary_lines = []
    trace_players = []

    # 前処理パラメータは固定リストを使う（旧 warmup 学習DBは廃止）
    saved_params = FIXED_PREPROCESS_PARAMS

    # パラメータがある場合はそれらを順に使う（最大10件）
    is_multi = len(label_regions) > 1
    if is_multi and arbitration_conflict:
        song_title = jacket_title or ocr_title
        primary_arbitration = {
            **primary_arbitration,
            "selected": song_title,
            "source": "jacket" if jacket_title else "ocr",
            "decision": "accepted",
            "reason": "multi_legacy_priority",
        }
    if title_fallback.get("executed"):
        title_fallback = apply_wide_fallback_screen_guard(
            title_fallback,
            is_multi=is_multi,
            existing_title_analysis=primary_title_analysis,
        )
        if title_fallback.get("jacket_analysis") is not None:
            jacket_analysis = title_fallback["jacket_analysis"]
            jacket_title = title_fallback.get("jacket_title")
        song_title = jacket_title or ocr_title
    # portrait 追加フォールバックは multi でないことが確定してから。
    # 通常・広域で曲名が取れている画像と landscape には触らない。
    # ラベル領域がゼロの場合は曲名が blur フォールバックの判定数
    # 選別でしか使われないため、blur でラベルが見つかるまで帯OCRを
    # 遅らせる（portrait_fallback_timing）。見つからなければ結果は
    # 空で、帯OCR分（v18中央値10.28秒）を払わずに済む。
    def _apply_portrait_fallback():
        nonlocal title_fallback, jacket_analysis, jacket_title
        nonlocal title_analysis, ocr_title, label_difficulty, song_title
        try:
            if collector is not None:
                with collector.stage("title_portrait_fallback"):
                    title_fallback = run_portrait_title_fallback(
                        original_img,
                        title_fallback,
                        analyze_title=analyze_song_title,
                        reader_factory=get_jp_en_reader,
                        existing_title_analysis=primary_title_analysis,
                    )
            else:
                title_fallback = run_portrait_title_fallback(
                    original_img,
                    title_fallback,
                    analyze_title=analyze_song_title,
                    reader_factory=get_jp_en_reader,
                    existing_title_analysis=primary_title_analysis,
                )
        except Exception as e:
            logging.warning(f"portrait曲名フォールバックで例外: {e}")
            if collector is not None:
                collector.error("title_portrait_fallback", e)
        if title_fallback.get("jacket_analysis") is not None:
            jacket_analysis = title_fallback["jacket_analysis"]
            jacket_title = title_fallback.get("jacket_title")
        if title_fallback.get("title_analysis") is not None:
            title_analysis = title_fallback["title_analysis"]
            ocr_title = title_fallback.get("ocr_title")
        if not label_difficulty:
            label_difficulty = title_fallback.get("label_difficulty")
        known_candidates = {
            (c.get("difficulty"), c.get("source"))
            for c in difficulty_label_candidates
        }
        for candidate in title_fallback.get(
                "difficulty_label_candidates") or []:
            key = (candidate.get("difficulty"), candidate.get("source"))
            if key in known_candidates:
                continue
            item = dict(candidate)
            if item.get("box"):
                item["box"] = normalized_box(
                    item["box"], original_w, original_h)
            difficulty_label_candidates.append(item)
            known_candidates.add(key)
        song_title = jacket_title or ocr_title
        return song_title

    portrait_timing = portrait_fallback_timing(
        is_multi=is_multi,
        song_title=song_title,
        is_portrait=is_portrait_image(original_img),
        wide_executed=bool(title_fallback.get("executed")),
        has_label_regions=bool(label_regions),
    )
    portrait_deferred = portrait_timing == "defer"
    if portrait_timing == "now":
        _apply_portrait_fallback()
    elif portrait_deferred:
        _deferred_trace = dict(title_fallback.get("trace") or {})
        _deferred_trace["portrait"] = {
            "executed": False,
            "reason": "deferred_until_blur_labels",
            "bands": [],
            "errors": [],
            "arbitration": None,
        }
        title_fallback = {**title_fallback, "trace": _deferred_trace}

    def _resolve_deferred_portrait_title(current_title):
        if not portrait_deferred:
            return current_title
        resolved = _apply_portrait_fallback()
        _record_title_trace()
        return resolved

    def _record_title_trace():
        if collector is not None:
            # 有効候補を通常の jacket/title へ反映し、保存済みトレースの
            # 既定再構成でも同じ曲名になるようにする。
            if title_fallback.get("executed") and (
                    title_fallback.get("jacket_analysis") is not None):
                collector.set("jacket", _trace_jacket(
                    jacket_analysis, original_w, original_h))
            collector.set("title_fallback", _trace_title_fallback(
                title_fallback.get("trace"), original_w, original_h))
            collector.set("title", {
                "target": target,
                "ocr_selected": ocr_title,
                "ocr_reason": (
                    title_analysis["reason"] if title_analysis
                    else "no_ocr_text"),
                "candidates": (
                    title_analysis["candidates"] if title_analysis else []),
                "candidate_total": (
                    title_analysis["candidate_total"] if title_analysis else 0),
                "truncated": bool(
                    title_analysis and title_analysis.get("truncated")),
                "ocr_tokens": capped_tokens,
                "ocr_token_total": len(song_block_tokens),
            })
            candidate_titles = [jacket_title, ocr_title, song_title]
            if jacket_analysis:
                candidate_titles.extend(
                    c.get("title") for c in jacket_analysis["candidates"])
            if title_analysis:
                candidate_titles.extend(
                    c.get("title") for c in title_analysis["candidates"])
            if primary_title_analysis:
                candidate_titles.extend(
                    c.get("title")
                    for c in primary_title_analysis.get("candidates") or [])
            collector.set(
                "master_charts", _master_charts_for_titles(candidate_titles))
            fallback_arbitration = (
                (title_fallback.get("trace") or {}).get("arbitration") or {})
            collector.update("arbitration", {
                "jacket_title": jacket_title,
                "jacket_reason": (
                    jacket_analysis["reason"] if jacket_analysis else None),
                "ocr_title": ocr_title,
                "ocr_reason": (
                    title_analysis["reason"] if title_analysis
                    else "no_ocr_text"),
                "final_title": song_title,
                "title_source": (
                    (primary_arbitration or {}).get("source")
                    if arbitration_conflict and not is_multi else
                    "jacket" if song_title and song_title == jacket_title else
                    "ocr" if song_title and song_title == ocr_title else None),
                "title_null_reason": (
                    None if song_title else
                    ((primary_arbitration or {}).get("reason")
                     if arbitration_conflict and not is_multi else None)
                    or fallback_arbitration.get("reason")
                    or "jacket_and_ocr_rejected"),
                "primary_arbitration": primary_arbitration,
                "title_fallback_executed": bool(
                    title_fallback.get("executed")),
                "title_fallback_source": (
                    (title_fallback.get("trace") or {}).get("title_source")),
                "title_fallback_guard_reason": fallback_arbitration.get(
                    "reason"),
                "title_fallback_ocr_agreement": fallback_arbitration.get(
                    "ocr_agreement"),
            })

    _record_title_trace()
    counts_started = (
        collector.begin_stage("counts")
        if collector is not None else None)
    for region, perfect_pos, miss_pos in region_entries:
        logging.info(f"Player_{player_number} の領域開始: {region}")
        x_label, y_label, square_width, square_height = region
        # マルチのみ名前（OCR＋切り抜き）を取得する。失敗しても判定認識は続ける
        player_name, name_image_b64 = (None, None)
        if is_multi:
            if collector is not None:
                with collector.stage("player_name_ocr"):
                    player_name, name_image_b64 = extract_player_name(
                        img, perfect_pos, miss_pos, get_jp_en_reader)
            else:
                player_name, name_image_b64 = extract_player_name(
                    img, perfect_pos, miss_pos, get_jp_en_reader)
        name_fields = {}
        if player_name:
            name_fields["name"] = player_name
        if name_image_b64:
            name_fields["name_image_base64"] = name_image_b64
        crop = img[y_label : y_label + square_height, x_label : x_label + square_width]
        player_trace = None
        if collector is not None:
            player_trace = {
                "player": player_number,
                "region": normalized_xywh(region, 1800, 1080),
                "perfect_label": normalized_xywh(perfect_pos, 1800, 1080),
                "miss_label": normalized_xywh(miss_pos, 1800, 1080),
                "counts_attempts": [],
                "counts_candidates": [],
                "selected_counts": None,
                "selection": None,
                "counts_corrected": False,
                "failure_reason": None,
            }
        if crop.size == 0:
            logging.warning(
                f"Player_{player_number}: crop.size == 0 でスキップされました"
            )
            if player_trace is not None:
                player_trace["failure_reason"] = "empty_crop"
                trace_players.append(player_trace)
            player_number += 1
            continue
        half = crop.shape[1] // 2
        right_half = crop[:, half : crop.shape[1]]

        ocr_success = False
        debug_crop_b64 = None
        debug_pre_b64 = None
        # ループ外で ocr_text_list を初期化して未定義参照を防ぐ
        ocr_text_list = []
        # 曲名が特定できていれば総ノーツ数集合で候補を選別できる。
        # 最初の候補の合計が一致しない場合は、誤読（0021->911 等）の
        # 可能性があるため前処理を変えて候補を集め続ける。
        totals = set()
        if song_title:
            chart = load_total_notes_map().get(song_title, {})
            if (label_difficulty and chart
                    and str(label_difficulty).upper() not in chart):
                # その曲に無い難易度表示（カスタム譜面の疑い）。
                # 公式総ノーツ数への残差補正で正しい判定数を壊さないよう、
                # 総ノーツ数制約による選別・補正を無効化する。
                logging.info(
                    f"カスタム譜面の疑い: {song_title} {label_difficulty} "
                    "はマスターデータに無いため総ノーツ数補正を無効化")
            else:
                totals = set(chart.values())
        candidates = []
        trace_candidates = []
        saw_all_zero = False
        zero_token_count = 0
        nonzero_token_seen = False

        # totals で裏が取れる場合だけ tesseract 先行読みで確定し、
        # EasyOCR の前処理ループを省略する。取れなければ従来通り。
        tesseract_values = (
            try_tesseract_counts(right_half, totals) if totals else None)
        if tesseract_values is not None:
            candidates.append((
                tesseract_values, 0.5, "tesseract", None))
            trace_candidates.append({
                "values": list(tesseract_values),
                "confidence": 0.5,
                "source": "tesseract",
                "recipe": "tesseract",
                "generation_phase": "tesseract",
            })
            nonzero_token_seen = True
            if player_trace is not None:
                player_trace["counts_attempts"].append({
                    "attempt": -1,
                    "recipe": "tesseract",
                    "values": list(tesseract_values),
                    "accepted_candidate": True,
                    "rejection_reason": None,
                })
        _fixed_started = (
            collector.begin_stage("counts_fixed_attempts")
            if collector is not None and tesseract_values is None
            else None)
        for attempt, chosen in enumerate(
                [] if tesseract_values is not None else saved_params):
            threshold = chosen["threshold"]
            blur_ksize = chosen["blur_ksize"]
            contrast = chosen["contrast"]
            # 拡大はピクセル数を面積比で増やす割に、EasyOCR 検出側の
            # 既定拡大と二重になる。判定数字は大きいため1.0で頭打ち
            # にする（ラベル再試行の頭打ちと同方針。精度は300件
            # リプレイの changed 0件ゲートで確認する）。
            resize_ratio = cap_counts_resize_ratio(chosen["resize_ratio"])
            gaussian_blur_ksize = chosen["gaussian_blur_ksize"]
            use_clahe = chosen["use_clahe"]

            preprocessed_right = preprocess_image_for_ocr(
                right_half,
                threshold,
                blur_ksize,
                contrast,
                resize_ratio,
                gaussian_blur_ksize=gaussian_blur_ksize,
                use_clahe=use_clahe,
            )
            ocr_text_list = extract_score_with_easyocr(preprocessed_right)

            # 切断判定用: 最後の試行だけでなく全試行の数字を見る
            # （最後の前処理で数字が消えると切断行が落ちていた）
            numbers = []
            for text in ocr_text_list:
                digits = re.sub(r"\D", "", str(text))
                if digits:
                    numbers.append(int(digits))
            if len(numbers) >= 5 and all(v == 0 for v in numbers[:5]):
                saw_all_zero = True
            zero_token_count += sum(1 for v in numbers if v == 0)
            if any(v != 0 for v in numbers):
                nonzero_token_seen = True
            attempt_trace = None
            if player_trace is not None:
                attempt_trace = {
                    "attempt": attempt,
                    "recipe": f"fixed[{attempt}]",
                    "params": dict(chosen),
                    "ocr_texts": [str(t)[:32] for t in ocr_text_list[:10]],
                    "accepted_candidate": False,
                    "rejection_reason": None,
                }
                player_trace["counts_attempts"].append(attempt_trace)

            if len(ocr_text_list) >= 5:
                try:
                    values = [int(ocr_text_list[i]) for i in range(5)]
                except (TypeError, ValueError) as e:
                    logging.warning(
                        f"[Player_{player_number}] OCR試行中に例外が発生（attempt={attempt}）: {e}"
                    )
                    if attempt_trace is not None:
                        attempt_trace["rejection_reason"] = "non_numeric"
                    continue
                if values[0] == 0 or values[1] >= values[0] * 1.5:
                    if attempt_trace is not None:
                        attempt_trace["values"] = list(values)
                        attempt_trace["rejection_reason"] = (
                            "perfect_zero_or_great_too_large")
                    continue
                candidates.append((
                    values,
                    0.5 - attempt * 0.01,
                    f"fixed[{attempt}]",
                    list(ocr_text_list[:5]),
                ))
                trace_candidates.append({
                    "values": list(values),
                    "confidence": 0.5 - attempt * 0.01,
                    "source": f"fixed[{attempt}]",
                    "recipe": f"fixed[{attempt}]",
                    "params": dict(chosen),
                    "raw_texts": list(ocr_text_list[:5]),
                    "generation_phase": "fixed",
                })
                if attempt_trace is not None:
                    attempt_trace["values"] = list(values)
                    attempt_trace["accepted_candidate"] = True
                if debug and debug_crop_b64 is None:
                    _, crop_buf = cv2.imencode(".png", right_half)
                    debug_crop_b64 = base64.b64encode(
                        crop_buf.tobytes()).decode("utf-8")
                    _, pre_buf = cv2.imencode(".png", preprocessed_right)
                    debug_pre_b64 = base64.b64encode(
                        pre_buf.tobytes()).decode("utf-8")
                    debug_params = {
                        "threshold": threshold,
                        "blur_ksize": blur_ksize,
                        "contrast": round(contrast, 3),
                        "resize_ratio": round(resize_ratio, 3),
                        "gaussian_blur": gaussian_blur_ksize,
                        "use_clahe": use_clahe,
                    }
                if not totals or sum(values) in totals:
                    # 曲名不明なら従来通り最初の候補、一致すれば確定
                    break
                if len({tuple(c[0]) for c in candidates}) >= 3:
                    # 候補が3種集まったら lenient 候補との選別に進む
                    # （全前処理を回すと OCR 時間が膨らむため）
                    break
            elif attempt_trace is not None:
                attempt_trace["rejection_reason"] = "fewer_than_5_tokens"

        if collector is not None and _fixed_started is not None:
            collector.end_stage("counts_fixed_attempts", _fixed_started)
        chosen_values = None
        chosen_description = None
        counts_corrected = False
        if candidates and totals and sum(candidates[0][0]) not in totals:
            # 合計が総ノーツ数に合わない: 候補読み取り（lenient）も
            # 集めて、一致候補・残差補正で選別する。ただし fixed 側に
            # 既に一致候補があれば選別は一致候補を最優先で採るため、
            # lenient は別の一致候補による confidence 上書きの可能性
            # しか無く省略する（fixed ループの一致即 break と同じ方針）。
            if not any(sum(c[0]) in totals for c in candidates):
                try:
                    if collector is not None:
                        collector.flag(
                            "counts_lenient_selection", executed=True)
                        _lenient_started = collector.begin_stage(
                            "counts_lenient_selection")
                    for detailed in extract_counts_candidates_detailed(
                            right_half,
                            ocr_purpose="counts_lenient_selection",
                            totals=totals):
                        candidates.append((
                            detailed["values"], detailed["confidence"],
                            "lenient", None))
                        trace_candidates.append({
                            **detailed,
                            "generation_phase": "lenient_selection",
                        })
                except Exception as e:
                    logging.warning(
                        f"[Player_{player_number}] 候補読み取りで例外: {e}")
                    if collector is not None:
                        collector.error("counts_lenient_selection", e)
                finally:
                    if collector is not None:
                        collector.end_stage(
                            "counts_lenient_selection", _lenient_started)
            chosen = choose_counts(candidates, totals)
            if chosen is not None:
                chosen_values, chosen_description = chosen
                counts_corrected = chosen_description.startswith("残差補正")
                logging.info(
                    f"Player_{player_number}: 判定カウント選別 "
                    f"{chosen_description} {chosen_values} "
                    f"(候補: {[(c[0], c[2]) for c in candidates]})"
                )
        if chosen_values is None and candidates:
            # 一致も補正もできなければ従来通り最初の候補を採用する
            # （難易度不明のまま残し、ラベル修正に委ねる）
            chosen_values = candidates[0][0]
            chosen_description = f"最初の候補 ({candidates[0][2]})"

        if chosen_values is not None:
            perfect_val, great_val, good_val, bad_val, miss_val = \
                chosen_values
            score = math.floor(
                perfect_val * 3 + great_val * 2 + good_val * 1)
            ocr_success = True
            entry = {
                # 難易度は読み取り後にプレイヤーごとに確定
                "song_difficulty": None,
                "song_title": song_title,
                "player": player_number,
                "perfect": perfect_val,
                "great": great_val,
                "good": good_val,
                "bad": bad_val,
                "miss": miss_val,
                "score": score,
                **name_fields,
            }
            if counts_corrected:
                entry["counts_corrected"] = True
            all_player_scores.append(entry)
            summary_lines.append(
                f"Player_{player_number}: 状態=正常 \n-# PERFECT={perfect_val}, GREAT={great_val}, GOOD={good_val}, BAD={bad_val}, MISS={miss_val}, スコア={score}"
            )

        if not ocr_success:
            # 最終フォールバック（低画質・ぼけ向け: 候補読み取り＋総ノーツ数選別）
            fallback_candidates = []
            if collector is not None:
                with collector.stage("counts_lenient_fallback"):
                    fallback_values = extract_counts_lenient(
                        right_half, title=song_title,
                        trace_out=fallback_candidates)
                collector.flag(
                    "counts_lenient_fallback", executed=True,
                    adopted=fallback_values is not None)
            else:
                fallback_values = extract_counts_lenient(
                    right_half, title=song_title, trace_out=None)
            if collector is not None:
                for detailed in fallback_candidates:
                    trace_candidates.append({
                        **detailed,
                        "generation_phase": "fallback_lenient",
                    })
                if fallback_values is not None:
                    chosen_values = list(fallback_values)
                    chosen_description = "fallback_lenient"
            if fallback_values is not None:
                perfect_val, great_val, good_val, bad_val, miss_val = fallback_values
                score = math.floor(
                    perfect_val * 3 + great_val * 2 + good_val * 1
                )
                ocr_success = True
                logging.info(
                    f"Player_{player_number}: 低画質フォールバックで読み取り成功 "
                    f"{fallback_values}"
                )
                all_player_scores.append(
                    {
                        "song_difficulty": None,
                        "song_title": song_title,
                        "player": player_number,
                        "perfect": perfect_val,
                        "great": great_val,
                        "good": good_val,
                        "bad": bad_val,
                        "miss": miss_val,
                        "score": score,
                        **name_fields,
                    }
                )
                summary_lines.append(
                    f"Player_{player_number}: 状態=正常（低画質フォールバック） \n-# PERFECT={perfect_val}, GREAT={great_val}, GOOD={good_val}, BAD={bad_val}, MISS={miss_val}, スコア={score}"
                )

        if not ocr_success and is_multi:
            # 切断プレイヤーは判定が全て0で表示される。PERFECT=0 は通常経路で
            # 棄却されるため、全試行のどこかで数字5つ全て0が読めた場合と、
            # 非ゼロの数字が一切読めずゼロだけが複数読めた場合に切断行と
            # して残す（最後の試行だけ見ると前処理次第で数字が消えて
            # 切断者がカードから消えていた）。
            # 名前・切り抜きも付くので行特定に使える。送信は総ノーツ数
            # 検証で弾かれる。
            if saw_all_zero or (
                not nonzero_token_seen and zero_token_count >= 5
            ):
                ocr_success = True
                chosen_values = [0, 0, 0, 0, 0]
                chosen_description = "disconnected_all_zero"
                all_player_scores.append(
                    {
                        "song_difficulty": None,
                        "song_title": song_title,
                        "player": player_number,
                        "perfect": 0,
                        "great": 0,
                        "good": 0,
                        "bad": 0,
                        "miss": 0,
                        "score": 0,
                        "disconnected": True,
                        **name_fields,
                    }
                )
                summary_lines.append(
                    f"Player_{player_number}: 状態=切断（判定全て0）"
                )

        if not ocr_success:
            all_player_scores.append(
                {
                    "player": player_number,
                    "error": "スコア認識に失敗（すべての候補でNG）",
                    "ocr_result": ocr_text_list,
                    **name_fields,
                    **(
                        {
                            "crop_image_base64": debug_crop_b64,
                            "preprocessed_image_base64": debug_pre_b64,
                        }
                        if debug
                        else {}
                    ),
                }
            )
            summary_lines.append(f"Player_{player_number}: 状態=認識失敗")
        if player_trace is not None:
            capped_raw = collector.cap(
                f"player_{player_number}_counts_candidates",
                trace_candidates,
                MAX_COUNTS_CANDIDATES_PER_PLAYER)
            player_trace["counts_candidates"] = _trace_counts_candidates(
                capped_raw)
            player_trace["counts_candidate_total"] = len(trace_candidates)
            player_trace["selected_counts"] = (
                list(chosen_values) if chosen_values is not None else None)
            player_trace["selection"] = chosen_description
            player_trace["counts_corrected"] = bool(counts_corrected)
            player_trace["disconnect_signals"] = {
                "saw_all_zero": saw_all_zero,
                "zero_token_count": zero_token_count,
                "nonzero_token_seen": nonzero_token_seen,
            }
            if not ocr_success:
                player_trace["failure_reason"] = "counts_not_recognized"
            trace_players.append(player_trace)
        if player_number == 1:
            single_counts_pool = list(candidates)
            single_counts_corrected = bool(counts_corrected)
        player_number += 1

    # ラベル領域が検出できなかった場合の最終フォールバック（ぼけ画像向け）
    if collector is not None:
        collector.end_stage("counts", counts_started)
        collector.set("players", trace_players)
    if not label_regions:
        try:
            if collector is not None:
                with collector.stage("blur_fallback"):
                    blur_result = handle_blur_fallback(
                        img, song_title, trace=collector,
                        title_resolver=(
                            _resolve_deferred_portrait_title
                            if portrait_deferred else None))
            else:
                blur_result = handle_blur_fallback(
                    img, song_title,
                    title_resolver=(
                        _resolve_deferred_portrait_title
                        if portrait_deferred else None))
        except Exception as e:
            logging.warning(f"ぼけフォールバックで例外: {e}")
            if collector is not None:
                collector.error("blur_fallback", e)
            blur_result = None
        if blur_result is not None:
            blur_result["api_version"] = API_VERSION
            apply_chart_type(blur_result, chart_marker)
            _attach_trace(
                blur_result, collector,
                blur_result.get("results") or [],
                screen_type="single_blur_fallback",
                layout=(
                    "portrait" if is_portrait_image(original_img)
                    else "normal"),
                player_count=len(blur_result.get("results") or []))
            if trace_init_error:
                blur_result["trace_error"] = trace_init_error
            return jsonify(blur_result)

    # 難易度をプレイヤーごとに確定する。マルチでは画面上部のラベルを
    # 全員にコピーせず、各人の判定合計（総ノーツ数）から個別に逆引き
    # する（切断・逆引き不能は None）。1人ではラベルを優先し、読めて
    # いなければ総ノーツ数で逆引きする。
    # OCR単独採用曲名の総ノーツ検証。カスタム譜面では正しい曲名でも
    # 公式総ノーツ数と一致しないため、不一致だけでは曲名を落とさず、
    # 強い次候補が総ノーツ一致する場合だけ切り替える。
    ocr_validation = None
    if (not is_multi and len(label_regions) == 1
            and not is_portrait_image(original_img)
            and not jacket_title and ocr_title
            and song_title == ocr_title
            and not title_fallback.get("executed")
            and len(all_player_scores) == 1
            and "perfect" in all_player_scores[0]):
        total = sum(
            all_player_scores[0][key]
            for key in ("perfect", "great", "good", "bad", "miss"))
        pool_totals = [sum(c[0]) for c in single_counts_pool]
        counts_reliable = (
            pool_totals.count(total) >= 2
            or any(
                sum(c[0]) == total and (c[1] or 0) >= 0.75
                for c in single_counts_pool))
        _validation_started = (
            collector.begin_stage("title_total_notes_validation")
            if collector is not None else None)
        ocr_validation = validate_ocr_title_total_notes(
            selected_title=song_title,
            candidates=(
                title_analysis["candidates"] if title_analysis else []),
            total_notes=total,
            master_charts=load_total_notes_map(),
            label_difficulty=label_difficulty,
            counts_reliable=counts_reliable,
            counts_corrected=single_counts_corrected,
        )
        if collector is not None:
            collector.end_stage(
                "title_total_notes_validation", _validation_started)
        if ocr_validation["decision"] == "mismatch_next_candidate":
            song_title = ocr_validation["selected"]
            all_player_scores[0]["song_title"] = song_title
            # 誤った曲名の総ノーツで選別・補正された判定数を、
            # 切り替え先の総ノーツで選び直す。
            totals = set(
                load_total_notes_map().get(song_title, {}).values())
            chosen = choose_counts(single_counts_pool, totals)
            if chosen is not None:
                values, description = chosen
                entry = all_player_scores[0]
                for key, value in zip(
                        ("perfect", "great", "good", "bad", "miss"),
                        values):
                    entry[key] = value
                entry["score"] = math.floor(
                    values[0] * 3 + values[1] * 2 + values[2])
                if description.startswith("残差補正"):
                    entry["counts_corrected"] = True
                else:
                    entry.pop("counts_corrected", None)
        if collector is not None:
            collector.update("arbitration", {
                "final_title": song_title,
                "title_source": (
                    "ocr" if song_title else None),
                "ocr_total_notes_validation": ocr_validation,
            })
    player_totals = [
        sum(ps[key] for key in ("perfect", "great", "good", "bad", "miss"))
        if "perfect" in ps
        else None
        for ps in all_player_scores
    ]
    _difficulty_started = (
        collector.begin_stage("difficulty_resolve")
        if collector is not None else None)
    difficulties = resolve_difficulties(
        song_title,
        player_totals,
        load_total_notes_map(),
        is_multi=is_multi,
        label_difficulty=label_difficulty,
    )
    for ps, difficulty, total in zip(
            all_player_scores, difficulties, player_totals):
        if "perfect" in ps:
            ps["song_difficulty"] = difficulty
            if custom_chart_suspected(
                    song_title, difficulty, total, load_total_notes_map()):
                ps["custom_chart_suspected"] = True
    if collector is not None:
        collector.end_stage("difficulty_resolve", _difficulty_started)
    if all_player_scores:
        logging.info(
            f"難易度確定: 曲名={song_title} ラベル={label_difficulty} "
            f"マルチ={is_multi} 結果={difficulties}"
        )

    if collector is not None:
        with collector.stage("difficulty_trace_build"):
            collector.set("difficulty", _difficulty_trace(
                label_candidates=difficulty_label_candidates,
                label_difficulty=label_difficulty,
                song_title=song_title,
                player_totals=player_totals,
                difficulties=difficulties,
                is_multi=is_multi,
            ))
    response = {"results": all_player_scores, "api_version": API_VERSION}
    # custom_chart_suspected 付与後に呼ぶことで、疑いのある行には
    # 根拠 total_notes_mismatch も付く（確定とは区別したまま）。
    apply_chart_type(response, chart_marker)
    _attach_trace(
        response, collector, all_player_scores,
        screen_type=(
            "multi" if is_multi else
            "single" if label_regions else "unknown_no_label_regions"),
        layout=(
            "multi" if is_multi else
            "no_result" if not label_regions else
            "portrait" if is_portrait_image(original_img) else "normal"),
        player_count=len(label_regions) or len(all_player_scores))
    if trace_init_error:
        response["trace_error"] = trace_init_error
    if debug and label_regions:
        # 通常処理で認識できた場合のみラベル画像を返す
        labeled_image = draw_labels(
            img,
            all_perfect_positions,
            all_miss_positions,
            labels=[f"Player_{i + 1}" for i in range(len(label_regions))],
        )
        _, encoded_img = cv2.imencode(".png", labeled_image)
        img_bytes = encoded_img.tobytes()
        img_b64 = base64.b64encode(img_bytes).decode("utf-8")
        response["debug_image_base64"] = img_b64
        response["debug_summary"] = "\n".join(summary_lines)
    elif (
        debug
        and len(response.get("results", [])) > 0
        and response["results"][0].get("note") == "simple preprocess fallback"
    ):
        # シンプル下処理で認識できた場合は上記で枠線画像を返す（summaryは空）
        response["debug_summary"] = "simple preprocess fallback"
    return jsonify(response)
