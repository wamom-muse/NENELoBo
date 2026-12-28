"""title_fallback の単体テスト。

実行: python3 -m unittest test_title_fallback
"""

import unittest

import numpy as np

import title_fallback


BRIGHT_FRAME_BGR = (200, 120, 240)
DIM_FRAME_BGR = (132, 71, 96)
MAGENTA_FRAME_BGR = (220, 50, 220)


def draw_frame(img, x0, y0, x1, y1, color, thickness=12):
    img[y0:y0 + thickness, x0:x1 + 1] = color
    img[y1 - thickness + 1:y1 + 1, x0:x1 + 1] = color
    img[y0:y1 + 1, x0:x0 + thickness] = color
    img[y0:y1 + 1, x1 - thickness + 1:x1 + 1] = color
    return img


def jacket_analysis(title, distance=2, second_distance=20):
    candidates = [{"title": title, "distance": distance}]
    if second_distance is not None:
        candidates.append({
            "title": "Other Song",
            "distance": second_distance,
        })
        candidates[0]["margin_to_second"] = second_distance - distance
    return {
        "selected": title,
        "reason": "accepted",
        "phash": "0000000000000000",
        "candidates": candidates,
        "candidate_total": len(candidates),
        "reference_count": len(candidates),
        "truncated": False,
        "thresholds": {"max_distance": 16, "min_margin": 6},
        "crop": None,
    }


def run_fallback_with_ocr(ocr_title, *, existing_title_analysis=None):
    img = np.full((1080, 1920, 3), (70, 70, 70), dtype=np.uint8)
    img[60:220, 120:280] = (180, 180, 180)
    draw_frame(img, 120, 60, 279, 219, BRIGHT_FRAME_BGR)

    class Reader:
        def readtext(self, _img, **_kwargs):
            return [
                ([[400, 80], [800, 80], [800, 120], [400, 120]],
                 ocr_title or "Unreadable", 0.95),
                ([[400, 140], [600, 140], [600, 170], [400, 170]],
                 "EXPERT", 0.9),
            ]

    def analyze_jacket(_img, crop=None, crop_info=None):
        analysis = jacket_analysis("Jacket Song")
        analysis["crop"] = crop_info
        return analysis

    def analyze_title(_target, _fragments):
        return {
            "selected": ocr_title,
            "reason": (
                "levenshtein_close" if ocr_title
                else "levenshtein_over_threshold"),
            "candidates": [{
                "title": ocr_title or "OCR Candidate",
                "method": "levenshtein",
                "distance": 0 if ocr_title else 9,
            }],
            "candidate_total": 1,
            "truncated": False,
        }

    return title_fallback.run_title_wide_fallback(
        img,
        analyze_jacket=analyze_jacket,
        analyze_title=analyze_title,
        reader_factory=lambda: Reader(),
        existing_title_analysis=existing_title_analysis,
    )


