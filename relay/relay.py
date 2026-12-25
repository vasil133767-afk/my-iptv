"""IPTV-ретранслятор.

Бере плейлист із GitHub і віддає його тюнеру за адресою
    http://<сервер>:<порт>/<TOKEN>/playlist.m3u
Канали з груп RELAY_GROUPS (за замовчуванням "Росія") переписуються так,
що відео йде через цей сервер; решта каналів іде напряму, як і раніше.

Налаштування (змінні оточення, файл /opt/iptv-relay/env):
  TOKEN           секретний ключ у адресі (обов'язково)
  PLAYLIST_URL    звідки брати плейлист
  RELAY_GROUPS    групи через кому, які йдуть через сервер
  PORT            порт (8080)
  UPSTREAM_PROXY  необов'язково: http://IP:порт або socks5://IP:порт,
                  через який сервер сам ходитиме за потоками

Приватний (VIP) список — ваші платні канали, які не повинні потрапити на GitHub:
  PRIVATE_FILE    файл на сервері (за замовчуванням /opt/iptv-relay/private.m3u)
  PRIVATE_URL     або посилання на плейлист провайдера (з токеном) — тоді
                  сервер сам підтягує свіжу версію кожні 10 хвилин
  PRIVATE_RELAY   1 (за замовчуванням) — VIP-канали йдуть через сервер; 0 — напряму
VIP-канали йдуть першими, своїми групами.

Канали з груп «для дорослих» (18+, XXX, Adult, Взрослые, Эротика…; шаблон ADULT_GROUPS)
не потрапляють в основний плейлист і віддаються окремо:
    http://<сервер>:<порт>/<TOKEN>/adult.m3u
Якщо такий самий канал є у звичайному плейлисті, звичайна копія прибирається.

Додаткові чужі плейлисти (найнижчий пріоритет, ідуть у кінці):
  EXTRA_URLS      посилання через пробіл; сервер підтягує їх кожні 10 хвилин
  З них повністю викидаються: кіно/серіали (VOD), спорт, 18+, дитячі, релакс,
  інші країни (Балтія, Вірменія, Молдова, Казахстан). EXTRA_EXCLUDE — свій шаблон на додачу.
  Решта розкладається по групах: Україна, Музика, Пізнавальні, Ace Stream,
  інше — у групу EXTRA_DEFAULT_GROUP («VPN»). Групи до SMALL_GROUP (5) каналів -> «Інше».
  Звіт про все це: http://<сервер>:<порт>/<TOKEN>/report.txt
  EXTRA_RELAY     1 (за замовчуванням) — через сервер; 0 — напряму
З них береться лише те, чого ще немає у VIP та в основному плейлисті.

Перевірка потоків (CHECK_INTERVAL, за замовчуванням кожні 3 години): сервер
перевіряє всі канали, що йдуть через нього. Для каналу з кількома посиланнями
(VIP, основний, додатковий) береться перше робоче за пріоритетом; канал, у якого
не працює жодне посилання, з плейлиста прибирається до наступної перевірки.
"""
import asyncio
import base64
import json
import os
import re
import time
import urllib.parse

from aiohttp import ClientSession, ClientTimeout, TCPConnector, web
try:
    from aiohttp import ClientConnectionResetError
except ImportError:  # старші версії aiohttp
    ClientConnectionResetError = ConnectionResetError

TOKEN = os.environ["TOKEN"]
PLAYLIST_URL = os.environ.get(
    "PLAYLIST_URL", "https://raw.githubusercontent.com/vasil133767-afk/my-iptv/main/playlist.m3u")
RELAY_GROUPS = {g.strip() for g in os.environ.get("RELAY_GROUPS", "Росія").split(",") if g.strip()}
PORT = int(os.environ.get("PORT", "8080"))
UPSTREAM_PROXY = os.environ.get("UPSTREAM_PROXY", "").strip()
DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
PLAYLIST_TTL = 600  # кешувати плейлист 10 хвилин

PRIVATE_FILE = os.environ.get("PRIVATE_FILE", "/opt/iptv-relay/private.m3u")
PRIVATE_URL = os.environ.get("PRIVATE_URL", "").strip()
PRIVATE_RELAY = os.environ.get("PRIVATE_RELAY", "1").strip() != "0"  # 0 — VIP напряму
# групи «для дорослих»: їх немає в основному плейлисті, вони лише за адресою .../adult.m3u
ADULT_RE = re.compile(os.environ.get(
    "ADULT_GROUPS", r"18\s*\+|\+\s*18|xxx|adult|erotic|взросл|доросл|эрот|ерот"), re.I)

_cache = {"time": 0.0, "text": ""}
_private = {"time": 0.0, "text": ""}

