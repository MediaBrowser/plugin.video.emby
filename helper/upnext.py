import base64
import json
import math
import re
from urllib.parse import urlencode

import xbmc

from helper import utils


ADDON_ENABLED = ("System.AddonIsEnabled(service.upnext) + "
                 "System.AddonIsEnabled(plugin.video.emby-next-gen)")
ART_TEMPLATE = "http://127.0.0.1:57342/picture/{}/p-{}-0-{}-{}--mime.{}"
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$")
EMBY_ITEM_ID = re.compile(r"[0-9]{1,20}")
ART_TAG_PATTERN = re.compile(r"[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)*")

def play_url(server_id, item_id, handoff):
    return "plugin://plugin.video.emby-next-gen/?" + urlencode({
        "mode": "play", "server": server_id, "item": item_id, "upnext": handoff,
    })


def dispatch(playing_item, handoff, publish):
    session_data = playing_item['EmbySessionData']
    server = playing_item['EmbyServer']
    if (playing_item['KodiType'] != "episode" or not server or not session_data.get("ItemId")
            or utils.enableSkipCredits or not xbmc.getCondVisibility(ADDON_ENABLED)):
        return

    runtime = session_data.get('RunTimeTicks')
    credits = playing_item['CreditsPositionTicks']
    if _notification_offset(runtime, credits) is not None:
        utils.start_thread(send_upnext, (server, session_data['ItemId'], runtime, credits,
                                         handoff, publish))


def send_upnext(server, item_id, runtime_ticks, credits_ticks, handoff, publish):
    try:
        return _send_upnext(server, item_id, runtime_ticks, credits_ticks, handoff, publish)
    except Exception:
        xbmc.log("EMBY.helper.upnext: Up Next integration failed", 2)
        return False


def _send_upnext(server, item_id, runtime_ticks, credits_ticks, handoff, publish):
    offset = _notification_offset(runtime_ticks, credits_ticks)
    if offset is None:
        return False

    current = server.API.get_Item(item_id, ("Episode",), True, False, True)

    if (current.get("Type") != "Episode" or not _valid_identifier(current.get("SeriesId"))
            or str(current.get("Id")) != str(item_id)):
        return False

    episodes = server.API.get_Episodes(current["SeriesId"], current["Id"])
    following = _following_episode(episodes, current.get("Id"))

    if not following:
        return False

    server_id = server.ServerData["ServerId"]
    following_id = following.get("Id", "")

    if not _valid_identifier(server_id) or not EMBY_ITEM_ID.fullmatch(str(following_id)):
        return False

    payload = {
        "current_episode": _episode_info(current, server_id),
        "next_episode": _episode_info(following, server_id),
        "play_url": play_url(server_id, following_id, handoff),
        "notification_offset": offset,
    }

    encoded_payload = base64.b64encode(
        json.dumps(payload).encode("utf-8")
    ).decode("ascii")
    return publish(
        str(server_id), str(following_id),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "JSONRPC.NotifyAll",
                "params": {
                    "sender": "plugin.service.emby-next-gen.SIGNAL",
                    "message": "upnext_data",
                    "data": [encoded_payload],
                },
            }
        ),
    )


def _following_episode(episodes, current_id):
    current_found = False

    for item in episodes:
        if current_found:
            return item

        if str(item.get("Id")) == str(current_id):
            current_found = True

    return None


def _episode_info(item, server_id):
    user_data = item.get("UserData")

    if not isinstance(user_data, dict):
        user_data = {}

    return {
        "episodeid": item.get("Id", ""),
        "tvshowid": item.get("SeriesId", ""),
        "title": _text(item.get("Name")),
        "art": _art(item, server_id),
        "season": _integer(item.get("ParentIndexNumber")),
        "episode": _integer(item.get("IndexNumber")),
        "showtitle": _text(item.get("SeriesName")),
        "plot": _text(item.get("Overview")),
        "playcount": _integer(user_data.get("PlayCount")),
        "rating": _number(item.get("CommunityRating")),
        "firstaired": _text(item.get("PremiereDate")),
        "runtime": _runtime(item.get("RunTimeTicks")),
    }


def _art(item, server_id):
    art = {
        "thumb": "",
        "tvshow.clearart": "",
        "tvshow.clearlogo": "",
        "tvshow.fanart": "",
        "tvshow.landscape": "",
        "tvshow.poster": "",
    }
    image_tags = item.get("ImageTags")

    if not isinstance(image_tags, dict):
        image_tags = {}

    if _valid_tag(image_tags.get("Primary")):
        art["thumb"] = _picture(server_id, item.get("Id"), "p", image_tags["Primary"])
    elif _valid_tag(image_tags.get("Thumb")):
        art["thumb"] = _picture(server_id, item.get("Id"), "t", image_tags["Thumb"])

    inherited_art = (
        ("tvshow.clearart", "ParentArtItemId", "ParentArtImageTag", "a"),
        ("tvshow.clearlogo", "ParentLogoItemId", "ParentLogoImageTag", "l"),
        ("tvshow.landscape", "ParentThumbItemId", "ParentThumbImageTag", "t"),
        ("tvshow.poster", "SeriesId", "SeriesPrimaryImageTag", "p"),
    )

    for art_key, item_key, tag_key, art_kind in inherited_art:
        tag = item.get(tag_key)

        if _valid_tag(tag):
            art[art_key] = _picture(server_id, item.get(item_key), art_kind, tag)

    backdrop_tags = item.get("ParentBackdropImageTags")

    if isinstance(backdrop_tags, (list, tuple)) and backdrop_tags:
        if _valid_tag(backdrop_tags[0]):
            art["tvshow.fanart"] = _picture(
                server_id,
                item.get("ParentBackdropItemId"),
                "B",
                backdrop_tags[0],
            )

    return art


def _picture(server_id, item_id, art_kind, image_tag):
    if (
        not _valid_identifier(server_id)
        or not _valid_identifier(item_id)
        or art_kind not in ("p", "a", "l", "t", "B")
        or not isinstance(image_tag, str)
        or not ART_TAG_PATTERN.fullmatch(image_tag)
    ):
        return ""

    return ART_TEMPLATE.format(server_id, item_id, art_kind, image_tag,
                               "png" if art_kind in ("a", "l") else "jpg")


def _valid_identifier(value):
    return isinstance(value, (str, int)) and bool(IDENTIFIER_PATTERN.fullmatch(str(value)))


def _valid_tag(value):
    return bool(value and value != "None")


def _text(value):
    return value if isinstance(value, str) else ""


def _number(value):
    if isinstance(value, bool):
        return 0

    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0

    if not math.isfinite(value):
        return 0

    if value.is_integer():
        return int(value)

    return value


def _integer(value):
    return int(_number(value))


def _runtime(runtime_ticks):
    runtime_ticks = _number(runtime_ticks)

    if runtime_ticks <= 0:
        return 0

    return int(runtime_ticks / 10_000_000)


def _notification_offset(runtime_ticks, credits_ticks):
    runtime_ticks = _number(runtime_ticks)
    credits_ticks = _number(credits_ticks)

    if runtime_ticks <= 0 or credits_ticks <= 0 or credits_ticks >= runtime_ticks:
        return None

    # Up Next truncates seconds to int; round up so it never opens before credits.
    seconds = math.ceil(credits_ticks / 10_000_000)
    return seconds if seconds * 10_000_000 < runtime_ticks else None
