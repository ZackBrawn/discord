import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
import requests
from bs4 import BeautifulSoup
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

ANALYSIS_WINDOW_HOURS = 12
PRICE_DATA_WAIT_SECONDS = 3
PRICE_STREAM_TIMEOUT_SECONDS = 15
DFASSISTS_PROXY_URL = "https://dfassists.com/api/df-proxy"
CATALOG_API_URL = f"{DFASSISTS_PROXY_URL}/ListItems"
CATALOG_CACHE_FILE = BASE_DIR / "item_catalog.json"
CATALOG_CACHE_TTL_SECONDS = 6 * 60 * 60
CATALOG_MAX_RESULTS = 25
CATALOG_PAGE_SIZE = 1000
CATALOG_MAX_PAGES = 30
CATALOG_QUALITY_LABELS = {
    0: "Unknown",
    1: "Common",
    2: "Uncommon",
    3: "Rare",
    4: "Epic",
    5: "Legendary",
    6: "Mythic",
}
CATALOG_WEAPON_SUFFIXES = (
    "assault rifle",
    "submachine gun",
    "sniper rifle",
    "marksman rifle",
    "light machine gun",
    "general machine gun",
    "machine gun",
    "shotgun",
    "pistol",
    "revolver",
    "crossbow",
    "bow",
)
CATALOG_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Connect-Protocol-Version": "1",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}
HTML_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Dest": "document",
    "Upgrade-Insecure-Requests": "1",
}
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("market_bot")

try:
    _file_handler = logging.FileHandler(BASE_DIR / "bot.log", encoding="utf-8")
except OSError:
    _file_handler = None
else:
    _file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    logging.getLogger().addHandler(_file_handler)


def load_bot_token():
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()

    if not token:
        raise RuntimeError(
            "DISCORD_BOT_TOKEN is missing. Set it in the local .env file, "
            "then run the bot again."
        )
    if token.upper().startswith("DISCORD_BOT_TOKEN="):
        raise RuntimeError(
            "Set only the raw Discord Bot Token as the value of "
            "DISCORD_BOT_TOKEN in .env."
        )

    return token


def load_guild_ids():
    value = os.getenv("DISCORD_GUILD_IDS", "").strip()
    if not value:
        value = os.getenv("DISCORD_GUILD_ID", "").strip()
    if not value:
        return []

    guild_ids = []
    for value_part in value.split(","):
        try:
            guild_id = int(value_part.strip())
        except ValueError as error:
            raise RuntimeError(
                "DISCORD_GUILD_IDS in .env must be a comma-separated list of numeric IDs."
            ) from error
        if guild_id <= 0:
            raise RuntimeError("DISCORD_GUILD_IDS in .env must contain positive Server IDs.")
        if guild_id not in guild_ids:
            guild_ids.append(guild_id)
    return guild_ids


PICK_RATE_SOURCE_URL = "https://codmunity.gg/delta-force-operations"
PICK_RATE_DISPLAY_LIMIT = 25
PICK_RATE_CACHE_TTL_SECONDS = 6 * 60 * 60
PICK_RATE_ITEM_RE = re.compile(
    r"Best (?P<name>.+?) Loadouts - (?P<rate>[\d.]+)% Pick Rate"
)
DAILY_CODE_SOURCE_URL = "https://dfassists.com/"
DAILY_CODE_CACHE_TTL_SECONDS = 10 * 60
DAILY_CODE_MAPS = (
    ("zero_dam", "Zero Dam"),
    ("longbow_valley", "Layali Grove"),
    ("bakshe", "Brakkesh"),
    ("spaceport", "Space City"),
    ("tide_prison", "Tide Prison"),
    ("az3", "AZ3"),
)
DAILY_CODE_RE = re.compile(r'dailyCodes\\?":\{(?P<body>[^{}]*)\}')
_pick_rate_cache = {"fetched_at": 0.0, "items": []}
_item_catalog_cache = {"fetched_at": 0.0, "items": []}
_daily_code_cache = {"fetched_at": 0.0, "codes": {}}