EXTRA_URLS = os.environ.get("EXTRA_URLS", "").split()
EXTRA_RELAY = os.environ.get("EXTRA_RELAY", "1").strip() != "0"
# Що викидається з додаткових плейлистів: причина -> шаблон (по групі та назві)
EXTRA_DROP = [
    ("18+", r"18\s*\+|\+\s*18|xxx|adult|взросл|доросл|эрот|ерот"),
    ("кіно: фільмотеки", r"кинозал|кіноза|kino\s*zal|kino\+|usba|vod\b"),
    ("дитячі", r"дет[иcс]|детск|дитяч|kids|child|мульт|cartoon|disney|nickelodeon|nick jr|карусель|малыш|малюк|"
               r"сказк|казк|anime|аниме"),
    ("інші країни", r"балти|baltic|латв|latvi|литв|lithuan|эстон|eston|армен|armen|молдов|moldov|казах|kazakh|qazaq|"
                    r"\b(kz|lv|lt|ee|am)\b|filmzone|\bgo3\b|[԰-֏]"),
    ("спорт", r"спорт|sport|футбол|football|soccer|setanta|eurosport|матч|match|ufc|nba|nhl|теннис|теніс|"
              r"хокке|хоккей|кхл|khl|fight|бокс|boxing|dazn|bundesliga|racing|баскет|basket|формул|\bf1\b|\bстарт\b"),
    ("релакс", r"relax|релакс"),
    ("службові", r"ревизия|ревізія"),
    ("радіо", r"fm\b|\bfm|радіо|радио|radio|nostalgie|\bnrj\b|\bmaximum\b"),
]
# Ефірні кіноканали не викидаються, а йдуть у групу «Кіно»
KINO_NAME = re.compile(r"кин[оа]|кіно|фильм|фільм|сериал|серіал|kino|film|movie|serial|cinema|синема|"
                       r"\b(bcu|amedia|viju|tv1000|cineman|kernel tv|goldline|mm|box)\b|иллюзион|еврокино|киноман|кинеко", re.I)
KINO_GROUP = re.compile(r"кино|кіно|kino|cinema|film", re.I)
if os.environ.get("EXTRA_EXCLUDE"):
    EXTRA_DROP.append(("власний фільтр", os.environ["EXTRA_EXCLUDE"]))
EXTRA_DROP = [(r, re.compile(p, re.I)) for r, p in EXTRA_DROP]
FOREIGN_ID = re.compile(r"\.(kz|am|md|lv|lt|ee)(@|$)", re.I)
VOD_NAME = re.compile(r"\|\s*(19|20)\d\d\s*\|")      # «Назва|2013|Жанр|...» — це фільм
VOD_URL = re.compile(r"\.(mp4|mkv|avi|mov|webm)(\?|$)", re.I)

# Куди кладуться канали з додаткових плейлистів: перша відповідна група
EXTRA_GROUPS = [
    ("Ace Stream", re.compile(r"ace\s*stream|торрент|torrent", re.I)),
    ("Україна", re.compile(r"укра|ukrain|🇺🇦", re.I)),
    ("Музика", re.compile(r"музык|музик|music", re.I)),
    ("Пізнавальні", re.compile(r"познават|пізнавал|docum|науч", re.I)),
]
# Українські канали: віддають потік лише на український IP, тому йдуть напряму
# і з Амстердама не перевіряються (там вони виглядали б мертвими).
UA_NAME = re.compile(r"[іїєґІЇЄҐ]|\bUA\b|суспільн|україн|укра|київ|киев|iнтер|\bictv\b|\bстб\b|спресо|"
                     r"1\s*\+\s*1|2\s*\+\s*2|\bтет\b|нло\s*tv|новий канал|прямий|рада\b|24 канал|5 канал", re.I)
ACE_URL = re.compile(r"^acestream:|:6878/|/ace/(getstream|manifest)", re.I)
EXTRA_DEFAULT_GROUP = os.environ.get("EXTRA_DEFAULT_GROUP", "VPN")
SMALL_GROUP = int(os.environ.get("SMALL_GROUP", "5"))   # групи з ≤5 каналів -> «Інше»
SMALL_GROUP_NAME = "Інше"
_extra = {}  # url -> {"time", "text"}

CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "10800"))  # с; 0 — не перевіряти
CHECK_TIMEOUT = 12
CHECK_WORKERS = 15
_alive = {}                                  # url -> True/False за останньою перевіркою
_stats = {"checked_at": 0.0}
_nl = {}               # «напряму»-посилання -> 'ok' / 'geo' / 'dead' з Амстердама
_index = {}            # ключ каналу -> кандидати (block, url, through) за пріоритетом
_index_time = [0.0]


async def load_extra(session, url) -> str:
    c = _extra.setdefault(url, {"time": 0.0, "text": ""})
    if time.time() - c["time"] > PLAYLIST_TTL or not c["text"]:
        try:
            async with session.get(url, headers={"User-Agent": DEFAULT_UA}) as r:
                if r.status == 200:
                    c["text"] = await r.text(errors="replace")
                    c["time"] = time.time()
        except Exception:
            pass  # лишається попередня версія
    return c["text"]


def tvg_id(extinf: str) -> str:
    m = re.search(r'tvg-id="([^"]+)"', extinf)
    return m.group(1).split("@")[0].lower() if m else ""


def extra_drop_reason(block, url) -> str:
    """Причина, з якої канал із додаткового плейлиста викидається, або ''."""
    name = block[0].rsplit(",", 1)[-1]
    text = group_of(block) + " " + name
    if is_adult(block):
        return "18+"
    if VOD_NAME.search(name) or VOD_URL.search(url):
        return "кіно: фільмотеки"
    for reason, rx in EXTRA_DROP:
        if rx.search(text):
            return reason
    if FOREIGN_ID.search(tvg_id(block[0])):
        return "інші країни"
    if is_adult(block):
        return "18+"
    return ""


