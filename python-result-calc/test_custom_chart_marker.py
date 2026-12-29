"""custom_chart_marker の単体テスト（合成画像 fixture）。

見本画像そのものはコミットせず、難易度ピル・創作譜面ロゴ・
下部クリエイト譜面バーの色と形状だけを再現した合成画像で判定する。

実行: python3 -m unittest test_custom_chart_marker
"""

import unittest

import numpy as np

from custom_chart_marker import (
    apply_chart_type,
    detect_chart_marker,
    marker_trace,
)

WIDTH, HEIGHT = 1600, 900
PILL_COLOR = (200, 120, 240)  # APPEND ピルの薄紫相当（彩色）
WHITE = (255, 255, 255)


def _blank():
    img = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    img[:, :] = (40, 40, 80)  # 暗い背景
    return img


def _draw_pill(img, *, logo=False, first_glyph_width=20, glyph_count=6,
               pill_width=None):
    """難易度ピルと白文字（＋任意で左端ロゴ）を描く。"""
    glyph_w, glyph_h, gap = 20, 24, 6
    logo_w, logo_h, logo_gap = 40, 28, 8
    text_w = glyph_count * glyph_w + (glyph_count - 1) * gap
    if first_glyph_width != glyph_w:
        text_w += first_glyph_width - glyph_w
    pill_w = pill_width or (
        text_w + 40 + (logo_w + logo_gap if logo else 0))
    pill_h = 56
    x0, y0 = 320, 80
    img[y0:y0 + pill_h, x0:x0 + pill_w] = PILL_COLOR
    x = x0 + 20
    glyph_y = y0 + (pill_h - glyph_h) // 2
    if logo:
        logo_y = y0 + (pill_h - logo_h) // 2
        img[logo_y:logo_y + logo_h, x:x + logo_w] = WHITE
        # ロゴ内部の色抜き（fill を実物並みの約0.8にする）
        img[logo_y + 6:logo_y + 12, x + 6:x + 18] = PILL_COLOR
        img[logo_y + 16:logo_y + 22, x + 22:x + 34] = PILL_COLOR
        x += logo_w + logo_gap
    for i in range(glyph_count):
        w = first_glyph_width if i == 0 else glyph_w
        img[glyph_y:glyph_y + glyph_h, x:x + w] = WHITE
        x += w + gap
    return img


def _draw_bottom_bar(img):
    """下部クリエイト譜面バー（彩色区間＋白区間）を描く。"""
    y0, bar_h = HEIGHT - 90, 56
    img[y0:y0 + bar_h, 350:750] = (220, 120, 240)
    img[y0:y0 + bar_h, 750:1250] = (245, 245, 250)
    return img


class DetectChartMarkerTest(unittest.TestCase):
    def test_official_pill_without_logo(self):
        marker = detect_chart_marker(_draw_pill(_blank()))
        self.assertEqual(marker["chart_type"], "official")
        self.assertEqual(
            marker["chart_type_reasons"], ["difficulty_pill_no_logo"])
        self.assertFalse(marker["custom_chart_confirmed"])
        self.assertTrue(marker["pill_found"])
        self.assertFalse(marker["logo_detected"])
        self.assertFalse(marker["bottom_indicator"])

    def test_custom_pill_logo_without_bottom_bar(self):
        # 下部が切り取られた画像でもピル内ロゴで確定する
        marker = detect_chart_marker(_draw_pill(_blank(), logo=True))
        self.assertEqual(marker["chart_type"], "custom")
        self.assertEqual(
            marker["chart_type_reasons"], ["difficulty_logo"])
        self.assertTrue(marker["custom_chart_confirmed"])
        self.assertTrue(marker["logo_detected"])
        self.assertFalse(marker["bottom_indicator"])

    def test_custom_logo_and_bottom_bar(self):
        img = _draw_bottom_bar(_draw_pill(_blank(), logo=True))
        marker = detect_chart_marker(img)
        self.assertEqual(marker["chart_type"], "custom")
        self.assertEqual(
            marker["chart_type_reasons"],
            ["difficulty_logo", "bottom_indicator"])
        self.assertTrue(marker["custom_chart_confirmed"])

    def test_bottom_bar_only_when_pill_missing(self):
        # 上部が切り取られた画像向けの副判定
        marker = detect_chart_marker(_draw_bottom_bar(_blank()))
        self.assertEqual(marker["chart_type"], "custom")
        self.assertEqual(
            marker["chart_type_reasons"], ["bottom_indicator"])
        self.assertTrue(marker["custom_chart_confirmed"])
        self.assertFalse(marker["pill_found"])

    def test_pill_without_logo_wins_over_bottom_bar(self):
        # 主判定優先: ロゴ無しピルがあれば下部バーで確定しない
        img = _draw_bottom_bar(_draw_pill(_blank()))
        marker = detect_chart_marker(img)
        self.assertEqual(marker["chart_type"], "official")
        self.assertFalse(marker["custom_chart_confirmed"])
        self.assertTrue(marker["bottom_indicator"])

    def test_wide_first_letter_is_not_logo(self):
        # MASTER の M のような広い左端文字で誤確定しない
        marker = detect_chart_marker(
            _draw_pill(_blank(), first_glyph_width=28))
        self.assertEqual(marker["chart_type"], "official")
        self.assertFalse(marker["custom_chart_confirmed"])

    def test_blank_image_is_unknown(self):
        marker = detect_chart_marker(_blank())
        self.assertEqual(marker["chart_type"], "unknown")
        self.assertEqual(marker["chart_type_reasons"], [])
        self.assertFalse(marker["custom_chart_confirmed"])

    def test_merged_glyphs_are_inconclusive(self):
        # ぼけで文字が融合し成分が取れないピルは公式と断定しない
        marker = detect_chart_marker(
            _draw_pill(_blank(), glyph_count=2, pill_width=200))
        self.assertEqual(marker["chart_type"], "unknown")
        self.assertTrue(marker["pill_found"])
        self.assertFalse(marker["custom_chart_confirmed"])

    def test_channel_order_does_not_matter(self):
        img = _draw_bottom_bar(_draw_pill(_blank(), logo=True))
        rgb = detect_chart_marker(img)
        bgr = detect_chart_marker(img[:, :, ::-1].copy())
        self.assertEqual(rgb["chart_type"], bgr["chart_type"])
        self.assertEqual(
            rgb["chart_type_reasons"], bgr["chart_type_reasons"])

    def test_invalid_inputs_are_unknown(self):
        for bad in (None, np.zeros((10, 10, 3), dtype=np.uint8),
                    np.zeros((900, 1600), dtype=np.uint8), "not an image"):
            marker = detect_chart_marker(bad)
            self.assertEqual(marker["chart_type"], "unknown")
            self.assertFalse(marker["custom_chart_confirmed"])


