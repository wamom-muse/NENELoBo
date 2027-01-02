"""ダッシュボード画面のルート（トップ・APIキー・labeling中継・
夜間レポート・トークン・エントリ操作）。

app.py から挙動不変で切り出したもの。エンドポイント名は
関数名のまま変えない。
"""
import base64
import binascii
import ipaddress
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from flask import (
    abort, redirect, render_template_string, request, send_file, session,
    url_for,
)

import api_keys as api_keys_mod
import sekai_rec
from entry_service import COUNT_KEYS, _parse_correction_form, _values_complete
from templates import CONFIRM_HTML, INDEX_HTML, LOGIN_HTML


def register_views(app, cfg, store, song_data, auth, entry_service,
                   api_key_store, reveal_store):
    """画面ルートを登録する。依存はローカル別名で受け、本体は移設前と同一。"""
    current_user = auth.current_user
    csrf_token = auth.csrf_token
    check_csrf = auth.check_csrf
    flash = auth.flash
    pop_flashes = auth.pop_flashes
    load_user_entries = entry_service.load_user_entries
    find_user_entry = entry_service.find_user_entry
    labeling_headers = entry_service.labeling_headers
    write_label = entry_service.write_label
    flash_sync_result = entry_service.flash_sync_result
    discard_image = entry_service.discard_image
    locked = entry_service.locked
    perform_send = entry_service.perform_send
    # ---- 画面 ----
    def render_index(user, new_api_key=None):
        titles, _table = song_data()
        html = render_template_string(
            INDEX_HTML,
            user=user,
            flashes=pop_flashes(),
            csrf=csrf_token(),
            has_token=store.has_token(user["id"]),
            token_cipher_ready=store.cipher.available,
            entries=load_user_entries(user["id"]),
            titles=titles,
            difficulties=sekai_rec.DIFFICULTIES,
            count_keys=COUNT_KEYS,
            api_keys=api_key_store.list_for_user(user["id"]),
            api_key_max=api_keys_mod.MAX_KEYS_PER_USER,
            new_api_key=new_api_key,
            operator_key_set=cfg["operator_key_set"],
        )
        response = app.response_class(html)
        if new_api_key:
            # 平文を含むページをブラウザ／中間キャッシュに残さない
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.route("/")
    def index():
        user = current_user()
        if not user:
            return render_template_string(
                LOGIN_HTML, flashes=pop_flashes(),
                oauth_ready=bool(cfg["discord_client_id"]
                                 and cfg["discord_client_secret"]),
                dev_login=cfg["dev_login"], csrf=csrf_token())
        # 発行直後のリダイレクト先でのみ平文を一度だけ消費して表示。
        # 再読み込みでは消費済みなので平文は出ず、再発行もされない
        new_api_key = reveal_store.pop(
            request.args.get("issued", ""), user["id"])
        return render_index(user, new_api_key=new_api_key)

    @app.route("/api-keys", methods=["POST"])
    def issue_api_key():
        user = current_user() or abort(401)
        check_csrf()
        try:
            _record, plaintext = api_key_store.issue(
                user["id"], request.form.get("label", ""))
        except api_keys_mod.ApiKeyLimitExceeded as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        # PRG: 直接ページを返すと再読み込みでPOSTが再送され
        # キーが繰り返し発行されるため、必ずリダイレクトする。
        # 平文はcookieに載せず、短命の一度きりストア経由で
        # リダイレクト先のGETで一度だけ表示する。
        reveal_id = reveal_store.put(user["id"], plaintext)
        flash("APIキーを発行しました。この画面を離れると再表示できません。")
        return redirect(url_for("index", issued=reveal_id), code=303)

    @app.route("/api-keys/<key_id>/delete", methods=["POST"])
    def delete_api_key(key_id):
        user = current_user() or abort(401)
        check_csrf()
        if api_key_store.revoke(user["id"], key_id):
            flash("APIキーを失効させました。")
        else:
            flash("そのAPIキーは見つかりませんでした。", "error")
        return redirect(url_for("index"))

    # ---- コミュニティ・ラベリング（/labeling/ 中継） ----
    def labeling_role(user):
        """'owner' / 'member' / None を返す。API障害時は fail-closed。

        ロール確認結果はセッションに TTL キャッシュする
        （ロールを剥がされた場合は最大 TTL 分だけ遅れて失効）。
        """
        owner_id = str(cfg.get("labeling_owner_id") or "")
        if owner_id and str(user["id"]) == owner_id:
            return "owner"
        cached = session.get("labeling_role")
        now = time.time()
        if isinstance(cached, dict) and cached.get("user_id") == str(user["id"]) \
                and now - float(cached.get("checked_at") or 0) \
                < cfg["labeling_role_cache_ttl"]:
            return cached.get("role")
        role = None
        try:
            member = cfg["fetch_guild_member"](
                cfg["labeling_guild_id"], str(user["id"]),
                cfg["bot_tokens"])
        except Exception as e:
            app.logger.warning("ギルドメンバー確認に失敗: %s", e)
            member = None
        if isinstance(member, dict):
            roles = [str(r) for r in (member.get("roles") or [])]
            if str(cfg["labeling_role_id"]) in roles:
                role = "member"
        session["labeling_role"] = {
            "user_id": str(user["id"]), "role": role, "checked_at": now}
        return role

    @app.route("/labeling")
    def labeling_redirect():
        return redirect("/labeling/", code=302)

    @app.route("/labeling/csrf-token")
    def labeling_csrf_token():
        user = current_user()
        if not user:
            return {"error": "login_required"}, 401
        if labeling_role(user) is None:
            return {"error": "forbidden"}, 403
        return {"csrf_token": csrf_token()}

    @app.route("/labeling/", defaults={"path": ""},
               methods=["GET", "POST", "DELETE", "PUT", "PATCH"])
    @app.route("/labeling/<path:path>",
               methods=["GET", "POST", "DELETE", "PUT", "PATCH"])
    def labeling_proxy(path):
        """labeling-app への中継。ログイン＋鯖民ロール（またはオーナー）必須。

        権限の最終判定は labeling-app 側（署名ヘッダーの role）でも行う。
        書き込み系はセッション CSRF トークン（X-CSRF-Token）必須。
        """
        user = current_user()
        is_api = path.startswith("api/")
        if not user:
            if is_api:
                return {"error": "login_required"}, 401
            return redirect(url_for("login"))
        role = labeling_role(user)
        if role is None:
            if is_api:
                return {"error": "forbidden"}, 403
            return (
                "<!DOCTYPE html><html lang=\"ja\"><meta charset=\"utf-8\">"
                "<title>教師データ入力</title>"
                "<p>このページは Top of the SEKAI の鯖民ロール保持者"
                "向けだよ。ロールが付いたらまた来てね。</p>"
                "<p><a href=\"/\">ダッシュボードへ戻る</a></p>"), 403
        if request.method not in ("GET", "HEAD"):
            sent = request.headers.get("X-CSRF-Token", "")
            if not sent or not secrets.compare_digest(
                    sent, session.get("csrf", "")):
                return {"error": "csrf_token_invalid"}, 400
        if not cfg["labeling_app_url"]:
            return {"error": "labeling_app_unavailable"}, 503
        target_path = "/" + urllib.parse.quote(path, safe="/")
        query = request.query_string.decode("utf-8", "replace")
        sign_path = target_path + (("?" + query) if query else "")
        url = cfg["labeling_app_url"].rstrip("/") + sign_path
        headers = labeling_headers(request.method, sign_path, user, role)
        headers["X-Forwarded-Prefix"] = "/labeling"
        if request.content_type:
            headers["Content-Type"] = request.content_type
        body = request.get_data() if request.method not in ("GET", "HEAD") else None
        req = urllib.request.Request(
            url, data=body, headers=headers, method=request.method)
        # リプレイ計測（オーナー）は長くかかるため余裕を持たせる
        timeout = 900 if path.startswith("api/evaluate/replay") else 60
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                status = resp.status
                content_type = resp.headers.get("Content-Type")
                upstream_cache = resp.headers.get("Cache-Control")
        except urllib.error.HTTPError as e:
            data = e.read()
            status = e.code
            content_type = e.headers.get("Content-Type") if e.headers else None
            upstream_cache = None
        except Exception as e:
            app.logger.warning("labeling-app 中継に失敗: %s", e)
            return {"error": "labeling_app_unavailable"}, 502
        response = app.response_class(data, status=status)
        if content_type:
            response.headers["Content-Type"] = content_type
        # 画像・サムネイルは上流のキャッシュ指示を通す
        # （全部 no-store にすると一覧再描画のたび全サムネイル再取得になる）
        if (upstream_cache and request.method == "GET" and path.startswith(
                ("thumbs/", "medium/", "images/"))):
            response.headers["Cache-Control"] = upstream_cache
        else:
            response.headers["Cache-Control"] = "private, no-store"
        return response

    # ---- 直撮りアンカー検出あそび場（/playground/ 中継） ----
    # 認証なしで公開する試作。転送先は botnet 内の anchor-playground
    # のみで、配下の既知ルートだけを通す。Cookie / Authorization 等の
    # 認証系ヘッダーは転送しない（公開アプリにセッションを渡さない）。
    _playground_allowed = re.compile(
        r"^(|api/models|api/infer|api/submit|healthz|static/[\w.-]+)$")

    def _playground_client_ip():
        # Tunnel 経由では Cloudflare が付ける CF-Connecting-IP が実 IP。
        # 無ければ X-Forwarded-For 先頭、最後に接続元を使う。
        # 形式が IP として妥当なものだけを通す。
        candidates = [
            request.headers.get("CF-Connecting-IP", ""),
            request.headers.get("X-Forwarded-For", "").split(",")[0],
            request.remote_addr or "",
        ]
        for raw in candidates:
            raw = raw.strip()
            if not raw:
                continue
            try:
                return str(ipaddress.ip_address(raw))
            except ValueError:
                continue
        return ""

    @app.route("/playground")
    def playground_redirect():
        return redirect("/playground/", code=302)

    @app.route("/playground/", defaults={"path": ""},
               methods=["GET", "POST"])
    @app.route("/playground/<path:path>", methods=["GET", "POST"])
    def playground_proxy(path):
        """anchor-playground への認証なし中継（既知ルートのみ）。"""
        if not _playground_allowed.match(path):
            return {"error": "not_found"}, 404
        if request.method == "POST" and path not in (
                "api/infer", "api/submit"):
            return {"error": "method_not_allowed"}, 405
        if not cfg.get("playground_app_url"):
            return {"error": "playground_unavailable"}, 503
        max_body = cfg.get("playground_max_body_bytes", 13 * 1024 * 1024)
        if request.content_length is not None \
                and request.content_length > max_body:
            return {"error": "payload_too_large"}, 413
        target_path = "/" + urllib.parse.quote(path, safe="/")
        query = request.query_string.decode("utf-8", "replace")
        url = cfg["playground_app_url"].rstrip("/") + target_path \
            + (("?" + query) if query else "")
        headers = {"X-Forwarded-Prefix": "/playground"}
        client_ip = _playground_client_ip()
        if client_ip:
            headers["X-Playground-Client-IP"] = client_ip
        if request.content_type:
            headers["Content-Type"] = request.content_type
        if request.headers.get("Accept"):
            headers["Accept"] = request.headers["Accept"]
        body = request.get_data() if request.method == "POST" else None
        if body is not None and len(body) > max_body:
            return {"error": "payload_too_large"}, 413
        req = urllib.request.Request(
            url, data=body, headers=headers, method=request.method)
        # 推論待ち行列＋2モデル比較でも収まる余裕
        timeout = 60 if path in ("api/infer", "api/submit") else 15
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                status = resp.status
                content_type = resp.headers.get("Content-Type")
                upstream_cache = resp.headers.get("Cache-Control")
        except urllib.error.HTTPError as e:
            data = e.read()
            status = e.code
            content_type = e.headers.get("Content-Type") if e.headers else None
            upstream_cache = None
        except Exception as e:
            app.logger.warning("anchor-playground 中継に失敗: %s", e)
            return {"error": "playground_unavailable"}, 502
        response = app.response_class(data, status=status)
        if content_type:
            response.headers["Content-Type"] = content_type
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if upstream_cache and request.method == "GET" \
                and path.startswith("static/"):
            response.headers["Cache-Control"] = upstream_cache
        else:
            response.headers["Cache-Control"] = "no-store"
        return response

    # ---- 夜間検証レポート（/nightly/ 静的サイト） ----
    def nightly_response(response):
        # 集計HTMLは人によって表示が変わらないのでログインなしで公開する。
        # ただし検索エンジンには載せない。生成済みHTMLにも効くよう、
        # metaタグではなく応答ヘッダーで付ける。
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["Cache-Control"] = "public, max-age=300"
        return response

    @app.route("/nightly")
    def nightly_redirect():
        return nightly_response(redirect("/nightly/", code=302))

    @app.route("/nightly/", defaults={"path": ""})
    @app.route("/nightly/<path:path>")
    def nightly_site(path):
        """夜間検証レポートの静的HTMLをログインなしで配信する。

        生成物は labeling-app の nightly_report_site.py が
        nightly_site_dir へ出す集計HTMLのみで、ここでは .html 以外を
        配信せず、nightly_site_dir の外も出さない。
        dashboard本体や /labeling/ の認証は変えない。
        """
        site_dir = Path(cfg["nightly_site_dir"]).resolve()
        rel = path or "index.html"
        if rel.endswith("/"):
            rel += "index.html"
        target = (site_dir / rel).resolve()
        if (target.suffix != ".html"
                or site_dir not in target.parents
                or not target.is_file()):
            return nightly_response(app.response_class(
                "<!DOCTYPE html><html lang=\"ja\"><meta charset=\"utf-8\">"
                "<title>夜間検証レポート</title>"
                "<p>まだレポートが生成されていないよ。"
                "夜間検証のあとにまた来てね。</p>"
                "<p><a href=\"/nightly/\">レポート一覧へ</a></p>",
                status=404, mimetype="text/html; charset=utf-8"))
        return nightly_response(
            send_file(target, mimetype="text/html; charset=utf-8"))

    @app.route("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.route("/token", methods=["POST"])
    def save_token():
        user = current_user() or abort(401)
        check_csrf()
        token = request.form.get("token", "").strip()
        if not token:
            flash("トークンが空です。", "error")
        elif not store.cipher.available:
            flash("サーバー側の暗号化鍵が未設定のため、トークンを保存できません。"
                  "管理者に連絡してください。", "error")
        else:
            store.set_token(user["id"], token)
            flash("SEKAI rec 連携トークンを保存しました。"
                  "正しいかどうかは初回送信時に確認されます。")
        return redirect(url_for("index"))

    @app.route("/token/delete", methods=["POST"])
    def delete_token():
        user = current_user() or abort(401)
        check_csrf()
        store.delete_token(user["id"])
        flash("SEKAI rec 連携トークンを削除しました。")
        return redirect(url_for("index"))

    @app.route("/entries/<path:key>/image")
    def entry_image(key):
        user = current_user() or abort(401)
        entry = find_user_entry(user["id"], key)
        if not entry or not entry.get("image_name"):
            abort(404)
        image_name = entry["image_name"]
        if image_name != Path(image_name).name:
            abort(404)
        path = cfg["images_dir"] / image_name
        if not path.is_file():
            abort(404)
        return send_file(path)

    @app.route("/entries/<path:key>/name-image/<int:player_index>")
    def entry_name_image(key, player_index):
        """マルチの名前切り抜き画像。本人のエントリの分だけ返す。"""
        user = current_user() or abort(401)
        entry = find_user_entry(user["id"], key)
        if not entry or not (0 <= player_index < len(entry["players"])):
            abort(404)
        encoded = entry["players"][player_index].get("name_image_base64")
        if not encoded:
            abort(404)
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            abort(404)
        response = app.response_class(data, mimetype="image/png")
        response.headers["Cache-Control"] = "private, max-age=3600"
        return response

    def locked(entry):
        state = entry.get("state") or {}
        return state.get("status") == "sent" and state.get("sent_saved")

    @app.route("/entries/<path:key>/confirm-correct", methods=["POST"])
    def confirm_correct(key):
        user = current_user() or abort(401)
        check_csrf()
        entry = find_user_entry(user["id"], key) or abort(404)
        if locked(entry):
            flash("送信済み（記録更新）のため変更できません。", "error")
            return redirect(url_for("index"))
        if not _values_complete(entry):
            flash("認識結果に不足があるため、そのままでは確定できません。"
                  "「認識できていません」から修正してください。", "error")
            return redirect(url_for("index"))
        sync_status = write_label(
            entry, entry["song_title"], entry["players"],
            entry.get("label_source") if entry.get("has_label")
            else "ocr-confirmed", user=user,
            chart_type=entry.get("chart_type"))
        flash_sync_result(sync_status, "確定しました。")
        store.upsert_entry_state(key, user["id"], status="confirmed",
                                 last_error=None)
        return redirect(url_for("confirm_page", key=key))

    @app.route("/entries/<path:key>/correct", methods=["POST"])
    def correct(key):
        user = current_user() or abort(401)
        check_csrf()
        entry = find_user_entry(user["id"], key) or abort(404)
        if locked(entry):
            flash("送信済み（記録更新）のため修正できません。", "error")
            return redirect(url_for("index"))
        parsed, error = _parse_correction_form(request.form, entry)
        if error:
            flash(error, "error")
            return redirect(url_for("index"))
        sync_status = write_label(entry, parsed["song_title"],
                                  parsed["players"], "manual", user=user,
                                  chart_type=parsed.get("chart_type"))
        flash_sync_result(sync_status, "修正を保存しました。")
        store.upsert_entry_state(
            key, user["id"], status="confirmed",
            corrected_json=json.dumps(parsed, ensure_ascii=False),
            last_error=None)
        return redirect(url_for("confirm_page", key=key))

    @app.route("/entries/<path:key>/not-result", methods=["POST"])
    def not_result(key):
        user = current_user() or abort(401)
        check_csrf()
        entry = find_user_entry(user["id"], key) or abort(404)
        if locked(entry):
            flash("送信済み（記録更新）のため変更できません。", "error")
            return redirect(url_for("index"))
        discard_image(entry, user=user)
        store.upsert_entry_state(key, user["id"], status="not_result")
        flash("リザルトではないものとして一覧から外しました。")
        return redirect(url_for("index"))

    @app.route("/entries/<path:key>/confirm")
    def confirm_page(key):
        user = current_user() or abort(401)
        entry = find_user_entry(user["id"], key) or abort(404)
        return render_template_string(
            CONFIRM_HTML, user=user, flashes=pop_flashes(), csrf=csrf_token(),
            entry=entry, has_token=store.has_token(user["id"]),
            count_keys=COUNT_KEYS)
    @app.route("/entries/<path:key>/send", methods=["POST"])
    def send(key):
        user = current_user() or abort(401)
        check_csrf()
        entry = find_user_entry(user["id"], key) or abort(404)
        try:
            player_index = int(request.form.get("player_index", "0"))
        except ValueError:
            player_index = 0
        result = perform_send(user["id"], entry, player_index)
        flash(result["message"],
              "error" if not result["ok"] or result["problems"] else "info")
        if result.get("redirect_confirm"):
            return redirect(url_for("confirm_page", key=key))
        return redirect(url_for("index"))

    # ---- 内部API（bot / bot-mini の送信ボタン用） ----