def fetch_weapon_pick_rates():
    """Fetch weapon pick rates from the codmunity.gg ranked list."""
    now = time.time()
    cached_items = _pick_rate_cache["items"]
    if cached_items and now - _pick_rate_cache["fetched_at"] < PICK_RATE_CACHE_TTL_SECONDS:
        return cached_items

    response = requests.get(
        PICK_RATE_SOURCE_URL,
        headers=HTML_HEADERS,
        timeout=40,
    )
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    ranked_list = soup.select_one('ol[aria-label="Weapon pick rate ranked list"]')
    if ranked_list is not None:
        entries = ranked_list.find_all("li", recursive=False)
    else:
        entries = soup.select('[title*="Pick Rate"]')

    items = []
    seen_names = set()
    for entry in entries:
        link = entry if entry.name == "a" else entry.find("a")
        title = (link.get("title") if link else "") or ""
        match = PICK_RATE_ITEM_RE.match(title)
        if not match:
            continue
        name = match.group("name").strip()
        key = name.casefold()
        if not name or key in seen_names:
            continue
        seen_names.add(key)
        items.append({"name": name, "rate": float(match.group("rate"))})

    if not items:
        raise ValueError("No Delta Force pick rate data returned by codmunity.gg.")

    items.sort(key=lambda item: item["rate"], reverse=True)
    _pick_rate_cache["fetched_at"] = now
    _pick_rate_cache["items"] = items
    return items


def format_pick_rate_list(items):
    """Build a monospace list with connecting dots and right-aligned pick rates."""
    shown = items[:PICK_RATE_DISPLAY_LIMIT]
    if not shown:
        return ""

    name_width = max(len(item["name"]) for item in shown)
    rate_width = max(len(f"{item['rate']:.1f}") for item in shown)
    lines = []
    for index, item in enumerate(shown, 1):
        name = item["name"]
        dots = "." * (name_width - len(name) + 4)
        lines.append(f"{index:>2}. {name}{dots} {item['rate']:>{rate_width}.1f}%")
    return "\n".join(lines)


def fetch_daily_codes(force_refresh=False):
    """Fetch daily codes (password rooms) embedded in dfassists.com."""
    now = time.time()
    cached_codes = _daily_code_cache["codes"]
    if (
        not force_refresh
        and cached_codes
        and now - _daily_code_cache["fetched_at"] < DAILY_CODE_CACHE_TTL_SECONDS
    ):
        return cached_codes

    response = requests.get(
        DAILY_CODE_SOURCE_URL,
        headers=HTML_HEADERS,
        timeout=30,
    )
    response.raise_for_status()

    match = DAILY_CODE_RE.search(response.text)
    if match is None:
        raise ValueError("Daily codes were not found on dfassists.com.")

    body = match.group("body").replace('\\"', '"')
    try:
        raw_codes = json.loads("{" + body + "}")
    except json.JSONDecodeError as error:
        raise ValueError("Daily code data on dfassists.com could not be parsed.") from error

    codes = {}
    for key, _name in DAILY_CODE_MAPS:
        value = raw_codes.get(key)
        if isinstance(value, str) and value.strip():
            codes[key] = value.strip()

    if not codes:
        raise ValueError("No daily codes are available on dfassists.com.")

    _daily_code_cache["fetched_at"] = now
    _daily_code_cache["codes"] = codes
    return codes


def build_daily_code_embed(codes, map_key=None):
    """Build the daily code embed for all maps or a single map."""
    now = datetime.now(timezone.utc)
    lines = []
    for key, name in DAILY_CODE_MAPS:
        if map_key is not None and key != map_key:
            continue
        code = codes.get(key)
        if not code:
            if map_key is not None:
                raise ValueError(f"Daily code for {name} is not available.")
            continue
        lines.append(f"**{name}**\n`{code}`")

    if not lines:
        raise ValueError("No daily codes are available.")

    embed = discord.Embed(
        title=f"Daily map code - {now.strftime('%d %b %Y')}",
        description="\n\n".join(lines),
        color=0x11313C,
    )
    embed.set_footer(text="Daily map passwords • Updates at 00:00 UTC")
    return embed


