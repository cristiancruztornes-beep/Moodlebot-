"""Cliente mínimo de Moodle: login, subida a 'Archivos privados' y enlaces directos."""
import re
import uuid
from urllib.parse import urlparse, parse_qs, quote

import requests
from bs4 import BeautifulSoup
from requests_toolbelt import MultipartEncoder, MultipartEncoderMonitor

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:120.0) Gecko/20100101 Firefox/120.0"


class MoodleError(Exception):
    pass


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

    # ---------- subida ----------
    def prepare(self):
        """Devuelve el contexto de subida. Usa el web service si hay token."""
        if self.token:
            return {"mode": "ws", "itemid": 0, "maxbytes": 0}
        r = self.s.get(self.base + "user/files.php", timeout=30)
        soup = BeautifulSoup(r.text, "html.parser")
        obj = soup.find("object", attrs={"type": "text/html"})
        fm = soup.find("div", {"class": "filemanager"})
        if not obj or not fm:
            raise MoodleError(
                "No pude abrir 'Archivos privados' y tampoco obtuve token del web service "
                f"({self.token_error or 'sin respuesta'}). Página final: {r.url}")
        q = {k: v[0] for k, v in parse_qs(urlparse(obj["data"]).query).items()}
        sk = soup.find("input", attrs={"name": "sesskey"})
        if sk:
            sesskey = sk["value"]
        else:
            m = re.search(r'"sesskey":"(\w+)"', r.text)
            if not m:
                raise MoodleError("No encontré el sesskey")
            sesskey = m.group(1)
        areamax = q.get("areamaxbytes", "-1")
        if areamax == "0":
            areamax = "-1"
        maxbytes = int(q.get("maxbytes", "0") or 0)
        return {
            "q": q,
            "sesskey": sesskey,
            "client_id": fm["id"].replace("filemanager-", ""),
            "areamax": areamax,
            "maxbytes": maxbytes,  # 0 o -1 = sin límite
            "itemid": q["itemid"],
        }

    def upload(self, path, ctx, progress=None):
        """Sube un archivo al borrador. progress(bytes_enviados, total)."""
        if ctx.get("mode") == "ws":
            return self._upload_ws(path, ctx, progress)
        q = ctx["q"]
        with open(path, "rb") as f:
            fields = {
                "repo_upload_file": (path.name, f, "application/octet-stream"),
                "title": "",
                "author": "",
                "license": "allrightsreserved",
                "itemid": q["itemid"],
                "repo_id": str(self.repo_id),
                "p": "",
                "page": "",
                "env": q["env"],
                "sesskey": ctx["sesskey"],
                "client_id": ctx["client_id"],
                "maxbytes": q["maxbytes"],
                "areamaxbytes": ctx["areamax"],
                "ctx_id": q["ctx_id"],
                "savepath": "/",
            }
            enc = MultipartEncoder(fields, boundary=uuid.uuid4().hex)

            def cb(m):
                if progress:
                    progress(m.bytes_read, m.len)

            mon = MultipartEncoderMonitor(enc, cb)
            r = self.s.post(
                self.base + "repository/repository_ajax.php?action=upload",
                data=mon,
                headers={"Content-Type": enc.content_type},
                timeout=None,
            )
        try:
            data = r.json()
        except Exception:
            raise MoodleError("Respuesta inválida del servidor al subir")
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
            r = self.s.post(
                self.base + "user/files.php",
                data={
                    "sesskey": ctx["sesskey"],
                    "_qf__core_user_form_private_files": 1,
                    "files_filemanager": ctx["itemid"],
                    "returnurl": self.base + "user/files.php",
                    "submitbutton": "Save changes",
                },
                timeout=60,
            )
            return r.ok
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