# Правила для ВСІХ джерел (VIP, основний, додаткові)
OCCUPIED = re.compile(r"novoross|новоросс|oplot|оплот|lugansk|луганск|luhansk|crimea\s*24|крым\s*24|"
                      r"pervyy\s*respublik|первый\s*республик|gorlovk|горловк|donetsk|донецк|tavriya|таврия", re.I)
SUSPILNE = re.compile(r"суспільн|suspiln", re.I)
SUSPILNE_KEEP = re.compile(r"перш|pershyi|культур|kultur|спорт|sport|новин|novyn|news|\(t2\)", re.I)


# Чорний список: сервери, що замість ефіру показують заставку «оплатіть підписку»,
# і небажані канали. Вбудовані + файл BLOCK_FILE (рядок = домен або частина назви каналу).
BLOCK_BUILTIN = ["cinerama.uz"]
BLOCK_FILE = os.environ.get("BLOCK_FILE", "/opt/iptv-relay/blocklist.txt")


def load_blocklist():
    hosts, names = [], []
    lines = list(BLOCK_BUILTIN)
    try:
        with open(BLOCK_FILE, encoding="utf-8", errors="replace") as f:
            lines += f.read().splitlines()
    except OSError:
        pass
    for l in lines:
        l = l.split("#", 1)[0].strip().lower()
        if not l:
            continue
        if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", l) or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", l):
            hosts.append(l)
        else:
            names.append(l)
    return hosts, names


def blocked(block, url, bl) -> bool:
    hosts, names = bl
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if any(host == h or host.endswith("." + h) for h in hosts):
        return True
    name = block[0].rsplit(",", 1)[-1].lower()
    return any(n in name for n in names)


def global_drop_reason(block, url="", bl=None) -> str:
    if bl and blocked(block, url, bl):
        return "чорний список / заставка"
    name = block[0].rsplit(",", 1)[-1]
    if OCCUPIED.search(name):
        return "окуповані території"
    if SUSPILNE.search(name) and not SUSPILNE_KEEP.search(name):
        return "регіональні Суспільне"
    if "iptv.org.ua" in name or "🛠" in name:
        return "службові"
    return ""


def is_ukrainian(block) -> bool:
    return tvg_id(block[0]).endswith(".ua") or bool(UA_NAME.search(block[0].rsplit(",", 1)[-1]))


def extra_group(block, url) -> str:
    g = group_of(block)
    if ACE_URL.search(url):
        return "Ace Stream"
    name = block[0].rsplit(",", 1)[-1]
    if KINO_NAME.search(name) or (KINO_GROUP.search(g) and not is_ukrainian(block)):
        return "Кіно"
    if is_ukrainian(block):
        return "Україна"
    for name, rx in EXTRA_GROUPS:
        if rx.search(g):
            return name
    return EXTRA_DEFAULT_GROUP


def set_group(extinf: str, group: str) -> str:
    if 'group-title="' in extinf:
        return re.sub(r'group-title="[^"]*"', f'group-title="{group}"', extinf)
    return extinf.replace("#EXTINF:-1", f'#EXTINF:-1 group-title="{group}"', 1)


_CYR = {"а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie", "ё": "e",
        "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh",
        "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ь": "", "ы": "y", "э": "e", "ю": "iu",
        "я": "ia", "'": "", "’": "", "+": " plus "}
_TRANSLIT = str.maketrans(_CYR)


def name_key(extinf: str) -> str:
    """Ключ для пошуку того самого каналу під різними назвами: латиниця й кирилиця
    зводяться до одного вигляду (Inter = Інтер, Suspilne = Суспільне), без «HD»,
    дужок, «Україна/UA», «TV/ТВ»."""
    name = extinf.rsplit(",", 1)[-1].lower()
    name = re.sub(r"\(.*?\)|\[.*?\]|[ⓈⒼⓎⓋⓄ]", " ", name)
    name = name.translate(_TRANSLIT)
    name = re.sub(r"\b(hd|fhd|uhd|sd|4k|tv|tb|ua|orig|original)\b", " ", name)
    name = re.sub(r"[^a-z0-9]+", "", name)
    for a, b in (("shch", "s"), ("kh", "x"), ("zh", "z"), ("ch", "c"), ("sh", "s"), ("ts", "c"),
                 ("ya", "ia"), ("yu", "iu"), ("ye", "ie"), ("h", "g"), ("y", "i"), ("j", "i"), ("w", "v")):
        name = name.replace(a, b)
    short = re.sub(r"ukraine|ukraina|ukrainy", "", name)
    if len(short) >= 3 and not short.isdigit():   # «Україна 24» не зводимо до «24»
        name = short
    return re.sub(r"(.)\1+", r"\1", name)


def parse_m3u(text: str):
    """Список (блок рядків #EXTINF/#EXTVLCOPT/..., посилання)."""
    items, block = [], []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#EXTM3U"):
            continue
        if s.startswith("#EXTINF"):
            block = [s]
        elif s.startswith("#"):
            if block:
                block.append(s)
        elif block:
            items.append((block, s))
            block = []
    return items


