"""バックフィル画像を教師データ（labeling/images）へ昇格する。

OCR 実行中でも、予測サイドカー（<画像名>.ocr.json）が書かれた
完了分だけをコピーするので、並行してラベリングを始められる。
コピーであって移動ではないため、バックフィル側の再開判定
（サイドカーの有無）には影響しない。

既定は dry-run。実際にコピーするには --execute を付ける。

例（labeling-app コンテナ内）:
  python promote_backfill.py                 # 件数確認だけ
  python promote_backfill.py --execute --limit 200
  # 曲名・難易度が合っていても判定数がずれる場合があるため、
  # 整合性OKも含めて昇格するなら階層を指定する
  python promote_backfill.py --execute --tiers 0,1,2 --limit 500
  # OCR全完了後の掃除（昇格済みのコピーをバックフィル側から消す）
  python promote_backfill.py --cleanup
  python promote_backfill.py --cleanup --execute
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
DEFAULT_SOURCES = ["/app/data/backfill/images", "/app/data/backfill-2/images"]
DEFAULT_DEST = "/app/data/labeling/images"


def queue_tier(prediction):
    """labeling-app の優先キューと同じ階層判定。(tier, reason) を返す。"""
    if not isinstance(prediction, dict):
        return 0, "予測なし"
    results = prediction.get("results")
    if not isinstance(results, list) or not results:
        return 0, "結果なし"
    rows = [r for r in results if isinstance(r, dict)]
    if len(rows) != len(results) or any(r.get("error") for r in rows):
        return 0, "エラー行"
    if any(not r.get("song_title") for r in rows):
        return 0, "曲名null"
    for r in rows:
        total = sum(int(r.get(k) or 0)
                    for k in ("perfect", "great", "good", "bad", "miss"))
        if total > 0 and not r.get("song_difficulty"):
            return 0, "難易度null"
    if any(r.get("counts_corrected") for r in rows):
        return 1, "判定数補正あり"
    return 2, "整合性OK"


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def collect_candidates(sources, dest, tiers, include_ok, limit=0,
                       write_cache=True, exclude_dirs=()):
    """昇格候補と除外内訳を返す。

    戻り値: (candidates, stats)
      candidates: [{src, name, tier, reason, hash}]（tier昇順・新しい順）
      stats: 除外理由ごとの件数
    """
    dest = Path(dest)
    existing_names = set()
    existing_hashes = set()
    if dest.is_dir():
        # 自動昇格で毎分呼ばれるため、dest 側ハッシュは
        # サイズ+更新時刻キーでキャッシュして再計算を避ける
        cache_path = dest / ".hash-cache.json"
        cache = load_json(cache_path) or {}
        cache_dirty = False
        for p in dest.iterdir():
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                existing_names.add(p.name)
                stat = p.stat()
                entry = cache.get(p.name)
                if (isinstance(entry, dict)
                        and entry.get("size") == stat.st_size
                        and entry.get("mtime") == stat.st_mtime):
                    existing_hashes.add(entry["hash"])
                else:
                    digest = sha256_file(p)
                    existing_hashes.add(digest)
                    cache[p.name] = {
                        "size": stat.st_size, "mtime": stat.st_mtime,
                        "hash": digest,
                    }
                    cache_dirty = True
        if cache_dirty:
            try:
                tmp = cache_path.with_name(
                    cache_path.name + f".tmp-{os.getpid()}")
                tmp.write_text(json.dumps(cache), encoding="utf-8")
                os.replace(tmp, cache_path)
            except OSError:
                pass

    # 対象外へ移した画像が昇格で戻ってこないよう、除外先も見る。
    # 既存教師データとの重複と混ぜず、discardedとして数える。
    discarded_names = set()
    discarded_hashes = set()
    for ex in exclude_dirs:
        ex = Path(ex)
        if not ex.is_dir():
            continue
        ex_cache_path = ex / ".hash-cache.json"
        ex_cache = load_json(ex_cache_path) or {}
        ex_dirty = False
        for p in ex.iterdir():
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                discarded_names.add(p.name)
                st = p.stat()
                ent = ex_cache.get(p.name)
                if (isinstance(ent, dict) and ent.get("size") == st.st_size
                        and ent.get("mtime") == st.st_mtime):
                    discarded_hashes.add(ent["hash"])
                else:
                    h = sha256_file(p)
                    discarded_hashes.add(h)
                    ex_cache[p.name] = {"size": st.st_size,
                                        "mtime": st.st_mtime, "hash": h}
                    ex_dirty = True
        if ex_dirty and write_cache:
            try:
                ex_cache_path.write_text(
                    json.dumps(ex_cache), encoding="utf-8")
            except OSError:
                pass

    stats = {
        "no_sidecar": 0,      # OCR未完了
        "existing_name": 0,   # 昇格済み（同名）
        "discarded": 0,       # 対象外（discardedに同名または同一ハッシュ）
        "duplicate": 0,       # 既存教師データまたは候補同士で重複
        "tier_excluded": 0,   # 対象階層外
    }
    # 候補の階層判定とハッシュは dest 側キャッシュに保存する。
    # 自動昇格が毎分走るため、未昇格の全画像を毎回読み直すと
    # ディスクとCPUを圧迫してラベリング画面まで重くなる。
    src_cache_path = dest / ".promote-cache.json"
    src_cache = load_json(src_cache_path) or {}
    src_cache_dirty = False

    by_tier = {0: [], 1: [], 2: []}
    for source in sources:
        source = Path(source)
        if not source.is_dir():
            continue
        for p in sorted(source.iterdir(), reverse=True):
            if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
                continue
            sidecar = Path(str(p) + ".ocr.json")
            if not sidecar.is_file():
                stats["no_sidecar"] += 1
                continue
            if p.name in existing_names:
                stats["existing_name"] += 1
                continue
            if p.name in discarded_names:
                stats["discarded"] += 1
                continue
            key = str(p)
            entry = src_cache.get(key) or {}
            try:
                sidecar_mtime = sidecar.stat().st_mtime
            except OSError:
                sidecar_mtime = None
            if (entry.get("sidecar_mtime") == sidecar_mtime
                    and "tier" in entry):
                tier, reason = entry["tier"], entry["reason"]
            else:
                tier, reason = queue_tier(load_json(sidecar))
                entry = {**entry, "sidecar_mtime": sidecar_mtime,
                         "tier": tier, "reason": reason}
                src_cache[key] = entry
                src_cache_dirty = True
            if tier not in tiers and not (tier == 2 and include_ok > 0):
                stats["tier_excluded"] += 1
                continue
            by_tier[tier].append({
                "src": p, "name": p.name, "tier": tier, "reason": reason,
            })

    for tier_items in by_tier.values():
        tier_items.sort(key=lambda i: i["name"], reverse=True)
    ordered = by_tier[0] + by_tier[1]
    if include_ok > 0:
        ordered += by_tier[2][:include_ok]
    elif 2 in tiers:
        ordered += by_tier[2]

    # ハッシュは優先順に、上限に達したら打ち切る
    seen_hashes = set(existing_hashes)
    candidates = []
    for item in ordered:
        if limit > 0 and len(candidates) >= limit:
            break
        p = item["src"]
        key = str(p)
        entry = src_cache.get(key) or {}
        try:
            stat = p.stat()
        except OSError:
            continue
        if (entry.get("size") == stat.st_size
                and entry.get("mtime") == stat.st_mtime
                and entry.get("hash")):
            digest = entry["hash"]
        else:
            digest = sha256_file(p)
            src_cache[key] = {**entry, "size": stat.st_size,
                              "mtime": stat.st_mtime, "hash": digest}
            src_cache_dirty = True
        if digest in discarded_hashes:
            stats["discarded"] += 1
            continue
        if digest in seen_hashes:
            stats["duplicate"] += 1
            continue
        seen_hashes.add(digest)
        candidates.append({**item, "hash": digest})

    if src_cache_dirty and write_cache:
        try:
            dest.mkdir(parents=True, exist_ok=True)
            tmp = src_cache_path.with_name(
                src_cache_path.name + f".tmp-{os.getpid()}")
            tmp.write_text(json.dumps(src_cache), encoding="utf-8")
            os.replace(tmp, src_cache_path)
        except OSError:
            pass
    return candidates, stats


def copy_atomic(src, dest):
    tmp = dest.with_name(dest.name + f".tmp-{os.getpid()}")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)


def promote(candidates, dest, limit, execute):
    dest = Path(dest)
    selected = candidates[:limit] if limit > 0 else candidates
    if execute:
        dest.mkdir(parents=True, exist_ok=True)
        for item in selected:
            copy_atomic(item["src"], dest / item["name"])
            copy_atomic(Path(str(item["src"]) + ".ocr.json"),
                        dest / (item["name"] + ".ocr.json"))
    return selected


def auto_promote_once(sources, dest, discarded_dir, limit, state,
                      fingerprint):
    """自動昇格を1回分実行し、(selected, remaining) を返す。

    上限+1件まで候補を見て、残りがある間は fingerprint を記録しない。
    これにより取得元が変わらなくても次回再走査され、上限で取りこぼした
    候補が昇格される。残りが無くなった回に fingerprint を記録し、
    以後は取得元が変わるまで走査しない。
    """
    if fingerprint == state.get("fingerprint"):
        return [], False
    collect_limit = limit + 1 if limit > 0 else 0
    candidates, _stats = collect_candidates(
        sources, dest, {0, 1, 2}, 0, limit=collect_limit,
        exclude_dirs=[str(discarded_dir)])
    remaining = limit > 0 and len(candidates) > limit
    selected = promote(candidates, dest, limit, True)
    if remaining:
        state.pop("fingerprint", None)
    else:
        state["fingerprint"] = fingerprint
    return selected, remaining


def cleanup_candidates(sources, dest, discarded_dir=None):
    """昇格済み元画像一覧を返す。

    削除対象は、取得元にサイドカーがあり、かつ同一ハッシュの
    画像＋サイドカーが labeling 側（dest または dest の隣の discarded）
    にあるものだけ。discarded 側にコピーが残るため対象外画像の原本も
    消せるが、discarded に画像だけある場合は消さない。

    OCR 実行中に消すとバックフィルの再開判定（サイドカーの有無）が
    壊れて再取得・再OCRになるため、掃除は OCR 全完了後に行うこと。
    """
    dest = Path(dest)
    if discarded_dir is None:
        discarded_dir = dest.parent / "discarded"
    dest_hashes = set()
    for labeling_dir in (dest, Path(discarded_dir)):
        if not labeling_dir.is_dir():
            continue
        for p in labeling_dir.iterdir():
            if (p.is_file() and p.suffix.lower() in IMAGE_EXTS
                    and Path(str(p) + ".ocr.json").is_file()):
                dest_hashes.add(sha256_file(p))
    targets = []
    for source in sources:
        source = Path(source)
        if not source.is_dir():
            continue
        for p in sorted(source.iterdir()):
            if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
                continue
            if not Path(str(p) + ".ocr.json").is_file():
                continue
            if sha256_file(p) in dest_hashes:
                targets.append(p)
    return targets


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="バックフィル画像を labeling/images へ昇格する")
    parser.add_argument("--source", action="append", dest="sources",
                        help="取得元 images ディレクトリ（複数可）")
    parser.add_argument("--dest", default=DEFAULT_DEST)
    parser.add_argument("--limit", type=int, default=200,
                        help="1回の昇格上限（0で無制限、既定200）")
    parser.add_argument("--tiers", default="0,1",
                        help="対象階層（既定 0,1 = 失敗ケースと補正あり）")
    parser.add_argument("--include-ok", type=int, default=0,
                        help="整合性OKもサンプルとしてこの件数まで含める")
    parser.add_argument("--execute", action="store_true",
                        help="実際にコピーする（無指定は dry-run）")
    parser.add_argument("--cleanup", action="store_true",
                        help="昇格済み画像をバックフィル側から削除する"
                             "（OCR全完了後に使う。既定は dry-run）")
    parser.add_argument("--include-discarded", action="store_true",
                        help="対象外（destの隣のdiscarded）も昇格候補に含める"
                             "（既定は除外。対象外画像が復活するので注意）")
    args = parser.parse_args(argv)

    tiers = {int(t) for t in args.tiers.split(",") if t.strip() != ""}
    sources = args.sources or DEFAULT_SOURCES
    if args.cleanup:
        targets = cleanup_candidates(sources, args.dest)
        total_bytes = sum(p.stat().st_size for p in targets)
        mode = "削除" if args.execute else "dry-run（削除予定）"
        print(f"{mode}: {len(targets)} 件 / {total_bytes / 1024**3:.2f} GiB")
        if args.execute:
            for p in targets:
                Path(str(p) + ".ocr.json").unlink(missing_ok=True)
                p.unlink(missing_ok=True)
        elif targets:
            print("実際に削除するには --cleanup --execute を付けて"
                  "再実行してください（OCR全完了後に行うこと）")
        return 0
    exclude_dirs = ([] if args.include_discarded
                    else [str(Path(args.dest).parent / "discarded")])
    candidates, stats = collect_candidates(
        sources, args.dest, tiers, args.include_ok, limit=args.limit,
        write_cache=args.execute, exclude_dirs=exclude_dirs)
    selected = promote(candidates, args.dest, args.limit, args.execute)

    by_reason = {}
    for item in selected:
        by_reason[item["reason"]] = by_reason.get(item["reason"], 0) + 1
    mode = "昇格" if args.execute else "dry-run（昇格予定）"
    print(f"{mode}: {len(selected)} 件 / 候補 {len(candidates)} 件")
    for reason, count in sorted(by_reason.items()):
        print(f"  {reason}: {count}")
    print("除外内訳: " + " / ".join(
        f"{k} {v}" for k, v in stats.items()))
    if not args.execute and selected:
        print("実際にコピーするには --execute を付けて再実行してください")
    return 0


if __name__ == "__main__":
    sys.exit(main())
