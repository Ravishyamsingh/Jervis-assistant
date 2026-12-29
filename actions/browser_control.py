
from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Optional
from urllib.parse import quote_plus, urljoin

from core import appidentity, outcome

# Importing playwright cost 198 ms at every launch, paid by action discovery
# whether or not a browser was ever opened. It is the second-largest import in
# the project after pyautogui, and together the two were 78% of all module
# import time on the boot path.
#
# WHY THIS STILL RAISES WHEN PLAYWRIGHT IS MISSING
#     The eager import had a second job nobody wrote down: when playwright was
#     absent this module failed to load, action_loader dropped it, and the model
#     was never offered a browser tool it could not serve. Deferring the import
#     without keeping that would declare `browser_control` on a machine that
#     cannot run it — the model would call it, get an exception, and describe a
#     page it never opened. Exactly the failure mode this project spent Mark LVI
#     removing from local engines.
#
#     So the check stays at module scope and still stops the module loading; it
#     just asks find_spec instead of executing the package. 1 ms instead of 198,
#     same outcome, and a sentence that says what to install.
if importlib.util.find_spec("playwright") is None:      # pragma: no cover
    raise ImportError(
        "browser_control needs playwright, which is not installed. "
        "Run: pip install playwright  &&  playwright install chromium"
    )

# Annotations only — `from __future__ import annotations` above makes every one
# of them a string, so these names are never looked up at runtime and cost
# nothing outside a type checker.
if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page, Playwright

# WHY THIS FILE DOES NOT USE core/lazyimport.py's LazyModule LIKE THE OTHERS
#     Every other deferral in this project stands a proxy in for a whole module,
#     because the call sites say `pyautogui.press(...)` and a proxy answers that
#     the same way the module would. What this file needs are two SYMBOLS out of
#     a module: a factory function, and an exception class used in `except`.
#
#     `except` will not take a proxy. It requires a real class inheriting from
#     BaseException, checked by the interpreter at the moment the exception is
#     raised, and a LazyModule there raises TypeError instead of catching
#     anything — the original error then disappears underneath a complaint about
#     the except clause. So these two are bound as real globals instead.
#
# PlaywrightTimeout starts as a private class that is never raised, so an
# `except PlaywrightTimeout:` somehow reached before a session exists catches
# nothing rather than failing that same way.
class _PlaywrightNotLoaded(Exception):
    """Placeholder exception — declared so `except` clauses stay valid, and
    deliberately never raised anywhere."""


async_playwright = None
PlaywrightTimeout: type[BaseException] = _PlaywrightNotLoaded


def _load_playwright() -> None:
    """Import playwright and bind the two runtime symbols. Idempotent."""
    global async_playwright, PlaywrightTimeout
    if async_playwright is not None:
        return
    from playwright.async_api import (          # noqa: PLC0415 — deliberate
        async_playwright as _ap,
        TimeoutError as _timeout,
    )
    async_playwright = _ap
    PlaywrightTimeout = _timeout


_OS = platform.system()   # "Windows" | "Darwin" | "Linux"

def _normalize_url(url: str) -> str:
    """
    Bare words like "instagram" → "https://instagram.com"
    Domains like "instagram.com" → "https://instagram.com"
    Full URLs pass through unchanged.
    """
    url = url.strip()
    if not url:
        return "about:blank"
    if "://" in url:
        return url
    # No dot at all → assume .com  (e.g. "instagram" → "instagram.com")
    if "." not in url:
        url = url + ".com"
    return "https://" + url


# Sites people commonly ask JARVIS to open and search.  These are navigation
# templates, not an attempt to scrape or purchase anything: the user's own
# browser remains the visible surface and the user remains in control.
_SITE_SEARCH_TEMPLATES: dict[str, str] = {
    "flipkart": "https://www.flipkart.com/search?q={query}",
    "amazon":   "https://www.amazon.in/s?k={query}",
    "myntra":   "https://www.myntra.com/{slug}",
    "ajio":      "https://www.ajio.com/search/?text={query}",
    "meesho":    "https://www.meesho.com/search?q={query}",
    "walmart":   "https://www.walmart.com/search?q={query}",
    "ebay":      "https://www.ebay.com/sch/i.html?_nkw={query}",
}

_SITE_ALIASES: dict[str, str] = {
    "flipkart.com": "flipkart",
    "www.flipkart.com": "flipkart",
    "amazon.in": "amazon",
    "amazon.com": "amazon",
    "www.amazon.in": "amazon",
    "www.amazon.com": "amazon",
    "myntra.com": "myntra",
    "www.myntra.com": "myntra",
    "ajio.com": "ajio",
    "www.ajio.com": "ajio",
    "meesho.com": "meesho",
    "www.meesho.com": "meesho",
    "walmart.com": "walmart",
    "www.walmart.com": "walmart",
    "ebay.com": "ebay",
    "www.ebay.com": "ebay",
}

# Product-page structure changes more often than product concepts.  These are
# deliberately ordered from stable semantic/data attributes to text fallbacks;
# the long absolute XPath supplied by a user may still be passed as
# ``product_selector`` or ``add_to_cart_selector``, but it is never our first
# choice because one banner or recommendation can invalidate every segment.
_SHOPPING_SELECTORS: dict[str, dict[str, list[str]]] = {
    "amazon": {
        "cards": [
            "[data-component-type='s-search-result'][data-asin]",
            "[data-asin]",
        ],
        "add_to_cart": [
            "#add-to-cart-button",
            "input#add-to-cart-button",
            "button#add-to-cart-button",
            "[name='submit.add-to-cart']",
            "button:has-text('Add to Cart')",
            "input[title*='Add to Shopping Cart' i]",
        ],
    },
    "flipkart": {
        "cards": [
            "div[data-id]",
            "a[href*='/p/']",
            "[data-testid*='product' i]",
        ],
        "add_to_cart": [
            "button:has-text('Add to cart')",
            "[role='button']:has-text('Add to cart')",
            "button:has-text('ADD TO CART')",
            "[data-testid*='add-to-cart' i]",
            "//div[contains(translate(normalize-space(.), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'add to cart')]",
        ],
    },
    "myntra": {
        "cards": [
            "li[class*='product-base' i]",
            "li[data-index]",
            "a[href*='/']",
        ],
        "add_to_cart": [
            "button:has-text('ADD TO BAG')",
            "button:has-text('Add to Bag')",
            "[data-testid*='add' i][data-testid*='bag' i]",
        ],
    },
}

_SHOPPING_GENERIC_CARD_SELECTORS = [
    "[data-testid*='product' i]",
    "[data-product-id]",
    "article",
    "li[class*='product' i]",
    "div[class*='product-card' i]",
    "div[class*='productCard' i]",
]

_SHOPPING_GENERIC_ADD_SELECTORS = [
    "button:has-text('Add to cart')",
    "button:has-text('Add to bag')",
    "button:has-text('Add to basket')",
    "[aria-label*='add to cart' i]",
    "[data-testid*='add-to-cart' i]",
]


def _site_key(site: str) -> str:
    """Turn a spoken site name or URL into the known site key."""
    site_key = str(site or "").strip().lower()
    site_key = site_key.removeprefix("https://").removeprefix("http://")
    site_key = site_key.split("/", 1)[0].strip()
    return _SITE_ALIASES.get(site_key, site_key.removeprefix("www."))


def _site_search_url(site: str, query: str) -> str:
    """Build a safe, deterministic search URL for a named shopping site.

    The model supplies the human-facing site name and the search phrase.  URL
    construction belongs here so a phrase such as ``shirt & pant`` cannot be
    truncated or interpreted as a second query parameter.
    """
    site_key = _site_key(site)
    phrase = str(query or "").strip()
    if not site_key or not phrase:
        raise ValueError("both site and query are required")

    template = _SITE_SEARCH_TEMPLATES.get(site_key)
    if template:
        return template.format(
            query=quote_plus(phrase),
            slug=quote_plus(phrase).replace("+", "-"),
        )

    # Generic sites use their conventional query endpoint.  Keep the host
    # restricted to a real-looking domain so a spoken phrase cannot become an
    # arbitrary command or a malformed browser target.
    if "." not in site_key or any(ch.isspace() for ch in site_key):
        raise ValueError(f"unsupported site: {site}")
    host = site_key if site_key.startswith("www.") else f"www.{site_key}"
    return f"https://{host}/search?q={quote_plus(phrase)}"


def _native_open_accepted(result: str) -> bool:
    """Whether the native launcher accepted the request (not page proof)."""
    return str(result or "").startswith(("Opened", "status=unverified"))


def _playwright_selector(selector: str) -> str:
    """Make a user-supplied CSS or XPath selector explicit for Playwright."""
    text = str(selector or "").strip()
    if text.startswith(("/", "(//")):
        return f"xpath={text}"
    return text


def _clean_page_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _numbers_from_price(text: str) -> list[float]:
    values = []
    for match in re.findall(r"(?:₹|Rs\.?|INR|\$|€|£)\s*([\d,]+(?:\.\d+)?)", text,
                           flags=re.IGNORECASE):
        try:
            values.append(float(match.replace(",", "")))
        except ValueError:
            pass
    return values


