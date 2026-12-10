"""Cliente mínimo de Moodle: login, subida a 'Archivos privados' y enlaces directos.

Dos métodos de subida:
  1) Web service (si el servidor da token).
  2) Formulario web de 'Archivos privados' (user/files.php), con varios
     métodos de lectura para soportar versiones distintas de Moodle.
"""
import re
import uuid
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup
from requests_toolbelt import MultipartEncoder, MultipartEncoderMonitor

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:120.0) Gecko/20100101 Firefox/120.0"


class MoodleError(Exception):
    pass


def _first(pattern, text, default=None):
    m = re.search(pattern, text)
    return m.group(1) if m else default


class Moodle:
    def __init__(self, host, user, password, repo_id=4):
        host = host.strip()
        if not host.startswith("http"):
            host = "https://" + host
        self.base = host.rstrip("/") + "/"
        self.user = user
        self.password = password
        self.repo_id = repo_id
        self.token = None
        self.token_error = None
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA

    # ---------- sesión ----------
    def login(self):
        url = self.base + "login/index.php"
        r = self.s.get(url, timeout=30)
        soup = BeautifulSoup(r.text, "html.parser")
        payload = {
            "username": self.user,
            "password": self.password,
            "anchor": "",
            "rememberusername": 1,
        }
        lt = soup.find("input", attrs={"name": "logintoken"})
        if lt:
            payload["logintoken"] = lt["value"]
        r = self.s.post(url, data=payload, timeout=30)
        if "login/index.php" in r.url or "loginerrors" in r.text:
            raise MoodleError("Usuario o contraseña incorrectos")
        self.token = self._get_token()

    def _get_token(self):
        try:
            r = self.s.post(
                self.base + "login/token.php",
                data={"username": self.user, "password": self.password,
                      "service": "moodle_mobile_app"},
                timeout=30,
            )
            data = r.json()
            self.token_error = data.get("error")
            return data.get("token")
        except Exception:
            return None

    # ---------- lectura de la página de archivos privados ----------
    def _files_page(self):
        r = self.s.get(self.base + "user/files.php", timeout=30)
        if "login/index.php" in r.url:
            raise MoodleError("La sesión no quedó iniciada")
        return r

    def prepare(self):
        """Devuelve el contexto de subida (web service o formulario web)."""
        if self.token:
            return {"mode": "ws", "itemid": 0, "maxbytes": 0}

        r = self._files_page()
        html = r.text
        soup = BeautifulSoup(html, "html.parser")

        # itemid: el campo oculto del formulario es lo más fiable
        inp = soup.find("input", attrs={"name": "files_filemanager"})
        itemid = inp["value"] if inp and inp.get("value") else None
        form = inp.find_parent("form") if inp else None
        itemid = itemid or _first(r'"itemid"\s*:\s*"?(\d+)', html)

        # client_id
        fm = soup.find("div", class_="filemanager")
        client_id = None
        if fm and fm.get("id"):
            client_id = fm["id"].replace("filemanager-", "")
        client_id = client_id or _first(r'filemanager-([0-9a-f]{6,})', html) \
            or _first(r'"client_id"\s*:\s*"([0-9a-f]+)"', html)

        # sesskey
        sk = soup.find("input", attrs={"name": "sesskey"})
        sesskey = sk["value"] if sk else _first(r'"sesskey"\s*:\s*"(\w+)"', html)

        # contexto, límites y repositorio
        ctx_id = (_first(r'ctx_id=(\d+)', html)
                  or _first(r'"ctx_id"\s*:\s*"?(\d+)', html)
                  or _first(r'"contextid"\s*:\s*"?(\d+)', html))
        maxbytes = _first(r'"maxbytes"\s*:\s*"?(-?\d+)', html) or _first(r'maxbytes=(-?\d+)', html) or "-1"
        areamax = _first(r'"areamaxbytes"\s*:\s*"?(-?\d+)', html) or _first(r'areamaxbytes=(-?\d+)', html) or "-1"
        if areamax == "0":
            areamax = "-1"
        repo = self.repo_id
        for m in re.finditer(r'"type"\s*:\s*"upload"', html):
            found = re.findall(r'"id"\s*:\s*"?(\d+)', html[max(0, m.start() - 500):m.start()])
            if found:
                repo = int(found[-1])
                break

        missing = [n for n, v in (("itemid", itemid), ("client_id", client_id),
                                  ("sesskey", sesskey), ("ctx_id", ctx_id)) if not v]
        if missing:
            raise MoodleError(
                "No pude leer la página de 'Archivos privados' (faltan: "
                + ", ".join(missing) + "). Usa /debug y mándame el archivo.")

        form_data = {}
        if form:
            for i in form.find_all("input"):
                if i.get("name") and i.get("type") in (None, "hidden", "text"):
                    form_data[i["name"]] = i.get("value", "")
        return {
            "mode": "web",
            "itemid": itemid,
            "client_id": client_id,
            "sesskey": sesskey,
            "ctx_id": ctx_id,
            "maxbytes_str": maxbytes,
            "maxbytes": int(maxbytes),
            "areamax": areamax,
            "repo": repo,
            "form": form_data,
        }

    # ---------- subida ----------
    def upload(self, path, ctx, progress=None):
        """Sube un archivo al borrador. progress(bytes_enviados, total)."""
        if ctx.get("mode") == "ws":
            return self._upload_ws(path, ctx, progress)
        with open(path, "rb") as f:
            fields = {
                "repo_upload_file": (path.name, f, "application/octet-stream"),
                "title": "",
                "author": "",
                "license": "allrightsreserved",
                "itemid": str(ctx["itemid"]),
                "repo_id": str(ctx["repo"]),
                "p": "",
                "page": "",
                "env": "filemanager",
                "sesskey": ctx["sesskey"],
                "client_id": ctx["client_id"],
                "maxbytes": ctx["maxbytes_str"],
                "areamaxbytes": ctx["areamax"],
                "ctx_id": ctx["ctx_id"],
                "savepath": "/",
            }
            enc = MultipartEncoder(fields, boundary=uuid.uuid4().hex)
            mon = MultipartEncoderMonitor(
                enc, lambda m: progress and progress(m.bytes_read, m.len))
            r = self.s.post(
                self.base + "repository/repository_ajax.php?action=upload",
                data=mon,
                headers={"Content-Type": enc.content_type},
                timeout=None,
            )
        try:
            data = r.json()
        except Exception:
            raise MoodleError(f"Respuesta inválida al subir (HTTP {r.status_code})")
        if "error" in data:
            raise MoodleError(str(data["error"]))
        return data["url"].replace("\\", "")

    def _upload_ws(self, path, ctx, progress):
        with open(path, "rb") as f:
            fields = {
                "token": self.token,
                "filearea": "draft",
                "itemid": str(ctx["itemid"]),
                "filepath": "/",
                "file_1": (path.name, f, "application/octet-stream"),
            }
            enc = MultipartEncoder(fields, boundary=uuid.uuid4().hex)
            mon = MultipartEncoderMonitor(
                enc, lambda m: progress and progress(m.bytes_read, m.len))
            r = self.s.post(
                self.base + "webservice/upload.php",
                data=mon,
                headers={"Content-Type": enc.content_type},
                timeout=None,
            )
        try:
            data = r.json()
        except Exception:
            raise MoodleError(f"Respuesta inválida de upload.php (HTTP {r.status_code})")
        if isinstance(data, dict):
            raise MoodleError(data.get("error") or data.get("message") or str(data))
        item = data[0]
        ctx["itemid"] = item["itemid"]
        return (f"{self.base}webservice/pluginfile.php/{item['contextid']}"
                f"/user/draft/{item['itemid']}/{quote(item['filename'])}")

    def save(self, ctx):
        """Confirma el borrador para que los archivos queden en 'Archivos privados'."""
        if ctx.get("mode") == "ws":
            try:
                r = self.s.post(
                    self.base + "webservice/rest/server.php",
                    data={"wstoken": self.token,
                          "wsfunction": "core_user_add_user_private_files",
                          "moodlewsrestformat": "json",
                          "draftid": ctx["itemid"]},
                    timeout=60,
                )
                res = r.json()
                return not (isinstance(res, dict) and "exception" in res)
            except Exception:
                return False
        try:
            data = dict(ctx.get("form") or {})
            data.setdefault("sesskey", ctx["sesskey"])
            data["files_filemanager"] = ctx["itemid"]
            data.setdefault("returnurl", self.base + "user/files.php")
            data["submitbutton"] = "Save changes"
            r = self.s.post(self.base + "user/files.php", data=data, timeout=60)
            return r.ok and "login/index.php" not in r.url
        except Exception:
            return False

    def direct_url(self, url, saved=True):
        m = re.search(r"pluginfile\.php/(\d+)/user/(?:draft/(\d+)|private)/(.+)$", url)
        if not m:
            return url
        ctx_id, draft, name = m.group(1), m.group(2), m.group(3)
        area = "private" if saved else f"draft/{draft}"
        out = f"{self.base}webservice/pluginfile.php/{ctx_id}/user/{area}/{name}"
        if self.token:
            out += "?token=" + self.token
        return out

    # ---------- diagnóstico ----------
    def diagnose(self):
        """Texto con lo que ve el bot en user/files.php (sin datos sensibles)."""
        r = self.s.get(self.base + "user/files.php", timeout=30)
        html = r.text
        soup = BeautifulSoup(html, "html.parser")
        out = [f"URL final: {r.url}", f"HTTP: {r.status_code}",
               f"Título: {soup.title.string.strip() if soup.title and soup.title.string else '-'}",
               f"Token web service: {'sí' if self.token else 'no (' + str(self.token_error) + ')'}",
               f"input files_filemanager: {bool(soup.find('input', attrs={'name': 'files_filemanager'}))}",
               f"div.filemanager: {bool(soup.find('div', class_='filemanager'))}",
               f"<object>: {bool(soup.find('object'))}",
               f"M.core_filepicker / form_filemanager: {'filemanager' in html}",
               "", "--- Fragmentos ---"]
        for kw in ("files_filemanager", "filemanager", "client_id", "itemid", "ctx_id", '"type":"upload"'):
            for m in list(re.finditer(re.escape(kw), html))[:2]:
                out.append(f"[{kw}] ..." + html[max(0, m.start() - 150): m.start() + 250].replace("\n", " ") + "...")
        text = "\n".join(out)
        text = re.sub(r'(sesskey["=:\s\']+)\w+', r"\1XXXX", text)
        text = re.sub(r"token=\w+", "token=XXXX", text)
        return text