def _normalize_catalog_item(raw_item, require_auctionable=True):
    if not isinstance(raw_item, dict):
        return None
    if require_auctionable and raw_item.get("auctionable") is not True:
        return None

    item_id = str(raw_item.get("id") or raw_item.get("itemId") or "").strip()
    name = str(raw_item.get("name") or raw_item.get("displayName") or "").strip()
    if not item_id or not name:
        return None

    try:
        quality = int(raw_item.get("quality"))
    except (TypeError, ValueError):
        quality = 0

    name_folded = name.casefold()
    weapon_priority = len(CATALOG_WEAPON_SUFFIXES)
    for index, suffix in enumerate(CATALOG_WEAPON_SUFFIXES):
        if name_folded.endswith(suffix):
            weapon_priority = index
            break

    return {
        "id": item_id,
        "name": name,
        "icon": str(raw_item.get("iconUrl") or "").strip(),
        "quality": quality,
        "quality_label": CATALOG_QUALITY_LABELS.get(quality, "Unknown"),
        "weapon": weapon_priority < len(CATALOG_WEAPON_SUFFIXES),
        "weapon_priority": weapon_priority,
    }


def _finalize_catalog(items):
    unique_items = {}
    for item in items:
        unique_items.setdefault(item["id"], item)

    catalog = sorted(unique_items.values(), key=lambda item: item["name"].casefold())
    name_counts = {}
    for item in catalog:
        key = item["name"].casefold()
        name_counts[key] = name_counts.get(key, 0) + 1
    for item in catalog:
        item["duplicate"] = name_counts[item["name"].casefold()] > 1
    return catalog


def _load_catalog_file():
    try:
        with CATALOG_CACHE_FILE.open(encoding="utf-8") as catalog_file:
            raw_items = json.load(catalog_file)
    except (OSError, json.JSONDecodeError):
        return []

    if not isinstance(raw_items, list):
        return []

    items = []
    for raw_item in raw_items:
        item = _normalize_catalog_item(raw_item, require_auctionable=False)
        if item is not None:
            items.append(item)
    return _finalize_catalog(items) if items else []


def _save_catalog_file(catalog):
    try:
        temp_file = CATALOG_CACHE_FILE.with_suffix(".json.tmp")
        with temp_file.open("w", encoding="utf-8") as catalog_file:
            json.dump(catalog, catalog_file, ensure_ascii=False)
        temp_file.replace(CATALOG_CACHE_FILE)
    except OSError:
        logger.warning("Could not save the item catalog cache.", exc_info=True)


def _download_item_catalog():
    """Download the full item catalog from DF Assists (all pages)."""
    items = []
    page_token = ""

    for _ in range(CATALOG_MAX_PAGES):
        payload = {
            "language": "LANGUAGE_EN",
            "pageSize": str(CATALOG_PAGE_SIZE),
        }
        if page_token:
            payload["pageToken"] = page_token

        response = requests.post(
            CATALOG_API_URL,
            json=payload,
            headers=CATALOG_HEADERS,
            timeout=45,
        )
        response.raise_for_status()
        data = response.json()

        if data.get("maintenance"):
            raise ValueError("The DF Assists item list is under maintenance.")

        batch = data.get("items") or data.get("auctionItems") or []
        for raw_item in batch:
            item = _normalize_catalog_item(raw_item)
            if item is not None:
                items.append(item)

        page_token = data.get("nextPageToken") or ""
        if not page_token:
            break

    if not items:
        raise ValueError("No items were returned by the DF Assists item list.")

    return _finalize_catalog(items)


def fetch_item_catalog(force_refresh=False):
    """Fetch the item catalog (6-hour cache; fall back to stale data on failure)."""
    now = time.time()
    cached_items = _item_catalog_cache["items"]
    if not cached_items:
        cached_items = _load_catalog_file()
        if cached_items:
            _item_catalog_cache["items"] = cached_items
            _item_catalog_cache["fetched_at"] = now

    if (
        cached_items
        and not force_refresh
        and now - _item_catalog_cache["fetched_at"] < CATALOG_CACHE_TTL_SECONDS
    ):
        return cached_items

    try:
        catalog = _download_item_catalog()
    except (requests.RequestException, ValueError):
        if cached_items:
            logger.warning(
                "Could not refresh the DF Assists item list; using cached data.",
                exc_info=True,
            )
            _item_catalog_cache["fetched_at"] = now
            return cached_items
        raise

    _item_catalog_cache["fetched_at"] = now
    _item_catalog_cache["items"] = catalog
    _save_catalog_file(catalog)
    return catalog


