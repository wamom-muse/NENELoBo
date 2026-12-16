#!/usr/bin/env python3
"""古い画像カードのボタン・状態・メッセージIDを手放す。

投稿が増えるとカード状態ファイル（data/card-states/<messageId>.json）と
.ocr.json のメッセージID記録が溜まるため、確定後一定期間（既定30日）で
手放す運用のための掃除スクリプト。対象は次の2種類:
- 1人分（.ocr.json に discord.channel_id / message_id 記録あり）:
  ラベル確定済みで、ラベルの確定・更新日時（labeled_at、無ければ
  ラベルファイルの mtime）から --days 日経過したもの。
  未確定のものは何日経っても対象外。
- チーム／メドレー等（カード状態ファイルのみで .ocr.json 記録が無いもの）:
  状態の作成日時（created_at、無ければ mtime）から --days 日経過したもの。

--execute 時の処理順序:
1. カードが101%表示中なら、100%で再描画して添付差し替えし表示を戻す
   （このときボタンも一緒に外す）
2. Discordメッセージの components を空にしてボタンを除去する
3. 成功したらカード状態ファイルを削除し、.ocr.json の discord から
   channel_id / message_id を消して手放し記録
   （{"format": "released", "released_at": ...}）を残す
Discord側が404（メッセージ削除済み）ならそのまま手放す。その他の失敗は
IDと状態を残して次回リトライする。

既定は dry-run で、対象件数・スキップ集計・対象一覧だけを表示し、
Discord API も描画 API も呼ばず、ファイルも変更しない。

使い方（labeling-app コンテナ内）:
    python cleanup_cards.py            # dry-run
    python cleanup_cards.py --execute  # 実際に手放す
"""
import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord_edit
import label_format

JST = timezone(timedelta(hours=9))

DEFAULT_DIR = Path(
    os.environ.get(
        "LABELING_IMAGES_DIR",
        str(Path(os.environ.get("LABELING_DATA_DIR", "/app/data/labeling"))
            / "images"),
    )
)