class TitleFallbackTest(unittest.TestCase):
    def test_primary_title_does_not_run_fallback(self):
        calls = []

        def runner():
            calls.append(True)
            raise AssertionError("fallback must not run")

        result = title_fallback.maybe_run_title_fallback(
            "Known Song", runner)
        self.assertFalse(result["executed"])
        self.assertEqual(result["selected"], "Known Song")
        self.assertEqual(calls, [])

    def test_wide_ocr_limits_detection_canvas_size(self):
        # 広域OCRだけ検出キャンバスを1600へ落とす（裾対策）。
        # 帯の切り出し範囲と選別は変えない。
        seen = {}

        class Reader:
            def readtext(self, _img, **kwargs):
                seen.update(kwargs)
                return [
                    ([[400, 80], [800, 80], [800, 120], [400, 120]],
                     "Wide Song", 0.95),
                    ([[400, 140], [600, 140], [600, 170], [400, 170]],
                     "EXPERT", 0.9),
                ]

        img = np.full((1080, 1920, 3), (70, 70, 70), dtype=np.uint8)
        analysis, selected, _trace = title_fallback.run_wide_title_ocr(
            img,
            reader=Reader(),
            analyze_title=lambda _target, _fragments: {
                "selected": "Wide Song",
                "reason": "levenshtein_close",
                "candidates": [],
                "candidate_total": 0,
                "truncated": False,
            },
        )
        self.assertEqual(
            seen, {"canvas_size": title_fallback.TITLE_WIDE_OCR_CANVAS_SIZE})
        self.assertEqual(title_fallback.TITLE_WIDE_OCR_CANVAS_SIZE, 1600)
        # 既定2560・従来1920より小さく、帯幅1920の文字高が
        # 検出側で大きく潰れない範囲に収める。
        self.assertLess(title_fallback.TITLE_WIDE_OCR_CANVAS_SIZE, 1920)
        self.assertGreaterEqual(
            title_fallback.TITLE_WIDE_OCR_CANVAS_SIZE, 1280)
        self.assertEqual(analysis["selected"], "Wide Song")
        self.assertEqual(selected["label_difficulty"], "EXPERT")

    def test_portrait_margin_frame_is_found_by_wide_search(self):
        # portrait: コンテンツが上27%付近から始まり、通常の
        # 左19%・上20%探索では枠が入らない。
        img = np.full((3000, 2250, 3), (80, 80, 80), dtype=np.uint8)
        img[810:900, 250:430] = (180, 180, 180)
        draw_frame(img, 250, 810, 429, 989, BRIGHT_FRAME_BGR)

        def analyze_jacket(_img, crop=None, crop_info=None):
            self.assertIsNotNone(crop)
            analysis = jacket_analysis("Portrait Song")
            analysis["crop"] = crop_info
            return analysis

        title, analysis, trace = title_fallback.choose_wide_jacket(
            img, analyze_jacket)
        self.assertEqual(title, "Portrait Song")
        self.assertEqual(analysis["selected"], "Portrait Song")
        self.assertEqual(trace["outcome"], "accepted")
        self.assertTrue(any(
            attempt["y_range"] == [0.18, 0.42]
            and attempt["method"] == "pink_frame_mask"
            for attempt in trace["search_windows"]))

    def test_multi_center_dim_frame_is_found(self):
        # ultrawide multi: 枠が中央寄りで、暗転紫枠になっている。
        img = np.full((1170, 2532, 3), (95, 90, 90), dtype=np.uint8)
        img[80:240, 760:920] = (170, 170, 170)
        draw_frame(img, 760, 80, 919, 239, DIM_FRAME_BGR)

        def analyze_jacket(_img, crop=None, crop_info=None):
            analysis = jacket_analysis("Multi Song", distance=4)
            analysis["crop"] = crop_info
            return analysis

        title, _analysis, trace = title_fallback.choose_wide_jacket(
            img, analyze_jacket)
        self.assertEqual(title, "Multi Song")
        self.assertTrue(any(
            attempt["method"] == "dim_frame_projection"
            for attempt in trace["search_windows"]))

    def test_magenta_frame_is_found(self):
        img = np.full((1080, 1920, 3), (70, 70, 70), dtype=np.uint8)
        img[60:220, 820:980] = (160, 160, 160)
        draw_frame(img, 820, 60, 979, 219, MAGENTA_FRAME_BGR)

        def analyze_jacket(_img, crop=None, crop_info=None):
            analysis = jacket_analysis("Magenta Song", distance=3)
            analysis["crop"] = crop_info
            return analysis

        title, _analysis, trace = title_fallback.choose_wide_jacket(
            img, analyze_jacket)
        self.assertEqual(title, "Magenta Song")
        self.assertTrue(any(
            attempt["mask_kind"] == "magenta"
            and attempt["method"] == "custom_frame_mask"
            for attempt in trace["search_windows"]))

    def test_competing_wide_jackets_stay_null(self):
        img = np.full((1080, 1920, 3), (70, 70, 70), dtype=np.uint8)
        img[60:220, 120:280] = (200, 50, 50)
        img[60:220, 1500:1660] = (50, 50, 200)
        draw_frame(img, 120, 60, 279, 219, BRIGHT_FRAME_BGR)
        draw_frame(img, 1500, 60, 1659, 219, BRIGHT_FRAME_BGR)

        def analyze_jacket(_img, crop=None, crop_info=None):
            # 左の赤いジャケットと右の青いジャケットで別曲になる。
            if crop[:, :, 2].mean() > crop[:, :, 0].mean():
                analysis = jacket_analysis("Left Song", distance=2)
            else:
                analysis = jacket_analysis("Right Song", distance=3)
            analysis["crop"] = crop_info
            return analysis

        title, analysis, trace = title_fallback.choose_wide_jacket(
            img, analyze_jacket)
        self.assertIsNone(title)
        self.assertIsNone(analysis["selected"])
        self.assertEqual(analysis["reason"], "ambiguous_wide_jacket")
        self.assertEqual(trace["outcome"], "ambiguous")

    def test_wide_ocr_selects_title_cluster_not_player_name(self):
        results = [
            ([[500, 850], [900, 850], [900, 900], [500, 900]],
             "Portrait Song", 0.95),
            ([[500, 920], [700, 920], [700, 960], [500, 960]],
             "MASTER", 0.9),
            ([[500, 1300], [900, 1300], [900, 1350], [500, 1350]],
             "Player Name", 0.99),
        ]
        selected = title_fallback.select_wide_title_tokens(
            results, image_width=2250, image_height=3000)
        self.assertEqual(selected["target"], "Portrait Song")
        self.assertEqual(selected["fragments"], ["Portrait Song"])
        self.assertEqual(selected["label_difficulty"], "MASTER")
        self.assertEqual(selected["cluster_reason"],
                         "near_difficulty_label")

    def test_fallback_ocr_exception_keeps_null(self):
        img = np.full((1080, 1920, 3), (70, 70, 70), dtype=np.uint8)

        class BrokenReader:
            def readtext(self, _img, **_kwargs):
                raise RuntimeError("ocr failed")

        result = title_fallback.run_title_wide_fallback(
            img,
            analyze_jacket=lambda *_args, **_kwargs: jacket_analysis(
                "Unused"),
            analyze_title=lambda *_args: {"selected": "Unused"},
            reader_factory=lambda: BrokenReader(),
        )
        self.assertTrue(result["executed"])
        self.assertIsNone(result["selected"])
        self.assertEqual(result["trace"]["errors"][0]["stage"],
                         "wide_title_ocr")
        self.assertNotIn("Player Name", str(result["trace"]))

    def test_fallback_jacket_wins_over_ocr(self):
        img = np.full((1080, 1920, 3), (70, 70, 70), dtype=np.uint8)
        img[60:220, 120:280] = (180, 180, 180)
        draw_frame(img, 120, 60, 279, 219, BRIGHT_FRAME_BGR)

        class Reader:
            def readtext(self, _img, **_kwargs):
                return [
                    ([[400, 80], [800, 80], [800, 120], [400, 120]],
                     "OCR Song", 0.95),
                    ([[400, 140], [600, 140], [600, 170], [400, 170]],
                     "EXPERT", 0.9),
                ]

        def analyze_jacket(_img, crop=None, crop_info=None):
            analysis = jacket_analysis("Jacket Song")
            analysis["crop"] = crop_info
            return analysis

        result = title_fallback.run_title_wide_fallback(
            img,
            analyze_jacket=analyze_jacket,
            analyze_title=lambda target, fragments: {
                "selected": "OCR Song",
                "reason": "levenshtein_close",
                "candidates": [{
                    "title": "OCR Song",
                    "method": "levenshtein",
                    "distance": 0,
                }],
                "candidate_total": 1,
                "truncated": False,
            },
            reader_factory=lambda: Reader(),
        )
        self.assertEqual(result["selected"], "Jacket Song")
        self.assertEqual(result["ocr_title"], "OCR Song")
        self.assertEqual(result["label_difficulty"], "EXPERT")
        self.assertEqual(result["trace"]["title_source"], "jacket_wide")
        self.assertEqual(result["trace"]["ocr"]["token_count"], 2)

    def test_multi_wide_jacket_only_stays_null(self):
        fallback = run_fallback_with_ocr(None)
        result = title_fallback.apply_wide_fallback_screen_guard(
            fallback, is_multi=True)
        self.assertIsNone(result["selected"])
        self.assertIsNone(result["jacket_title"])
        self.assertEqual(result["withheld_jacket_title"], "Jacket Song")
        self.assertEqual(
            result["jacket_analysis"]["reason"],
            "wide_fallback_jacket_requires_ocr_agreement")
        arbitration = result["trace"]["arbitration"]
        self.assertFalse(arbitration["ocr_agreement"])
        self.assertEqual(arbitration["decision"], "withheld")

    def test_multi_wide_jacket_with_wide_ocr_agreement_is_accepted(self):
        fallback = run_fallback_with_ocr("Jacket Song")
        result = title_fallback.apply_wide_fallback_screen_guard(
            fallback, is_multi=True)
        self.assertEqual(result["selected"], "Jacket Song")
        self.assertEqual(result["jacket_title"], "Jacket Song")
        arbitration = result["trace"]["arbitration"]
        self.assertTrue(arbitration["ocr_agreement"])
        self.assertEqual(
            arbitration["agreement_source"], "wide_ocr_selected")

    def test_multi_wide_jacket_with_existing_ocr_candidate_is_accepted(self):
        existing = {
            "selected": None,
            "candidates": [{
                "title": "Jacket Song",
                "method": "levenshtein",
                "distance": 3,
            }],
        }
        fallback = run_fallback_with_ocr(
            None, existing_title_analysis=existing)
        result = title_fallback.apply_wide_fallback_screen_guard(
            fallback,
            is_multi=True,
            existing_title_analysis=existing,
        )
        self.assertEqual(result["selected"], "Jacket Song")
        self.assertEqual(
            result["trace"]["arbitration"]["agreement_source"],
            "existing_ocr_candidate")

    def test_multi_disagreement_uses_accepted_ocr(self):
        fallback = run_fallback_with_ocr("OCR Song")
        result = title_fallback.apply_wide_fallback_screen_guard(
            fallback, is_multi=True)
        self.assertEqual(result["selected"], "OCR Song")
        self.assertIsNone(result["jacket_title"])
        self.assertEqual(result["trace"]["title_source"], "ocr_wide")

    def test_portrait_wide_jacket_only_is_accepted(self):
        fallback = run_fallback_with_ocr(None)
        result = title_fallback.apply_wide_fallback_screen_guard(
            fallback, is_multi=False)
        self.assertEqual(result["selected"], "Jacket Song")
        self.assertEqual(result["jacket_title"], "Jacket Song")
        self.assertEqual(
            result["trace"]["arbitration"]["decision"], "accepted")


    def _portrait_fallback(self, *, jacket_distance=18,
                           second_distance=22, ocr_distance=2):
        img = np.full((3000, 2250, 3), (80, 80, 80), dtype=np.uint8)
        fallback = {
            "executed": True,
            "selected": None,
            "jacket_title": None,
            "ocr_title": None,
            "jacket_analysis": {
                "selected": None,
                "reason": "distance_over_threshold",
                "candidates": [
                    {"title": "Portrait Song", "distance": jacket_distance,
                     "margin_to_second": second_distance - jacket_distance},
                    {"title": "Other Song", "distance": second_distance},
                ],
                "candidate_total": 2,
                "reference_count": 2,
                "truncated": False,
                "thresholds": {"max_distance": 16, "min_margin": 6},
                "crop": {"frame_bbox": (1100, 760, 1500, 940)},
            },
            "title_analysis": None,
            "label_difficulty": None,
            "difficulty_label_candidates": [],
            "trace": {"executed": True, "selected": None},
        }

        class Reader:
            def readtext(self, _img, **_kwargs):
                return [
                    ([[100, 100], [700, 100], [700, 160], [100, 160]],
                     "Portrait Song", 0.95),
                    ([[100, 200], [400, 200], [400, 240], [100, 240]],
                     "MASTER", 0.9),
                    ([[100, 500], [700, 500], [700, 560], [100, 560]],
                     "Player Name", 0.99),
                ]

        def analyze_title(_target, fragments):
            self.assertIn("Portrait Song", fragments)
            return {
                "selected": None,
                "reason": "levenshtein_over_threshold",
                "candidates": [
                    {"title": "Portrait Song", "method": "levenshtein",
                     "distance": ocr_distance},
                    {"title": "Other Song", "method": "levenshtein",
                     "distance": ocr_distance + 4},
                ],
                "candidate_total": 2,
                "truncated": False,
            }

        return title_fallback.run_portrait_title_fallback(
            img, fallback,
            analyze_title=analyze_title,
            reader_factory=lambda: Reader())

    def test_portrait_jacket_ocr_agreement_accepts_weak_jacket(self):
        result = self._portrait_fallback()
        self.assertEqual(result["selected"], "Portrait Song")
        self.assertEqual(result["jacket_title"], "Portrait Song")
        self.assertEqual(
            result["jacket_analysis"]["reason"],
            "accepted_portrait_ocr_agreement")
        portrait = result["trace"]["portrait"]
        self.assertTrue(portrait["executed"])
        self.assertEqual(portrait["bands"][0]["variant"], "jacket_surround")
        self.assertEqual(
            portrait["arbitration"]["reason"],
            "portrait_jacket_ocr_agreement")
        self.assertNotIn("Player Name", str(portrait))

    def test_portrait_weak_jacket_without_ocr_evidence_stays_null(self):
        result = self._portrait_fallback(ocr_distance=9)
        self.assertIsNone(result["selected"])
        self.assertEqual(
            result["trace"]["portrait"]["arbitration"]["decision"],
            "withheld")

    def test_portrait_too_weak_jacket_stays_null_even_with_ocr(self):
        result = self._portrait_fallback(
            jacket_distance=24, second_distance=30)
        self.assertIsNone(result["selected"])

    def test_portrait_ocr_selected_is_accepted(self):
        img = np.full((3000, 2250, 3), (80, 80, 80), dtype=np.uint8)
        fallback = {
            "executed": True, "selected": None, "jacket_title": None,
            "ocr_title": None, "jacket_analysis": None,
            "title_analysis": None, "label_difficulty": None,
            "difficulty_label_candidates": [],
            "trace": {"executed": True, "selected": None},
        }

        class Reader:
            def readtext(self, _img, **_kwargs):
                return [([[100, 100], [700, 100], [700, 160], [100, 160]],
                         "Portrait Song", 0.95)]

        result = title_fallback.run_portrait_title_fallback(
            img, fallback,
            analyze_title=lambda *_args: {
                "selected": "Portrait Song",
                "reason": "levenshtein_close",
                "candidates": [{"title": "Portrait Song",
                                "method": "levenshtein", "distance": 0}],
                "candidate_total": 1, "truncated": False,
            },
            reader_factory=lambda: Reader())
        self.assertEqual(result["selected"], "Portrait Song")
        self.assertEqual(result["trace"]["title_source"], "ocr_portrait")
        self.assertEqual(result["trace"]["portrait"]["bands"][0]["variant"],
                         "right_band")

    def test_portrait_band_ocr_limits_detection_canvas_size(self):
        # portrait帯OCRだけ検出キャンバスを1920へ落とす（裾対策）。
        # 帯の切り出し・採用条件は変えない。2本目まで走るよう
        # 強い採用も共同仲裁も成立しない読み取りにする。
        seen = []
        img = np.full((3000, 2250, 3), (80, 80, 80), dtype=np.uint8)
        fallback = {
            "executed": True, "selected": None, "jacket_title": None,
            "ocr_title": None, "jacket_analysis": None,
            "title_analysis": None, "label_difficulty": None,
            "difficulty_label_candidates": [],
            "trace": {"executed": True, "selected": None},
        }

        class Reader:
            def readtext(self, _img, **kwargs):
                seen.append(kwargs)
                return [([[100, 100], [700, 100], [700, 160], [100, 160]],
                         "Portrait Song", 0.95)]

        result = title_fallback.run_portrait_title_fallback(
            img, fallback,
            analyze_title=lambda *_args: {
                "selected": "Portrait Song",
                "reason": "levenshtein_threshold",
                "candidates": [
                    {"title": "Portrait Song", "method": "levenshtein",
                     "distance": 2},
                    {"title": "Other Song", "method": "levenshtein",
                     "distance": 6},
                ],
                "candidate_total": 2, "truncated": False,
            },
            reader_factory=lambda: Reader())
        self.assertIsNone(result["selected"])
        self.assertEqual(len(seen), 2)
        for kwargs in seen:
            self.assertEqual(
                kwargs,
                {"canvas_size":
                 title_fallback.TITLE_PORTRAIT_OCR_CANVAS_SIZE})
        self.assertEqual(
            title_fallback.TITLE_PORTRAIT_OCR_CANVAS_SIZE, 1920)

    def _portrait_band_sequence(self, band_results, analyses):
        # band_results / analyses は帯ごとの読み取り結果と解析結果。
        # 解析は断片が取れた帯でだけ順に消費される。
        shapes = []
        img = np.full((3000, 2250, 3), (80, 80, 80), dtype=np.uint8)
        fallback = {
            "executed": True, "selected": None, "jacket_title": None,
            "ocr_title": None, "jacket_analysis": None,
            "title_analysis": None, "label_difficulty": None,
            "difficulty_label_candidates": [],
            "trace": {"executed": True, "selected": None},
        }
        results_iter = iter(band_results)
        analyses_iter = iter(analyses)

        class Reader:
            def readtext(self, ocr_img, **_kwargs):
                shapes.append(ocr_img.shape)
                return next(results_iter)

        result = title_fallback.run_portrait_title_fallback(
            img, fallback,
            analyze_title=lambda *_args: next(analyses_iter),
            reader_factory=lambda: Reader())
        return result, shapes

    @staticmethod
    def _portrait_fragment():
        return [([[100, 100], [700, 100], [700, 160], [100, 160]],
                 "Portrait Song", 0.95)]

    @staticmethod
    def _portrait_analysis(reason, selected="Portrait Song"):
        return {
            "selected": selected,
            "reason": reason,
            "candidates": [
                {"title": "Portrait Song", "method": "levenshtein",
                 "distance": 2},
                {"title": "Other Song", "method": "levenshtein",
                 "distance": 6},
            ],
            "candidate_total": 2, "truncated": False,
        }

    def test_portrait_second_band_reduced_when_first_has_no_fragments(
            self):
        result, shapes = self._portrait_band_sequence([[], []], [])
        self.assertIsNone(result["selected"])
        self.assertEqual(len(shapes), 2)
        bands = result["trace"]["portrait"]["bands"]
        self.assertEqual(bands[1]["variant"], "content_contrast_reduced")
        self.assertTrue(bands[1]["reduced"])
        self.assertEqual(
            bands[1]["input_max_size"],
            title_fallback.TITLE_PORTRAIT_REDUCED_BAND_MAX_SIZE)
        self.assertLessEqual(
            max(shapes[1][:2]),
            title_fallback.TITLE_PORTRAIT_REDUCED_BAND_MAX_SIZE)

    def test_portrait_reduced_band_evidence_escalates_to_full(self):
        # 縮小側で弱い証拠が出たら従来解像度で再確認し、
        # そちらで強い読み取りになれば採用する。
        result, shapes = self._portrait_band_sequence(
            [[], self._portrait_fragment(), self._portrait_fragment()],
            [self._portrait_analysis("levenshtein_threshold"),
             self._portrait_analysis("levenshtein_close")])
        self.assertEqual(result["selected"], "Portrait Song")
        self.assertEqual(len(shapes), 3)
        bands = result["trace"]["portrait"]["bands"]
        self.assertEqual(
            [band["variant"] for band in bands],
            ["right_band", "content_contrast_reduced",
             "content_contrast"])
        self.assertFalse(bands[2]["reduced"])
        self.assertEqual(
            bands[2]["input_max_size"],
            title_fallback.TITLE_PORTRAIT_BAND_MAX_SIZE)
        self.assertGreater(max(shapes[2][:2]), max(shapes[1][:2]))

    def test_portrait_reduced_band_strong_ocr_is_accepted(self):
        result, shapes = self._portrait_band_sequence(
            [[], self._portrait_fragment()],
            [self._portrait_analysis("levenshtein_close")])
        self.assertEqual(result["selected"], "Portrait Song")
        self.assertEqual(len(shapes), 2)

    def test_portrait_second_band_full_when_first_has_fragments(self):
        result, shapes = self._portrait_band_sequence(
            [self._portrait_fragment(), self._portrait_fragment()],
            [self._portrait_analysis("levenshtein_threshold"),
             self._portrait_analysis("levenshtein_threshold")])
        self.assertIsNone(result["selected"])
        self.assertEqual(len(shapes), 2)
        bands = result["trace"]["portrait"]["bands"]
        self.assertEqual(bands[1]["variant"], "content_contrast")
        self.assertFalse(bands[1]["reduced"])
        self.assertGreater(
            max(shapes[1][:2]),
            title_fallback.TITLE_PORTRAIT_REDUCED_BAND_MAX_SIZE)

    def _portrait_ocr_only(self, reason, *, jacket_analysis=None):
        img = np.full((3000, 2250, 3), (80, 80, 80), dtype=np.uint8)
        fallback = {
            "executed": True, "selected": None, "jacket_title": None,
            "ocr_title": None, "jacket_analysis": jacket_analysis,
            "title_analysis": None, "label_difficulty": None,
            "difficulty_label_candidates": [],
            "trace": {"executed": True, "selected": None},
        }

        class Reader:
            def readtext(self, _img, **_kwargs):
                return [([[100, 100], [700, 100], [700, 160], [100, 160]],
                         "Portrait Song", 0.95)]

        return title_fallback.run_portrait_title_fallback(
            img, fallback,
            analyze_title=lambda *_args: {
                "selected": "Portrait Song",
                "reason": reason,
                "candidates": [
                    {"title": "Portrait Song", "method": "levenshtein",
                     "distance": 2},
                    {"title": "Other Song", "method": "levenshtein",
                     "distance": 6},
                ],
                "candidate_total": 2, "truncated": False,
            },
            reader_factory=lambda: Reader())

    def test_portrait_weak_ocr_reasons_stay_null(self):
        for reason in ("two_char_phrase", "levenshtein_threshold"):
            with self.subTest(reason=reason):
                result = self._portrait_ocr_only(reason)
                self.assertIsNone(result["selected"])
                arbitration = result["trace"]["portrait"]["arbitration"]
                self.assertEqual(arbitration["decision"], "withheld")
                self.assertEqual(
                    arbitration["reason"], "portrait_ocr_weak_reason")
                self.assertEqual(arbitration["ocr_reason"], reason)

    def test_portrait_strong_ocr_reasons_are_accepted(self):
        for reason in ("unique_phrase", "reading_full",
                       "levenshtein_close"):
            with self.subTest(reason=reason):
                result = self._portrait_ocr_only(reason)
                self.assertEqual(result["selected"], "Portrait Song")
                self.assertEqual(
                    result["trace"]["title_source"], "ocr_portrait")

    def test_portrait_weak_ocr_with_jacket_agreement_is_accepted(self):
        jacket_analysis = {
            "selected": None,
            "reason": "distance_over_threshold",
            "candidates": [
                {"title": "Portrait Song", "distance": 18,
                 "margin_to_second": 4},
                {"title": "Other Song", "distance": 22},
            ],
            "candidate_total": 2, "reference_count": 2,
            "truncated": False,
            "thresholds": {"max_distance": 16, "min_margin": 6},
            "crop": {"frame_bbox": (1100, 760, 1500, 940)},
        }
        result = self._portrait_ocr_only(
            "levenshtein_threshold", jacket_analysis=jacket_analysis)
        self.assertEqual(result["selected"], "Portrait Song")
        self.assertEqual(
            result["trace"]["portrait"]["arbitration"]["reason"],
            "portrait_jacket_ocr_agreement")

    def test_landscape_does_not_run_portrait_fallback(self):
        img = np.full((1080, 1920, 3), (80, 80, 80), dtype=np.uint8)
        fallback = {
            "executed": True, "selected": None,
            "trace": {"executed": True, "selected": None},
        }
        calls = []
        result = title_fallback.run_portrait_title_fallback(
            img, fallback,
            analyze_title=lambda *_args: calls.append(True),
            reader_factory=lambda: calls.append(True))
        self.assertFalse(result["trace"]["portrait"]["executed"])
        self.assertEqual(
            result["trace"]["portrait"]["reason"], "not_portrait")
        self.assertEqual(calls, [])

    def test_portrait_fallback_timing(self):
        base = dict(
            is_multi=False, song_title=None, is_portrait=True,
            wide_executed=True, has_label_regions=True)
        timing = title_fallback.portrait_fallback_timing
        # ラベル領域があれば判定数読み取りの前に従来通り実行する。
        self.assertEqual(timing(**base), "now")
        # ラベル領域ゼロでは blur でラベルが見つかるまで遅らせる。
        self.assertEqual(
            timing(**{**base, "has_label_regions": False}), "defer")
        # 従来の発火条件を満たさない場合は領域の有無によらず skip。
        for override in (
                {"is_multi": True},
                {"song_title": "Known Song"},
                {"is_portrait": False},
                {"wide_executed": False}):
            self.assertEqual(timing(**{**base, **override}), "skip")
            self.assertEqual(
                timing(**{**base, **override,
                          "has_label_regions": False}),
                "skip")

    def test_portrait_title_already_found_does_not_run(self):
        img = np.full((3000, 2250, 3), (80, 80, 80), dtype=np.uint8)
        fallback = {
            "executed": True, "selected": "Known Song",
            "trace": {"executed": True, "selected": "Known Song"},
        }
        calls = []
        result = title_fallback.run_portrait_title_fallback(
            img, fallback,
            analyze_title=lambda *_args: calls.append(True),
            reader_factory=lambda: calls.append(True))
        self.assertFalse(result["trace"]["portrait"]["executed"])
        self.assertEqual(calls, [])



if __name__ == "__main__":
    unittest.main()