async def load_private(session) -> str:
    """Текст VIP-списку: з PRIVATE_URL (з кешем) або з PRIVATE_FILE."""
    if PRIVATE_URL:
        if time.time() - _private["time"] > PLAYLIST_TTL or not _private["text"]:
            try:
                async with session.get(PRIVATE_URL, headers={"User-Agent": DEFAULT_UA}) as r:
                    if r.status == 200:
                        _private["text"] = await r.text(errors="replace")
                        _private["time"] = time.time()
            except Exception:
                pass  # лишається попередня версія
        return _private["text"]
    try:
        with open(PRIVATE_FILE, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


# ---------- кодування адрес ----------

def enc(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def dec(s: str) -> str:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def relay_link(base: str, url: str, headers: dict) -> str:
    path = urllib.parse.urlparse(url).path.lower()
    ext = ".m3u8" if path.endswith(".m3u8") or path.endswith(".m3u") else os.path.splitext(path)[1][:6]
    link = f"{base}/s/{enc(url)}{ext or ''}"
    if headers:
        link += "?h=" + enc(json.dumps(headers, separators=(",", ":")))
    return link


def channel_headers(block: list) -> dict:
    """user-agent / referrer, вказані в плейлисті для каналу."""
    text = "\n".join(block)
    h = {}
    m = re.search(r'http-user-agent="([^"]+)"|http-user-agent=(.+)', text)
    if m:
        h["User-Agent"] = (m.group(1) or m.group(2)).strip()
    m = re.search(r'http-referrer="([^"]+)"|http-referrer=(.+)', text)
    if m:
        h["Referer"] = (m.group(1) or m.group(2)).strip()
    return h


# ---------- HTTP-клієнт ----------

def make_session() -> ClientSession:
    timeout = ClientTimeout(total=None, sock_connect=10, sock_read=30)
    if UPSTREAM_PROXY.startswith("socks"):
        from aiohttp_socks import ProxyConnector  # pip install aiohttp-socks
        return ClientSession(connector=ProxyConnector.from_url(UPSTREAM_PROXY, limit=200),
                             timeout=timeout, auto_decompress=True)
    return ClientSession(connector=TCPConnector(limit=200), timeout=timeout)


def proxy_kw() -> dict:
    return {"proxy": UPSTREAM_PROXY} if UPSTREAM_PROXY.startswith("http") else {}


# ---------- обробники ----------

def check_token(request):
    if request.match_info["token"] != TOKEN:
        raise web.HTTPNotFound()


def base_url(request) -> str:
    return f"{request.scheme}://{request.host}/{TOKEN}"


def group_of(block) -> str:
    m = re.search(r'group-title="([^"]*)"', block[0])
    if m:
        return m.group(1)
    g = next((b[8:].strip() for b in block[1:] if b.startswith("#EXTGRP:")), "")
    return g


def is_adult(block) -> bool:
    return bool(ADULT_RE.search(group_of(block)))


async def load_main(session) -> str:
    if time.time() - _cache["time"] > PLAYLIST_TTL or not _cache["text"]:
        # сам плейлист береться з GitHub напряму, без UPSTREAM_PROXY
        async with session.get(PLAYLIST_URL, headers={"User-Agent": DEFAULT_UA}) as r:
            if r.status != 200:
                raise web.HTTPBadGateway(text=f"GitHub повернув {r.status}")
            _cache["text"] = await r.text()
            _cache["time"] = time.time()
    return _cache["text"]


async def collect(session, drops=None):
    """Усі кандидати у порядку пріоритету: VIP, основний, додаткові.
    Кожен — (block, url, through_server, adult, source).
    drops (якщо дано) отримує (причина, група джерела, назва) викинутих з додаткових."""
    items = []

    bl = load_blocklist()

    def gdrop(block, url, src):
        reason = global_drop_reason(block, url, bl)
        if reason and drops is not None:
            drops.append((reason, f"{group_of(block) or '(без групи)'} [{src}]", block[0].rsplit(",", 1)[-1]))
        return bool(reason)

    for block, url in parse_m3u(await load_private(session)):
        if not gdrop(block, url, "VIP"):
            items.append((block, url, PRIVATE_RELAY, is_adult(block), "vip"))
    for block, url in parse_m3u(await load_main(session)):
        if not gdrop(block, url, "основний"):
            items.append((block, url, group_of(block) in RELAY_GROUPS, is_adult(block), "main"))
    ua_keys = {name_key(it[0][0]) for it in items if group_of(it[0]) == "Україна"} - {""}
    for src in EXTRA_URLS:
        for block, url in parse_m3u(await load_extra(session, src)):
            reason = global_drop_reason(block, url, bl) or extra_drop_reason(block, url)
            if reason:
                if drops is not None:
                    drops.append((reason, group_of(block) or "(без групи)", block[0].rsplit(",", 1)[-1]))
                continue
            grp = extra_group(block, url)
            if grp not in ("Ace Stream", "Кіно") and name_key(block[0]) in ua_keys:
                grp = "Україна"   # той самий канал є серед українських в основному списку
            # Ace Stream і українські — напряму; решта — через сервер
            through = (EXTRA_RELAY and url.startswith("http") and grp not in ("Ace Stream", "Україна")
                       and not is_ukrainian(block))   # українські — лише з українського IP
            block = [set_group(block[0], grp)] + block[1:]
            items.append((block, url, through, False, "extra"))
    return items


# ---------- перевірка потоків ----------
# Перевіряються лише ті, що йдуть через сервер: для них перевірка з Амстердама
# точна. Канали «напряму» дивляться з українського IP — їх не чіпаємо.

async def probe_status(session, block, url) -> str:
    """'ok' — працює; 'geo' — 401/403/451 (найчастіше блок за країною: з України може
    працювати); 'dead' — немає потоку, помилка сервера або тиша."""
    hdrs = {"User-Agent": DEFAULT_UA, **channel_headers(block)}
    try:
        async with session.get(url, headers=hdrs, allow_redirects=True,
                               timeout=ClientTimeout(total=CHECK_TIMEOUT), **proxy_kw()) as r:
            if r.status in (401, 403, 451):
                return "geo"
            if r.status >= 400:
                return "dead"
            data = await r.content.read(4096)
            text = data.decode("utf-8", "replace")
            if ".m3u" in url.split("?")[0].lower() or "mpegurl" in r.headers.get("Content-Type", "").lower():
                return "ok" if "#EXT" in text else "dead"
            return "ok" if data else "dead"
    except Exception:
        return "dead"


async def probe(session, block, url) -> bool:
    return await probe_status(session, block, url) == "ok"


async def check_all(app):
    session = app["session"]
    try:
        items = await collect(session)
    except Exception as e:
        print(f"перевірка: не вдалося зібрати списки ({type(e).__name__})")
        return
    todo = {it[1]: it[0] for it in items if it[2] and it[1].startswith("http")}
    # «напряму» (українські): теж пробуємо з Амстердама — якщо відкривається,
    # канал піде через сервер і для нього запрацює заміна дублем
    direct = {it[1]: it[0] for it in items
              if not it[2] and it[1].startswith("http") and not ACE_URL.search(it[1])}
    sem = asyncio.Semaphore(CHECK_WORKERS)

    async def one(url, block):
        async with sem:
            _alive[url] = await probe(session, block, url)

    async def one_nl(url, block):
        async with sem:
            _nl[url] = await probe_status(session, block, url)

    t0 = time.time()
    await asyncio.gather(*(one(u, b) for u, b in todo.items()),
                         *(one_nl(u, b) for u, b in direct.items()))
    for u in list(_alive):          # прибрати посилання, яких уже немає у списках
        if u not in todo:
            del _alive[u]
    for u in list(_nl):
        if u not in direct:
            del _nl[u]
    nl = [v for v in _nl.values()]
    print(f"перевірка «напряму» з Амстердама: {len(nl)} — відкриваються {nl.count('ok')} "
          f"(підуть через сервер), блок за країною {nl.count('geo')}, мертві {nl.count('dead')}", flush=True)
    _stats["checked_at"] = time.time()
    dead = sum(1 for v in _alive.values() if not v)
    print(f"перевірка: {len(todo)} потоків за {time.time() - t0:.0f} с, не працює {dead}", flush=True)


async def checker_loop(app):
    await asyncio.sleep(5)
    while True:
        await check_all(app)
        await asyncio.sleep(CHECK_INTERVAL)


def works(url, through) -> bool:
    """Ще не перевірене — вважаємо робочим. «Напряму» мертве лише якщо з Амстердама
    воно не 403, а саме мертве (404, 500, тиша)."""
    if through:
        return _alive.get(url, True)
    return _nl.get(url) != "dead"


def eff_through(url, through) -> bool:
    """Йде через сервер: за налаштуванням, або «напряму»-канал, що відкривається з Амстердама."""
    return through or _nl.get(url) == "ok"


def verified(url, through) -> bool:
    """Перевірено, що працює саме з сервера."""
    return (through and _alive.get(url) is True) or (not through and _nl.get(url) == "ok")


def quality_rank(c) -> int:
    """Чим менше, тим краще: 720p (і 576–720) — першим, далі невідома якість,
    далі 1080p/4K. Сортування стабільне, тож пріоритет джерел усередині зберігається."""
    if not MAX_HEIGHT:
        return 0
    name = c[0][0].rsplit(",", 1)[-1].lower()
    m = re.search(r"(\d{3,4})[pi]\b", name)
    if m:
        h = int(m.group(1))
        return 0 if 540 <= h <= MAX_HEIGHT else (2 if h > MAX_HEIGHT else 1)
    if re.search(r"\b(uhd|4k|fhd|1080)\b", name):
        return 2
    return 1


def order_cands(cands):
    """Спершу перевірено робочі (за пріоритетом), далі неперевірені/«блок за країною», мертві в кінці."""
    a = sorted([c for c in cands if verified(c[1], c[2])], key=quality_rank)
    b = sorted([c for c in cands if not verified(c[1], c[2]) and works(c[1], c[2])], key=quality_rank)
    return a + b, [c for c in cands if not works(c[1], c[2])]


async def assemble(session, adult: bool):
    """Плейлист як список (block, url, through) плюс дані для звіту.
    Для кожного каналу береться перше РОБОЧЕ посилання за пріоритетом
    VIP > основний > додаткові; назву й групу канал бере від першого кандидата."""
    drops = []
    items = [it for it in await collect(session, drops) if it[3] == adult]

    groups, order, by_id = {}, [], {}
    for i, it in enumerate(items):
        ace = bool(ACE_URL.search(it[1]))
        key = name_key(it[0][0]) or f"#{i}"
        tid = tvg_id(it[0][0])
        if ace:   # Ace Stream — окремо: не підміняє звичайні канали і навпаки
            key, tid = "ace:" + key, ""
        if tid and tid in by_id and key not in groups:
            key = by_id[tid]               # той самий tvg-id під іншою назвою
        if tid:
            by_id.setdefault(tid, key)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(it)

    picked, dead_list, st = [], [], {"dups": 0, "replaced": 0}
    for key in order:
        cands = groups[key]
        good, _bad = order_cands(cands)
        pick = good[0] if good else None
        if pick is None:
            dead_list.append((group_of(cands[0][0]), cands[0][0][0].rsplit(",", 1)[-1], len(cands)))
            continue
        st["dups"] += len(cands) - 1
        if pick is not cands[0]:
            st["replaced"] += 1
        picked.append(([cands[0][0][0]] + pick[0][1:], pick[1], eff_through(pick[1], pick[2]), key))
        _index[key] = [(c[0], c[1], c[2]) for c in cands]

    # дрібні групи -> «Інше»
    sizes = {}
    for block, *_ in picked:
        sizes[group_of(block)] = sizes.get(group_of(block), 0) + 1
    small = {g: n for g, n in sizes.items()
             if n <= SMALL_GROUP and g not in (SMALL_GROUP_NAME, "Україна", "Росія", "Кіно", "Ace Stream", EXTRA_DEFAULT_GROUP)}
    if small and not adult:
        picked = [([set_group(b[0], SMALL_GROUP_NAME)] + b[1:] if group_of(b) in small else b, u, t, k)
                  for b, u, t, k in picked]
    _index_time[0] = time.time()
    return picked, {"drops": drops, "dead": dead_list, "small": small, **st}


def channel_id(key: str) -> str:
    """Постійна адреса каналу для файлу тюнера ('' — якщо стабільного ключа немає)."""
    if key.startswith("#"):
        return ""
    return key.replace("ace:", "ace-", 1)


async def build(request, adult: bool, tuner: bool = False):
    """tuner=True: замість прямих посилань — постійні адреси каналів на сервері
    (.../ch/<канал>.m3u8). Сервер сам вибирає робоче джерело при кожному увімкненні."""
    check_token(request)
    session: ClientSession = request.app["session"]
    base = base_url(request)
    await load_main(session)
    header = next((l.strip() for l in _cache["text"].splitlines() if l.startswith("#EXTM3U")), "#EXTM3U")
    picked, rep = await assemble(session, adult)

    out, relayed = [header], 0
    for block, url, through, key in picked:
        cid = channel_id(key) if tuner else ""
        if cid:
            block = [block[0]] + [b for b in block[1:] if not b.startswith("#EXTVLCOPT")]
            out.extend(block + [f"{base}/ch/{cid}.m3u8"])
            continue
        if through and url.startswith("http"):
            hdrs = channel_headers(block)
            # тюнеру більше не треба підставляти UA/referrer — це робить сервер
            block = [block[0]] + [b for b in block[1:] if not b.startswith("#EXTVLCOPT")]
            url = relay_link(base, url, hdrs)
            relayed += 1
        out.extend(block + [url])
    return web.Response(text="\n".join(out) + "\n", content_type="audio/x-mpegurl",
                        headers={"X-Channels": str(len(picked)), "X-Relayed-Channels": str(relayed),
                                 "X-Duplicates-Removed": str(rep["dups"]),
                                 "X-Replaced-By-Working-Duplicate": str(rep["replaced"]),
                                 "X-Dead-Removed": str(len(rep["dead"])),
                                 "X-Extra-Excluded": str(len(rep["drops"])),
                                 "X-Last-Check": last_check()})


def last_check() -> str:
    t = _stats["checked_at"]
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t)) if t else "ще ні"


