"""Discord OAuth2（identify）と、過去投稿の投稿者特定のためのAPI呼び出し。"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = os.environ.get("DISCORD_API_BASE", "https://discord.com/api/v10")
USER_AGENT = "DiscordBot (https://github.com/wamom-question/NENELoBo, 1.0)"


def _request(method, url, *, headers=None, data=None, timeout=10):
    req = urllib.request.Request(
        url,
        data=data,
        headers={"User-Agent": USER_AGENT, **(headers or {})},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw) if raw else None
        except ValueError:
            return e.code, raw[:200]
    except Exception as e:
        return None, str(e)[:200]


def authorize_url(client_id, redirect_uri, state):
    params = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "identify",
        "state": state,
    })
    return f"https://discord.com/oauth2/authorize?{params}"


def exchange_code(client_id, client_secret, code, redirect_uri):
    """認可コードをアクセストークンに交換する。失敗時は None。"""
    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
    }).encode("utf-8")
    status, body = _request(
        "POST",
        f"{API_BASE}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=data,
    )
    if status != 200 or not isinstance(body, dict):
        return None
    return body.get("access_token")


def fetch_current_user(access_token):
    status, body = _request(
        "GET",
        f"{API_BASE}/users/@me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if status != 200 or not isinstance(body, dict) or not body.get("id"):
        return None
    return body


def fetch_message_author(channel_id, message_id, bot_tokens):
    """メッセージの投稿者を特定する。

    bot の返信メッセージの場合は referenced_message（元の投稿）の投稿者を、
    元投稿そのものの場合はその投稿者を返す。
    戻り値: {author_id, posted_at, guild_id} または None（取得できない）。
    bot_tokens は順に試す（bot 本体 → bot-mini）。
    """
    for token in bot_tokens:
        if not token:
            continue
        for attempt in range(2):
            status, body = _request(
                "GET",
                f"{API_BASE}/channels/{channel_id}/messages/{message_id}",
                headers={"Authorization": f"Bot {token}"},
            )
            if status == 429 and attempt == 0 and isinstance(body, dict):
                wait = float(body.get("retry_after", 1) or 1)
                time.sleep(min(wait, 5))
                continue
            break
        if status != 200 or not isinstance(body, dict):
            continue
        ref = body.get("referenced_message")
        source = ref if isinstance(ref, dict) and ref.get("author") else body
        author = source.get("author") or {}
        if author.get("bot"):
            # 返信参照が取れず bot 自身のメッセージしか見えない場合は帰属不明
            continue
        return {
            "author_id": str(author["id"]) if author.get("id") else None,
            "posted_at": source.get("timestamp"),
            "guild_id": str(body["guild_id"]) if body.get("guild_id") else None,
        }
    return None


def fetch_guild_member(guild_id, user_id, bot_tokens):
    """ギルドメンバー情報を Bot トークンで引く。

    戻り値: メンバー dict（roles を含む）/ None（メンバーでない・
    取得失敗）。呼び出し側は None を fail-closed で扱うこと。
    bot_tokens は順に試す（bot 本体 → bot-mini）。
    """
    for token in bot_tokens:
        if not token:
            continue
        for attempt in range(2):
            status, body = _request(
                "GET",
                f"{API_BASE}/guilds/{guild_id}/members/{user_id}",
                headers={"Authorization": f"Bot {token}"},
            )
            if status == 429 and attempt == 0 and isinstance(body, dict):
                wait = float(body.get("retry_after", 1) or 1)
                time.sleep(min(wait, 5))
                continue
            break
        if status == 200 and isinstance(body, dict):
            return body
        if status == 404:
            # メンバーでないことが確定。他トークンでも同じ
            return None
    return None
