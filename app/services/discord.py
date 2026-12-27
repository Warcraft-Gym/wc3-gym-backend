"""The Discord calls and the guild membership behind a login.

The login trades Discord's authorization code for a token that only
identifies the account (`identify` scope), once; the bot reads the guild. Membership is all the
guild decides: app.services.admins says who administers the site.
"""

import base64
import logging
import os
from collections import Counter
from pathlib import Path
from time import monotonic, sleep
from typing import Any

import requests

from app.core.exceptions import ApiError
from app.models.discord_role_binding import GuildRole

logger = logging.getLogger(__name__)

API_URL = "https://discord.com/api/v10"

# Seconds a Discord call can hold the thread before it fails.
REQUEST_TIMEOUT = 10
# The longest a channel call waits out a rate limit before it gives up.
RETRY_WAIT_LIMIT = 5.0
# Seconds a guild membership answer, or the whole member list, is reused before the bot asks again.
ROLE_TTL = 60.0
# Minutes a thread stays in the channel list after its last message: a week,
# Discord's longest; a new message brings an archived thread back.
THREAD_ARCHIVE_MINUTES = 10080
# The longest name Discord takes for a thread.
THREAD_NAME_LIMIT = 100
# What a read of the guild that Discord did not answer tells the admin.
GUILD_SILENT = "Discord did not answer. Try again in a minute."

# One connection pool for every Discord call, so a call pays no new TCP handshake.
_session = requests.Session()
# discord id -> (monotonic expiry, role)
_roles: dict[str, tuple[float, str]] = {}
# application id -> emoji id by name, filled only by a successful read
_emojis: dict[str, dict[str, str]] = {}
# (monotonic expiry, every guild member) of the last full listing
_member_list: tuple[float, list[dict[str, Any]]] | None = None


def _user_get(access_token: str, path: str) -> requests.Response:
    return _session.get(
        f"{API_URL}{path}",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=REQUEST_TIMEOUT,
    )