async def playlist(request):
    return await build(request, adult=False)


async def playlist_adult(request):
    return await build(request, adult=True)


async def tuner_playlist(request):
    return await build(request, adult=False, tuner=True)


async def tuner_playlist_adult(request):
    return await build(request, adult=True, tuner=True)


async def report(request):
    """Звіт: групи, що вийшли; що викинуто фільтром; мертві; злиті дрібні групи."""
    check_token(request)
    session: ClientSession = request.app["session"]
    picked, rep = await assemble(session, adult=False)
    L = [f"Звіт ретранслятора. Остання перевірка потоків: {last_check()}", ""]

    sizes = {}
    for b, *_ in picked:
        sizes[group_of(b)] = sizes.get(group_of(b), 0) + 1
    L.append(f"== Групи в плейлисті: {len(picked)} каналів")
    L += [f"{n:6}  {g}" for g, n in sorted(sizes.items(), key=lambda x: -x[1])]

    L += ["", f"== Викинуто фільтром і вашими правилами: {len(rep['drops'])} (не мертві й не дублі)"]
    by_reason = {}
    for reason, grp, _ in rep["drops"]:
        by_reason.setdefault(reason, {}).setdefault(grp, 0)
        by_reason[reason][grp] += 1
    for reason, grps in sorted(by_reason.items(), key=lambda x: -sum(x[1].values())):
        L.append(f"-- {reason}: {sum(grps.values())}")
        L += [f"{n:6}  {g}" for g, n in sorted(grps.items(), key=lambda x: -x[1])]

    L += ["", f"== Злито в «{SMALL_GROUP_NAME}» (групи до {SMALL_GROUP} каналів): {len(rep['small'])}"]
    L += [f"{n:6}  {g}" for g, n in sorted(rep["small"].items(), key=lambda x: -x[1])]

    L += ["", f"== Мертві канали (не працює жодне посилання): {len(rep['dead'])}"]
    L += [f"  [{g}] {n}" + (f"  (посилань: {k})" if k > 1 else "") for g, n, k in rep["dead"]]

    L += ["", f"Дублів прибрано: {rep['dups']}; замінено робочим дублем: {rep['replaced']}"]
    return web.Response(text="\n".join(L) + "\n", content_type="text/plain", charset="utf-8")