def cached_catalog_items():
    """Return the catalog from memory/file only, without network access."""
    items = _item_catalog_cache["items"]
    if items:
        return items

    items = _load_catalog_file()
    if items:
        _item_catalog_cache["items"] = items
        _item_catalog_cache["fetched_at"] = time.time()
    return items


def catalog_display_name(item):
    """Item name; append rarity when names are duplicated."""
    if item.get("duplicate"):
        return f"{item['name']} ({item.get('quality_label', 'Unknown')})"
    return item["name"]


def search_item_catalog(query, limit=None):
    """Search items by name, prioritizing word prefixes."""
    return _search_catalog_items(fetch_item_catalog(), query, limit)


def search_cached_catalog(query, limit=None):
    """Like search_item_catalog, but uses only the local cache."""
    return _search_catalog_items(cached_catalog_items(), query, limit)


def _search_catalog_items(catalog, query, limit=None):
    needle = (query or "").strip().casefold()

    if not needle:
        results = catalog
    else:
        ranked = []
        for item in catalog:
            name = item["name"].casefold()
            tokens = name.split()
            position = name.find(needle)
            if position < 0:
                continue

            if name == needle:
                base = 0
            elif tokens[0] == needle:
                base = 1
            elif tokens[0].startswith(needle):
                base = 2
            elif any(token.startswith(needle) for token in tokens):
                base = 3
            else:
                base = 4

            # Prioritize weapons so "m" shows M4A1/MCX instead of attachments
            # or other items that happen to share the same prefix.
            weapon_boost = 0 if (item.get("weapon") and base <= 3) else 1
            ranked.append(
                (
                    weapon_boost,
                    item.get("weapon_priority", len(CATALOG_WEAPON_SUFFIXES)),
                    base,
                    position,
                    len(name),
                    name,
                    item,
                )
            )

        ranked.sort(key=lambda entry: entry[:6])
        results = [entry[6] for entry in ranked]

    return results[:limit] if limit is not None else results


def find_catalog_item(item_id):
    target = str(item_id or "").strip().casefold()
    if not target:
        return None

    for item in fetch_item_catalog():
        if item["id"].casefold() == target:
            return item
    return None


def resolve_catalog_item(query):
    """Return (item, all_candidates); item only when unambiguous."""
    catalog_item = find_catalog_item(query)
    if catalog_item is not None:
        return catalog_item, []

    matches = search_item_catalog(query)
    if not matches:
        return None, []

    needle = str(query or "").strip().casefold()
    exact_name = [item for item in matches if item["name"].casefold() == needle]
    if len(exact_name) == 1:
        return exact_name[0], matches

    # If the keyword matches only one weapon (e.g. "m4" or "mcx"), show that
    # weapon directly even when similarly named attachments also match.
    weapons = [item for item in matches if item.get("weapon")]
    if len(weapons) == 1:
        return weapons[0], matches

    if len(matches) == 1:
        return matches[0], matches

    return None, matches


def catalog_autocomplete_items():
    """Remaining catalog in alphabetical order."""
    return cached_catalog_items()[:CATALOG_MAX_RESULTS]


def fetch_price_data(item_id, item_name, image_url):
    """Fetch the latest price and price change for one item."""
    session = requests.Session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }

    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(hours=ANALYSIS_WINDOW_HOURS)
    payload = {
        "auctionItemId": item_id,
        "startTime": start_time.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "endTime": end_time.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }

    logger.info(
        "Fetching %s price history for the last %d hours...",
        item_name,
        ANALYSIS_WINDOW_HOURS,
    )
    response = session.post(
        f"{DFASSISTS_PROXY_URL}/GetAuctionItemPriceSeries",
        json=payload,
        headers=headers,
        timeout=20,
    )
    response.raise_for_status()
    data = response.json()

    mean_price = calculate_mean_price(data.get("prices", []))
    if mean_price is None:
        raise ValueError("No valid price history is available for this item.")

    logger.info(
        "Waiting %d seconds, then fetching the latest live price...",
        PRICE_DATA_WAIT_SECONDS,
    )
    time.sleep(PRICE_DATA_WAIT_SECONDS)
    current_price = fetch_current_price(session, item_id, headers)
    change_percent = (current_price - mean_price) / mean_price * 100
    return item_name, image_url, current_price, change_percent


