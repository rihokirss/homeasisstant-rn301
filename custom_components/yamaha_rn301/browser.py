"""Receiver menus, persisted list cache and Home Assistant media sources."""

import asyncio
import html
import logging
import time
import xml.etree.ElementTree as ET
from typing import NamedTuple
from urllib.parse import quote, unquote

from homeassistant.components import media_source
from homeassistant.components.media_player import BrowseMedia
from homeassistant.components.media_player.const import MediaClass, MediaType
from homeassistant.components.media_player.errors import BrowseError
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
# Polling while a NET RADIO or SERVER list is busy loading; a page takes
# about half a second, a media server waking up several seconds
LIST_BUSY_POLL_INTERVAL = 0.15
LIST_BUSY_TIMEOUT = 10
# Seconds before a Jump_Line the receiver did not act on is sent again
LIST_JUMP_RESEND = 2
# Seconds spent reading a list that was never read before showing what was
# read so far; a page of 8 takes 0.5-1 s
LIST_FIRST_VIEW_BUDGET = 2
# Lists read longer ago than this are read again in the background when
# opened, so the next view is current
LIST_REFRESH_AGE = 600
# Lists read longer ago than this are dropped from storage
LIST_STORAGE_MAX_AGE = 30 * 24 * 3600


class ListSource(NamedTuple):
    """An input whose menu is browsed through the List_Info/List_Control API."""

    tag: str
    prefix: str  # for media content IDs
    item_class: str
    item_type: str
    empty_title: str


LIST_SOURCES = {
    "Server": ListSource(
        "SERVER", "server", MediaClass.TRACK, MediaType.MUSIC, "No servers available"
    ),
    "Net Radio": ListSource(
        "NET_RADIO", "netradio", MediaClass.CHANNEL, MediaType.CHANNEL, "No stations available"
    ),
}


def _path_part(item):
    """Media ID part for a list item: its line number and, to find it again
    after the list changed, its name."""
    return f"{item['line_id']}~{quote(item['title'], safe='')}"


def _split_part(part):
    """Line number and name of a media ID part; IDs from before 1.5.2 have no name."""
    line_id, _, title = part.partition("~")
    return int(line_id[5:]), unquote(title) if title else None