MAX_HEIGHT = int(os.environ.get("MAX_HEIGHT", "720"))   # 0 — не обмежувати


def limit_variants(text: str) -> str:
    """У списку якостей (master-плейлисті) лишає варіанти до MAX_HEIGHT (720p).
    Якщо таких немає — лишає найменший. Без RESOLUTION у варіантів — нічого не міняє."""
    if not MAX_HEIGHT or "#EXT-X-STREAM-INF" not in text:
        return text
    lines = text.splitlines()
    variants, i = [], 0
    while i < len(lines):
        if lines[i].startswith("#EXT-X-STREAM-INF"):
            m = re.search(r"RESOLUTION=\d+x(\d+)", lines[i])
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or lines[j].startswith("#")):
                j += 1
            if not m or j >= len(lines):
                return text
            variants.append((int(m.group(1)), i, j))
            i = j
        i += 1
    if len(variants) < 2:
        return text
    keep = [v for v in variants if v[0] <= MAX_HEIGHT] or [min(variants)]
    drop = {k for v in variants if v not in keep for k in range(v[1], v[2] + 1)}
    return "\n".join(l for n, l in enumerate(lines) if n not in drop) + "\n"


def rewrite_m3u8(text: str, src: str, base: str, headers: dict) -> str:
    def fix(u):
        return relay_link(base, urllib.parse.urljoin(src, u), headers)

    out = []
    for line in text.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.append(fix(s))
        elif 'URI="' in s:  # EXT-X-KEY, EXT-X-MEDIA, EXT-X-MAP тощо
            out.append(re.sub(r'URI="([^"]+)"', lambda m: f'URI="{fix(m.group(1))}"', s))
        else:
            out.append(line)
    return "\n".join(out) + "\n"


