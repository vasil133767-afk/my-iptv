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
  EXTRA_EXCLUDE   шаблон: групи й назви, які з них викидаються повністю
                  (за замовчуванням кіно/серіали, спорт, 18+, дитячі, релакс, VOD)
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
EXTRA_EXCLUDE = re.compile(os.environ.get("EXTRA_EXCLUDE",
    r"кин[оа]|фильм|фільм|сериал|серіал|kino|film|movie|serial|vod|cinema|синема|"
    r"спорт|sport|футбол|football|soccer|setanta|eurosport|матч|match|ufc|nba|nhl|теннис|теніс|"
    r"18\s*\+|\+\s*18|xxx|adult|взросл|доросл|эрот|ерот|"
    r"дет[ис]|дитяч|kids|мульт|cartoon|relax|релакс|ревизия|ревізія"), re.I)
VOD_NAME = re.compile(r"\|\s*(19|20)\d\d\s*\|")      # «Назва|2013|Жанр|...» — це фільм
VOD_URL = re.compile(r"\.(mp4|mkv|avi|mov|webm)(\?|$)", re.I)
_extra = {}  # url -> {"time", "text"}

CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "10800"))  # с; 0 — не перевіряти
CHECK_TIMEOUT = 12
CHECK_WORKERS = 15
_alive = {}                                  # url -> True/False за останньою перевіркою
_stats = {"checked_at": 0.0}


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


def extra_unwanted(block, url) -> bool:
    name = block[0].rsplit(",", 1)[-1]
    return bool(EXTRA_EXCLUDE.search(group_of(block)) or EXTRA_EXCLUDE.search(name)
                or VOD_NAME.search(name) or VOD_URL.search(url))


def name_key(extinf: str) -> str:
    """Назва каналу без «HD», дужок і розділових знаків — для пошуку дублів."""
    name = extinf.rsplit(",", 1)[-1].lower()
    name = re.sub(r"\(.*?\)|\[.*?\]|[ⓈⒼⓎⓋⓄ]", "", name)
    name = re.sub(r"\b(hd|fhd|uhd|sd|4k)\b", "", name)
    return re.sub(r"\W+", "", name)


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


async def collect(session):
    """Усі кандидати у порядку пріоритету: VIP, основний, додаткові.
    Кожен — (block, url, through_server, adult)."""
    items = []
    for block, url in parse_m3u(await load_private(session)):
        items.append((block, url, PRIVATE_RELAY, is_adult(block)))
    for block, url in parse_m3u(await load_main(session)):
        items.append((block, url, group_of(block) in RELAY_GROUPS, is_adult(block)))
    for src in EXTRA_URLS:
        for block, url in parse_m3u(await load_extra(session, src)):
            if extra_unwanted(block, url) or is_adult(block):
                continue
            items.append((block, url, EXTRA_RELAY, False))
    return items


# ---------- перевірка потоків ----------
# Перевіряються лише ті, що йдуть через сервер: для них перевірка з Амстердама
# точна. Канали «напряму» дивляться з українського IP — їх не чіпаємо.

async def probe(session, block, url) -> bool:
    hdrs = {"User-Agent": DEFAULT_UA, **channel_headers(block)}
    try:
        async with session.get(url, headers=hdrs, allow_redirects=True,
                               timeout=ClientTimeout(total=CHECK_TIMEOUT), **proxy_kw()) as r:
            if r.status >= 400:
                return False
            data = await r.content.read(4096)
            text = data.decode("utf-8", "replace")
            if ".m3u" in url.split("?")[0].lower() or "mpegurl" in r.headers.get("Content-Type", "").lower():
                return "#EXT" in text
            return len(data) > 0
    except Exception:
        return False


async def check_all(app):
    session = app["session"]
    try:
        items = await collect(session)
    except Exception as e:
        print(f"перевірка: не вдалося зібрати списки ({type(e).__name__})")
        return
    todo = {url: block for block, url, through, _ in items if through and url.startswith("http")}
    sem = asyncio.Semaphore(CHECK_WORKERS)

    async def one(url, block):
        async with sem:
            _alive[url] = await probe(session, block, url)

    t0 = time.time()
    await asyncio.gather(*(one(u, b) for u, b in todo.items()))
    for u in list(_alive):          # прибрати посилання, яких уже немає у списках
        if u not in todo:
            del _alive[u]
    _stats["checked_at"] = time.time()
    dead = sum(1 for v in _alive.values() if not v)
    print(f"перевірка: {len(todo)} потоків за {time.time() - t0:.0f} с, не працює {dead}", flush=True)