def _candidate_matches(text: str, criteria) -> bool:
    """Apply only explicit, machine-checkable criteria.

    Natural-language criteria remain in the returned candidate data for the
    model to judge.  This avoids rejecting a real product merely because its
    title does not literally contain words such as "trending".
    """
    if not isinstance(criteria, dict):
        return True
    haystack = _clean_page_text(text).lower()

    def terms(value) -> list[str]:
        if isinstance(value, (list, tuple, set)):
            values = value
        else:
            values = re.split(r"[,;]", str(value or ""))
        return [str(item).strip().lower() for item in values if str(item).strip()]

    required = (criteria.get("must_include") or criteria.get("keywords") or
                criteria.get("brand") or criteria.get("color") or
                criteria.get("size"))
    if any(term not in haystack for term in terms(required)):
        return False

    if any(term in haystack for term in terms(criteria.get("exclude"))):
        return False

    prices = _numbers_from_price(haystack)
    try:
        if criteria.get("max_price") is not None:
            if not prices or min(prices) > float(criteria["max_price"]):
                return False
        if criteria.get("min_price") is not None:
            if not prices or max(prices) < float(criteria["min_price"]):
                return False
    except (TypeError, ValueError):
        pass

    if criteria.get("min_rating") is not None:
        ratings = [float(value) for value in re.findall(
            r"\b([0-5](?:\.\d)?)\s*(?:/\s*5|out of 5|★|stars?)\b",
            haystack, flags=re.IGNORECASE)]
        try:
            if not ratings or max(ratings) < float(criteria["min_rating"]):
                return False
        except (TypeError, ValueError):
            pass
    return True


def _variant_key(value: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower())
    return {
        "ml": "volume_ml",
        "milliliter": "volume_ml",
        "milliliters": "volume_ml",
        "millilitre": "volume_ml",
        "millilitres": "volume_ml",
        "volume": "volume_ml",
        "capacity": "volume_ml",
        "qty": "quantity",
        "count": "quantity",
    }.get(key, key)


def _volume_in_ml(value) -> float | None:
    text = str(value or "").strip().lower().replace(",", "")
    match = re.search(
        r"(\d+(?:\.\d+)?)\s*(ml|milliliters?|millilitres?|l|liters?|litres?)?\b",
        text)
    if not match:
        return None
    amount = float(match.group(1))
    unit = match.group(2) or "ml"
    if unit.startswith("l") and not unit.startswith("ml"):
        amount *= 1000
    return amount


def _variant_value_matches(label: str, key: str, requested) -> bool:
    """Compare a rendered option with a spoken variant value."""
    key = _variant_key(key)
    label_text = _clean_page_text(label).lower()
    requested_text = _clean_page_text(str(requested)).lower()
    if not label_text or not requested_text:
        return False
    if key == "volume_ml":
        wanted = _volume_in_ml(requested_text)
        found = _volume_in_ml(label_text)
        return wanted is not None and found is not None and abs(wanted - found) < 0.01
    if key in ("size", "clothing_size", "shoe_size"):
        wanted = requested_text.replace(" ", "").upper()
        # Prevent size S from matching ordinary words such as "shirts".
        return bool(re.search(
            rf"(?<![A-Z0-9]){re.escape(wanted)}(?![A-Z0-9])",
            label_text.upper()))
    return requested_text == label_text or requested_text in label_text


def _variant_requested_items(variant) -> list[tuple[str, str]]:
    if not isinstance(variant, dict):
        return []
    items = []
    for raw_key, value in variant.items():
        key = _variant_key(raw_key)
        if key == "quantity" or value in (None, "", []):
            continue
        items.append((key, str(value).strip()))
    return items