# ---------- буфер для каналів через сервер ----------
# HOLDBACK: тюнер бачить список без найсвіжіших фрагментів -> стартує трохи позаду
#           прямого ефіру й має запас (фрагмент зазвичай 4–6 с).
# PREFETCH: сервер наперед завантажує найновіші фрагменти, поки тюнер їх ще не попросив.
HOLDBACK = int(os.environ.get("HOLDBACK", "1"))
PREFETCH = int(os.environ.get("PREFETCH", "3"))
SEG_CACHE_MB = int(os.environ.get("SEG_CACHE_MB", "120"))
_seg = {}       # url -> (time, bytes, content_type)
_seg_busy = {}  # url -> asyncio.Task


def seg_cache_trim():
    now = time.time()
    for u in [u for u, v in _seg.items() if now - v[0] > 90]:
        _seg.pop(u, None)
    total = sum(len(v[1]) for v in _seg.values())
    for u, v in sorted(_seg.items(), key=lambda x: x[1][0]):
        if total <= SEG_CACHE_MB * 1_000_000:
            break
        total -= len(v[1])
        _seg.pop(u, None)


async def fetch_segment(session, url, headers):
    try:
        async with session.get(url, headers={"User-Agent": DEFAULT_UA, **headers}, allow_redirects=True,
                               timeout=ClientTimeout(total=40, sock_connect=8, sock_read=15), **proxy_kw()) as r:
            if r.status >= 400:
                return None
            data = await r.read()
            _seg[url] = (time.time(), data, r.headers.get("Content-Type", "video/mp2t"))
            seg_cache_trim()
            return _seg[url]
    except Exception:
        return None
    finally:
        _seg_busy.pop(url, None)


def prefetch(session, urls, headers):
    for u in urls:
        if u not in _seg and u not in _seg_busy:
            _seg_busy[u] = asyncio.create_task(fetch_segment(session, u, headers))


def buffer_playlist(text: str, src: str, session, headers) -> str:
    """Медіа-плейлист (з фрагментами): прибрати HOLDBACK найсвіжіших і почати
    завантажувати PREFETCH останніх у пам'ять сервера."""
    if "#EXTINF" not in text or "#EXT-X-ENDLIST" in text:
        return text
    lines = text.splitlines()
    seg_idx = [i for i, l in enumerate(lines) if l.strip() and not l.startswith("#")]
    if HOLDBACK and len(seg_idx) > HOLDBACK + 2:
        cut = set()
        for i in seg_idx[-HOLDBACK:]:
            cut.add(i)
            j = i - 1
            while j >= 0 and lines[j].startswith("#") and not lines[j].startswith("#EXTM3U"):
                cut.add(j)        # #EXTINF і супутні теги цього фрагмента
                if lines[j].startswith("#EXTINF"):
                    break
                j -= 1
        lines = [l for n, l in enumerate(lines) if n not in cut]
        seg_idx = [i for i, l in enumerate(lines) if l.strip() and not l.startswith("#")]
    if PREFETCH:
        prefetch(session, [urllib.parse.urljoin(src, lines[i].strip()) for i in seg_idx[-PREFETCH:]], headers)
    return "\n".join(lines) + "\n"


