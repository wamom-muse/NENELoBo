"""自己ベスト台帳の再構築・鮮度確認・帰属キャッシュ育成。

台帳本体の読み書きは best_ledger.py、ここは dashboard 側の
運用（裏スレッド・許可リスト/ユーザー一覧の同期状態）を持つ。
app.py から挙動不変で切り出したもの。ログ文面・スレッド名・
起動条件は変えない。
"""
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import best_ledger as best_ledger_mod
import entries as entries_mod


def create_ledger_service(app, cfg, store, song_data, entry_service):
    """台帳まわりの状態とクロージャ群を作り、裏スレッドを起動する。"""
    resolve_authors = entry_service.resolve_authors
    decorate_entries = entry_service.decorate_entries

    # ---- 自己ベスト台帳 ----
    # 正は labeling 側データで、台帳は全走査再構築できる集約
    # キャッシュ。差分更新は持たず、鮮度（既定1時間）を過ぎたら
    # 裏スレッドで再構築する。修正・削除は再構築で必ず反映され、
    # 古い行が残らない代わりに、反映は最大で鮮度分だけ遅れる。
    # 台帳に入れるのはランキング有効ギルド（bot が同期する
    # 許可リスト）のデータだけ。未同期の間は空に保つ安全側。
    # 表示名はユーザー一覧（別ファイル）で持ち、参照時に join する。
    ledger_state = {"ledger": None, "building": False}
    ledger_lock = threading.Lock()
    sync_state = {
        # None は未同期。同期後は [{guild_id, result_channel_id}]
        "ranking_guilds": best_ledger_mod.load_ranking_guilds(
            cfg["ranking_guilds_path"]),
        "directory": best_ledger_mod.load_directory(
            cfg["user_directory_path"]),
    }
    sync_lock = threading.Lock()

    def current_ledger():
        if ledger_state["ledger"] is None:
            ledger_state["ledger"] = best_ledger_mod.load_ledger(
                cfg["best_ledger_path"])
        return ledger_state["ledger"]

    def ranking_guild_ids():
        guilds = sync_state["ranking_guilds"]
        if guilds is None:
            return None
        return sorted(g["guild_id"] for g in guilds)

    def channel_guild_map():
        """チャンネル→ギルド解決キャッシュの確定分 {channel: guild}。"""
        return {
            channel_id: row["guild_id"]
            for channel_id, row
            in store.get_channel_guild_cache_map().items()
            if row.get("found") and row.get("guild_id")
        }

    def rebuild_best_ledger():
        """全走査して台帳を作り直す。呼び出し側で ledger_lock を
        保持すること。マスターデータが読めないときは既存台帳を
        空で上書きせず None を返す。許可リスト未同期の間は
        他ギルドのデータを入れないよう空の台帳を書く。"""
        ranking_guilds = sync_state["ranking_guilds"]
        if ranking_guilds is None:
            ledger = best_ledger_mod.make_ledger(
                [], 0, ranking_guild_ids=None)
            best_ledger_mod.save_ledger(cfg["best_ledger_path"], ledger)
            ledger_state["ledger"] = ledger
            app.logger.info(
                "ランキング有効ギルド未同期のため台帳は空です")
            return ledger
        _titles, table = song_data()
        if not table:
            app.logger.warning(
                "マスターデータが読めないため台帳再構築を中止します")
            return None
        all_entries = entries_mod.load_entries(
            cfg["images_dir"], cfg["card_state_dir"], song_table=table)
        # 再構築では Discord API を叩かない（resolve_authors 参照）。
        # author不明のままの分は今回の台帳に入らず、通常経路で
        # キャッシュされた後の次回再構築で入る
        targets = [e for e in all_entries
                   if e.get("kind") in ("solo", "medley")]
        resolve_authors(targets, allow_api=False)
        now = datetime.now(timezone.utc)
        for i in range(0, len(all_entries), 500):
            decorate_entries(all_entries[i:i + 500], now)
            # 裏スレッドが通常リクエストの処理を譲る（GIL/I/O競合対策）
            time.sleep(0.01)
        stats = {}
        rows = best_ledger_mod.build_rows(
            all_entries, table,
            song_ids=best_ledger_mod.load_song_ids(cfg["assets_dir"]),
            ranking_guilds=ranking_guilds,
            channel_guilds=channel_guild_map(), stats=stats)
        ledger = best_ledger_mod.make_ledger(
            rows, len(all_entries),
            ranking_guild_ids=ranking_guild_ids())
        best_ledger_mod.save_ledger(cfg["best_ledger_path"], ledger)
        ledger_state["ledger"] = ledger
        app.logger.info(
            "自己ベスト台帳を再構築しました: %d行（元エントリ%d件、"
            "未収録: 帰属情報なし%d件・投稿者不明%d件・"
            "ギルド不明%d件・他ギルド%d件）",
            len(rows), len(all_entries),
            stats.get("missing_attribution", 0),
            stats.get("unknown_author", 0),
            stats.get("unknown_guild", 0), stats.get("other_guild", 0))
        return ledger

    def run_ledger_rebuild():
        if not ledger_lock.acquire(blocking=False):
            return False
        ledger_state["building"] = True
        try:
            rebuild_best_ledger()
        except Exception:
            app.logger.exception("自己ベスト台帳の再構築に失敗しました")
        finally:
            ledger_state["building"] = False
            ledger_lock.release()
        return True

    def ledger_is_stale():
        ledger = current_ledger()
        age = best_ledger_mod.ledger_age_seconds(ledger)
        if age is None or age > cfg["best_ledger_max_age_seconds"]:
            return True
        # 許可リストが構築時と変わっていたら鮮度内でも再構築する
        return ledger.get("ranking_guild_ids") != ranking_guild_ids()

    def ensure_ledger_fresh_async():
        if ledger_is_stale() and not ledger_state["building"]:
            threading.Thread(
                target=run_ledger_rebuild, daemon=True,
                name="best-ledger-rebuild").start()

    def run_ledger_rebuild_async():
        if ledger_state["building"]:
            return False
        threading.Thread(
            target=run_ledger_rebuild, daemon=True,
            name="best-ledger-rebuild").start()
        return True

    # ---- 帰属キャッシュ育成 ----
    # 投稿者不明・旧チャンネルのギルド不明のまま台帳に入らない
    # 過去分を、裏スレッドで少しずつ Discord API で特定して
    # author / channel-guild キャッシュを育てる。再構築本体では
    # API を叩かない（#219 の詰まり対策）ため、育成は再構築と
    # 別スレッドで小バッチ＋間隔付きで進め、特定できた分は
    # 次回再構築で台帳に入る。削除済み等で確定した否定は
    # definitive として記録し、二度と引かない。
    CULTIVATION_RETRY_DAYS = 1
    CULTIVATION_REBUILD_EVERY = 200

    def _cache_retry_due(cached, now):
        """否定キャッシュを再試行してよいか。確定分は再試行しない。"""
        if not cached:
            return True
        if cached.get("found"):
            return False
        if cached.get("definitive"):
            return False
        fetched_at = entries_mod.parse_datetime(cached.get("fetched_at"))
        return fetched_at is None or fetched_at <= (
            now - timedelta(days=CULTIVATION_RETRY_DAYS))

    def collect_cultivation_targets():
        """特定すべき (author対象, channel対象, 理由) を返す。

        理由は対象0件のときの切り分け用（"unsynced" 許可リスト
        未同期 / "no_song_table" マスター読めない / "ok" 通常）。
        """
        ranking_guilds = sync_state["ranking_guilds"]
        if ranking_guilds is None:
            return [], [], "unsynced"
        _titles, table = song_data()
        if not table:
            return [], [], "no_song_table"
        all_entries = entries_mod.load_entries(
            cfg["images_dir"], cfg["card_state_dir"], song_table=table)
        targets = [e for e in all_entries
                   if e.get("kind") in ("solo", "medley")]
        resolve_authors(targets, allow_api=False)
        now = datetime.now(timezone.utc)
        for i in range(0, len(all_entries), 500):
            decorate_entries(all_entries[i:i + 500], now)
            time.sleep(0.01)
        found = best_ledger_mod.attribution_targets(
            all_entries, table, ranking_guilds=ranking_guilds,
            channel_guilds=channel_guild_map())
        author_cache = store.get_author_cache_map()
        author_targets = [
            key for key in found["author"]
            if _cache_retry_due(author_cache.get(key), now)]
        channel_cache = store.get_channel_guild_cache_map()
        channel_targets = [
            channel_id for channel_id in found["channel"]
            if _cache_retry_due(channel_cache.get(channel_id), now)]
        return author_targets, channel_targets, "ok"

    def cultivate_batch(author_targets, channel_targets, batch):
        """対象を最大 batch 件だけ特定する。チャンネル解決を先に
        （1件で旧チャンネル分の大量の行が解けるため）。
        戻り値: (処理数, 解決数, 残りauthor対象, 残りchannel対象)。"""
        call_delay = cfg["best_ledger_cultivation_call_delay_seconds"]
        processed = resolved = 0
        remaining_channels = list(channel_targets)
        remaining_authors = list(author_targets)
        while remaining_channels and processed < batch:
            channel_id = remaining_channels.pop(0)
            cached = store.get_channel_guild_cache_map().get(channel_id)
            if not _cache_retry_due(
                    cached, datetime.now(timezone.utc)):
                continue
            guild_id, definitive = cfg["fetch_channel_guild"](
                channel_id, cfg["bot_tokens"])
            store.set_channel_guild_cache(
                channel_id, guild_id, guild_id is not None,
                definitive=definitive)
            processed += 1
            if guild_id:
                resolved += 1
            if call_delay:
                time.sleep(call_delay)
        while remaining_authors and processed < batch:
            channel_id, message_id = remaining_authors.pop(0)
            cached = store.get_author_cache(channel_id, message_id)
            if not _cache_retry_due(
                    cached, datetime.now(timezone.utc)):
                continue
            result, definitive = cfg["fetch_message_author_detailed"](
                channel_id, message_id, cfg["bot_tokens"])
            if result and result.get("author_id"):
                store.set_author_cache(
                    channel_id, message_id, result["author_id"],
                    result.get("posted_at"), result.get("guild_id"),
                    True, definitive=True)
                resolved += 1
            else:
                store.set_author_cache(
                    channel_id, message_id, None, None, None, False,
                    definitive=definitive)
            processed += 1
            if call_delay:
                time.sleep(call_delay)
        return processed, resolved, remaining_authors, remaining_channels

    def ledger_cultivation_loop():
        app.logger.info(
            "台帳帰属キャッシュ育成を開始します"
            "（%s秒後、バッチ%d件・間隔%s秒）",
            cfg["best_ledger_autobuild_delay_seconds"],
            max(1, int(cfg["best_ledger_cultivation_batch"])),
            cfg["best_ledger_cultivation_interval_seconds"])
        time.sleep(cfg["best_ledger_autobuild_delay_seconds"])
        batch = max(1, int(cfg["best_ledger_cultivation_batch"]))
        interval = max(
            0.0, float(cfg["best_ledger_cultivation_interval_seconds"]))
        resolved_since_rebuild = 0
        while True:
            try:
                if ledger_state["building"]:
                    time.sleep(10)
                    continue
                author_targets, channel_targets, reason = \
                    collect_cultivation_targets()
                if not author_targets and not channel_targets:
                    # 対象0件でも理由を残す（動いていないのか
                    # 特定すべきものが無いのかをログで切り分ける）
                    app.logger.info(
                        "台帳帰属キャッシュ育成: 対象なし（%s）",
                        {"unsynced": "ランキング有効ギルド未同期",
                         "no_song_table": "マスターデータが読めない",
                         "ok": "特定すべき過去分なし"}.get(
                             reason, reason))
                    time.sleep(600)
                    continue
                app.logger.info(
                    "台帳帰属キャッシュ育成: 対象 投稿者%d件・"
                    "チャンネル%d件",
                    len(author_targets), len(channel_targets))
                while author_targets or channel_targets:
                    while ledger_state["building"]:
                        time.sleep(10)
                    processed, resolved, author_targets, \
                        channel_targets = cultivate_batch(
                            author_targets, channel_targets, batch)
                    resolved_since_rebuild += resolved
                    app.logger.info(
                        "台帳帰属キャッシュ育成: %d件処理・%d件解決"
                        "（残り 投稿者%d件・チャンネル%d件）",
                        processed, resolved, len(author_targets),
                        len(channel_targets))
                    if resolved_since_rebuild and (
                            not author_targets and not channel_targets
                            or resolved_since_rebuild
                            >= CULTIVATION_REBUILD_EVERY):
                        # 特定できた分を台帳へ反映する
                        run_ledger_rebuild_async()
                        resolved_since_rebuild = 0
                    if author_targets or channel_targets:
                        time.sleep(interval)
                time.sleep(600)
            except Exception:
                app.logger.exception("台帳帰属キャッシュ育成に失敗しました")
                time.sleep(600)

    if cfg["best_ledger_autobuild"]:
        def ledger_watch_loop():
            app.logger.info(
                "自己ベスト台帳の鮮度確認を開始します（%s秒後）",
                cfg["best_ledger_autobuild_delay_seconds"])
            time.sleep(cfg["best_ledger_autobuild_delay_seconds"])
            while True:
                try:
                    stale = ledger_is_stale()
                    app.logger.info(
                        "自己ベスト台帳の鮮度確認: %s",
                        "古いため再構築します" if stale else "鮮度内")
                    if stale:
                        ensure_ledger_fresh_async()
                except Exception:
                    app.logger.exception("台帳の鮮度確認に失敗しました")
                time.sleep(600)

        threading.Thread(
            target=ledger_watch_loop, daemon=True,
            name="best-ledger-watch").start()
        threading.Thread(
            target=ledger_cultivation_loop, daemon=True,
            name="best-ledger-cultivation").start()
    else:
        app.logger.warning(
            "自己ベスト台帳の自動再構築・育成は無効です"
            "（BEST_LEDGER_AUTOBUILD）")
    return SimpleNamespace(
        ledger_state=ledger_state, ledger_lock=ledger_lock,
        sync_state=sync_state, sync_lock=sync_lock,
        current_ledger=current_ledger,
        ranking_guild_ids=ranking_guild_ids,
        rebuild_best_ledger=rebuild_best_ledger,
        run_ledger_rebuild_async=run_ledger_rebuild_async,
        ledger_is_stale=ledger_is_stale,
        ensure_ledger_fresh_async=ensure_ledger_fresh_async)