def exchange_code(code: str, redirect_uri: str) -> str:
    """The account's access token for the authorization code Discord sent back."""
    response = _session.post(
        f"{API_URL}/oauth2/token",
        auth=(
            os.environ["DISCORD_APPLICATION_ID"],
            os.environ["DISCORD_CLIENT_SECRET"],
        ),
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return str(response.json()["access_token"])


def identify(access_token: str) -> dict[str, Any]:
    """The Discord account behind that access token."""
    response = _user_get(access_token, "/users/@me")
    if not response.ok:
        raise ApiError(502, {"error": "Discord refused the login"})
    return dict(response.json())


def avatar_url(account: dict[str, Any]) -> str | None:
    """The account's avatar image, or None when it has the default one."""
    avatar = account.get("avatar")
    if not avatar:
        return None
    return f"https://cdn.discordapp.com/avatars/{account['id']}/{avatar}.png"


def _bot_call(method: str, url: str, **kwargs: Any) -> requests.Response:  # noqa: ANN401  # requests' own keywords
    """One call as the bot. A rate limit names its wait, and one wait is
    enough at the pace the bot keeps; a second 429 is the caller's answer."""
    response = _session.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
    if response.status_code == 429:
        wait = float(response.json().get("retry_after", RETRY_WAIT_LIMIT))
        sleep(min(wait, RETRY_WAIT_LIMIT))
        response = _session.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
    return response


def _bot_get(path: str) -> requests.Response | None:
    """A guild read as the bot; None with no bot token or when Discord is unreachable."""
    headers = _bot_headers()
    if not headers:
        return None
    try:
        return _bot_call("GET", f"{API_URL}{path}", headers=headers)
    except requests.RequestException as error:
        logger.warning("Discord read failed for %s: %s", path, error)
        return None


def role_for(discord_id: str) -> str:
    """The account's role as the bot sees it: "member", or "guest" outside the guild."""
    # ponytail: per-process cache; a guild join or leave shows after up to ROLE_TTL seconds
    cached = _roles.get(discord_id)
    if cached and cached[0] > monotonic():
        return cached[1]
    guild_id = os.getenv("DISCORD_GUILD_ID", "")
    member = _bot_get(f"/guilds/{guild_id}/members/{discord_id}")
    if member is not None and member.status_code == 404:
        # A guest logs in and sees the public pages; the routes of a player refuse it.
        role = "guest"
    elif member is None or not member.ok:
        raise ApiError(502, {"error": "Discord refused the membership check"})
    else:
        role = "member"
    _roles[discord_id] = (monotonic() + ROLE_TTL, role)
    return role


def _bot_headers() -> dict[str, str] | None:
    """The bot's authorization, or None when no bot token is configured."""
    token = os.getenv("DISCORD_BOT_TOKEN")
    return {"Authorization": f"Bot {token}"} if token else None


def connected() -> bool:
    """Whether a bot token is configured, so the guild can be read at all."""
    return _bot_headers() is not None


def set_role(discord_id: str, role_id: str, grant: bool) -> bool:
    """Grant or revoke a guild role, and say whether Discord took it.

    Discord refusing it is a warning, not a failure: the role sync logs it and
    goes on, and a member's own switch answers that it did not go through.
    """
    headers = _bot_headers()
    if not headers or not role_id:
        return False
    guild_id = os.getenv("DISCORD_GUILD_ID", "")
    method = "PUT" if grant else "DELETE"
    url = f"{API_URL}/guilds/{guild_id}/members/{discord_id}/roles/{role_id}"
    try:
        response = _bot_call(method, url, headers=headers)
    except requests.RequestException as error:
        logger.warning("Discord role write failed for %s: %s", discord_id, error)
        return False
    if not response.ok:
        logger.warning(
            "Discord refused the role write for %s: %s",
            discord_id,
            response.status_code,
        )
    else:
        _note_role(discord_id, role_id, grant)
    return response.ok


def _note_role(discord_id: str, role_id: str, grant: bool) -> None:
    """Keep the cached member list true after a role write that went through."""
    if _member_list is None:
        return
    for member in _member_list[1]:
        if member["user"]["id"] != discord_id:
            continue
        roles = member.setdefault("roles", [])
        if grant and role_id not in roles:
            roles.append(role_id)
        elif not grant and role_id in roles:
            roles.remove(role_id)
        return


def guild_member_list() -> list[dict[str, Any]] | None:
    """Every guild member, paged; None when the guild has no answer.

    One paged listing instead of one read per account, reused for ROLE_TTL
    seconds so the reads of one page share it. Needs the Server Members
    intent on the bot.
    """
    global _member_list
    # shortcut: per-process cache like role_for, so each instance reads its own list; share it if 429s come back
    if _member_list is not None and _member_list[0] > monotonic():
        return _member_list[1]
    guild_id = os.getenv("DISCORD_GUILD_ID", "")
    members: list[dict[str, Any]] = []
    after = "0"
    while True:
        response = _bot_get(f"/guilds/{guild_id}/members?limit=1000&after={after}")
        if response is None or not response.ok:
            if response is not None:
                logger.warning(
                    "Discord refused the member list: %s", response.status_code
                )
            return None
        page = response.json()
        members += page
        if len(page) < 1000:
            _member_list = (monotonic() + ROLE_TTL, members)
            return members
        after = page[-1]["user"]["id"]


def member_name(member: dict[str, Any]) -> str:
    """The name a guild member goes by in the guild."""
    user = member.get("user", {})
    return str(
        member.get("nick")
        or user.get("global_name")
        or user.get("username")
        or user.get("id", "")
    )


def guild_members() -> dict[str, set[str]] | None:
    """The roles every guild member holds, by account id; None when the guild has no answer."""
    members = guild_member_list()
    if members is None:
        return None
    return {member["user"]["id"]: set(member.get("roles", [])) for member in members}


def guild_roles() -> list[GuildRole]:
    """Every guild role but @everyone, highest first; empty when the guild has no answer.

    A role is manageable when it sits below the bot's own highest role and
    Discord does not manage it itself, which is exactly what the bot can grant.
    When the bot's own roles cannot be read, the answer is 502, never a list
    that shows every role out of reach.
    """
    guild_id = os.getenv("DISCORD_GUILD_ID", "")
    response = _bot_get(f"/guilds/{guild_id}/roles")
    if response is None or not response.ok:
        return []
    roles = [role for role in response.json() if role["id"] != guild_id]
    positions = {role["id"]: role["position"] for role in roles}
    members = guild_members() or {}
    # The bot is a member like any other; its own id comes from /users/@me
    me = _bot_get("/users/@me")
    bot_id = me.json().get("id", "") if me is not None and me.ok else ""
    held = members.get(bot_id)
    if held is None:
        bot = _bot_get(f"/guilds/{guild_id}/members/{bot_id}") if bot_id else None
        if bot is None or not bot.ok:
            raise ApiError(502, {"error": GUILD_SILENT})
        held = set(bot.json().get("roles", []))
    top = max((positions.get(role_id, 0) for role_id in held), default=0)
    counts = Counter(
        role_id for roles_held in members.values() for role_id in roles_held
    )
    return sorted(
        (
            GuildRole(
                id=role["id"],
                name=role["name"],
                color=f"#{role['color']:06x}" if role.get("color") else None,
                position=role["position"],
                members=counts[role["id"]],
                manageable=role["position"] < top and not role.get("managed", False),
            )
            for role in roles
        ),
        key=lambda role: role.position,
        reverse=True,
    )


def member_roles(discord_id: str) -> set[str] | None:
    """The guild roles that account holds, or None when the guild has no answer.

    None is the answer with no bot token, for an account outside the guild,
    and for a refused read: the caller leaves that account alone.
    """
    guild_id = os.getenv("DISCORD_GUILD_ID", "")
    response = _bot_get(f"/guilds/{guild_id}/members/{discord_id}")
    if response is None or response.status_code == 404:
        return None
    if not response.ok:
        logger.warning(
            "Discord refused the member read for %s: %s",
            discord_id,
            response.status_code,
        )
        return None
    return set(response.json().get("roles", []))


# Interaction replies. The interaction token is the authorization; no bot token is needed.
def _interaction_call(
    method: str,
    application_id: str,
    token: str,
    path: str,
    message: dict[str, Any] | None,
) -> None:
    url = f"{API_URL}/webhooks/{application_id}/{token}{path}"
    try:
        response = _session.request(method, url, json=message, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as error:
        logger.warning("Discord interaction call failed for %s: %s", path, error)
        return
    if not response.ok:
        logger.warning(
            "Discord refused the interaction call %s: %s", path, response.status_code
        )


def edit_reply(application_id: str, token: str, message: dict[str, Any]) -> None:
    """Replace the deferred reply the adapter sent, private as it was."""
    _interaction_call("PATCH", application_id, token, "/messages/@original", message)


def _channel_call(
    method: str, path: str, message: dict[str, Any] | None
) -> requests.Response | None:
    """A call on a channel as the bot. None with no bot token, or when Discord
    is unreachable or refuses it."""
    headers = _bot_headers()
    if not headers:
        return None
    try:
        response = _bot_call(
            method, f"{API_URL}/channels/{path}", headers=headers, json=message
        )
    except requests.RequestException as error:
        logger.warning("Discord channel call failed for %s: %s", path, error)
        return None
    if not response.ok:
        logger.warning(
            "Discord refused the channel call %s: %s", path, response.status_code
        )
        return None
    return response


def post_to_channel(channel_id: str, message: dict[str, Any]) -> str | None:
    """Post a message in a channel as the bot. The id of the message, or None
    when it did not go out."""
    response = _channel_call("POST", f"{channel_id}/messages", message)
    return str(response.json()["id"]) if response else None


def start_thread(channel_id: str, message_id: str, name: str) -> str | None:
    """Open a public thread under a message in a channel, which the channel
    lists under its name. The id of the thread, which Discord gives the
    message's own, or None when it did not open."""
    response = _channel_call(
        "POST",
        f"{channel_id}/messages/{message_id}/threads",
        {
            "name": name[:THREAD_NAME_LIMIT],
            "auto_archive_duration": THREAD_ARCHIVE_MINUTES,
        },
    )
    return str(response.json()["id"]) if response else None


def edit_channel_message(
    channel_id: str, message_id: str, message: dict[str, Any]
) -> None:
    """Replace a message the bot posted in a channel."""
    _channel_call("PATCH", f"{channel_id}/messages/{message_id}", message)


def delete_channel_message(channel_id: str, message_id: str) -> None:
    """Take down a message the bot posted in a channel."""
    _channel_call("DELETE", f"{channel_id}/messages/{message_id}", None)


def post_reply(
    application_id: str, token: str, channel_id: str, message: dict[str, Any]
) -> str | None:
    """Post the answer in the channel as the bot, and drop the private "thinking" reply.

    A follow-up through the interaction token cannot leave the deferred reply's
    private state (the first one edits it), so the public post uses the bot
    token. Without a bot token, or when Discord refuses the post, the answer
    stays in the private reply instead of going nowhere. The id of the channel
    post, or None when the answer stayed private.
    """
    message_id = post_to_channel(channel_id, message)
    if message_id:
        _interaction_call("DELETE", application_id, token, "/messages/@original", None)
        return message_id
    edit_reply(application_id, token, message)
    return None


def app_emojis(application_id: str) -> dict[str, str]:
    """The application's emojis by name, kept after the first successful read;
    empty until `just discord-emojis` uploads them, without an application id,
    or while Discord cannot be reached."""
    if not application_id:
        return {}
    if application_id in _emojis:
        return _emojis[application_id]
    response = _bot_get(f"/applications/{application_id}/emojis")
    if response is None or not response.ok:
        return {}
    emojis = {item["name"]: item["id"] for item in response.json()["items"]}
    _emojis[application_id] = emojis
    return emojis


def emoji_url(emoji_id: str) -> str:
    """Where Discord serves an emoji as an image."""
    return f"https://cdn.discordapp.com/emojis/{emoji_id}.png"


def upload_app_emoji(name: str, image: bytes, mime: str = "image/png") -> bool:
    """Upload one image as an application emoji under the name. An emoji that
    exists already is left as it is, and False says so: Discord cannot swap an
    emoji's image, so a new picture needs the old emoji deleted first."""
    headers = _bot_headers()
    application_id = os.getenv("DISCORD_APPLICATION_ID", "")
    if not headers or not application_id:
        raise ApiError(
            503, {"error": "DISCORD_BOT_TOKEN and DISCORD_APPLICATION_ID are needed"}
        )
    if name in app_emojis(application_id):
        return False
    encoded = base64.b64encode(image).decode()
    response = _session.request(
        "POST",
        f"{API_URL}/applications/{application_id}/emojis",
        headers=headers,
        json={"name": name, "image": f"data:{mime};base64,{encoded}"},
        timeout=REQUEST_TIMEOUT,
    )
    if not response.ok:
        raise ApiError(response.status_code, {"error": response.text})
    return True


def upload_app_emojis(folder: Path) -> list[str]:
    """Upload every PNG in the folder as an application emoji named by its
    file stem; an emoji that exists already is left as it is."""
    return [
        png.stem
        for png in sorted(folder.glob("*.png"))
        if upload_app_emoji(png.stem, png.read_bytes())
    ]


def register_guild_commands(commands: list[dict[str, Any]]) -> list[str]:
    """Replace the guild's slash commands with these; guild commands update at once."""
    headers = _bot_headers()
    application_id = os.getenv("DISCORD_APPLICATION_ID", "")
    guild_id = os.getenv("DISCORD_GUILD_ID", "")
    if not headers or not application_id or not guild_id:
        raise ApiError(
            503,
            {
                "error": "DISCORD_BOT_TOKEN, DISCORD_APPLICATION_ID and DISCORD_GUILD_ID are needed"
            },
        )
    response = _session.request(
        "PUT",
        f"{API_URL}/applications/{application_id}/guilds/{guild_id}/commands",
        headers=headers,
        json=commands,
        timeout=REQUEST_TIMEOUT,
    )
    if not response.ok:
        raise ApiError(
            502,
            {
                "error": f"Discord refused the commands: {response.status_code} {response.text}"
            },
        )
    return [command["name"] for command in response.json()]