def _load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _parse_datetime(value):
    """ISO日時文字列を aware datetime にする。読めなければ None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt


def _file_datetime(path):
    return datetime.fromtimestamp(Path(path).stat().st_mtime, tz=JST)


def _label_datetime(label, label_path):
    dt = _parse_datetime(label.get("labeled_at")) if label else None
    return dt or _file_datetime(label_path)


def _state_datetime(state, state_path):
    dt = _parse_datetime(state.get("created_at")) if state else None
    return dt or _file_datetime(state_path)


def collect(images_dir, state_dir, days=30, now=None):
    """対象とスキップを仕分ける。(targets, skips) を返す。

    targets: dict のリスト。kind は "single"（.ocr.json 記録あり）か
    "state"（状態ファイルのみ）。共通キー: name / channel_id / message_id /
    state_path / state / age_days。single は path / prediction も持つ。
    skips: スキップ理由 -> 件数 の Counter
    """
    now = now or datetime.now(JST)
    cutoff = now - timedelta(days=days)
    images_dir = Path(images_dir)
    state_dir = Path(state_dir)
    targets = []
    skips = Counter()
    referenced_message_ids = set()

    for ocr_path in sorted(images_dir.glob("*.ocr.json")):
        name = ocr_path.name[: -len(".ocr.json")]
        try:
            prediction = _load_json(ocr_path)
        except Exception:
            skips["ocr.jsonが読めない"] += 1
            continue
        if not isinstance(prediction, dict):
            skips["ocr.jsonが読めない"] += 1
            continue
        discord_info = prediction.get("discord")
        if isinstance(discord_info, dict) and discord_info.get("message_id"):
            referenced_message_ids.add(str(discord_info["message_id"]))
        if isinstance(discord_info, dict) \
                and discord_info.get("format") == "released":
            skips["手放し済み"] += 1
            continue
        if (
            not isinstance(discord_info, dict)
            or not discord_info.get("channel_id")
            or not discord_info.get("message_id")
        ):
            skips["メッセージID未記録"] += 1
            continue

        label = None
        label_path = images_dir / (name + ".json")
        if label_path.exists():
            try:
                loaded = _load_json(label_path)
                label = loaded if isinstance(loaded, dict) else None
            except Exception:
                label = None
        if label is None:
            skips["未確定（ラベル無し）"] += 1
            continue
        labeled_at = _label_datetime(label, label_path)
        if labeled_at > cutoff:
            skips[f"期間内（確定後{days}日未満）"] += 1
            continue

        message_id = str(discord_info["message_id"])
        state_path = state_dir / f"{message_id}.json"
        state = None
        if state_path.exists():
            try:
                loaded = _load_json(state_path)
                state = loaded if isinstance(loaded, dict) else None
            except Exception:
                state = None
        targets.append(
            {
                "kind": "single",
                "name": name,
                "path": ocr_path,
                "prediction": prediction,
                "channel_id": str(discord_info["channel_id"]),
                "message_id": message_id,
                "state_path": state_path if state_path.exists() else None,
                "state": state,
                "age_days": (now - labeled_at).days,
            }
        )

    if state_dir.is_dir():
        for state_path in sorted(state_dir.glob("*.json")):
            message_id = state_path.name[: -len(".json")]
            if message_id in referenced_message_ids:
                # 1人分の状態は .ocr.json 側の判定（確定＋期間）に従う。
                # 未確定・期間内ならここでも手放さない。
                continue
            try:
                state = _load_json(state_path)
            except Exception:
                skips["状態ファイルが読めない"] += 1
                continue
            if not isinstance(state, dict):
                skips["状態ファイルが読めない"] += 1
                continue
            created_at = _state_datetime(state, state_path)
            if created_at > cutoff:
                skips[f"状態ファイル期間内（{days}日未満）"] += 1
                continue
            channel_id = state.get("channel_id")
            targets.append(
                {
                    "kind": "state",
                    "name": f"card-state:{message_id}",
                    "channel_id": str(channel_id) if channel_id else None,
                    "message_id": message_id,
                    "state_path": state_path,
                    "state": state,
                    "age_days": (now - created_at).days,
                }
            )
    return targets, skips


def _is_not_found(status):
    return isinstance(status, str) and status.startswith("HTTP 404")


def _release_locally(target, now=None):
    """状態ファイルを削除し、1人分は .ocr.json に手放し記録を残す。"""
    if target.get("state_path") is not None:
        try:
            Path(target["state_path"]).unlink()
        except FileNotFoundError:
            pass
    if target["kind"] == "single":
        prediction = target["prediction"]
        prediction["discord"] = {
            "format": "released",
            "released_at": (now or datetime.now(JST)).isoformat(
                timespec="seconds"),
        }
        with open(target["path"], "w", encoding="utf-8") as fh:
            json.dump(prediction, fh, ensure_ascii=False, indent=2)


def _release_target(target, now=None):
    """1件を手放す。(成功か, 理由) を返す。失敗時はIDと状態を残す。"""
    channel_id = target.get("channel_id")
    message_id = target["message_id"]
    state = target.get("state") or {}

    if not channel_id:
        # channel_id が記録されていない旧いチーム／メドレー状態。
        # ボタンは外せない（押しても「データが見つからない」になる）ので、
        # 状態ファイルだけ手放す。
        _release_locally(target, now=now)
        return True, "channel_id未記録のため状態のみ削除"

    # 本文（メドレーのメンション等）を保つため先に取得する。
    # ここで404ならメッセージ自体が消えているのでそのまま手放す。
    ok, status, content = discord_edit.get_message_content(
        channel_id, message_id)
    if not ok:
        if _is_not_found(status):
            _release_locally(target, now=now)
            return True, "メッセージ削除済み（404）"
        return False, status

    if state.get("rate_mode") == "101":
        # 101%表示のままボタンを消すとその表示で固定されるため、
        # 100%で再描画して添付差し替えし、ボタンも一緒に外す。
        payload = {k: v for k, v in state.items()
                   if k not in ("channel_id", "created_at")}
        # 旧カード状態の song_level は描画 payload に含めない
        payload = label_format.strip_song_level(payload)
        payload["rate_mode"] = "100"
        png = discord_edit.render_card_png(payload)
        if not png:
            return False, "card render failed"
        ok, status = discord_edit.edit_message_card(
            channel_id, message_id, png, "100",
            content=content, components=[],
        )
        if not ok:
            if _is_not_found(status):
                _release_locally(target, now=now)
                return True, "メッセージ削除済み（404）"
            return False, status
    else:
        ok, status = discord_edit.remove_message_components(
            channel_id, message_id)
        if not ok:
            if _is_not_found(status):
                _release_locally(target, now=now)
                return True, "メッセージ削除済み（404）"
            return False, status

    _release_locally(target, now=now)
    return True, "ok"


def run(images_dir, state_dir=None, execute=False, days=30, limit=None,
        interval=1.0, now=None, sleep=time.sleep, out=print):
    """掃除を実行し、集計 dict を返す。"""
    if state_dir is None:
        state_dir = discord_edit.CARD_STATE_DIR
    targets, skips = collect(images_dir, state_dir, days=days, now=now)
    total_targets = len(targets)
    if limit is not None:
        targets = targets[:limit]

    mode = "実行" if execute else "dry-run"
    out(f"== カード掃除（{mode}、{days}日経過分）: {images_dir} ==")
    out(f"対象: {total_targets} 件"
        + (f"（--limit で {len(targets)} 件に制限）"
           if limit is not None and len(targets) < total_targets else ""))
    for reason, count in sorted(skips.items()):
        out(f"スキップ: {reason}: {count} 件")
    for t in targets:
        rate = " 101%表示" if (t.get("state") or {}).get("rate_mode") == "101" else ""
        channel = "" if t.get("channel_id") else " channel_id未記録"
        out(f"  {t['name']}  kind={t['kind']}  {t['age_days']}日経過{rate}{channel}")

    stats = {
        "targets": total_targets,
        "attempted": 0,
        "succeeded": 0,
        "failed": 0,
        "skips": dict(skips),
        "failures": [],
    }
    if not execute:
        out("dry-run のため変更していません。"
            "実行するには --execute を付けてください。")
        return stats
    if not discord_edit.TOKEN:
        out("DISCORD_TOKEN が無いため実行できません。")
        stats["failed"] = len(targets)
        stats["failures"] = [(t["name"], "DISCORD_TOKEN未設定")
                              for t in targets]
        return stats

    for i, t in enumerate(targets):
        if i and interval > 0:
            sleep(interval)
        stats["attempted"] += 1
        try:
            ok, status = _release_target(t, now=now)
        except Exception as e:  # 1件の失敗で全体を止めない
            ok, status = False, f"{type(e).__name__}: {e}"
        if not ok:
            stats["failed"] += 1
            stats["failures"].append((t["name"], status))
            out(f"失敗（IDと状態を残して次回リトライ）: {t['name']}: {status}")
            continue
        stats["succeeded"] += 1
        out(f"手放し完了: {t['name']}"
            + (f"（{status}）" if status != "ok" else ""))

    out(f"結果: 成功 {stats['succeeded']} 件 / 失敗 {stats['failed']} 件")
    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="確定後一定期間のカードのボタン・状態・メッセージIDを"
                    "手放す（既定は dry-run）")
    parser.add_argument("--execute", action="store_true",
                        help="実際に手放す（付けないと dry-run）")
    parser.add_argument("--days", type=int, default=30,
                        help="手放すまでの日数（既定30）")
    parser.add_argument("--limit", type=int, default=None,
                        help="処理する対象の上限件数")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="編集間隔（秒、既定1）")
    parser.add_argument("--dir", default=str(DEFAULT_DIR),
                        help="対象ディレクトリ（既定: data/labeling/images）")
    parser.add_argument("--state-dir", default=None,
                        help="カード状態ディレクトリ（既定: data/card-states）")
    args = parser.parse_args(argv)
    stats = run(
        args.dir,
        state_dir=args.state_dir,
        execute=args.execute,
        days=args.days,
        limit=args.limit,
        interval=args.interval,
    )
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