def calculate_mean_price(prices):
    valid_prices = []
    for point in prices:
        try:
            average = float(point["priceAvg"])
        except (KeyError, TypeError, ValueError):
            continue

        if average > 0:
            valid_prices.append(average)

    if not valid_prices:
        return None

    return sum(valid_prices) / len(valid_prices)


def fetch_current_price(session, item_id, headers):
    with session.post(
        f"{DFASSISTS_PROXY_URL}/stream-prices",
        json={"itemIds": [item_id]},
        headers=headers,
        stream=True,
        timeout=(10, PRICE_STREAM_TIMEOUT_SECONDS),
    ) as response:
        response.raise_for_status()
        for raw_line in response.iter_lines():
            if not raw_line:
                continue
            line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
            if not line.startswith("data: "):
                continue

            try:
                data = json.loads(line[6:])
            except ValueError:
                continue

            if isinstance(data, list):
                prices = data
            elif isinstance(data, dict):
                prices = data.get("prices", data.get("data", []))
            else:
                continue

            if not isinstance(prices, list):
                continue
            for item in prices:
                if not isinstance(item, dict):
                    continue
                if item.get("auctionItemId") != item_id:
                    continue
                try:
                    price = float(item["price"])
                except (KeyError, TypeError, ValueError):
                    continue
                if price > 0:
                    return price

    raise ValueError(f"Live price for item {item_id} was not found in the price stream.")