async def upstream(request, url: str, headers: dict, may_fail: bool = False):
    """Віддати потік з джерела через сервер. may_fail=True: якщо джерело не працює,
    повернути None (щоб спробувати інше), а не помилку."""
    session: ClientSession = request.app["session"]
    if "Range" not in request.headers:
        if url in _seg_busy:                      # уже завантажується наперед — дочекатися
            await asyncio.shield(_seg_busy[url])
        if url in _seg:                           # фрагмент уже в буфері сервера
            _, data, ctype = _seg[url]
            return web.Response(body=data, content_type=(ctype.split(";")[0] or "video/mp2t"))

    up_headers = {"User-Agent": DEFAULT_UA, **headers}
    if "Range" in request.headers:
        up_headers["Range"] = request.headers["Range"]

    try:
        r = await session.get(url, headers=up_headers, allow_redirects=True,
                              timeout=ClientTimeout(total=None, sock_connect=8, sock_read=15), **proxy_kw())
    except Exception as e:
        if may_fail:
            return None
        raise web.HTTPBadGateway(text=f"джерело недоступне: {type(e).__name__}")

    try:
        ctype = r.headers.get("Content-Type", "")
        is_playlist = "mpegurl" in ctype.lower() or url.split("?")[0].lower().endswith((".m3u8", ".m3u"))
        if r.status >= 400:
            if may_fail:
                return None
            return web.Response(status=r.status, text=f"джерело повернуло {r.status}")

        if is_playlist:
            body = await r.content.read(5_000_000)
            text = body.decode("utf-8", "replace")
            if "#EXTM3U" in text:
                text = limit_variants(text)
                text = buffer_playlist(text, str(r.url), session, headers)
                return web.Response(text=rewrite_m3u8(text, str(r.url), base_url(request), headers),
                                    content_type="application/vnd.apple.mpegurl",
                                    headers={"Cache-Control": "no-cache"})
            if may_fail:
                return None
            return web.Response(body=body, status=r.status, content_type=ctype.split(";")[0] or None)

        resp = web.StreamResponse(status=r.status)
        for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            if h in r.headers:
                resp.headers[h] = r.headers[h]
        await resp.prepare(request)
        try:
            async for chunk in r.content.iter_chunked(65536):
                await resp.write(chunk)
            await resp.write_eof()
        except (ConnectionError, ClientConnectionResetError):
            pass  # тюнер перемкнув канал або відключився — це нормально
        except Exception:
            pass  # джерело обірвало потік посередині
        return resp
    finally:
        r.release()


async def stream(request):
    check_token(request)
    data = request.match_info["data"].split(".", 1)[0]
    try:
        url = dec(data)
        headers = json.loads(dec(request.query["h"])) if "h" in request.query else {}
    except Exception:
        raise web.HTTPBadRequest()
    if not url.startswith(("http://", "https://")):
        raise web.HTTPBadRequest()
    return await upstream(request, url, headers)


async def channel(request):
    """Постійна адреса каналу: сервер бере перше робоче джерело, а якщо воно
    не відповіло — одразу наступне. Українські (напряму) й Ace — перенаправлення."""
    check_token(request)
    cid = request.match_info["cid"].rsplit(".", 1)[0]
    key = "ace:" + cid[4:] if cid.startswith("ace-") else cid
    session: ClientSession = request.app["session"]
    if key not in _index or time.time() - _index_time[0] > PLAYLIST_TTL:
        await assemble(session, adult=False)
        await assemble(session, adult=True)
    cands = _index.get(key)
    if not cands:
        raise web.HTTPNotFound(text="такого каналу зараз немає в жодному джерелі")
    good, bad = order_cands(cands)
    for block, url, through in good + bad:
        if not (eff_through(url, through) and url.startswith("http")):
            raise web.HTTPFound(url)          # напряму з вашого IP (українські з блоком за країною, Ace)
        resp = await upstream(request, url, channel_headers(block), may_fail=True)
        if resp is not None:
            return resp
        if through:
            _alive[url] = False               # до наступної перевірки вважаємо мертвим
        else:
            _nl[url] = "dead"
    raise web.HTTPBadGateway(text="жодне джерело каналу зараз не працює")


async def on_startup(app):
    app["session"] = make_session()
    if CHECK_INTERVAL > 0:
        app["checker"] = asyncio.create_task(checker_loop(app))


async def on_cleanup(app):
    if "checker" in app:
        app["checker"].cancel()
    await app["session"].close()


def make_app():
    app = web.Application()
    app.router.add_get("/{token}/playlist.m3u", playlist)
    app.router.add_get("/{token}/adult.m3u", playlist_adult)
    app.router.add_get("/{token}/report.txt", report)
    app.router.add_get("/{token}/tuner.m3u", tuner_playlist)
    app.router.add_get("/{token}/tuner-adult.m3u", tuner_playlist_adult)
    app.router.add_get("/{token}/ch/{cid}", channel)
    app.router.add_get("/{token}/s/{data}", stream)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    print(f"ретранслятор: порт {PORT}, групи через сервер: {', '.join(sorted(RELAY_GROUPS))}"
          + (f", вихідний проксі: {UPSTREAM_PROXY.split('@')[-1]}" if UPSTREAM_PROXY else ""))
    web.run_app(make_app(), port=PORT, access_log=None, print=None)