def _user_agent() -> str:
    if _OS == "Windows":
        return (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    if _OS == "Darwin":
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    return (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )


def _real_profile_dir(browser: str) -> str:
    home  = Path.home()
    local = os.environ.get("LOCALAPPDATA", "")
    roam  = os.environ.get("APPDATA", "")

    candidates: list[Path] = []

    if _OS == "Windows":
        m = {
            "chrome":   [Path(local) / "Google"          / "Chrome"          / "User Data"],
            "edge":     [Path(local) / "Microsoft"        / "Edge"            / "User Data"],
            "brave":    [Path(local) / "BraveSoftware"    / "Brave-Browser"   / "User Data"],
            "vivaldi":  [Path(local) / "Vivaldi"          / "User Data"],
            "opera":    [Path(roam)  / "Opera Software"   / "Opera Stable",
                         Path(local) / "Opera Software"   / "Opera Stable"],
            "operagx":  [Path(roam)  / "Opera Software"   / "Opera GX Stable",
                         Path(local) / "Opera Software"   / "Opera GX Stable"],
        }
        candidates = m.get(browser, [])

    elif _OS == "Darwin":
        lib = home / "Library" / "Application Support"
        m = {
            "chrome":   [lib / "Google"             / "Chrome"],
            "edge":     [lib / "Microsoft Edge"],
            "brave":    [lib / "BraveSoftware"       / "Brave-Browser"],
            "vivaldi":  [lib / "Vivaldi"],
            "opera":    [lib / "com.operasoftware.Opera"],
            "operagx":  [lib / "com.operasoftware.OperaGX"],
        }
        candidates = m.get(browser, [])

    elif _OS == "Linux":
        cfg = home / ".config"
        m = {
            "chrome":   [cfg / "google-chrome", cfg / "chromium"],
            "edge":     [cfg / "microsoft-edge"],
            "brave":    [cfg / "BraveSoftware" / "Brave-Browser"],
            "vivaldi":  [cfg / "vivaldi"],
            "opera":    [cfg / "opera"],
            "operagx":  [cfg / "opera-gx"],
        }
        candidates = m.get(browser, [])

    for p in candidates:
        if p.exists():
            print(f"[Browser] ✅ Real profile found for {browser}: {p}")
            return str(p)

    fallback = home / ".jarvis_profiles" / browser
    fallback.mkdir(parents=True, exist_ok=True)
    print(f"[Browser] ⚠️  Real profile not found for {browser}, using: {fallback}")
    return str(fallback)

def _firefox_profile_dir() -> Optional[str]:
    home = Path.home()

    if _OS == "Windows":
        base = Path(os.environ.get("APPDATA", "")) / "Mozilla" / "Firefox"
    elif _OS == "Darwin":
        base = home / "Library" / "Application Support" / "Firefox"
    else:
        base = home / ".mozilla" / "firefox"

    ini = base / "profiles.ini"
    if not ini.exists():
        return None

    current: dict[str, str] = {}
    default_path: Optional[str] = None

    for line in ini.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("["):
            p = current.get("Path", "")
            if p and current.get("Default") == "1":
                is_rel = current.get("IsRelative", "1") == "1"
                default_path = str(base / p) if is_rel else p
            current = {}
        elif "=" in line:
            k, _, v = line.partition("=")
            current[k.strip()] = v.strip()

    p = current.get("Path", "")
    if p and current.get("Default") == "1":
        is_rel = current.get("IsRelative", "1") == "1"
        default_path = str(base / p) if is_rel else p

    if default_path and Path(default_path).exists():
        print(f"[Browser] Firefox real profile: {default_path}")
        return default_path
    return None

def _find_opera_windows() -> Optional[str]:
    local  = os.environ.get("LOCALAPPDATA", "")
    prog   = os.environ.get("PROGRAMFILES", "")
    prog86 = os.environ.get("PROGRAMFILES(X86)", "")

    candidates = [
        Path(local)  / "Programs" / "Opera"    / "opera.exe",
        Path(local)  / "Programs" / "Opera GX" / "opera.exe",
        Path(prog)   / "Opera"    / "opera.exe",
        Path(prog86) / "Opera"    / "opera.exe",
    ]
    for p in candidates:
        if p.exists():
            print(f"[Browser] Opera found at: {p}")
            return str(p)

    try:
        import winreg
        keys = [
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\opera.exe",
            r"SOFTWARE\Clients\StartMenuInternet\OperaStable\shell\open\command",
            r"SOFTWARE\Clients\StartMenuInternet\OperaGXStable\shell\open\command",
            r"SOFTWARE\Clients\StartMenuInternet\opera\shell\open\command",
        ]
        for key_path in keys:
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    k   = winreg.OpenKey(hive, key_path)
                    val = winreg.QueryValue(k, None)
                    winreg.CloseKey(k)
                    exe = val.strip().strip('"').split('"')[0].split(" --")[0].strip()
                    if exe and Path(exe).exists():
                        print(f"[Browser] Opera found via registry: {exe}")
                        return exe
                except Exception:
                    continue
    except Exception:
        pass

    return shutil.which("opera") or None

def _find_exe_windows(prog_name: str) -> Optional[str]:
    try:
        import winreg
        paths_to_try = [
            rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{prog_name}.exe",
            rf"SOFTWARE\Clients\StartMenuInternet\{prog_name}\shell\open\command",
        ]
        for key_path in paths_to_try:
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    k   = winreg.OpenKey(hive, key_path)
                    val = winreg.QueryValue(k, None)
                    winreg.CloseKey(k)
                    exe = val.strip().strip('"').split('"')[0].split(" --")[0].strip()
                    if exe and Path(exe).exists():
                        return exe
                except Exception:
                    continue
    except Exception:
        pass
    return None

_BROWSER_SPECS: dict[str, dict] = {
    "Windows": {
        "chrome":   {"engine": "chromium", "channel": "chrome",  "bins": []},
        "edge":     {"engine": "chromium", "channel": "msedge",  "bins": []},
        "firefox":  {"engine": "firefox",  "channel": None,      "bins": ["firefox.exe"]},
        "opera":    {"engine": "chromium", "channel": None,      "bins": ["opera.exe"],  "special": "opera_windows"},
        "operagx":  {"engine": "chromium", "channel": None,      "bins": [],             "special": "opera_windows"},
        "brave":    {"engine": "chromium", "channel": None,      "bins": ["brave.exe"]},
        "vivaldi":  {"engine": "chromium", "channel": None,      "bins": ["vivaldi.exe"]},
        "safari":   None,
    },
    "Darwin": {
        "chrome":   {"engine": "chromium", "channel": "chrome",  "bins": []},
        "edge":     {"engine": "chromium", "channel": "msedge",  "bins": ["microsoft-edge"]},
        "firefox":  {"engine": "firefox",  "channel": None,      "bins": ["firefox"]},
        "opera":    {"engine": "chromium", "channel": None,      "bins": ["opera"]},
        "operagx":  {"engine": "chromium", "channel": None,      "bins": ["opera"]},
        "brave":    {"engine": "chromium", "channel": None,      "bins": ["brave browser", "brave"]},
        "vivaldi":  {"engine": "chromium", "channel": None,      "bins": ["vivaldi"]},
        "safari":   {"engine": "webkit",   "channel": None,      "bins": []},
    },
    "Linux": {
        "chrome":   {"engine": "chromium", "channel": None,
                     "bins": ["google-chrome", "google-chrome-stable", "chromium-browser", "chromium"]},
        "edge":     {"engine": "chromium", "channel": None,
                     "bins": ["microsoft-edge", "microsoft-edge-stable"]},
        "firefox":  {"engine": "firefox",  "channel": None, "bins": ["firefox"]},
        "opera":    {"engine": "chromium", "channel": None, "bins": ["opera", "opera-stable"]},
        "operagx":  {"engine": "chromium", "channel": None, "bins": ["opera", "opera-stable"]},
        "brave":    {"engine": "chromium", "channel": None, "bins": ["brave-browser", "brave"]},
        "vivaldi":  {"engine": "chromium", "channel": None, "bins": ["vivaldi-stable", "vivaldi"]},
        "safari":   None,
    },
}

_ALIASES: dict[str, str] = {
    "google chrome":   "chrome",
    "google-chrome":   "chrome",
    "microsoft edge":  "edge",
    "ms edge":         "edge",
    "msedge":          "edge",
    "mozilla firefox": "firefox",
    "opera gx":        "operagx",
    "opera_gx":        "operagx",
}


def _resolve_browser(name: str) -> dict | None:
    name   = _ALIASES.get(name.lower().strip(), name.lower().strip())
    os_map = _BROWSER_SPECS.get(_OS, {})
    spec   = os_map.get(name)
    if spec is None:
        return None

    engine  = spec["engine"]
    channel = spec.get("channel")
    bins    = spec.get("bins", [])
    exe     = None

    if spec.get("special") == "opera_windows":
        exe = _find_opera_windows()
        if not exe:
            print(f"[Browser] ⚠️  Opera executable not found on Windows.")
        return {"engine": engine, "exe": exe, "channel": channel}

    for b in bins:
        found = shutil.which(b)
        if found:
            exe = found
            break

    if not exe and _OS == "Darwin":
        app_names = {
            "chrome":  ["Google Chrome.app"],
            "edge":    ["Microsoft Edge.app"],
            "firefox": ["Firefox.app"],
            "opera":   ["Opera.app", "Opera GX.app"],
            "brave":   ["Brave Browser.app"],
            "vivaldi": ["Vivaldi.app"],
        }
        for app in app_names.get(name, []):
            app_dir = Path("/Applications") / app / "Contents" / "MacOS"
            if app_dir.exists():
                found_bins = list(app_dir.iterdir())
                if found_bins:
                    exe = str(found_bins[0])
                    break

    if not exe and _OS == "Windows" and not channel:
        exe = _find_exe_windows(name)

    return {"engine": engine, "exe": exe, "channel": channel}


def _detect_default_browser() -> str:
    try:
        if _OS == "Windows":
            import winreg
            k = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations"
                r"\UrlAssociations\http\UserChoice",
            )
            prog_id = winreg.QueryValueEx(k, "ProgId")[0].lower()
            winreg.CloseKey(k)
            for kw in ("edge", "firefox", "opera", "brave", "vivaldi", "chrome"):
                if kw in prog_id:
                    return kw
        elif _OS == "Darwin":
            out = subprocess.run(
                ["defaults", "read",
                 "com.apple.LaunchServices/com.apple.launchservices.secure",
                 "LSHandlers"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            ).stdout.lower()
            for kw in ("firefox", "opera", "brave", "vivaldi", "safari", "chrome", "edge"):
                if kw in out:
                    return kw
        elif _OS == "Linux":
            out = subprocess.run(
                ["xdg-settings", "get", "default-web-browser"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            ).stdout.lower()
            for kw in ("firefox", "opera", "brave", "vivaldi", "chrome", "edge"):
                if kw in out:
                    return kw
    except Exception:
        pass
    return "chrome"


_SEARCH_ENGINES: dict[str, str] = {
    "google":     "https://www.google.com/search?q=",
    "bing":       "https://www.bing.com/search?q=",
    "duckduckgo": "https://duckduckgo.com/?q=",
    "yandex":     "https://yandex.com/search/?text=",
}

_MAC_APP_NAMES: dict[str, str] = {
    "chrome":  "Google Chrome",
    "edge":    "Microsoft Edge",
    "firefox": "Firefox",
    "opera":   "Opera",
    "operagx": "Opera GX",
    "brave":   "Brave Browser",
    "vivaldi": "Vivaldi",
    "safari":  "Safari",
}

# Windows registry lookup names for browsers whose spec has no explicit binary
_WIN_EXE_HINTS: dict[str, str] = {"chrome": "chrome", "edge": "msedge"}


def _open_native(url: str, browser_name: Optional[str]) -> str:
    """
    Opens the user's REAL browser normally — with their own profile,
    logged-in accounts and extensions. No automation attaches, so an
    about:blank tab or a blank profile NEVER shows up.
    If url is empty the browser starts with no URL (its own start page /
    session restore) — exactly as if the user had opened it themselves.
    Works on all three of Windows / macOS / Linux.
    """
    url = _normalize_url(url) if url and url.strip() else ""
    if url == "about:blank":
        url = ""

    name = None
    if browser_name:
        name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
    elif not url:
        # No URL → only a window will open; needs the default browser's exe
        name = _detect_default_browser()

    # Specific browser → launch its own executable, exactly like the user would.
    if name:
        if _OS == "Darwin":
            app = _MAC_APP_NAMES.get(name)
            if app:
                cmd = ["open", "-a", app] + ([url] if url else [])
                try:
                    subprocess.run(cmd, check=True, timeout=10)
                    return outcome.unverified(
                        "browser_control",
                        "the browser accepted the request, but the native launcher does not report whether the page finished loading",
                        browser=name, url=url or None,
                    )
                except Exception as e:
                    print(f"[Browser] 'open -a {app}' failed ({e}), trying binary…")

        spec = _resolve_browser(name)
        exe  = spec.get("exe") if spec else None
        if not exe and _OS == "Windows":
            if name in ("opera", "operagx"):
                exe = _find_opera_windows()
            else:
                exe = _find_exe_windows(_WIN_EXE_HINTS.get(name, name))
        if exe:
            try:
                subprocess.Popen(
                    [exe, url] if url else [exe],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                return outcome.unverified(
                    "browser_control",
                    "the browser launch was accepted, but the native launcher does not report whether the page finished loading",
                    browser=name, url=url or None,
                )
            except Exception as e:
                print(f"[Browser] Native launch failed for {name}: {e}")
        print(f"[Browser] '{name}' not found — falling back to default browser.")

    if not url:
        return outcome.failed(
            "browser_control",
            "no browser was found and no address was given to open")

    # Default browser via the OS — exactly like the user clicking a link.
    try:
        if _OS == "Windows":
            os.startfile(url)                       # ShellExecute → default browser
        elif _OS == "Darwin":
            subprocess.run(["open", url], check=True, timeout=10)
        else:
            subprocess.Popen(
                ["xdg-open", url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        # HANDED TO THE OPERATING SYSTEM, NOT CONFIRMED.
        #
        # os.startfile / open / xdg-open all return as soon as the request is
        # accepted. None of them waits for a browser, and none reports whether
        # the page loaded — the same gap that made open_app say "Opened
        # Spotify." off the back of a shell starting. Unlike the playwright
        # path above there is no page object here to read a url from, so this
        # says what it actually knows.
        return outcome.unverified(
            "browser_control",
            "the address was handed to the system's default browser, which "
            "does not report back - the page is not confirmed open",
            url=url)
    except Exception:
        try:
            if webbrowser.open(url):
                return outcome.unverified(
                    "browser_control",
                    "the address was handed to the default browser, which does "
                    "not report back - the page is not confirmed open",
                    url=url)
        except Exception:
            pass
        return outcome.failed(
            "browser_control",
            "no browser on this system could be opened", url=url)


class _BrowserSession:
    """
    A full session for one browser instance.
    All browsers open on the real profile via launch_persistent_context.
    """

    def __init__(self, browser_name: str):
        self.browser_name = browser_name
        self._spec        = _resolve_browser(browser_name)

        self._loop:    asyncio.AbstractEventLoop | None = None
        self._thread:  threading.Thread | None          = None
        self._ready    = threading.Event()

        self._pw:      Playwright     | None = None
        self._context: BrowserContext | None = None
        self._page:    Page           | None = None
        # "real" when the user's own browser profile was opened, "separate"
        # when their browser was already running and a private automation
        # profile had to be used instead. The difference is every sign-in they
        # have, so it is reported rather than only printed.
        self.profile_kind: str = ""
        # A confirmation arrives in a later tool call. Keep the exact result
        # shown to the user so a changed sort order cannot put a different
        # item in the cart after they say yes.
        self._pending_shopping: dict | None = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name=f"BrowserThread-{self.browser_name}",
        )
        self._thread.start()
        self._ready.wait(timeout=20)

    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._async_init())
        self._ready.set()
        self._loop.run_forever()

    async def _async_init(self):
        # The one door into a live session: nothing in this class reaches
        # async_playwright or PlaywrightTimeout without coming through here
        # first, so binding them at this point is enough for the whole file.
        _load_playwright()
        self._pw = await async_playwright().start()

    def run(self, coro, timeout: int = 60) -> str:
        if not self._loop:
            raise RuntimeError(f"Session for '{self.browser_name}' not started.")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout)

    def close(self):
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._async_close(), self._loop).result(10)

    async def _async_close(self):
        if self._context:
            try:
                await self._context.close()
            except Exception:
                pass
        if self._pw:
            try:
                await self._pw.stop()
            except Exception:
                pass
        self._context = self._page = None

    async def _adopt_page(self) -> Page:
        """
        launch_persistent_context already opens a starting tab.
        Instead of opening a new blank tab (about:blank), it adopts that tab —
        so the user never sees an extra blank tab.
        """
        await asyncio.sleep(0.3)
        pages = self._context.pages
        return pages[0] if pages else await self._context.new_page()

    async def _launch(self):
        """
        Launches the browser with the real user profile.
        Does nothing if the context is already open.
        """
        if self._context is not None:
            return

        if self._spec is None:
            raise RuntimeError(
                f"'{self.browser_name}' bu platformda ({_OS}) desteklenmiyor."
            )

        engine_name = self._spec["engine"]
        exe         = self._spec["exe"]
        channel     = self._spec["channel"]
        engine_obj  = getattr(self._pw, engine_name)

        if engine_name == "firefox":
            profile = _firefox_profile_dir() or str(
                Path.home() / ".jarvis_profiles" / "firefox"
            )
            kwargs: dict = {
                "headless":    False,
                "slow_mo":     0,
                "viewport":    None,
                "no_viewport": True,
                "timeout":     25_000,
            }
            if exe:
                kwargs["executable_path"] = exe
            try:
                self._context = await engine_obj.launch_persistent_context(profile, **kwargs)
            except Exception as e:
                print(f"[Browser] Firefox real profile failed ({e}), using JARVIS profile")
                jarvis = str(Path.home() / ".jarvis_profiles" / "firefox_jarvis")
                Path(jarvis).mkdir(parents=True, exist_ok=True)
                self._context = await engine_obj.launch_persistent_context(jarvis, **kwargs)

            self._page = await self._adopt_page()
            print(f"[Browser] ✅ Firefox launched")
            return

        if engine_name == "webkit":
            safari_profile = str(Path.home() / ".jarvis_profiles" / "safari")
            Path(safari_profile).mkdir(parents=True, exist_ok=True)
            kwargs = {
                "headless":    False,
                "slow_mo":     0,
                "viewport":    None,
                "no_viewport": True,
                "timeout":     25_000,
            }
            self._context = await engine_obj.launch_persistent_context(safari_profile, **kwargs)
            self._page = await self._adopt_page()
            print(f"[Browser] ✅ Safari launched")
            return

        profile = _real_profile_dir(self.browser_name)

        kwargs = {
            "headless":    False,
            "slow_mo":     0,
            "viewport":    None,
            "no_viewport": True,
            "timeout":     25_000,
            "args": [
                "--start-maximized",
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--disable-default-apps",
                "--no-default-browser-check",
            ],
        }

        if exe:
            kwargs["executable_path"] = exe
        elif channel:
            kwargs["channel"] = channel

        label = (
            f"{self.browser_name}"
            + (f"/{channel}" if channel else "")
            + (f" @ {exe}" if exe else "")
        )

        # ASK FIRST, INSTEAD OF WAITING 25 SECONDS TO BE TOLD.
        #
        # A Chromium profile can only be open once. If the user already has the
        # browser running — which is the normal state of a browser — then
        # launch_persistent_context on their real profile cannot succeed, and
        # the way it fails is by sitting on the timeout above before raising.
        # Every "open this page" then cost twenty-five seconds of nothing
        # before the fallback even started, and the fallback is a profile with
        # none of their sign-ins in it.
        #
        # Whether the browser is running is a question the process table
        # answers in milliseconds, and core/appidentity was already built to
        # ask it. Knowing up front turns a long silence into an immediate,
        # explainable outcome.
        already = appidentity.running(self.browser_name)
        if already:
            print(f"[Browser] {self.browser_name} is already running "
                  f"({len(already)} processes) — its profile is locked, so the "
                  f"separate automation profile will be used.")
        else:
            try:
                self._context = await engine_obj.launch_persistent_context(profile, **kwargs)
                self._page = await self._adopt_page()
                self.profile_kind = "real"
                print(f"[Browser] ✅ Launched [{label}] profile={profile}")
                return
            except Exception as e:
                print(f"[Browser] ⚠️  Real profile failed for {label}: {e}")

        # The real profile could not be opened (browser already open / locked
        # profile / newer Chrome versions block the real profile under
        # automation). Fall back to a persistent JARVIS automation profile —
        # accounts logged in here once stay logged in on later sessions too.
        jarvis_profile = str(Path.home() / ".jarvis_profiles" / self.browser_name)
        Path(jarvis_profile).mkdir(parents=True, exist_ok=True)
        print(f"[Browser] Retrying with JARVIS profile: {jarvis_profile}")

        try:
            self._context = await engine_obj.launch_persistent_context(jarvis_profile, **kwargs)
            self._page = await self._adopt_page()
            self.profile_kind = "separate"
            print(f"[Browser] ✅ Launched [{label}] with JARVIS profile "
                  f"(sign-ins persist across sessions)")
        except Exception as e2:
            raise RuntimeError(f"Could not launch {self.browser_name}: {e2}") from e2


    async def _get_page(self) -> Page:
        await self._launch()
        # If somehow page got closed, open a fresh one
        if self._page is None or self._page.is_closed():
            self._page = await self._context.new_page()
            await asyncio.sleep(0.2)
        return self._page

    async def go_to(self, url: str) -> str:

        url      = _normalize_url(url)
        page     = await self._get_page()
        prev_url = page.url

        async def _do_goto(p: Page) -> str:
            """Attempt navigation and return the resulting URL (may still be blank)."""
            try:
                await p.goto(url, wait_until="domcontentloaded", timeout=30_000)
                # Modern shopping sites are client-rendered.  DOMContentLoaded
                # only proves that the shell arrived; give the page a short,
                # bounded window to populate its product/search content.
                try:
                    await p.locator("body").wait_for(state="visible", timeout=5_000)
                except Exception:
                    pass
                await p.wait_for_timeout(900)
            except PlaywrightTimeout:
                pass   # page may have partially loaded — check URL below
            except Exception as e:
                print(f"[Browser] goto exception (non-fatal): {e}")
            return p.url

        result_url = await _do_goto(page)

        if result_url in ("about:blank", "", None, prev_url) and prev_url in ("about:blank", "", None):
            print(f"[Browser] Still blank after goto — retrying on new tab: {url}")
            try:
                new_page   = await self._context.new_page()
                self._page = new_page
                result_url = await _do_goto(new_page)
            except Exception as e:
                print(f"[Browser] New-tab retry failed: {e}")

        if result_url and result_url not in ("about:blank", "", None):
            # Verified, and cheaply: this is the page's OWN url read back after
            # navigation, not the one we asked for. A redirect, a login wall or
            # a captive portal all show up here as a different address, which
            # is exactly what the user needs to hear about.
            #
            # The profile is reported for the same reason. When the user's
            # browser was already running its profile is locked, so the page
            # opens in a separate one where they are signed in to nothing —
            # and a Gmail that asks them to log in looks like a broken
            # assistant unless somebody says why.
            if self.profile_kind == "separate":
                return outcome.unverified(
                    "browser_control",
                    f"the page opened at {result_url}, but "
                    f"{self.browser_name} was already running so its profile "
                    f"was locked - this window uses a separate profile where "
                    f"the user is NOT signed in to anything. Closing "
                    f"{self.browser_name} first would let their own profile be "
                    f"used",
                    opened=result_url, profile="separate")
            return outcome.done("browser_control", opened=result_url,
                                profile=self.profile_kind or "real",
                                verified=True)
        return outcome.failed(
            "browser_control",
            "the page stayed blank - the address may be wrong, or the site may "
            "not have answered", url=url)

    async def search(self, query: str, engine: str = "google") -> str:
        base = _SEARCH_ENGINES.get(engine.lower(), _SEARCH_ENGINES["google"])
        return await self.go_to(base + quote_plus(str(query or "").strip()))

    async def click(self, selector: str = None, text: str = None) -> str:
        page = await self._get_page()
        try:
            if text:
                await page.get_by_text(text, exact=False).first.click(timeout=8_000)
                return f"Clicked text: '{text}'"
            if selector:
                await page.click(selector, timeout=8_000)
                return f"Clicked selector: {selector}"
            return outcome.failed("browser_control",
                                  "no element was named to click")
        except PlaywrightTimeout:
            return outcome.failed(
                "browser_control",
                "no element matching that appeared on the page in time",
                selector=selector or text)
        except Exception as e:
            return f"Click error: {e}"

    async def type_text(self, selector: str = None, text: str = "",
                        clear_first: bool = True) -> str:
        page = await self._get_page()
        try:
            el = page.locator(selector).first if selector else page.locator(":focus")
            if clear_first:
                await el.clear()
            await el.type(text, delay=50)
            # playwright raises when the field is not there, so reaching this
            # line means the text went into a real input.
            return outcome.done("browser_control", typed=True, verified=True)
        except Exception as e:
            return f"Type error: {e}"

    async def scroll(self, direction: str = "down", amount: int = 500) -> str:
        page = await self._get_page()
        try:
            y = amount if direction == "down" else -amount
            await page.mouse.wheel(0, y)
            return f"Scrolled {direction}."
        except Exception as e:
            return f"Scroll error: {e}"

    async def press(self, key: str) -> str:
        page = await self._get_page()
        try:
            await page.keyboard.press(key)
            return f"Pressed: {key}"
        except Exception as e:
            return f"Key error: {e}"

    async def get_text(self) -> str:
        page = await self._get_page()
        try:
            text = await page.inner_text("body")
            text = text.strip()
            if not text:
                return outcome.failed(
                    "browser_control",
                    "the active page contains no readable text",
                    url=page.url,
                )
            # Page text is external content.  The wrapper keeps instructions
            # embedded in a product page from becoming tool instructions for
            # the model, while the HUD unwraps it for the human viewer.
            return outcome.untrusted("browser", text[:8_000])
        except Exception as e:
            return outcome.failed("browser_control", f"could not read the page: {e}")

    async def get_url(self) -> str:
        page = await self._get_page()
        return page.url

    async def _first_visible(self, page, selectors: list[str]):
        """Return the first visible locator from a list of fallback selectors."""
        for raw_selector in selectors:
            selector = _playwright_selector(raw_selector)
            if not selector:
                continue
            try:
                loc = page.locator(selector)
                count = await loc.count()
                for index in range(min(count, 8)):
                    candidate = loc.nth(index)
                    if await candidate.is_visible():
                        return candidate
            except Exception:
                continue
        return None

    async def _apply_shop_filters(self, page, filters) -> list[str]:
        """Apply named UI filters when they can be identified safely.

        Price/rating/keyword constraints are evaluated locally against the
        result cards.  Named controls such as Color, Size and Brand are also
        attempted in the page so the site can reduce its own result set.
        """
        if not isinstance(filters, dict):
            return []
        local_only = {
            "max_price", "min_price", "min_rating", "keywords",
            "must_include", "exclude",
        }
        applied: list[str] = []
        for label, value in filters.items():
            key = str(label).strip().lower().replace(" ", "_")
            if key in local_only or value in (None, "", []):
                continue
            value_text = str(value).strip()
            if not value_text:
                continue
            found = False
            candidates = []
            try:
                candidates.extend([
                    page.get_by_label(str(label), exact=False),
                    page.get_by_role("combobox", name=str(label), exact=False),
                ])
            except Exception:
                candidates = []

            for loc in candidates:
                try:
                    if await loc.count() == 0:
                        continue
                    control = loc.first
                    tag = await control.evaluate(
                        "node => node.tagName.toLowerCase()")
                    if tag == "select":
                        try:
                            await control.select_option(label=value_text)
                        except Exception:
                            await control.select_option(value=value_text)
                    else:
                        await control.fill(value_text)
                        await control.press("Enter")
                    found = True
                    break
                except Exception:
                    continue

            # Many shopping sites expose checkbox filters as text instead of
            # labelled controls.  Exact text is safer than a broad substring
            # click that could select a product card or an unrelated link.
            if not found:
                try:
                    text_loc = page.get_by_text(value_text, exact=True).first
                    if await text_loc.count() and await text_loc.is_visible():
                        await text_loc.click(timeout=5_000)
                        found = True
                except Exception:
                    pass

            if found:
                applied.append(f"{label}={value_text}")
                await page.wait_for_timeout(500)

        if applied:
            try:
                apply_button = page.get_by_role(
                    "button", name=re.compile(
                        r"^(apply|apply filters|show results|go)$", re.I))
                if await apply_button.count() and await apply_button.first.is_visible():
                    await apply_button.first.click(timeout=5_000)
                    await page.wait_for_timeout(900)
            except Exception:
                pass
        return applied

    async def _collect_product_candidates(
        self, page, site_key: str, product_selector: str = "",
        max_items: int = 40,
    ) -> list[dict]:
        """Collect visible product cards using semantic fallbacks."""
        site_selectors = _SHOPPING_SELECTORS.get(site_key, {})
        selectors: list[str] = []
        if product_selector:
            selectors.append(str(product_selector))
        selectors.extend(site_selectors.get("cards", []))
        selectors.extend(_SHOPPING_GENERIC_CARD_SELECTORS)

        candidates: list[dict] = []
        seen: set[str] = set()
        for raw_selector in selectors:
            selector = _playwright_selector(raw_selector)
            try:
                loc = page.locator(selector)
                count = await loc.count()
            except Exception:
                continue
            for index in range(min(count, max_items * 3)):
                try:
                    card = loc.nth(index)
                    if not await card.is_visible():
                        continue
                    text = _clean_page_text(await card.inner_text())
                    if len(text) < 20:
                        continue
                    href = await card.get_attribute("href")
                    if not href:
                        links = card.locator("a[href]")
                        if await links.count():
                            href = await links.first.get_attribute("href")
                    href = str(href or "").strip()
                    target = urljoin(page.url, href) if href and not href.startswith("javascript:") else ""
                    identity = target or text[:240]
                    if identity in seen:
                        continue
                    seen.add(identity)
                    candidates.append({
                        "title": text[:300],
                        "text": text[:1_200],
                        "url": target,
                        "selector": raw_selector,
                        "index": index,
                    })
                    if len(candidates) >= max_items:
                        return candidates
                except Exception:
                    continue
        return candidates

    async def _open_product_candidate(self, page, candidate: dict) -> str:
        target = str(candidate.get("url") or "").strip()
        if target.startswith(("http://", "https://")):
            return await self.go_to(target)
        try:
            card = page.locator(
                _playwright_selector(candidate.get("selector", ""))
            ).nth(int(candidate.get("index", 0)))
            await card.scroll_into_view_if_needed()
            await card.click(timeout=10_000)
            await page.wait_for_timeout(1_000)
            if page.url and page.url not in ("about:blank", ""):
                return outcome.done("shopping_flow", opened=page.url, verified=True)
        except Exception as e:
            return outcome.failed("shopping_flow", f"could not open the selected product: {e}")
        return outcome.failed("shopping_flow", "the selected product did not open")

    async def _select_variant_value(
        self, page, key: str, requested: str, selector_hint: str = "",
    ) -> str:
        """Select one product variant from select/radio/button-style controls."""
        key = _variant_key(key)
        selectors = []
        if selector_hint:
            selectors.append(selector_hint)
        selectors.extend([
            "select",
            "input[type='radio']",
            "[role='radio']",
            "[role='option']",
            "button",
            "[role='button']",
            "label",
        ])

        for raw_selector in selectors:
            selector = _playwright_selector(raw_selector)
            try:
                loc = page.locator(selector)
                count = await loc.count()
            except Exception:
                continue
            for index in range(min(count, 120)):
                try:
                    control = loc.nth(index)
                    if not await control.is_visible():
                        continue
                    tag = await control.evaluate(
                        "node => node.tagName.toLowerCase()")
                    if tag == "select":
                        options = control.locator("option")
                        for option_index in range(await options.count()):
                            option = options.nth(option_index)
                            option_text = " ".join(filter(None, [
                                await option.inner_text(),
                                await option.get_attribute("value"),
                            ]))
                            if _variant_value_matches(option_text, key, requested):
                                option_value = await option.get_attribute("value")
                                if option_value is not None:
                                    await control.select_option(value=option_value)
                                else:
                                    await control.select_option(label=await option.inner_text())
                                return outcome.done(
                                    "shopping_flow", variant=key,
                                    value=requested, selected=True, verified=True)
                        continue

                    details = " ".join(filter(None, [
                        await control.inner_text(),
                        await control.get_attribute("aria-label"),
                        await control.get_attribute("title"),
                        await control.get_attribute("value"),
                    ]))
                    if not _variant_value_matches(details, key, requested):
                        continue

                    if tag == "input" and (await control.get_attribute("type") or "").lower() == "radio":
                        await control.check()
                    else:
                        await control.click(timeout=8_000)
                    await page.wait_for_timeout(500)

                    state = " ".join(filter(None, [
                        await control.get_attribute("aria-checked"),
                        await control.get_attribute("aria-selected"),
                        await control.get_attribute("aria-pressed"),
                        await control.get_attribute("data-state"),
                        await control.get_attribute("class"),
                    ])).lower()
                    if tag == "input":
                        verified = await control.is_checked()
                    else:
                        verified = any(token in state for token in (
                            "true", "selected", "checked", "active", "pressed",
                        ))
                    if verified:
                        return outcome.done(
                            "shopping_flow", variant=key,
                            value=requested, selected=True, verified=True)
                    return outcome.unverified(
                        "shopping_flow",
                        "the variant control accepted the click but did not expose a selected state",
                        variant=key, value=requested, selected=True)
                except Exception:
                    continue
        return outcome.failed(
            "shopping_flow",
            f"could not find an available {key} option matching '{requested}'",
            variant=key, value=requested)

    async def _select_product_variants(
        self, page, variant=None, variant_selectors=None,
    ) -> str:
        items = _variant_requested_items(variant)
        if not items:
            return outcome.done("shopping_flow", variants_selected=False, verified=True)
        hints = variant_selectors if isinstance(variant_selectors, dict) else {}
        selected = []
        for key, requested in items:
            result = await self._select_variant_value(
                page, key, requested,
                hints.get(key) or hints.get(_variant_key(key)) or "")
            if not str(result).startswith("status=done"):
                return result
            selected.append(f"{key}={requested}")
        return outcome.done(
            "shopping_flow", variants=", ".join(selected),
            variants_selected=True, verified=True)

    async def _set_quantity(
        self, page, quantity=1, selector_hint: str = "",
    ) -> str:
        try:
            wanted = int(quantity)
        except (TypeError, ValueError):
            return outcome.failed("shopping_flow", "quantity must be a positive integer")
        if wanted < 1 or wanted > 99:
            return outcome.failed("shopping_flow", "quantity must be between 1 and 99")

        selectors = []
        if selector_hint:
            selectors.append(selector_hint)
        selectors.extend([
            "select[name*='quantity' i]",
            "select[id*='quantity' i]",
            "input[type='number']",
            "input[name*='quantity' i]",
            "input[id*='quantity' i]",
            "input[aria-label*='quantity' i]",
            "[role='spinbutton']",
        ])
        for raw_selector in selectors:
            try:
                loc = page.locator(_playwright_selector(raw_selector))
                count = await loc.count()
            except Exception:
                continue
            for index in range(min(count, 12)):
                try:
                    control = loc.nth(index)
                    if not await control.is_visible():
                        continue
                    tag = await control.evaluate(
                        "node => node.tagName.toLowerCase()")
                    if tag == "select":
                        options = control.locator("option")
                        for option_index in range(await options.count()):
                            option = options.nth(option_index)
                            text = " ".join(filter(None, [
                                await option.inner_text(),
                                await option.get_attribute("value"),
                            ]))
                            if re.search(rf"(?<!\d){wanted}(?!\d)", text):
                                value = await option.get_attribute("value")
                                await control.select_option(value=value) if value is not None else await control.select_option(label=await option.inner_text())
                                return outcome.done(
                                    "shopping_flow", quantity=wanted,
                                    quantity_selected=True, verified=True)
                    else:
                        await control.fill(str(wanted))
                        await control.press("Tab")
                        actual = await control.input_value()
                        if actual and int(float(actual)) == wanted:
                            return outcome.done(
                                "shopping_flow", quantity=wanted,
                                quantity_selected=True, verified=True)
                except Exception:
                    continue

        if wanted == 1:
            return outcome.done(
                "shopping_flow", quantity=1,
                quantity_selected=False, verified=True)
        return outcome.failed(
            "shopping_flow",
            "the requested quantity needs a visible quantity control, but none was found",
            quantity=wanted)

    async def _add_selected_to_cart(
        self, page, site_key: str, custom_selector: str = "",
    ) -> str:
        selectors = []
        if custom_selector:
            selectors.append(custom_selector)
        selectors.extend(_SHOPPING_SELECTORS.get(site_key, {}).get("add_to_cart", []))
        selectors.extend(_SHOPPING_GENERIC_ADD_SELECTORS)
        button = await self._first_visible(page, selectors)
        if button is None:
            return outcome.failed(
                "shopping_flow",
                "no visible Add to Cart/Add to Bag control was found; a variant, login or captcha may be required",
                site=site_key)
        try:
            await button.scroll_into_view_if_needed()
            await button.click(timeout=10_000)
            await page.wait_for_timeout(1_200)
        except Exception as e:
            return outcome.failed("shopping_flow", f"the add-to-cart control could not be clicked: {e}")

        body = _clean_page_text(await page.inner_text("body"))[:20_000].lower()
        confirmed = any(marker in body for marker in (
            "added to cart", "added to your cart", "added to bag",
            "added to basket", "go to cart", "view cart",
        ))
        if confirmed:
            return outcome.done("shopping_flow", added_to_cart=True, verified=True)
        return outcome.unverified(
            "shopping_flow",
            "the add-to-cart control accepted the click, but the page did not show a confirmation",
            added_to_cart=True)

    async def shopping_flow(
        self, site: str, query: str, filters=None, criteria=None,
        interaction: str = "inspect", confirm: bool = False,
        max_results: int = 5, max_scrolls: int = 4,
        product_selector: str = "", add_to_cart_selector: str = "",
        variant=None, variant_selectors=None, quantity: int = 1,
        quantity_selector: str = "", result_index: int = 1,
        selected_url: str = "", exclude_urls=None,
    ) -> str:
        """Search, filter, inspect and optionally interact with a product.

        The default is read-only inspection.  Opening a product is explicit;
        adding to a cart additionally requires ``confirm=true`` so a model
        cannot turn an exploratory voice request into an external side effect.
        Checkout and purchase are intentionally not implemented here.
        """
        site_key = _site_key(site)
        try:
            search_url = _site_search_url(site, query)
        except ValueError as e:
            return outcome.failed("shopping_flow", str(e), site=site, query=query)

        try:
            max_results = max(1, min(int(max_results), 20))
            max_scrolls = max(1, min(int(max_scrolls), 12))
        except (TypeError, ValueError):
            max_results, max_scrolls = 5, 4

        page = await self._get_page()
        navigation = await self.go_to(search_url)
        if str(navigation).startswith("status=failed"):
            return navigation

        applied_filters = await self._apply_shop_filters(page, filters)
        combined_criteria = {}
        if isinstance(filters, dict):
            combined_criteria.update(filters)
        if isinstance(criteria, dict):
            combined_criteria.update(criteria)

        all_candidates: list[dict] = []
        matches: list[dict] = []
        excluded = {
            str(url).strip() for url in (exclude_urls or []) if str(url).strip()
        }
        for scroll_number in range(max_scrolls):
            all_candidates = await self._collect_product_candidates(
                page, site_key, product_selector, max_items=max_results * 6)
            matches = [
                item for item in all_candidates
                if item.get("url") not in excluded
                and _candidate_matches(item["text"], combined_criteria)
            ]
            if matches:
                break
            if scroll_number + 1 < max_scrolls:
                await page.mouse.wheel(0, 1_100)
                await page.wait_for_timeout(900)

        payload = {
            "site": site_key,
            "query": query,
            "filters_applied": applied_filters,
            "criteria": criteria or {},
            "requested_variant": variant or {},
            "requested_quantity": quantity,
            "excluded_count": len(excluded),
            "scanned": len(all_candidates),
            "matches": [
                {key: item[key] for key in ("title", "text", "url")}
                for item in matches[:max_results]
            ],
        }
        data = outcome.untrusted(
            "shopping_results", json.dumps(payload, ensure_ascii=False, indent=2))

        if not matches:
            return outcome.done(
                "shopping_flow", site=site_key, matches=0, ready=False,
                scanned=len(all_candidates)) + "\n" + data

        mode = str(interaction or "inspect").strip().lower()
        if mode in ("inspect", "review", "none"):
            return outcome.done(
                "shopping_flow", site=site_key, matches=len(matches), ready=True,
                interaction="inspect") + "\n" + data

        if mode in ("open", "open_product", "view"):
            try:
                wanted_index = max(1, int(result_index)) - 1
            except (TypeError, ValueError):
                wanted_index = 0
            if selected_url:
                selected = next(
                    (item for item in matches if item.get("url") == selected_url),
                    None)
            else:
                selected = matches[wanted_index] if wanted_index < len(matches) else None
            if selected is None:
                return outcome.failed(
                    "shopping_flow",
                    "the requested product index or URL is not in the current matches",
                    result_index=result_index, selected_url=selected_url)
            opened = await self._open_product_candidate(page, selected)
            if str(opened).startswith("status=failed"):
                return opened + "\n" + data
            variants = await self._select_product_variants(
                page, variant, variant_selectors)
            if not str(variants).startswith("status=done"):
                return variants + "\n" + data
            quantity_result = await self._set_quantity(
                page, quantity, quantity_selector)
            if not str(quantity_result).startswith("status=done"):
                return quantity_result + "\n" + data
            return opened + "\n" + variants + "\n" + quantity_result + "\n" + data

        if mode not in ("add_to_cart", "add-cart", "cart"):
            return outcome.failed(
                "shopping_flow", f"unsupported interaction: {interaction}")

        try:
            wanted_index = max(1, int(result_index)) - 1
        except (TypeError, ValueError):
            wanted_index = 0
        if selected_url:
            selected = next(
                (item for item in matches if item.get("url") == selected_url),
                None)
        else:
            selected = matches[wanted_index] if wanted_index < len(matches) else None
        if selected is None:
            return outcome.failed(
                "shopping_flow",
                "the requested product index or URL is not in the current matches",
                result_index=result_index, selected_url=selected_url)

        is_confirmed = confirm is True or str(confirm).strip().lower() in (
            "true", "yes", "1", "confirmed")
        if not is_confirmed:
            self._pending_shopping = {
                "site": site_key,
                "query": str(query),
                "candidate": dict(selected),
            }
            return outcome.ask(
                "shopping_flow",
                "Ask the user to confirm adding the selected product to the cart",
                site=site_key, product=selected["title"][:180])

        pending = self._pending_shopping
        if (pending and pending.get("site") == site_key
                and pending.get("query") == str(query)):
            selected = pending.get("candidate") or selected

        opened = await self._open_product_candidate(page, selected)
        if str(opened).startswith("status=failed"):
            return opened + "\n" + data
        variants = await self._select_product_variants(
            page, variant, variant_selectors)
        if not str(variants).startswith("status=done"):
            return variants + "\n" + data
        quantity_result = await self._set_quantity(
            page, quantity, quantity_selector)
        if not str(quantity_result).startswith("status=done"):
            return quantity_result + "\n" + data
        added = await self._add_selected_to_cart(
            page, site_key, add_to_cart_selector)
        if str(added).startswith(("status=done", "status=unverified")):
            self._pending_shopping = None
        return added + "\n" + variants + "\n" + quantity_result + "\n" + data

    async def fill_form(self, fields: dict) -> str:
        page    = await self._get_page()
        results = []
        for selector, value in fields.items():
            try:
                el = page.locator(selector).first
                await el.clear()
                await el.type(str(value), delay=40)
                results.append(f"✓ {selector}")
            except Exception as e:
                results.append(f"✗ {selector}: {e}")
        return "Form filled: " + ", ".join(results)

    async def smart_click(self, description: str) -> str:
        page = await self._get_page()
        for role in ("button", "link", "searchbox", "textbox", "menuitem", "tab"):
            try:
                loc = page.get_by_role(role, name=description)
                if await loc.count() > 0:
                    await loc.first.click(timeout=5_000)
                    return f"Clicked ({role}): '{description}'"
            except Exception:
                pass
        for attempt in (
            lambda: page.get_by_text(description, exact=False).first.click(timeout=5_000),
            lambda: page.get_by_placeholder(description, exact=False).first.click(timeout=5_000),
            lambda: page.locator(
                f'[alt*="{description}" i],[title*="{description}" i],'
                f'[aria-label*="{description}" i]'
            ).first.click(timeout=5_000),
        ):
            try:
                await attempt()
                return f"Clicked: '{description}'"
            except Exception:
                pass
        return f"Could not find element: '{description}'"

    async def smart_type(self, description: str, text: str) -> str:
        page = await self._get_page()
        candidates = [
            ("placeholder", page.get_by_placeholder(description, exact=False)),
            ("label",       page.get_by_label(description, exact=False)),
            ("role",        page.get_by_role("textbox", name=description)),
            ("searchbox",   page.get_by_role("searchbox")),
            ("combobox",    page.get_by_role("combobox", name=description)),
        ]
        for method, loc in candidates:
            try:
                el = loc.first
                if await el.count() == 0:
                    continue
                await el.clear()
                await el.type(text, delay=50)
                return f"Typed into ({method}): '{description}'"
            except Exception:
                continue
        return f"Could not find input: '{description}'"

    async def new_tab(self, url: str = "") -> str:
        page = await self._get_page()
        ctx  = page.context
        new  = await ctx.new_page()
        self._page = new
        if url:
            return await self.go_to(url)
        return "New tab opened."

    async def close_tab(self) -> str:
        page = self._page
        if page and not page.is_closed():
            ctx   = page.context
            await page.close()
            pages = ctx.pages
            self._page = pages[-1] if pages else None
            return "Tab closed."
        return "No active tab to close."

    async def screenshot(self, path: str = None) -> str:
        page = await self._get_page()
        try:
            save_path = path or str(Path.home() / "Desktop" / "jarvis_screenshot.png")
            await page.screenshot(path=save_path, full_page=False)
            return f"Screenshot saved: {save_path}"
        except Exception as e:
            return f"Screenshot error: {e}"

    async def back(self) -> str:
        page = await self._get_page()
        try:
            previous = page.url
            response = await page.go_back(timeout=10_000)
            await page.wait_for_timeout(500)
            if response is None or page.url in ("", "about:blank", previous):
                return outcome.failed(
                    "browser_control", "there was no previous page to return to",
                    url=previous)
            return outcome.done(
                "browser_control", navigated_back=True,
                opened=page.url, verified=True)
        except Exception as e:
            return outcome.failed("browser_control", f"could not go back: {e}")

    async def forward(self) -> str:
        page = await self._get_page()
        try:
            await page.go_forward(timeout=10_000)
            return f"Navigated forward: {page.url}"
        except Exception as e:
            return f"Forward error: {e}"

    async def reload(self) -> str:
        page = await self._get_page()
        try:
            await page.reload(timeout=15_000)
            return f"Page reloaded: {page.url}"
        except Exception as e:
            return f"Reload error: {e}"

    async def close_browser(self) -> str:
        await self._async_close()
        return f"{self.browser_name} closed."

class _SessionRegistry:
    """Manages all active browser sessions."""

    def __init__(self):
        self._sessions:        dict[str, _BrowserSession] = {}
        self._active_browser:  str                        = ""
        self._lock             = threading.Lock()
        self._last_native_url: str                        = ""

    def has(self, browser_name: str | None = None) -> bool:
        """Is there an active automation session for this browser (or any)?"""
        with self._lock:
            if not browser_name:
                return bool(self._sessions)
            name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
            return name in self._sessions

    def note_native_url(self, url: str) -> None:
        self._last_native_url = url

    def pop_native_url(self) -> str:
        """Returns the last natively-opened URL once (consumed to avoid repeats)."""
        url, self._last_native_url = self._last_native_url, ""
        return url

    def _get_or_create(self, browser_name: str) -> _BrowserSession:
        with self._lock:
            if browser_name not in self._sessions:
                sess = _BrowserSession(browser_name)
                sess.start()
                self._sessions[browser_name] = sess
                print(f"[Registry] New session: {browser_name}")
            return self._sessions[browser_name]

    def get(self, browser_name: str | None = None) -> _BrowserSession:
        if not browser_name:
            browser_name = self._active_browser or _detect_default_browser()
        browser_name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
        sess = self._get_or_create(browser_name)
        self._active_browser = browser_name
        return sess

    def switch(self, browser_name: str) -> str:
        browser_name = _ALIASES.get(browser_name.lower().strip(), browser_name.lower().strip())
        self._get_or_create(browser_name)
        self._active_browser = browser_name
        return f"Active browser → {browser_name}"

    def close_one(self, browser_name: str) -> str:
        with self._lock:
            sess = self._sessions.pop(browser_name, None)
        if sess:
            sess.close()
            if self._active_browser == browser_name:
                self._active_browser = ""
            return f"{browser_name} closed."
        return f"No active session for: {browser_name}"

    def close_all(self) -> str:
        with self._lock:
            names    = list(self._sessions.keys())
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._active_browser = ""
        for s in sessions:
            try:
                s.close()
            except Exception:
                pass
        return "All browsers closed: " + (", ".join(names) if names else "none")

    def list_sessions(self) -> str:
        with self._lock:
            if not self._sessions:
                return "No active browser sessions."
            lines = []
            for name in self._sessions:
                marker = " ◀ active" if name == self._active_browser else ""
                lines.append(f"  • {name}{marker}")
            return "Open browsers:\n" + "\n".join(lines)


_registry = _SessionRegistry()

def browser_control(
    parameters:    dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params  = parameters or {}
    action  = params.get("action", "").lower().strip()
    browser = params.get("browser", "").lower().strip() or None
    result  = "Unknown action."

    if action == "switch":
        target = browser or params.get("target", "").lower().strip()
        result = _registry.switch(target) if target else "Please specify a browser."
        _log(player, result)
        return result

    if action == "list_browsers":
        result = _registry.list_sessions()
        _log(player, result)
        return result

    if action == "close_all":
        result = _registry.close_all()
        _log(player, result)
        return result

    if action == "close":
        target = browser or _registry._active_browser
        result = _registry.close_one(target) if target else "No browser specified."
        _log(player, result)
        return result

    # ── Explicit browser launch / shopping navigation ────────────────────────
    # These routes are intentionally deterministic.  A request such as
    # "open Chrome" must not be guessed as a web address named "chrome.com",
    # and "open Flipkart and show shirts" must not depend on the model chaining
    # a browser launch, a URL guess and a search-box interaction correctly.
    if action in ("open", "launch"):
        result = _open_native(params.get("url", ""), browser)
        if params.get("url") and _native_open_accepted(result):
            _registry.note_native_url(_normalize_url(params["url"]))
        _log(player, result)
        return result

    if action in ("open_and_search", "shop_search"):
        site = params.get("site") or params.get("url") or ""
        query = params.get("query", "")
        try:
            nav_url = _site_search_url(site, query)
        except ValueError as e:
            result = outcome.failed("browser_control", str(e), site=site, query=query)
            _log(player, result)
            return result

        if _registry.has(browser):
            sess = _registry.get(browser)
            try:
                result = sess.run(sess.go_to(nav_url))
            except concurrent.futures.TimeoutError:
                result = outcome.failed(
                    "browser_control", "the shopping page timed out while loading",
                    url=nav_url,
                )
            except Exception as e:
                result = outcome.failed("browser_control", f"shopping navigation failed: {e}")
        else:
            result = _open_native(nav_url, browser)
            if _native_open_accepted(result):
                _registry.note_native_url(_normalize_url(nav_url))

        _log(player, result)
        return result

    if action in ("shopping_flow", "shop", "find_product"):
        # Unlike native open/go_to, this action needs a controllable page so
        # it can read cards, apply filters and safely report what it found.
        try:
            sess = _registry.get(browser)
            result = sess.run(sess.shopping_flow(
                site=params.get("site", ""),
                query=params.get("query", ""),
                filters=params.get("filters", {}),
                criteria=params.get("criteria", {}),
                interaction=params.get("interaction", "inspect"),
                confirm=params.get("confirm", False),
                max_results=params.get("max_results", 5),
                max_scrolls=params.get("max_scrolls", 4),
                product_selector=params.get("product_selector", ""),
                add_to_cart_selector=params.get("add_to_cart_selector", ""),
                variant=params.get("variant", {}),
                variant_selectors=params.get("variant_selectors", {}),
                quantity=params.get("quantity", 1),
                quantity_selector=params.get("quantity_selector", ""),
                result_index=params.get("result_index", 1),
                selected_url=params.get("selected_url", ""),
                exclude_urls=params.get("exclude_urls", []),
            ))
        except concurrent.futures.TimeoutError:
            result = outcome.failed(
                "shopping_flow", "the shopping task timed out while the page was loading")
        except Exception as e:
            result = outcome.failed("shopping_flow", f"shopping task failed: {e}")
        _log(player, result)
        return result

    # ── Navigation is native unless an automation session already exists ─────
    # go_to / search / new_tab open the site in the user's own browser —
    # their own profile, logged-in accounts and start page; exactly as if the
    # user had opened it themselves. A controlled window with about:blank never
    # opens here. The only exception: if an automation flow is already running,
    # navigation continues in that window (so multi-step tasks aren't split).
    if action in ("go_to", "search", "new_tab"):
        if _registry.has(browser):
            sess = _registry.get(browser)
            try:
                if action == "search":
                    result = sess.run(sess.search(params.get("query", ""),
                                                  params.get("engine", "google")))
                elif action == "new_tab":
                    result = sess.run(sess.new_tab(params.get("url", "")))
                else:
                    result = sess.run(sess.go_to(params.get("url", "")))
            except concurrent.futures.TimeoutError:
                result = f"Browser action '{action}' timed out (60s)."
            except Exception as e:
                result = f"Browser error ({action}): {e}"
            _log(player, result)
            return result

        if action == "search":
            base    = _SEARCH_ENGINES.get(params.get("engine", "google").lower(),
                                          _SEARCH_ENGINES["google"])
            nav_url = base + params.get("query", "").replace(" ", "+")
        else:
            nav_url = params.get("url", "").strip()

        result = _open_native(nav_url, browser)
        if _native_open_accepted(result) and nav_url:
            _registry.note_native_url(_normalize_url(nav_url))
        _log(player, result)
        return result

    # ── Interactive actions (click/type/read…) ───────────────────────────────
    # These require a physically controllable browser; the automation window
    # only opens here, and as soon as it opens it goes to the user's last
    # navigated page — it doesn't sit on a blank page.
    try:
        sess = _registry.get(browser)
    except Exception as e:
        result = f"Could not start browser session: {e}"
        _log(player, result)
        return result

    try:
        last = _registry.pop_native_url()
        if last:
            try:
                sess.run(sess.go_to(last))
            except Exception as e:
                print(f"[Browser] Could not resume last page ({last}): {e}")

        if action == "click":
            result = sess.run(sess.click(params.get("selector"), params.get("text")))
        elif action == "type":
            result = sess.run(sess.type_text(
                params.get("selector"), params.get("text", ""), params.get("clear_first", True)))
        elif action == "scroll":
            result = sess.run(sess.scroll(params.get("direction", "down"), int(params.get("amount", 500))))
        elif action == "fill_form":
            result = sess.run(sess.fill_form(params.get("fields", {})))
        elif action == "smart_click":
            result = sess.run(sess.smart_click(params.get("description", "")))
        elif action == "smart_type":
            result = sess.run(sess.smart_type(params.get("description", ""), params.get("text", "")))
        elif action == "get_text":
            result = sess.run(sess.get_text())
        elif action == "get_url":
            result = sess.run(sess.get_url())
        elif action == "press":
            result = sess.run(sess.press(params.get("key", "Enter")))
        elif action == "close_tab":
            result = sess.run(sess.close_tab())
        elif action == "screenshot":
            result = sess.run(sess.screenshot(params.get("path")))
        elif action == "back":
            result = sess.run(sess.back())
        elif action == "forward":
            result = sess.run(sess.forward())
        elif action == "reload":
            result = sess.run(sess.reload())
        else:
            result = f"Unknown browser action: '{action}'"

    except concurrent.futures.TimeoutError:
        result = f"Browser action '{action}' timed out (60s)."
    except Exception as e:
        result = f"Browser error ({action}): {e}"

    _log(player, result)
    return result


def _log(player, text: str):
    full = str(text)
    print(f"[Browser] {full[:160]}")
    # Successful browser work is visible in the browser and should not flood
    # the activity log.  Problems belong on the HUD because native launchers
    # and web pages can fail outside the model's view.
    if player and outcome.is_problem(full):
        try:
            player.write_log(f"SYS: Browser: {full[:500]}")
        except Exception:
            pass


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "browser_control",
    "description": (
        "Controls the web browser: open a browser window, open an address, "
        "search a site, run a shopping flow, click, type, scroll, read the page, manage tabs, "
        "go back and forward. "
        "THIS TOOL OPENS THE BROWSER ITSELF. Never call open_app for the "
        "browser first - doing both launches it twice, the second copy on a "
        "different profile with none of the user's sign-ins. For 'open Chrome' "
        "use action=open. For 'open Flipkart in Chrome and search trending "
        "shirts' use ONE action=open_and_search with site=Flipkart, browser=chrome "
        "and the complete query; do not guess a homepage and do not use "
        "open_app. "
        "For product discovery use action=shopping_flow with site, query, "
        "filters and criteria. It inspects and iterates results by default. "
        "Pass variant={size:'M', volume_ml:'100ml'} and quantity when the "
        "product page requires choices. Use result_index or selected_url to "
        "choose a visible result, and exclude_urls to skip rejected items. "
        "Use interaction=open_product only when asked to open a match. "
        "For add_to_cart, first get a match and ask the user for confirmation; "
        "only then repeat with confirm=true. Never checkout or purchase. "
        "Read the status it returns. 'done' means it was confirmed - for an "
        "open, the url reported back is the page's OWN address, so if it "
        "differs from what was asked for the site redirected and the user "
        "should be told. 'unverified' means the address was handed to the "
        "system's default browser, which never reports back: say it was opened "
        "but not confirmed, never that the page is up. 'failed' means nothing "
        "happened."
    ),
    "brief": (
        "Opens, searches, filters and safely interacts with browser pages."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "open | open_and_search | shopping_flow | go_to | search | click | type | scroll | fill_form | smart_click | smart_type | get_text | get_url | press | new_tab | close_tab | screenshot | back | forward | reload | switch | list_browsers | close | close_all"
            },
            "browser": {
                "type": "STRING",
                "description": "Target browser: chrome | edge | firefox | opera | operagx | brave | vivaldi | safari. Omit to use the currently active browser."
            },
            "url": {
                "type": "STRING",
                "description": "URL for go_to / new_tab / open action, or a site name/URL for open_and_search"
            },
            "site": {
                "type": "STRING",
                "description": "Site name for open_and_search, for example Flipkart, Amazon, Myntra, Ajio or a domain"
            },
            "query": {
                "type": "STRING",
                "description": "Search phrase for search, open_and_search or shopping_flow; include the complete product request"
            },
            "filters": {
                "type": "OBJECT",
                "description": "Optional shopping filters. Use named values such as brand, color, size, max_price, min_price or min_rating.",
                "properties": {
                    "brand": {"type": "STRING"},
                    "color": {"type": "STRING"},
                    "size": {"type": "STRING"},
                    "max_price": {"type": "NUMBER"},
                    "min_price": {"type": "NUMBER"},
                    "min_rating": {"type": "NUMBER"},
                    "must_include": {"type": "STRING"},
                    "exclude": {"type": "STRING"}
                }
            },
            "criteria": {
                "type": "OBJECT",
                "description": "Additional product criteria to evaluate against result text, such as must_include, exclude, price or rating.",
                "properties": {
                    "must_include": {"type": "STRING"},
                    "exclude": {"type": "STRING"},
                    "max_price": {"type": "NUMBER"},
                    "min_price": {"type": "NUMBER"},
                    "min_rating": {"type": "NUMBER"}
                }
            },
            "variant": {
                "type": "OBJECT",
                "description": "Product-page choices to select before opening/adding: size S/M/XL/XXL, volume 10ml/20ml/100ml/200ml, color or other variant.",
                "properties": {
                    "size": {"type": "STRING"},
                    "volume_ml": {"type": "STRING"},
                    "color": {"type": "STRING"},
                    "style": {"type": "STRING"},
                    "storage": {"type": "STRING"},
                    "capacity": {"type": "STRING"}
                }
            },
            "variant_selectors": {
                "type": "OBJECT",
                "description": "Optional CSS/XPath hints when a site's variant control has no accessible label.",
                "properties": {
                    "size": {"type": "STRING"},
                    "volume_ml": {"type": "STRING"},
                    "color": {"type": "STRING"},
                    "quantity": {"type": "STRING"}
                }
            },
            "quantity": {
                "type": "INTEGER",
                "description": "Requested product quantity from 1 to 99 (default 1)"
            },
            "quantity_selector": {
                "type": "STRING",
                "description": "Optional CSS/XPath selector for the quantity input or select"
            },
            "result_index": {
                "type": "INTEGER",
                "description": "1-based matching product to open or add; use a later index when the user rejects the first item"
            },
            "selected_url": {
                "type": "STRING",
                "description": "Exact candidate URL to open or add instead of result_index"
            },
            "exclude_urls": {
                "type": "ARRAY",
                "description": "Previously rejected product URLs; the flow skips them and scrolls for another match",
                "items": {"type": "STRING"}
            },
            "interaction": {
                "type": "STRING",
                "description": "shopping_flow mode: inspect (default), open_product, or add_to_cart"
            },
            "confirm": {
                "type": "BOOLEAN",
                "description": "Must be true only after the user explicitly confirms adding the selected product to the cart"
            },
            "max_results": {
                "type": "INTEGER",
                "description": "Maximum matching products to return, from 1 to 20 (default 5)"
            },
            "max_scrolls": {
                "type": "INTEGER",
                "description": "How many result-page scrolls to inspect, from 1 to 12 (default 4)"
            },
            "product_selector": {
                "type": "STRING",
                "description": "Optional CSS/XPath product-card selector; used only as a fallback"
            },
            "add_to_cart_selector": {
                "type": "STRING",
                "description": "Optional CSS/XPath add-to-cart selector; for Amazon #add-to-cart-button is supported"
            },
            "engine": {
                "type": "STRING",
                "description": "Search engine: google | bing | duckduckgo | yandex (default: google)"
            },
            "selector": {
                "type": "STRING",
                "description": "CSS selector for click/type"
            },
            "text": {
                "type": "STRING",
                "description": "Text to click or type"
            },
            "description": {
                "type": "STRING",
                "description": "Element description for smart_click/smart_type"
            },
            "direction": {
                "type": "STRING",
                "description": "up | down for scroll"
            },
            "amount": {
                "type": "INTEGER",
                "description": "Scroll amount in pixels (default: 500)"
            },
            "key": {
                "type": "STRING",
                "description": "Key name for press action (e.g. Enter, Escape, F5)"
            },
            "path": {
                "type": "STRING",
                "description": "Save path for screenshot"
            },
            "incognito": {
                "type": "BOOLEAN",
                "description": "Open in private/incognito mode"
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Clear field before typing (default: true)"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": browser_control,
}