class MediaBrowser:
    """Browse the active Yamaha input and optionally the HA library."""

    async def async_browse_media(self, media_content_type=None, media_content_id=None):
        library = "media_source" in self.hass.config.top_level_components
        if library and (
            self._source not in LIST_SOURCES
            or (media_content_id or "").startswith("media-source://")
        ):
            return await media_source.async_browse_media(
                self.hass,
                media_content_id,
                content_filter=lambda item: (
                    item.can_expand or (item.media_content_type or "").startswith("audio/")
                ),
            )
        result = await self._browse_receiver(media_content_type, media_content_id)
        if self._source == "Net Radio" and media_content_id in (None, "netradio_root"):
            # Keep all native folders accessible even if bookmarks fail to load.
            favorites = next(
                (item for item in result.children if item.can_expand and item.title == "My Stations"),
                None,
            )
            if favorites:
                try:
                    folder = await self._browse_receiver("folder", favorites.media_content_id)
                    result.children[:0] = [item for item in folder.children if item.can_play]
                except BrowseError as err:
                    _LOGGER.debug("Cannot show station shortcuts: %s", err)
        if library and media_content_id is None:
            result.children.append(
                BrowseMedia(
                    media_class=MediaClass.DIRECTORY,
                    media_content_id="media-source://",
                    media_content_type="folder",
                    title="Home Assistant",
                    can_play=False,
                    can_expand=True,
                )
            )
        return result

    async def _browse_receiver(self, media_content_type=None, media_content_id=None):
        """Browse the NET RADIO and SERVER menus"""
        src = LIST_SOURCES.get(self._source)
        if src is None:
            raise BrowseError(f"Browsing is not supported for source {self._source}")
        try:
            if media_content_id is None or media_content_id == f"{src.prefix}_root":
                return await self._browse_list(src, f"{src.prefix}_root")
            if media_content_id.startswith(f"{src.prefix}_all:"):
                return await self._browse_list(
                    src, media_content_id.split(":", 1)[1], show_all=True
                )
            if media_content_id.startswith(f"{src.prefix}_menu:root:"):
                return await self._browse_list(src, media_content_id)
            raise BrowseError(f"Unknown media ID {media_content_id}")
        except BrowseError:
            raise
        except HomeAssistantError as e:
            # Such as the receiver being in standby: shown in the media browser
            raise BrowseError(str(e)) from e
        except Exception as e:
            _LOGGER.exception("Error browsing %s media: %s", src.tag, e)
            raise BrowseError(f"Browsing {self._source} failed") from e

    async def _browse_list(self, src, menu_id, show_all=False):
        """Browse a NET RADIO or SERVER folder as one continuous list.

        The receiver shows 8 lines at a time and takes 0.5-1 s per page, and
        the media browser cannot load a list bit by bit. So a list that was
        never read shows what could be read in LIST_FIRST_VIEW_BUDGET seconds,
        the rest is read in the background, and "Show all" shows it whole.
        Lists are kept, also across restarts, so they open at once next time;
        old ones are read again in the background. Moving up is left to the
        media browser's own back navigation.
        """
        path = menu_id.split(":")[2:]
        key = f"{src.tag}|{':'.join(path)}"
        if show_all and self._list_task and self._list_task[0] == key:
            # The rest of this list is being read: wait for it
            await asyncio.wait([self._list_task[1]])
        await self._cancel_list_task()

        entry = self._list_cache.get(key)
        if entry is None or (show_all and not entry["listing"]["complete"]):
            async with self._list_lock:
                await self._show_list(src, path)
                listing = await self._read_list(
                    src,
                    entry["listing"] if entry else None,
                    None if show_all else LIST_FIRST_VIEW_BUDGET,
                )
            entry = self._store_list(key, listing)
        listing = entry["listing"]

        # Skip a level that holds nothing but one folder, such as YCast's
        # "My Stations" with its single "Bookmarks" category, or a media
        # server list with one server
        items = listing["items"]
        if listing["complete"] and len(items) == 1 and items[0]["attribute"] == "Container":
            only = await self._browse_list(
                src, f"{src.prefix}_menu:root:{':'.join(path + [_path_part(items[0])])}"
            )
            only.media_content_id = menu_id
            only.title = listing["menu_name"] or only.title
            return only

        children = self._create_browse_media_children(src, items, path, listing["menu_layer"])
        if not children and listing["complete"] and listing["menu_layer"] == 1:
            children.append(
                BrowseMedia(
                    media_class=MediaClass.DIRECTORY,
                    media_content_id="empty",
                    media_content_type="info",
                    title=src.empty_title,
                    can_play=False,
                    can_expand=False,
                )
            )
        if not listing["complete"]:
            children.append(
                BrowseMedia(
                    media_class=MediaClass.DIRECTORY,
                    media_content_id=f"{src.prefix}_all:{menu_id}",
                    media_content_type="folder",
                    title=f"⬇️ Show all {listing['max_line']}",
                    can_play=False,
                    can_expand=True,
                )
            )

        result = BrowseMedia(
            media_class=MediaClass.DIRECTORY,
            media_content_id=f"{src.prefix}_all:{menu_id}" if show_all else menu_id,
            media_content_type="folder",
            title=listing["menu_name"] or self._source,
            can_play=False,
            can_expand=True,
            children=children,
        )
        # Started last: the task may run eagerly up to its first wait
        if not listing["complete"] or time.time() - entry["time"] > LIST_REFRESH_AGE:
            self._start_list_task(src, key, path)
        return result

    async def _read_list(self, src, listing=None, budget=None):
        """Read the list the receiver shows, continuing listing if it was read in part.

        Stops after budget seconds, or at the end when budget is None. The
        listing is updated page by page, so a read that is cancelled keeps
        what it read.
        """
        parsed = self._parse_list_info(await self._wait_for_list(src))
        if listing is None or listing["max_line"] != parsed["max_line"]:
            listing = {
                "menu_name": parsed["menu_name"],
                "menu_layer": parsed["menu_layer"],
                "max_line": parsed["max_line"],
                "items": [],
                "next_line": 1,
                "complete": False,
            }
        deadline = None if budget is None else time.monotonic() + budget
        line = listing["next_line"]
        while line <= parsed["max_line"]:
            if deadline is not None and listing["items"] and time.monotonic() >= deadline:
                break
            shown_start = (parsed["current_line"] - 1) // 8 * 8 + 1
            if not shown_start <= line < shown_start + 8:
                parsed = await self._jump_to_line(src, line)
                continue
            listing["items"].extend(
                item for item in parsed["items"] if int(item["line_id"][5:]) >= line
            )
            line = shown_start + 8
            listing["next_line"] = line
        listing["complete"] = line > parsed["max_line"]
        return listing

    def _store_list(self, key, listing):
        """Keep a listing for browsing and save it for after a restart."""
        entry = self._list_cache[key] = {"time": time.time(), "listing": listing}
        if self._list_store is not None:
            self._list_store.async_delay_save(lambda: self._list_cache, 10)
        return entry

    def _start_list_task(self, src, key, path):
        """Read the rest of a list, or all of an old one, in the background."""
        self._list_task = (
            key,
            self.hass.async_create_background_task(
                self._read_list_in_background(src, key, path), f"{DOMAIN} read {key}"
            ),
        )

    async def _read_list_in_background(self, src, key, path):
        entry = self._list_cache[key]
        moving = True
        try:
            async with self._list_lock:
                await self._show_list(src, path)
                # From here on the receiver stays in this list, only its page changes
                moving = False
                if entry["listing"]["complete"]:
                    # Read an old list again; it is shown until the new one is done
                    listing = await self._read_list(src)
                else:
                    listing = await self._read_list(src, entry["listing"])
            self._store_list(key, listing)
        except asyncio.CancelledError:
            if moving:
                # The receiver may have stopped anywhere on the way
                self._list_paths.pop(src.tag, None)
            if self._list_store is not None:
                self._list_store.async_delay_save(lambda: self._list_cache, 10)
            raise
        except HomeAssistantError as err:
            _LOGGER.debug("Reading %s in the background failed: %s", key, err)

    async def _cancel_list_task(self):
        """Stop a background read; the receiver's menu is needed for something else."""
        if self._list_task is not None:
            task = self._list_task[1]
            self._list_task = None
            task.cancel()
            await asyncio.wait([task])

    async def _show_list(self, src, path):
        """Make the receiver show the list at path, walking there from the root if needed."""
        parsed = self._parse_list_info(await self._wait_for_list(src))
        shown = self._list_paths.get(src.tag)
        # Walking the menu from the root is slow, so skip it when the list
        # shown is the one browsed last (e.g. right after browsing in the UI),
        # or step down when it is the parent (opening a folder in it)
        if shown == (path, parsed["menu_name"]) and parsed["menu_layer"] == len(path) + 1:
            pass
        elif (
            path and shown == (path[:-1], parsed["menu_name"]) and parsed["menu_layer"] == len(path)
        ):
            await self._select_list_line(src, path[-1])
            await asyncio.sleep(0.5)
            parsed = self._parse_list_info(await self._wait_for_list(src))
        else:
            parsed = self._parse_list_info(await self._navigate_to_list_path(src, path))
        self._list_paths[src.tag] = (path, parsed["menu_name"])

    async def _navigate_and_play(self, src, media_id):
        """Navigate to and play a NET RADIO station or SERVER track"""
        parts = media_id.split(":")
        if len(parts) < 3 or not parts[-1].startswith("Line_"):
            _LOGGER.warning("Could not extract line_id from %s", media_id)
            return

        await self._cancel_list_task()
        async with self._list_lock:
            # A stored media ID played from an automation may find the
            # receiver showing another list
            await self._show_list(src, parts[2:-1])
            await self._select_list_line(src, parts[-1])
            await asyncio.sleep(0.2)

            # Start playing
            await self._do_api_put(
                f"<{src.tag}><Play_Control><Playback>Play</Playback></Play_Control></{src.tag}>"
            )
        self._played_from[src.tag] = parts[2:-1]

    async def _radio_items(self, src, path):
        await self._show_list(src, path)
        listing = await self._read_list(src, budget=LIST_FIRST_VIEW_BUDGET)
        self._store_list(f"{src.tag}|{':'.join(path)}", listing)
        return listing["items"]

    async def _resume_station(self, title=None, *, step=0):
        """Direct_Sel works even when Play or Skip is ignored after Stop."""
        src = LIST_SOURCES["Net Radio"]
        await self._cancel_list_task()
        async with self._list_lock:
            path = []
            station = None
            if title and not step and self._played_from.get(src.tag):
                path = self._played_from[src.tag]
                items = await self._radio_items(src, path)
                station = next(
                    (i for i in items if i["attribute"] == "Item" and i["title"] == title), None
                )
            if not station:
                path = []
                items = await self._radio_items(src, path)
                for child in ("My Stations", "Bookmarks"):
                    folder = next(
                        (i for i in items if i["attribute"] == "Container" and i["title"] == child),
                        None,
                    )
                    if not folder:
                        break
                    path = [*path, _path_part(folder)]
                    items = await self._radio_items(src, path)
                stations = [i for i in items if i["attribute"] == "Item"]
                names = [i["title"] for i in stations]
                if not stations or (title and not step and title not in names):
                    raise HomeAssistantError("Select a station in Browse media first")
                index = names.index(title) if title in names else (-1 if step > 0 else 0)
                station = stations[(index + step) % len(stations)]
            status = await self._do_api_get(
                "<Main_Zone><Basic_Status>GetParam</Basic_Status></Main_Zone>"
            )
            if "<Input_Sel>NET RADIO<" in status and "<Power>On<" in status:
                await self._select_list_line(src, _path_part(station))
                self._played_from[src.tag] = path
                self._last_station = station["title"]

    async def _play_last_track(self, src):
        """Select the track that played last again, as the receiver ignores Play after Stop."""
        title = self._last_song
        folder = self._played_from.get(src.tag)
        # Tracks play on through their folder, so the track is in the folder
        # played from in Home Assistant, if that list was read whole
        entry = (
            self._list_cache.get(f"{src.tag}|{':'.join(folder)}") if folder is not None else None
        )
        line = (
            next(
                (
                    int(item["line_id"][5:])
                    for item in entry["listing"]["items"]
                    if item["title"] == title
                ),
                None,
            )
            if entry
            else None
        )
        await self._cancel_list_task()
        async with self._list_lock:
            if line is not None:
                await self._show_list(src, folder)
            else:
                # Played from the receiver: its menu still shows the folder
                # the track was selected in, unless it was moved since
                line = self._parse_list_info(await self._wait_for_list(src))["current_line"]
            # Selecting a track starts playing it
            await self._select_list_line(src, f"Line_{line}~{quote(title, safe='')}")

    def _parse_list_info(self, data):
        """Parse a List_Info response"""
        tree = ET.fromstring(data)
        menu_name = None
        menu_layer = 1
        current_line = 1
        max_line = 1
        items = []

        for node in tree[0][0]:
            if node.tag == "Menu_Name":
                menu_name = node.text
            elif node.tag == "Menu_Layer":
                menu_layer = int(node.text) if node.text else 1
            elif node.tag == "Cursor_Position":
                for cursor_node in node:
                    if cursor_node.tag == "Current_Line":
                        current_line = int(cursor_node.text) if cursor_node.text else 1
                    elif cursor_node.tag == "Max_Line":
                        max_line = int(cursor_node.text) if cursor_node.text else 1
            elif node.tag == "Current_List":
                for line in node:
                    if line.tag.startswith("Line_"):
                        txt_node = line.find("Txt")
                        attr_node = line.find("Attribute")

                        if txt_node is not None and attr_node is not None and txt_node.text:
                            items.append(
                                {
                                    "line_id": line.tag,
                                    # The receiver escapes "&" twice ("&amp;amp;")
                                    "title": html.unescape(txt_node.text),
                                    "attribute": attr_node.text,
                                }
                            )

        # Current_List holds one page of up to 8 lines, numbered Line_1..Line_8
        # on every page. Store absolute line numbers so the item can be
        # selected again from any page (see _select_list_line).
        page_start = (current_line - 1) // 8 * 8 + 1
        for item in items:
            item["line_id"] = f"Line_{page_start + int(item['line_id'][5:]) - 1}"

        return {
            "menu_name": menu_name,
            "menu_layer": menu_layer,
            "current_line": current_line,
            "max_line": max_line,
            "items": items,
        }

    def _create_browse_media_children(self, src, items, base_path, menu_layer=1):
        """Create BrowseMedia children from parsed items"""
        children = []

        for item in items:
            path = ":".join(base_path + [_path_part(item)])
            if item["attribute"] == "Container":
                # Folder/Album - extend current path
                media_type = "album" if src.tag == "SERVER" and menu_layer > 4 else "folder"
                children.append(
                    BrowseMedia(
                        title=item["title"],
                        # Use ALBUM for album-level containers, DIRECTORY for other folders
                        media_class=MediaClass.ALBUM
                        if media_type == "album"
                        else MediaClass.DIRECTORY,
                        media_content_id=f"{src.prefix}_menu:root:{path}",
                        media_content_type=media_type,
                        can_play=False,
                        can_expand=True,
                    )
                )
            elif item["attribute"] == "Item":
                # Track or station
                children.append(
                    BrowseMedia(
                        title=item["title"],
                        media_class=src.item_class,
                        media_content_id=f"{src.prefix}_track:root:{path}",
                        media_content_type=src.item_type,
                        can_play=True,
                        can_expand=False,
                    )
                )

        return children

    async def _navigate_to_list_path(self, src, path_parts):
        """Navigate to a menu path from the root and return the list there"""
        # Always reset to root first to ensure consistency
        await self._reset_list_to_root(src)

        # Navigate through the path step by step, letting each list finish
        # loading before selecting the next step in it
        for step in path_parts:
            await self._select_list_line(src, step)
            await asyncio.sleep(0.5)
            await self._wait_for_list(src)

        return await self._wait_for_list(src)

    async def _select_list_line(self, src, part):
        """Select an item in the current list by a media ID part (line number and name)."""
        number, title = _split_part(part)
        # Direct_Sel only addresses the 8 lines of the page shown, so first
        # jump to the page that holds the item
        parsed = await self._jump_to_line(src, number)
        if title is not None and title not in (
            item["title"] for item in parsed["items"] if item["line_id"] == f"Line_{number}"
        ):
            # The list changed since the media ID was made, e.g. stations were
            # added to a Radio Browser list: find the item by its name
            number = next(
                (
                    int(item["line_id"][5:])
                    for item in (await self._read_list(src))["items"]
                    if item["title"] == title
                ),
                None,
            )
            if number is None:
                raise HomeAssistantError(f"{title} is no longer in the {self._source} list")
            await self._jump_to_line(src, number)
        await self._do_api_put(
            f"<{src.tag}><List_Control><Direct_Sel>Line_{(number - 1) % 8 + 1}</Direct_Sel></List_Control></{src.tag}>"
        )

    async def _jump_to_line(self, src, line):
        """Show the page holding a line of the current list and return the list info."""
        # The receiver may still report the old page as ready right after the
        # jump, then is busy while it loads the new one (about half a second
        # for NET RADIO) and ignores selections until it is done. Now and then
        # it ignores the jump itself; it is absolute, so it is safe to resend.
        deadline = time.monotonic() + LIST_BUSY_TIMEOUT
        resend = 0
        while True:
            if time.monotonic() >= resend:
                await self._do_api_put(
                    f"<{src.tag}><List_Control><Jump_Line>{line}</Jump_Line></List_Control></{src.tag}>"
                )
                resend = time.monotonic() + LIST_JUMP_RESEND
            parsed = self._parse_list_info(await self._wait_for_list(src))
            shown_start = (parsed["current_line"] - 1) // 8 * 8 + 1
            if shown_start <= line < shown_start + 8:
                return parsed
            if time.monotonic() >= deadline:
                raise BrowseError(f"The receiver did not show line {line}, try again")
            await asyncio.sleep(LIST_BUSY_POLL_INTERVAL)

    async def _wait_for_list(self, src):
        """Return the current list once the receiver is no longer busy loading it."""
        deadline = time.monotonic() + LIST_BUSY_TIMEOUT
        while True:
            data = await self._do_api_get(f"<{src.tag}><List_Info>GetParam</List_Info></{src.tag}>")
            if data and "Menu_Status>Busy<" not in data:
                return data
            if time.monotonic() >= deadline:
                raise BrowseError("The receiver did not respond, try again")
            await asyncio.sleep(LIST_BUSY_POLL_INTERVAL)

    async def _reset_list_to_root(self, src):
        """Return the menu to its root level"""
        data = await self._wait_for_list(src)
        menu_layer = self._parse_list_info(data)["menu_layer"]
        # Bounded in case the receiver ignores Return
        for attempt in range(menu_layer - 1):
            await self._do_api_put(
                f"<{src.tag}><List_Control><Cursor>Return</Cursor></List_Control></{src.tag}>"
            )
            data = await self._wait_for_list(src)
            if self._parse_list_info(data)["menu_layer"] == 1:
                break
