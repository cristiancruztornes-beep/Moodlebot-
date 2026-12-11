import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from cryptography.fernet import Fernet
from yarl import URL

import aiohttp
from aiohttp import web
from telethon import Button, TelegramClient, events
from telethon.sessions import StringSession

from moodle import Moodle, MoodleError

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN = os.environ.get("ADMIN", "").lstrip("@").lower()  # username o ID numérico
DATA_DIR = Path(os.environ.get("DATA_DIR", "."))
DEFAULT_PART_MB = int(os.environ.get("PART_MB", "100"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"

PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
# Clave derivada del BOT_TOKEN: los enlaces siguen válidos tras reiniciar el servicio
FERNET = Fernet(base64.urlsafe_b64encode(hashlib.sha256(BOT_TOKEN.encode()).digest()))

client = TelegramClient(StringSession(), API_ID, API_HASH)
client.parse_mode = None


# ---------------------------------------------------------------- base de datos
class DB:
    def __init__(self, path):
        self.path = path
        self.data = {"users": {}, "allowed": []}
        if path.exists():
            self.data = json.loads(path.read_text())

    def save(self):
        self.path.write_text(json.dumps(self.data, indent=1))

    def get(self, uid):
        return self.data["users"].get(str(uid))

    def set(self, uid, **kw):
        u = self.data["users"].setdefault(str(uid), {"repo": 4, "part_mb": DEFAULT_PART_MB})
        u.update(kw)
        self.save()

    def delete(self, uid):
        self.data["users"].pop(str(uid), None)
        self.save()


DATA_DIR.mkdir(parents=True, exist_ok=True)
db = DB(DATA_DIR / "database.json")


def is_admin(sender):
    return ADMIN and ADMIN in {(sender.username or "").lower(), str(sender.id)}


def is_allowed(sender):
    if is_admin(sender):
        return True
    keys = {(sender.username or "").lower(), str(sender.id)}
    return bool(keys & set(db.data["allowed"]))


# ---------------------------------------------------------------- utilidades
class Cancelled(Exception):
    pass


def fmt_size(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


def bar(pct, w=12):
    f = int(w * pct / 100)
    return "█" * f + "░" * (w - f)


class Job:
    def __init__(self):
        self.id = uuid.uuid4().hex[:8]
        self.cancelled = False
        self.done = False
        self.phase = "⏳ Iniciando"
        self.name = ""
        self.cur = 0
        self.total = 0
        self.t0 = time.time()
        self.extra = ""

    def start(self, phase, name, total=0):
        self.phase, self.name, self.cur, self.total = phase, name, 0, total
        self.t0 = time.time()

    def set(self, cur, total=None):
        if self.cancelled:
            raise Cancelled()
        self.cur = cur
        if total:
            self.total = total

    def render(self):
        speed = self.cur / max(time.time() - self.t0, 0.1)
        if self.total:
            pct = self.cur * 100 / self.total
            eta = (self.total - self.cur) / speed if speed else 0
            body = (f"{bar(pct)} {pct:.1f}%\n"
                    f"{fmt_size(self.cur)} / {fmt_size(self.total)}\n"
                    f"⚡ {fmt_size(speed)}/s · ⏱ {int(eta)}s")
        else:
            body = f"{fmt_size(self.cur)} · ⚡ {fmt_size(speed)}/s"
        return f"{self.phase}\n📄 {self.name}\n{body}{self.extra}"


jobs = {}
locks = defaultdict(asyncio.Lock)


async def ticker(msg, job):
    last = None
    while not job.done:
        text = job.render()
        if text != last:
            try:
                await msg.edit(text, buttons=[Button.inline("❌ Cancelar", f"c:{job.id}".encode())])
                last = text
            except Exception:
                pass
        await asyncio.sleep(3)


# ---------------------------------------------------------------- descarga / corte
def name_from_response(r, url):
    cd = r.headers.get("Content-Disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)"?', cd)
    name = unquote(m.group(1)) if m else unquote(Path(urlparse(str(r.url)).path).name)
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip() or "archivo"
    return name


async def download_url(url, dest, job):
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": UA}) as s:
        async with s.get(url, allow_redirects=True) as r:
            r.raise_for_status()
            name = name_from_response(r, url)
            path = dest / name
            job.start("⬇️ Descargando", name, r.content_length or 0)
            done = 0
            with open(path, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 20):
                    f.write(chunk)
                    done += len(chunk)
                    job.set(done)
    return path


def split_file(path, part_size, job):
    if path.stat().st_size <= part_size:
        return [path]
    parts = []
    i = 1
    with open(path, "rb") as src:
        while True:
            p = path.with_name(f"{path.name}.{i:03d}")
            written = 0
            with open(p, "wb") as out:
                while written < part_size:
                    data = src.read(min(8 << 20, part_size - written))
                    if not data:
                        break
                    out.write(data)
                    written += len(data)
            if written == 0:
                p.unlink()
                break
            parts.append(p)
            i += 1
            if written < part_size:
                break
    path.unlink()
    return parts


# ---------------------------------------------------------------- enlaces con proxy
def make_link(user, file_url, name):
    """Enlace público que descarga sin sesión: este servidor inicia sesión por ti."""
    payload = json.dumps({"h": user["host"], "u": user["user"],
                          "p": user["password"], "f": file_url})
    token = FERNET.encrypt(payload.encode()).decode()
    return f"{PUBLIC_URL}/d/{token}/{quote(name, safe='')}"


_cookie_cache = {}  # token -> (momento, cookies)


async def get_cookies(token, data):
    hit = _cookie_cache.get(token)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    m = Moodle(data["h"], data["u"], data["p"])
    await asyncio.to_thread(m.login)
    cookies = m.s.cookies.get_dict()
    _cookie_cache[token] = (time.time(), cookies)
    return cookies


async def proxy_download(request):
    token = request.match_info["token"]
    try:
        data = json.loads(FERNET.decrypt(token.encode()))
    except Exception:
        return web.Response(status=404, text="Enlace inválido")
    try:
        cookies = await get_cookies(token, data)
    except Exception:
        return web.Response(status=502, text="No pude iniciar sesión en Moodle")

    base = data["h"] if data["h"].startswith("http") else "https://" + data["h"]
    headers = {"User-Agent": UA}
    if request.headers.get("Range"):
        headers["Range"] = request.headers["Range"]
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers,
                                     cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
        s.cookie_jar.update_cookies(cookies, URL(base))
        async with s.get(data["f"], allow_redirects=True) as up:
            ctype = up.headers.get("Content-Type", "")
            if up.status >= 400 or ctype.startswith("text/html"):
                _cookie_cache.pop(token, None)
                return web.Response(status=502, text="Moodle no entregó el archivo")
            name = unquote(request.match_info["name"]) or "archivo"
            h = {"Content-Type": ctype or "application/octet-stream",
                 "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name),
                 "Accept-Ranges": "bytes"}
            for k in ("Content-Length", "Content-Range"):
                if k in up.headers:
                    h[k] = up.headers[k]
            resp = web.StreamResponse(status=up.status, headers=h)
            await resp.prepare(request)
            async for chunk in up.content.iter_chunked(1 << 20):
                await resp.write(chunk)
            await resp.write_eof()
            return resp


# Sesión y borrador de perfil reutilizados entre subidas seguidas del mismo usuario:
# así no se abre un borrador ni un login nuevo por cada parte.
sessions = {}  # uid -> {"m", "ctx", "mode", "t", "names"}
SESSION_TTL = 20 * 60


async def get_session(uid, user):
    mode = user.get("mode", "auto")
    s = sessions.get(uid)
    if s and s["mode"] == mode and time.time() - s["t"] < SESSION_TTL:
        s["t"] = time.time()
        return s["m"], s["ctx"], s
    sessions.pop(uid, None)
    m = Moodle(user["host"], user["user"], user["password"], user.get("repo", 4))
    await asyncio.to_thread(m.login)
    ctx = await asyncio.to_thread(m.prepare, mode)
    if ctx["mode"] in ("profile", "calendar"):
        s = {"m": m, "ctx": ctx, "mode": mode, "t": time.time(), "names": []}
        sessions[uid] = s
        return m, ctx, s
    return m, ctx, None


def is_storage_error(ex):
    t = str(ex).lower()
    return any(k in t for k in ("pool", "dataroot", "almacén", "almacen", "disk space"))


STORAGE_HINT = (
    "\n\n💡 Es un fallo de almacenamiento del servidor de Moodle, no del tamaño. "
    "Reintentar el mismo archivo da el mismo error. Prueba otro tamaño de partes, por ejemplo "
    "/zips 3 (así cada parte tiene un contenido distinto y a veces sí pasa), o inténtalo más tarde."
)

# ---------------------------------------------------------------- flujo principal
async def process(event, url=None):
    uid = event.sender_id
    user = db.get(uid)
    if not user or "host" not in user:
        await event.reply("Primero inicia sesión:\n/login <host> <usuario> <contraseña>")
        return

    async with locks[uid]:
        job = Job()
        jobs[job.id] = job
        status = await event.reply("⏳ Iniciando...",
                                   buttons=[Button.inline("❌ Cancelar", f"c:{job.id}".encode())])
        tick = asyncio.create_task(ticker(status, job))
        workdir = Path(tempfile.mkdtemp(prefix="job_"))
        final = ""
        links = []
        entry = None
        try:
            # 1) obtener el archivo
            if url:
                path = await download_url(url, workdir, job)
            else:
                media = event.message.file
                name = (media.name if media and media.name else f"{event.id}{media.ext or ''}")
                job.start("⬇️ Descargando de Telegram", name, media.size or 0)
                path = Path(await event.message.download_media(
                    file=str(workdir / name),
                    progress_callback=lambda c, t: job.set(c, t)))

            # 2) conectar a Moodle
            job.start("🔐 Conectando a Moodle", path.name)
            m, ctx, sess = await get_session(uid, user)

            # 3) cortar si hace falta
            part_size = user.get("part_mb", DEFAULT_PART_MB) * 1024 * 1024
            if ctx["maxbytes"] > 0:
                part_size = min(part_size, ctx["maxbytes"] - 1024)
            job.start("✂️ Preparando", path.name)
            parts = await asyncio.to_thread(split_file, path, part_size, job)

            # 4) subir
            raw_urls = []
            disguised = {}
            for i, p in enumerate(parts, 1):
                shown = p.name
                if user.get("mask"):
                    # Se sube con nombre de sticker; el nombre real se restaura en el enlace de Render
                    newp = p.with_name(f"{uuid.uuid4().hex[:10]}.webp")
                    p.rename(newp)
                    disguised[newp.name] = shown
                    p = newp
                job.start(f"☁️ Subiendo {i}/{len(parts)}", shown, p.stat().st_size)
                raw = None
                for attempt in range(1, 4):
                    try:
                        raw = await asyncio.to_thread(
                            m.upload, p, ctx, lambda c, t: job.set(c, t))
                        job.extra = ""
                        break
                    except Cancelled:
                        raise
                    except Exception as ex:
                        if attempt == 3 or is_storage_error(ex):
                            raise
                        job.start(f"☁️ Subiendo {i}/{len(parts)}", shown, p.stat().st_size)
                        job.extra = f"\n⚠️ Falló ({str(ex)[:80]}). Reintento {attempt + 1}/3..."
                        await asyncio.sleep(5)
                raw_urls.append((p.name, raw))
                p.unlink()

            warn = ""
            if sess is not None:
                sess["names"] += [unquote(u.split("?")[0].rsplit("/", 1)[-1]) for _, u in raw_urls]
                present = await asyncio.to_thread(m.draft_files, ctx)
                if present is not None:
                    missing = [n for n in sess["names"] if n not in present]
                    if missing:
                        warn = ("\n⚠️ Moodle borró estas partes del borrador: " + ", ".join(missing)
                                + ".\nEn este modo parece conservar solo " + str(len(present))
                                + " archivo(s). Para varias partes usa /modo evidencia.")
                        sess["names"] = [n for n in sess["names"] if n in present]
            title = re.sub(r"\.\d{3}$", "", parts[0].name)
            links, saved, note = await asyncio.to_thread(m.finalize, ctx, raw_urls, title)
            links = [(disguised.get(n, n), u) for n, u in links]
            if disguised:
                note = (note + "\n" if note else "") + (
                    "🎭 Disfraz activo: el enlace directo de Moodle baja con otro nombre "
                    "(renómbralo tú); el de Render lo restaura solo.")
            if PUBLIC_URL and not m.token:
                how = user.get("links", "ambos")
                direct = links
                prox = [(n, make_link(user, u, n)) for n, u in direct]
                if how == "proxy":
                    links = prox
                elif how == "ambos":
                    links = [(n, f"🇨🇺 Directo (nacional, con la sesión de Moodle abierta):\n{u}\n\n"
                                 f"🌐 Proxy (usa datos de Internet):\n{p}")
                             for (n, u), (_, p) in zip(direct, prox)]
                if how != "directo" and ctx["mode"] == "evidence":
                    note = ""
            if ctx["mode"] in ("profile", "calendar", "evidence"):
                entry = {
                    "id": uuid.uuid4().hex[:6], "title": title, "mode": ctx["mode"],
                    "t": time.time(), "itemid": ctx["itemid"],
                    "client_id": ctx.get("client_id"), "eid": ctx.get("eid"),
                    "files": [unquote(u.split("?")[0].rsplit("/", 1)[-1]) for _, u in raw_urls],
                }
                hist = db.data.setdefault("history", {}).setdefault(str(uid), [])
                hist.append(entry)
                del hist[:-30]
                db.save()
            final = f"✅ Listo: {len(links)} archivo(s) subido(s)"
            final += warn
            if note:
                final += f"\n⚠️ {note}"
        except Cancelled:
            final = "🚫 Cancelado"
        except MoodleError as e:
            sessions.pop(uid, None)
            final = f"❌ Moodle: {e}" + (STORAGE_HINT if is_storage_error(e) else "")
        except Exception as e:
            sessions.pop(uid, None)
            final = f"❌ Error: {type(e).__name__}: {e}" + (STORAGE_HINT if is_storage_error(e) else "")
        finally:
            job.done = True
            tick.cancel()
            jobs.pop(job.id, None)
            shutil.rmtree(workdir, ignore_errors=True)

        try:
            await status.edit(final, buttons=None)
        except Exception:
            pass
        if links:
            text = "\n\n".join(f"📄 {n}\n{u}" for n, u in links)
            btn = [Button.inline("🗑 Eliminar de Moodle", f"x:{entry['id']}".encode())] if entry else None
            if len(text) < 3500:
                await event.reply(text, buttons=btn)
            else:
                f = DATA_DIR / f"links_{uuid.uuid4().hex[:6]}.txt"
                f.write_text("\n".join(u for _, u in links))
                await event.reply("🔗 Enlaces:", file=str(f), buttons=btn)
                f.unlink()


# ---------------------------------------------------------------- comandos
HELP = (
    "🤖 Bot de subidas a Moodle\n\n"
    "Envíame un enlace directo o un archivo y lo subo a tu Moodle.\n\n"
    "/login <host> <usuario> <contraseña>\n"
    "/logout – borrar tus credenciales\n"
    "/me – ver tu configuración\n"
    "/repo <n> – ID del repositorio (por defecto 4)\n"
    "/zips <MB> – tamaño de cada parte (por defecto 100)\n"
    "/modo <auto|perfil|calendario|privado|evidencia> – dónde sube\n"
    "/enlaces <directo|proxy|ambos> – tipo de enlace de descarga\n"
    "/archivos – ver y eliminar lo que subiste\n"
    "/disfraz <on|off> – subir con nombre de sticker\n"
    "/debug – diagnóstico de tu Moodle\n"
    "\nAdmin: /add <usuario> · /ban <usuario>"
)


def allowed_only(handler):
    async def wrapper(event):
        sender = await event.get_sender()
        if not is_allowed(sender):
            return
        await handler(event, sender)
    return wrapper


@client.on(events.NewMessage(incoming=True, pattern=r"^/(start|help)"))
@allowed_only
async def cmd_help(event, sender):
    await event.reply(HELP)


@client.on(events.NewMessage(incoming=True, pattern=r"^/login\s+(\S+)\s+(\S+)\s+(.+)$"))
@allowed_only
async def cmd_login(event, sender):
    host, usr, pwd = event.pattern_match.groups()
    try:
        await event.delete()  # borra el mensaje con la contraseña
    except Exception:
        pass
    msg = await client.send_message(event.chat_id, "🔐 Probando credenciales...")
    try:
        m = Moodle(host, usr, pwd.strip())
        await asyncio.to_thread(m.login)
    except Exception as e:
        await msg.edit(f"❌ No pude iniciar sesión: {e}")
        return
    db.set(sender.id, host=host, user=usr, password=pwd.strip())
    await msg.edit("✅ Sesión guardada. Ya puedes enviarme enlaces o archivos.")


@client.on(events.NewMessage(incoming=True, pattern=r"^/debug"))
@allowed_only
async def cmd_debug(event, sender):
    u = db.get(sender.id)
    if not u or "host" not in u:
        await event.reply("Primero haz /login")
        return
    try:
        m = Moodle(u["host"], u["user"], u["password"], u.get("repo", 4))
        await asyncio.to_thread(m.login)
        text = await asyncio.to_thread(m.diagnose)
    except Exception as e:
        text = f"Error: {e}"
    f = DATA_DIR / f"debug_{uuid.uuid4().hex[:6]}.txt"
    f.write_text(text)
    await event.reply("🔧 Diagnóstico:", file=str(f))
    f.unlink()


@client.on(events.NewMessage(incoming=True, pattern=r"^/logout"))
@allowed_only
async def cmd_logout(event, sender):
    db.delete(sender.id)
    await event.reply("🗑 Credenciales borradas.")


@client.on(events.NewMessage(incoming=True, pattern=r"^/me"))
@allowed_only
async def cmd_me(event, sender):
    u = db.get(sender.id)
    if not u or "host" not in u:
        await event.reply("Sin sesión. Usa /login")
        return
    await event.reply(f"🌐 {u['host']}\n👤 {u['user']}\n📦 Repo ID: {u['repo']}\n✂️ Partes: {u['part_mb']} MB\n📍 Modo: {u.get('mode', 'auto')}\n🔗 Enlaces: {u.get('links', 'ambos')}\n🎭 Disfraz: {'on' if u.get('mask') else 'off'}")


@client.on(events.NewMessage(incoming=True, pattern=r"^/repo\s+(\d+)"))
@allowed_only
async def cmd_repo(event, sender):
    db.set(sender.id, repo=int(event.pattern_match.group(1)))
    await event.reply("✅ Repo ID actualizado")


@client.on(events.NewMessage(incoming=True, pattern=r"^/modo\s+(auto|perfil|calendario|privado|evidencia)"))
@allowed_only
async def cmd_modo(event, sender):
    db.set(sender.id, mode=event.pattern_match.group(1))
    await event.reply(f"✅ Modo de subida: {event.pattern_match.group(1)}")


@client.on(events.NewMessage(incoming=True, pattern=r"^/enlaces\s+(directo|proxy|ambos)"))
@allowed_only
async def cmd_enlaces(event, sender):
    db.set(sender.id, links=event.pattern_match.group(1))
    await event.reply(f"✅ Tipo de enlaces: {event.pattern_match.group(1)}")


@client.on(events.NewMessage(incoming=True, pattern=r"^/disfraz\s+(on|off)"))
@allowed_only
async def cmd_disfraz(event, sender):
    on = event.pattern_match.group(1) == "on"
    db.set(sender.id, mask=on)
    await event.reply("🎭 Disfraz " + ("activado: subo los archivos con nombre de sticker (.webp)." if on
                                       else "desactivado."))


@client.on(events.NewMessage(incoming=True, pattern=r"^/zips\s+(\d+)"))
@allowed_only
async def cmd_zips(event, sender):
    db.set(sender.id, part_mb=max(1, int(event.pattern_match.group(1))))
    await event.reply("✅ Tamaño de partes actualizado")


async def delete_entry(uid, entry):
    user = db.get(uid)
    m = Moodle(user["host"], user["user"], user["password"], user.get("repo", 4))
    await asyncio.to_thread(m.login)
    return await asyncio.to_thread(m.delete, entry)


def history(uid):
    return db.data.setdefault("history", {}).setdefault(str(uid), [])


@client.on(events.NewMessage(incoming=True, pattern=r"^/archivos"))
@allowed_only
async def cmd_archivos(event, sender):
    hist = history(sender.id)
    if not hist:
        await event.reply("No tengo subidas guardadas para borrar.")
        return
    rows, lines = [], []
    for i, e in enumerate(reversed(hist[-10:]), 1):
        when = time.strftime("%d/%m %H:%M", time.localtime(e["t"]))
        lines.append(f"{i}. {e['title']} ({e['mode']}, {when})")
        rows.append([Button.inline(f"🗑 {i}. {e['title'][:30]}", f"x:{e['id']}".encode())])
    rows.append([Button.inline("🗑 Borrar todo", b"xa")])
    await event.reply("📦 Tus subidas recientes:\n\n" + "\n".join(lines), buttons=rows)


@client.on(events.CallbackQuery(pattern=rb"x:(\w+)"))
async def on_delete(event):
    sender = await event.get_sender()
    if not is_allowed(sender):
        return
    eid = event.pattern_match.group(1).decode()
    hist = history(sender.id)
    entry = next((e for e in hist if e["id"] == eid), None)
    if not entry:
        await event.answer("Ya no está en mi historial", alert=True)
        return
    await event.answer("Eliminando...")
    try:
        ok, msg = await delete_entry(sender.id, entry)
    except Exception as ex:
        ok, msg = False, f"{type(ex).__name__}: {ex}"
    if ok:
        hist.remove(entry)
        db.save()
    await client.send_message(event.chat_id, f"{'✅' if ok else '❌'} {entry['title']}: {msg}")


@client.on(events.CallbackQuery(pattern=rb"xa"))
async def on_delete_all(event):
    sender = await event.get_sender()
    if not is_allowed(sender):
        return
    await event.answer("Eliminando todo...")
    hist = history(sender.id)
    done = failed = 0
    for entry in list(hist):
        try:
            ok, _ = await delete_entry(sender.id, entry)
        except Exception:
            ok = False
        if ok:
            hist.remove(entry)
            done += 1
        else:
            failed += 1
    db.save()
    await client.send_message(event.chat_id, f"🗑 Eliminados: {done} · Fallidos: {failed}")


@client.on(events.NewMessage(incoming=True, pattern=r"^/(add|ban)\s+@?(\S+)"))
async def cmd_admin(event):
    sender = await event.get_sender()
    if not is_admin(sender):
        return
    action, who = event.pattern_match.groups()
    who = who.lower()
    lst = db.data["allowed"]
    if action == "add" and who not in lst:
        lst.append(who)
    elif action == "ban" and who in lst:
        lst.remove(who)
    db.save()
    await event.reply("✅ Hecho")


URL_RE = re.compile(r"https?://\S+")


@client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private and not (e.raw_text or "").startswith("/")))
async def on_message(event):
    sender = await event.get_sender()
    if not is_allowed(sender):
        return
    if event.message.file:
        await process(event)
        return
    for url in URL_RE.findall(event.raw_text or ""):
        await process(event, url)


@client.on(events.CallbackQuery(pattern=rb"c:(\w+)"))
async def on_cancel(event):
    job = jobs.get(event.pattern_match.group(1).decode())
    if job:
        job.cancelled = True
        await event.answer("Cancelando...")
    else:
        await event.answer("Ya terminó")


async def health(request):
    return web.Response(text="ok")


async def start_web():
    """Servidor HTTP mínimo: Render lo exige en los Web Services."""
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_get("/d/{token}/{name:.*}", proxy_download)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", "10000"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    print(f"Web escuchando en el puerto {port}")


async def keep_alive():
    """Se llama a sí mismo cada 10 min para que el plan gratis no se duerma."""
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        return
    while True:
        await asyncio.sleep(600)
        try:
            async with aiohttp.ClientSession() as s:
                await s.get(url + "/health", timeout=aiohttp.ClientTimeout(total=20))
        except Exception:
            pass


async def main():
    await start_web()
    asyncio.create_task(keep_alive())
    await client.start(bot_token=BOT_TOKEN)
    me = await client.get_me()
    print(f"Bot listo: @{me.username}")
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