class ApplyChartTypeTest(unittest.TestCase):
    def test_rows_and_response_get_fields(self):
        marker = detect_chart_marker(_draw_pill(_blank(), logo=True))
        response = {"results": [
            {"player": 1, "custom_chart_suspected": True},
            {"player": 2},
        ]}
        apply_chart_type(response, marker)
        self.assertEqual(response["chart_type"], "custom")
        self.assertTrue(response["custom_chart_confirmed"])
        self.assertIn(
            "total_notes_mismatch", response["chart_type_reasons"])
        row1, row2 = response["results"]
        self.assertEqual(row1["chart_type"], "custom")
        self.assertIn("difficulty_logo", row1["chart_type_reasons"])
        self.assertIn("total_notes_mismatch", row1["chart_type_reasons"])
        self.assertTrue(row1["custom_chart_confirmed"])
        # 疑いの無い行には total_notes_mismatch を付けない
        self.assertNotIn(
            "total_notes_mismatch", row2["chart_type_reasons"])
        self.assertEqual(row2["chart_type"], "custom")

    def test_suspected_alone_does_not_confirm(self):
        # 総ノーツ数不一致の疑いだけでは確定にしない（従来の疑い維持）
        marker = detect_chart_marker(_blank())
        response = {"results": [
            {"player": 1, "custom_chart_suspected": True}]}
        apply_chart_type(response, marker)
        self.assertEqual(response["chart_type"], "unknown")
        self.assertFalse(response["custom_chart_confirmed"])
        row = response["results"][0]
        self.assertTrue(row["custom_chart_suspected"])
        self.assertEqual(
            row["chart_type_reasons"], ["total_notes_mismatch"])
        self.assertFalse(row["custom_chart_confirmed"])

    def test_empty_results_still_get_top_level_fields(self):
        marker = detect_chart_marker(_draw_pill(_blank()))
        response = {"results": []}
        apply_chart_type(response, marker)
        self.assertEqual(response["chart_type"], "official")
        self.assertEqual(
            response["chart_type_reasons"], ["difficulty_pill_no_logo"])
        self.assertFalse(response["custom_chart_confirmed"])

    def test_marker_trace_has_no_personal_fields(self):
        marker = detect_chart_marker(
            _draw_bottom_bar(_draw_pill(_blank(), logo=True)))
        trace = marker_trace(marker)
        self.assertEqual(trace["chart_type"], "custom")
        self.assertEqual(
            trace["chart_type_reasons"],
            ["difficulty_logo", "bottom_indicator"])
        self.assertTrue(trace["custom_chart_confirmed"])
        self.assertTrue(trace["pill_found"])
        self.assertTrue(trace["logo_detected"])
        self.assertTrue(trace["bottom_indicator"])
        self.assertEqual(
            set(trace),
            {"chart_type", "chart_type_reasons",
             "custom_chart_confirmed", "pill_found", "logo_detected",
             "bottom_indicator", "pill_box", "logo_width_ratio",
             "logo_area_ratio"})


if __name__ == "__main__":
    unittest.main()