async def checker_loop(app):
    await asyncio.sleep(5)
    while True:
        await check_all(app)
        await asyncio.sleep(CHECK_INTERVAL)


def works(url, through) -> bool:
    """Ще не перевірене або напряму — вважаємо робочим."""
    return not through or _alive.get(url, True)


async def build(request, adult: bool):
    """adult=False — основний плейлист без «дорослих» груп; True — лише вони.
    Для кожного каналу (за назвою) береться перше РОБОЧЕ посилання за пріоритетом
    VIP > основний > додаткові. Назву й групу канал бере від першого кандидата."""
    check_token(request)
    session: ClientSession = request.app["session"]
    base = base_url(request)
    await load_main(session)
    header = next((l.strip() for l in _cache["text"].splitlines() if l.startswith("#EXTM3U")), "#EXTM3U")

    excluded = 0
    if not adult:
        for src in EXTRA_URLS:
            excluded += sum(1 for b, u in parse_m3u(await load_extra(session, src))
                            if extra_unwanted(b, u) or is_adult(b))
    items = [it for it in await collect(session) if it[3] == adult]

    groups, order = {}, []
    for i, it in enumerate(items):
        key = name_key(it[0][0]) or f"#{i}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(it)

    out, relayed, count, dead, replaced, dups = [header], 0, 0, 0, 0, 0
    for key in order:
        cands = groups[key]
        pick = next((c for c in cands if works(c[1], c[2])), None)
        if pick is None:
            dead += 1
            continue
        dups += len(cands) - 1
        if pick is not cands[0]:
            replaced += 1
        block, url, through, _ = pick
        block = [cands[0][0][0]] + block[1:]   # назва й група від пріоритетного запису
        if through and url.startswith("http"):
            hdrs = channel_headers(block)
            # тюнеру більше не треба підставляти UA/referrer — це робить сервер
            block = [block[0]] + [b for b in block[1:] if not b.startswith("#EXTVLCOPT")]
            url = relay_link(base, url, hdrs)
            relayed += 1
        out.extend(block + [url])
        count += 1
    checked = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(_stats["checked_at"])) if _stats["checked_at"] else "ще ні"
    return web.Response(text="\n".join(out) + "\n", content_type="audio/x-mpegurl",
                        headers={"X-Channels": str(count), "X-Relayed-Channels": str(relayed),
                                 "X-Duplicates-Removed": str(dups),
                                 "X-Replaced-By-Working-Duplicate": str(replaced),
                                 "X-Dead-Removed": str(dead), "X-Extra-Excluded": str(excluded),
                                 "X-Last-Check": checked})


async def playlist(request):
    return await build(request, adult=False)


async def playlist_adult(request):
    return await build(request, adult=True)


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

    up_headers = {"User-Agent": DEFAULT_UA, **headers}
    if "Range" in request.headers:
        up_headers["Range"] = request.headers["Range"]

    session: ClientSession = request.app["session"]
    try:
        r = await session.get(url, headers=up_headers, allow_redirects=True, **proxy_kw())
    except Exception as e:
        raise web.HTTPBadGateway(text=f"джерело недоступне: {type(e).__name__}")

    try:
        ctype = r.headers.get("Content-Type", "")
        is_playlist = "mpegurl" in ctype.lower() or url.split("?")[0].lower().endswith((".m3u8", ".m3u"))
        if r.status >= 400:
            return web.Response(status=r.status, text=f"джерело повернуло {r.status}")

        if is_playlist:
            body = await r.content.read(5_000_000)
            text = body.decode("utf-8", "replace")
            if "#EXTM3U" in text:
                return web.Response(text=rewrite_m3u8(text, str(r.url), base_url(request), headers),
                                    content_type="application/vnd.apple.mpegurl",
                                    headers={"Cache-Control": "no-cache"})
            return web.Response(body=body, status=r.status, content_type=ctype.split(";")[0] or None)

        resp = web.StreamResponse(status=r.status)
        for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            if h in r.headers:
                resp.headers[h] = r.headers[h]
        await resp.prepare(request)
        async for chunk in r.content.iter_chunked(65536):
            await resp.write(chunk)
        await resp.write_eof()
        return resp
    finally:
        r.release()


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
    app.router.add_get("/{token}/s/{data}", stream)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    print(f"ретранслятор: порт {PORT}, групи через сервер: {', '.join(sorted(RELAY_GROUPS))}"
          + (f", вихідний проксі: {UPSTREAM_PROXY.split('@')[-1]}" if UPSTREAM_PROXY else ""))
    web.run_app(make_app(), port=PORT, access_log=None, print=None)