def build_market_embed(item_name, image_url, current_price, change_percent):
    if change_percent > 0:
        direction = "Up"
        trend_icon = "📈"
        color = 15158332
    elif change_percent < 0:
        direction = "Down"
        trend_icon = "📉"
        color = 3066993
    else:
        direction = "Unchanged"
        trend_icon = "➖"
        color = 9807270

    percent_text = f"{abs(change_percent):.1f}".replace(".", ",")
    price_text = f"{current_price:,.0f}".replace(",", ".")
    embed = discord.Embed(
        title=f"{item_name} {trend_icon}   {percent_text}%  |  {price_text}",
        description=(
            f"Current price: **{price_text}**\n"
            f"{direction} **{percent_text}%** in {ANALYSIS_WINDOW_HOURS} hours"
        ),
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    if image_url:
        embed.set_thumbnail(url=image_url)
    return embed


class CatalogResultSelect(discord.ui.Select):
    def __init__(self, items):
        options = [
            discord.SelectOption(
                label=catalog_display_name(item)[:100],
                value=item["id"],
                description=(
                    item["quality_label"][:100]
                    if item["quality_label"] != "Unknown"
                    else None
                ),
            )
            for item in items[:CATALOG_MAX_RESULTS]
        ]
        super().__init__(
            placeholder="Select an item...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            catalog_item = await asyncio.to_thread(find_catalog_item, self.values[0])
            if catalog_item is None:
                raise ValueError("The selected item is no longer in the catalog.")
            item_data = await asyncio.to_thread(
                fetch_price_data,
                catalog_item["id"],
                catalog_item["name"],
                catalog_item["icon"],
            )
        except (requests.RequestException, ValueError):
            logger.exception(
                "Failed to fetch market data for catalog item %s", self.values[0]
            )
            await interaction.followup.send(
                "Failed to fetch item price data. Please try again later.",
                ephemeral=True,
            )
            return

        embed = build_market_embed(*item_data)
        await interaction.followup.send(embed=embed, ephemeral=True)


class CatalogResultView(discord.ui.View):
    def __init__(self, items):
        super().__init__(timeout=180)
        self.add_item(CatalogResultSelect(items))


class MarketBot(commands.Bot):
    async def setup_hook(self):
        cached_catalog = await asyncio.to_thread(cached_catalog_items)
        if cached_catalog:
            logger.info(
                "Loaded %d cached Delta Force items; refreshing in the background.",
                len(cached_catalog),
            )
            self._catalog_refresh_task = asyncio.create_task(
                self._refresh_item_catalog()
            )
        else:
            try:
                catalog = await asyncio.to_thread(fetch_item_catalog, True)
            except (requests.RequestException, ValueError):
                logger.exception(
                    "Could not preload the Delta Force item catalog; "
                    "item autocomplete will use the built-in fallback."
                )
            else:
                logger.info(
                    "Loaded %d Delta Force items for search and /item-price.",
                    len(catalog),
                )

        guild_ids = load_guild_ids()
        if guild_ids:
            guild_sync_ok = False
            for guild_id in guild_ids:
                guild = discord.Object(id=guild_id)
                self.tree.copy_global_to(guild=guild)
                try:
                    synced_commands = await self.tree.sync(guild=guild)
                except discord.Forbidden:
                    logger.error(
                        "Could not sync commands to server %d: missing access. "
                        "Check the server ID and make sure the bot is installed there.",
                        guild_id,
                    )
                except discord.HTTPException:
                    logger.exception(
                        "Could not sync commands to server %d.",
                        guild_id,
                    )
                else:
                    guild_sync_ok = True
                    logger.info(
                        "Synced %d application command(s) to server %d.",
                        len(synced_commands),
                        guild_id,
                    )

            # Global and guild commands can appear twice in Discord. After the
            # guild commands are synced, clear the global commands.
            if guild_sync_ok:
                self.tree.clear_commands(guild=None)
                try:
                    await self.tree.sync()
                except discord.HTTPException:
                    logger.exception(
                        "Could not clear global application commands; "
                        "duplicate commands may still appear."
                    )
                else:
                    logger.info(
                        "Cleared global application commands so server commands "
                        "are not duplicated."
                    )
        else:
            synced_commands = await self.tree.sync()
            logger.info(
                "Synced %d global application command(s). Global commands can take "
                "some time to appear; set DISCORD_GUILD_IDS for instant server sync.",
                len(synced_commands),
            )
            await self.clear_stale_guild_commands()

    async def _refresh_item_catalog(self):
        try:
            catalog = await asyncio.to_thread(fetch_item_catalog, True)
        except (requests.RequestException, ValueError):
            logger.exception(
                "Could not refresh the Delta Force item catalog in the background."
            )
        else:
            logger.info("Refreshed Delta Force item catalog: %d items.", len(catalog))

    async def clear_stale_guild_commands(self):
        """Delete guild-only commands so they do not duplicate global commands."""
        try:
            guilds = [guild async for guild in self.fetch_guilds(limit=None)]
        except discord.HTTPException:
            logger.exception(
                "Could not list servers to clear stale guild application commands."
            )
            return

        for guild in guilds:
            target = discord.Object(id=guild.id)
            self.tree.clear_commands(guild=target)
            try:
                await self.tree.sync(guild=target)
            except discord.HTTPException:
                logger.exception(
                    "Could not clear guild application commands in server %d.",
                    guild.id,
                )
            else:
                logger.info(
                    "Cleared guild application commands in server %d so global "
                    "commands are not duplicated.",
                    guild.id,
                )


intents = discord.Intents.default()
bot = MarketBot(command_prefix="!", intents=intents)


FALLBACK_ITEM_NAMES = (
    "M4A1 Assault Rifle",
    "MCX LT Assault Rifle",
    "AK-12 Assault Rifle",
    "AKM Assault Rifle",
    "M14 Marksman Rifle",
    "M250 General Machine Gun",
    "M249 Light Machine Gun",
    "AWM Sniper Rifle",
    "M700 Sniper Rifle",
    "Desert Eagle",
    "G18",
    "M1911",
    "MP5 Submachine Gun",
    "MP7 Submachine Gun",
    "MK4 Submachine Gun",
    "M1014 Shotgun",
    "M870 Shotgun",
    "SCAR-H Assault Rifle",
    "K416 Assault Rifle",
    "K437 Assault Rifle",
)


def _fallback_autocomplete_items(query):
    """Emergency suggestions without network access or catalog processing."""
    needle = (query or "").strip().casefold()
    items = []
    seen_names = set()

    for name in FALLBACK_ITEM_NAMES:
        if len(items) >= CATALOG_MAX_RESULTS:
            break
        if needle and needle not in name.casefold():
            continue
        if name.casefold() in seen_names:
            continue
        items.append(
            {
                "id": name,
                "name": name,
                "quality_label": "Popular",
                "duplicate": False,
            }
        )
        seen_names.add(name.casefold())

    return items[:CATALOG_MAX_RESULTS]


def _build_autocomplete_choices(items):
    choices = []
    for item in items[:CATALOG_MAX_RESULTS]:
        try:
            display_name = catalog_display_name(item)[:100]
            value = str(item.get("id") or item.get("name") or "").strip()[:100]
        except Exception:
            logger.exception("Could not build an autocomplete choice.")
            continue
        if display_name and value:
            choices.append(app_commands.Choice(name=display_name, value=value))
    return choices


async def _autocomplete_response(
    current: str,
) -> list[app_commands.Choice[str]]:
    try:
        if current.strip():
            matches = await asyncio.wait_for(
                asyncio.to_thread(search_cached_catalog, current, CATALOG_MAX_RESULTS),
                timeout=2.0,
            )
        else:
            matches = await asyncio.wait_for(
                asyncio.to_thread(catalog_autocomplete_items),
                timeout=2.0,
            )
    except Exception:
        logger.exception("Autocomplete catalog lookup failed; using fallback.")
        matches = _fallback_autocomplete_items(current)
    else:
        if not matches:
            matches = _fallback_autocomplete_items(current)

    return _build_autocomplete_choices(matches)[:CATALOG_MAX_RESULTS]


async def item_price_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    return await _autocomplete_response(current)


async def send_item_price(interaction: discord.Interaction, query: str):
    """Search for an item and send its latest price embed."""
    query = (query or "").strip()
    if not query:
        await interaction.response.send_message(
            "Please type the item name first, e.g., `m4a1`.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(thinking=True)

    try:
        catalog_item, matches = await asyncio.to_thread(resolve_catalog_item, query)
    except (requests.RequestException, ValueError):
        logger.exception("Failed to load the item catalog.")
        await interaction.followup.send(
            "Failed to load item catalog. Please try again later.",
            ephemeral=True,
        )
        return

    if catalog_item is None:
        if not matches:
            await interaction.followup.send(
                "Item not found. Please select an item from the autocomplete list.",
                ephemeral=True,
            )
            return

        shown = matches[:CATALOG_MAX_RESULTS]
        note = ""
        if len(matches) > len(shown):
            note = (
                f" Showing {len(shown)} of {len(matches)} results; "
                "clarify the search term for other results."
            )
        await interaction.followup.send(
            f"Found {len(matches)} items for **{query}**.{note} "
            "Please select one:",
            view=CatalogResultView(shown),
            ephemeral=True,
        )
        return

    try:
        item_data = await asyncio.to_thread(
            fetch_price_data,
            catalog_item["id"],
            catalog_item["name"],
            catalog_item["icon"],
        )
    except (requests.RequestException, ValueError):
        logger.exception(
            "Failed to fetch market data for %s", catalog_item["name"]
        )
        await interaction.followup.send(
            "Failed to fetch item price data. Please try again later.",
            ephemeral=True,
        )
        return

    embed = build_market_embed(*item_data)
    await interaction.followup.send(embed=embed)


@bot.tree.command(
    name="item-price",
    description="Show the price of a Delta Force item from the entire catalog.",
)
@app_commands.describe(item="Type the item name, then select from the suggestions.")
@app_commands.autocomplete(item=item_price_autocomplete)
async def item_price(interaction: discord.Interaction, item: str):
    await send_item_price(interaction, item)


@bot.tree.command(
    name="gun-pick-rate",
    description="Show the top 25 Delta Force weapon pick rates from codmunity.gg.",
)
async def gun_pick_rate(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        items = await asyncio.to_thread(fetch_weapon_pick_rates)
    except (requests.RequestException, ValueError):
        logger.exception("Failed to fetch Delta Force weapon pick rates.")
        await interaction.followup.send(
            "Could not fetch weapon pick rate data from codmunity.gg. "
            "Please try again later.",
            ephemeral=True,
        )
        return

    description = f"```\n{format_pick_rate_list(items)}\n```"
    embed = discord.Embed(
        title="Delta Force Operations — Weapon Pick Rate",
        url=PICK_RATE_SOURCE_URL,
        description=description,
        color=0x75C017,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_footer(text=f"Source: {PICK_RATE_SOURCE_URL}")
    await interaction.followup.send(embed=embed)


@bot.tree.command(
    name="daily-code",
    description="Show today's daily code (password room) for Delta Force.",
)
@app_commands.describe(map="Choose map. Leave blank to show all maps.")
@app_commands.choices(
    map=[
        app_commands.Choice(name=name, value=key)
        for key, name in DAILY_CODE_MAPS
    ]
)
async def daily_code(
    interaction: discord.Interaction,
    map: app_commands.Choice[str] = None,
):
    await interaction.response.defer(thinking=True)
    try:
        codes = await asyncio.to_thread(fetch_daily_codes)
        embed = build_daily_code_embed(
            codes,
            map.value if map is not None else None,
        )
    except (requests.RequestException, ValueError):
        logger.exception("Failed to fetch Delta Force daily codes.")
        await interaction.followup.send(
            "Failed to fetch daily codes, Please try again later.",
            ephemeral=True,
        )
        return

    await interaction.followup.send(embed=embed)


@bot.tree.command(name="admin", description="Admin command.")
@app_commands.guild_only()
@app_commands.describe(
    channel_id="Channel ID",
    message_id="Message ID",
)
async def delete_message(
    interaction: discord.Interaction,
    channel_id: str,
    message_id: str,
):
    owner_id = os.getenv("DISCORD_OWNER_ID", "").strip()
    if not owner_id.isdecimal() or int(owner_id) <= 0:
        logger.error("DISCORD_OWNER_ID is missing or invalid.")
        await interaction.response.send_message(
            "The bot owner is not configured. Set DISCORD_OWNER_ID and restart the bot.",
            ephemeral=True,
        )
        return

    if interaction.user.id != int(owner_id):
        await interaction.response.send_message(
            "Only the bot owner can use this command.",
            ephemeral=True,
        )
        return

    if not channel_id.isdecimal() or int(channel_id) <= 0:
        await interaction.response.send_message(
            "The channel ID must be a positive number.",
            ephemeral=True,
        )
        return
    if not message_id.isdecimal() or int(message_id) <= 0:
        await interaction.response.send_message(
            "The message ID must be a positive number.",
            ephemeral=True,
        )
        return

    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used in a server.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)
    try:
        channel = await bot.fetch_channel(int(channel_id))
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            await interaction.followup.send(
                "That ID is not a supported text channel or thread.",
                ephemeral=True,
            )
            return
        if channel.guild.id != interaction.guild.id:
            await interaction.followup.send(
                "The channel must be in the same server where this command is used.",
                ephemeral=True,
            )
            return

        message = await channel.fetch_message(int(message_id))
        await message.delete()
    except discord.NotFound:
        await interaction.followup.send(
            "Not found.",
            ephemeral=True,
        )
        return
    except discord.Forbidden:
        await interaction.followup.send(
            "Unauthorized.",
            ephemeral=True,
        )
        return
    except discord.HTTPException:
        logger.exception(
            "Failed %s in channel %s.",
            message_id,
            channel_id,
        )
        await interaction.followup.send(
            "Failed.",
            ephemeral=True,
        )
        return

    await interaction.followup.send("Success.", ephemeral=True)


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You need the Manage Server permission to use this command."
    else:
        logger.error("Application command failed.", exc_info=error)
        message = "The command failed. Check the bot logs for details."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


def main():
    token = load_bot_token()
    try:
        bot.run(token)
    except discord.LoginFailure as error:
        raise RuntimeError(
            "Discord rejected DISCORD_BOT_TOKEN. In Developer Portal, reset the Bot "
            "Token, update it in .env, and try again. Do not use a webhook URL, "
            "Client Secret, or Application ID."
        ) from error


if __name__ == "__main__":
    main()
