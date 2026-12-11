"""Cliente mínimo de Moodle.

Métodos de subida (se prueban en este orden):
  1) Web service            -> si el servidor entrega token.
  2) Archivos privados      -> user/files.php
  3) Evidencias (Plan de aprendizaje) -> admin/tool/lp/user_evidence_edit.php
  4) Perfil (borrador de la foto de perfil) -> user/edit.php
  5) Calendario (borrador de "importar calendario") -> calendar/import.php
Todos usan el mismo endpoint de subida (repository_ajax.php?action=upload).
"""
import re
import uuid
from urllib.parse import quote, urlparse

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
        self.userid = None
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA

    # ---------- sesión ----------
    def login(self):
        url = self.base + "login/index.php"
        r = self.s.get(url, timeout=30)
        soup = BeautifulSoup(r.text, "html.parser")
        payload = {"username": self.user, "password": self.password,
                   "anchor": "", "rememberusername": 1}
        lt = soup.find("input", attrs={"name": "logintoken"})
        if lt:
            payload["logintoken"] = lt["value"]
        r = self.s.post(url, data=payload, timeout=30)
        if "login/index.php" in r.url or "loginerrors" in r.text:
            raise MoodleError("Usuario o contraseña incorrectos")
        self.userid = self._find_userid(r.text)
        self.token = self._get_token()

    def _find_userid(self, html):
        pats = [r'data-userid="(\d+)"', r'"userId"\s*:\s*"?(\d+)',
                r'user/profile\.php\?id=(\d+)', r'user/edit\.php\?id=(\d+)']
        for p in pats:
            v = _first(p, html)
            if v and v != "0":
                return v
        try:
            r = self.s.get(self.base + "my/", timeout=30)
            for p in pats:
                v = _first(p, r.text)
                if v and v != "0":
                    return v
        except Exception:
            pass
        return None

    def _get_token(self):
        try:
            r = self.s.post(
                self.base + "login/token.php",
                data={"username": self.user, "password": self.password,
                      "service": "moodle_mobile_app"}, timeout=30)
            data = r.json()
            self.token_error = data.get("error")
            return data.get("token")
        except Exception:
            return None

    # ---------- lectura de páginas con filemanager ----------
    def _parse_fm(self, r, field):
        """Extrae los datos de subida de una página con filemanager o filepicker."""
        html = r.text
        soup = BeautifulSoup(html, "html.parser")
        Q = r'\\?"'  # comilla normal o escapada (\")

        def js(key, val):
            return Q + key + Q + r"\s*:\s*" + val

        obj = soup.find("object")
        itemid = None
        if obj and obj.get("data"):
            itemid = _first(r"itemid=(\d+)", obj["data"])
        if not itemid:
            inp = soup.find("input", attrs={"name": field})
            itemid = inp["value"] if inp and (inp.get("value") or "").isdigit() else None
        itemid = itemid or _first(js("itemid", r'\\?"?(\d+)'), html)

        fm = soup.find("div", class_="filemanager")
        client_id = fm["id"].replace("filemanager-", "") if fm and fm.get("id") else None
        client_id = (client_id or _first(r"filemanager-([0-9a-f]{6,})", html)
                     or _first(js("client_id", Q + r"([0-9a-f]+)"), html))

        sk = soup.find("input", attrs={"name": "sesskey"})
        sesskey = sk["value"] if sk else _first(js("sesskey", Q + r"(\w+)"), html)

        ctx_id = (_first(r"ctx_id=(\d+)", html) or _first(js("ctx_id", r'\\?"?(\d+)'), html)
                  or _first(js("contextid", r'\\?"?(\d+)'), html))
        maxbytes = (_first(js("maxbytes", r'\\?"?(-?\d+)'), html)
                    or _first(r"(?<![a-z])maxbytes=(-?\d+)", html) or "-1")
        areamax = (_first(js("areamaxbytes", r'\\?"?(-?\d+)'), html)
                   or _first(r"areamaxbytes=(-?\d+)", html) or "-1")
        if areamax == "0":
            areamax = "-1"
        env = ("filepicker" if re.search(r"env=filepicker|" + js("env", Q + "filepicker"), html)
               else "filemanager")
        repo = self.repo_id
        for m in re.finditer(js("type", Q + "upload" + Q), html):
            found = re.findall(js("id", r'\\?"?(\d+)'), html[max(0, m.start() - 500):m.start()])
            if found:
                repo = int(found[-1])
                break

        missing = [n for n, v in (("itemid", itemid), ("client_id", client_id),
                                  ("sesskey", sesskey), ("ctx_id", ctx_id)) if not v]
        if missing:
            raise MoodleError("faltan " + ", ".join(missing))

        form = soup.find("input", attrs={"name": field})
        form = form.find_parent("form") if form else None
        form_data = {}
        if form:
            for i in form.find_all("input"):
                if i.get("name") and i.get("type") in (None, "hidden", "text"):
                    form_data[i["name"]] = i.get("value", "")
        return {"itemid": itemid, "client_id": client_id, "sesskey": sesskey,
                "ctx_id": ctx_id, "maxbytes_str": maxbytes, "maxbytes": int(maxbytes),
                "areamax": areamax, "repo": repo, "env": env, "form": form_data}

    def _prepare_private(self):
        r = self.s.get(self.base + "user/files.php", timeout=30)
        if r.status_code != 200 or "login/index.php" in r.url:
            raise MoodleError(f"user/files.php no disponible (HTTP {r.status_code})")
        ctx = self._parse_fm(r, "files_filemanager")
        ctx["mode"] = "private"
        return ctx

    def _evidence_url(self):
        return f"{self.base}admin/tool/lp/user_evidence_edit.php?userid={self.userid}"

    def _prepare_evidence(self):
        if not self.userid:
            raise MoodleError("no pude detectar tu ID de usuario")
        r = self.s.get(self._evidence_url(), timeout=30)
        if r.status_code != 200 or "login/index.php" in r.url:
            raise MoodleError(f"evidencias no disponible (HTTP {r.status_code})")
        ctx = self._parse_fm(r, "files")
        ctx["mode"] = "evidence"
        return ctx

    def _prepare_profile(self):
        if not self.userid:
            raise MoodleError("no pude detectar tu ID de usuario")
        r = self.s.get(f"{self.base}user/edit.php?id={self.userid}&returnto=profile", timeout=30)
        if r.status_code != 200 or "login/index.php" in r.url:
            raise MoodleError(f"editar perfil no disponible (HTTP {r.status_code})")
        ctx = self._parse_fm(r, "imagefile")
        ctx["mode"] = "profile"
        return ctx

    def _prepare_calendar(self):
        r = self.s.get(self.base + "calendar/import.php", timeout=30)
        if r.status_code != 200 or "login/index.php" in r.url:
            raise MoodleError(f"importar calendario no disponible (HTTP {r.status_code})")
        ctx = self._parse_fm(r, "importfile")
        ctx["mode"] = "calendar"
        return ctx

    def prepare(self, mode="auto"):
        """Devuelve el contexto de subida. mode: auto | perfil | privado | evidencia."""
        if self.token and mode == "auto":
            return {"mode": "ws", "itemid": 0, "maxbytes": 0}
        methods = {"privado": (self._prepare_private, "Archivos privados"),
                   "evidencia": (self._prepare_evidence, "Evidencias"),
                   "perfil": (self._prepare_profile, "Perfil"),
                   "calendario": (self._prepare_calendar, "Calendario")}
        order = [mode] if mode in methods else ["privado", "evidencia", "perfil", "calendario"]
        errors = []
        for key in order:
            fn, label = methods[key]
            try:
                return fn()
            except Exception as e:
                errors.append(f"{label}: {e}")
        raise MoodleError("Ningún método de subida funcionó → " + " | ".join(errors)
                          + ". Usa /debug y mándame el archivo.")

    # ---------- subida ----------
    def upload(self, path, ctx, progress=None):
        """Sube un archivo al borrador. progress(bytes_enviados, total)."""
        if ctx["mode"] == "ws":
            return self._upload_ws(path, ctx, progress)
        with open(path, "rb") as f:
            fields = {
                "repo_upload_file": (path.name, f, "application/octet-stream"),
                "title": "", "author": "", "license": "allrightsreserved",
                "itemid": str(ctx["itemid"]), "repo_id": str(ctx["repo"]),
                "p": "", "page": "", "env": ctx.get("env", "filemanager"),
                "sesskey": ctx["sesskey"], "client_id": ctx["client_id"],
                "maxbytes": ctx["maxbytes_str"], "areamaxbytes": ctx["areamax"],
                "ctx_id": ctx["ctx_id"], "savepath": "/",
            }
            enc = MultipartEncoder(fields, boundary=uuid.uuid4().hex)
            mon = MultipartEncoderMonitor(
                enc, lambda m: progress and progress(m.bytes_read, m.len))
            r = self.s.post(self.base + "repository/repository_ajax.php?action=upload",
                            data=mon, headers={"Content-Type": enc.content_type},
                            timeout=(30, 900))
        try:
            data = r.json()
        except Exception:
            raise MoodleError(f"Respuesta inválida al subir (HTTP {r.status_code})")
        if data.get("event") == "fileexists" and data.get("existingfile"):
            return data["existingfile"]["url"].replace("\\", "")  # ya estaba subido
        if "error" in data:
            raise MoodleError(str(data["error"]))
        return data["url"].replace("\\", "")

    def _upload_ws(self, path, ctx, progress):
        with open(path, "rb") as f:
            fields = {"token": self.token, "filearea": "draft",
                      "itemid": str(ctx["itemid"]), "filepath": "/",
                      "file_1": (path.name, f, "application/octet-stream")}
            enc = MultipartEncoder(fields, boundary=uuid.uuid4().hex)
            mon = MultipartEncoderMonitor(
                enc, lambda m: progress and progress(m.bytes_read, m.len))
            r = self.s.post(self.base + "webservice/upload.php", data=mon,
                            headers={"Content-Type": enc.content_type}, timeout=None)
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

    # ---------- confirmar y obtener enlaces ----------
    def finalize(self, ctx, uploaded, title):
        """uploaded = [(nombre, url_borrador)]. Devuelve (enlaces, guardado, nota)."""
        mode = ctx["mode"]
        if mode == "evidence":
            return self._finalize_evidence(ctx, uploaded, title)
        if mode in ("profile", "calendar"):
            # Se queda como borrador (no se guarda ningún formulario)
            donde = "tu perfil" if mode == "profile" else "el calendario"
            return (list(uploaded), True,
                    f"Los archivos quedan como borrador de {donde} y Moodle los borra a los pocos días.")
        saved = self._save_private(ctx)
        links = [(n, self._direct(u, saved)) for n, u in uploaded]
        note = "" if saved else "No pude confirmar el guardado; los enlaces son de borrador y caducan."
        return links, saved, note

    def _save_private(self, ctx):
        try:
            if ctx["mode"] == "ws":
                r = self.s.post(self.base + "webservice/rest/server.php",
                                data={"wstoken": self.token,
                                      "wsfunction": "core_user_add_user_private_files",
                                      "moodlewsrestformat": "json",
                                      "draftid": ctx["itemid"]}, timeout=60)
                res = r.json()
                return not (isinstance(res, dict) and "exception" in res)
            data = dict(ctx.get("form") or {})
            data.setdefault("sesskey", ctx["sesskey"])
            data["files_filemanager"] = ctx["itemid"]
            data.setdefault("returnurl", self.base + "user/files.php")
            data["submitbutton"] = "Save changes"
            r = self.s.post(self.base + "user/files.php", data=data, timeout=60)
            return r.ok and "login/index.php" not in r.url
        except Exception:
            return False

    def _direct(self, url, saved=True):
        m = re.search(r"pluginfile\.php/(\d+)/user/(?:draft/(\d+)|private)/(.+)$", url)
        if not m:
            return url
        ctx_id, draft, name = m.group(1), m.group(2), m.group(3)
        area = "private" if saved else f"draft/{draft}"
        pre = "webservice/" if self.token else ""
        out = f"{self.base}{pre}pluginfile.php/{ctx_id}/user/{area}/{name}"
        return out + ("?token=" + self.token if self.token else "")

    def _finalize_evidence(self, ctx, uploaded, title):
        form = dict(ctx.get("form") or {})
        form.update({
            "userid": self.userid, "sesskey": ctx["sesskey"],
            "_qf__tool_lp_form_user_evidence": 1,
            "name": title, "description[text]": "", "description[format]": 1,
            "url": "", "files": ctx["itemid"], "submitbutton": "Guardar cambios",
        })
        post_url = f"{self.base}admin/tool/lp/user_evidence_edit.php?id=&userid={self.userid}&return="
        r = self.s.post(post_url, data=form, timeout=120)
        eid = _first(r"[?&]id=(\d+)", r.url)
        soup = BeautifulSoup(r.text, "html.parser")
        found = {}
        for a in soup.find_all("a", href=True):
            if "pluginfile.php" in a["href"] and "userevidence" in a["href"]:
                href = a["href"].split("?")[0]
                found[href.rsplit("/", 1)[-1]] = a["href"]
        links = []
        for name, raw in uploaded:
            q = quote(name)
            url = found.get(q) or found.get(name)
            if not url and eid:
                cid = _first(r"pluginfile\.php/(\d+)/", " ".join(found.values())) or ctx["ctx_id"]
                url = f"{self.base}pluginfile.php/{cid}/core_competency/userevidence/{eid}/{q}"
            if url:
                if self.token:
                    url = url.replace("pluginfile.php", "webservice/pluginfile.php") + (
                        ("&" if "?" in url else "?") + "token=" + self.token)
                links.append((name, url))
        ctx["eid"] = eid
        if not eid or not links:
            raise MoodleError("Subí el archivo pero no pude confirmar la evidencia")
        return links, True, "Estos enlaces requieren tener la sesión de Moodle abierta en el navegador."

    def draft_files(self, ctx):
        """Archivos que hay ahora mismo en el borrador (o None si no se pudo leer)."""
        return self._draft_names(ctx["sesskey"], ctx)

    # ---------- eliminar ----------
    def delete(self, e):
        """Elimina lo subido. e = entrada del historial. Devuelve (ok, mensaje)."""
        try:
            if e["mode"] == "evidence":
                return self._delete_evidence(e)
            if e["mode"] in ("profile", "calendar"):
                return self._delete_profile(e)
        except Exception as ex:
            return False, f"{type(ex).__name__}: {ex}"
        return False, "Este modo de subida no permite eliminar desde el bot"

    def _sesskey_from(self, url):
        r = self.s.get(url, timeout=30)
        sk = BeautifulSoup(r.text, "html.parser").find("input", attrs={"name": "sesskey"})
        return sk["value"] if sk else _first(r'"sesskey"\s*:\s*"(\w+)"', r.text)

    def _delete_evidence(self, e):
        sk = self._sesskey_from(f"{self.base}admin/tool/lp/user_evidence_list.php?userid={self.userid}")
        if not sk:
            return False, "No pude obtener el sesskey"
        payload = [{"index": 0, "methodname": "core_competency_delete_user_evidence",
                    "args": {"id": int(e["eid"])}}]
        r = self.s.post(f"{self.base}lib/ajax/service.php?sesskey={sk}&info=core_competency_delete_user_evidence",
                        json=payload, timeout=60)
        res = r.json()
        if isinstance(res, list) and res and res[0].get("error") is False:
            return True, "Evidencia eliminada"
        msg = ""
        if isinstance(res, list) and res and isinstance(res[0].get("exception"), dict):
            msg = res[0]["exception"].get("message", "")
        return False, msg or "Moodle rechazó la eliminación"

    def _draft_names(self, sk, e):
        """Nombres de archivo que siguen en el borrador, o None si no se pudo leer."""
        try:
            r = self.s.post(f"{self.base}repository/draftfiles_ajax.php?action=list",
                            data={"sesskey": sk, "client_id": e["client_id"],
                                  "filepath": "/", "itemid": e["itemid"]}, timeout=30)
            data = r.json()
            return {f.get("filename") for f in data.get("list", [])}
        except Exception:
            return None

    def _delete_profile(self, e):
        page = (f"{self.base}calendar/import.php" if e["mode"] == "calendar"
                else f"{self.base}user/edit.php?id={self.userid}&returnto=profile")
        sk = self._sesskey_from(page)
        if not sk:
            return False, "No pude obtener el sesskey"
        failed = []
        for name in e["files"]:
            gone = False
            for action in ("dodelete", "delete"):
                self.s.post(f"{self.base}repository/draftfiles_ajax.php?action={action}",
                            data={"sesskey": sk, "client_id": e["client_id"], "filepath": "/",
                                  "itemid": e["itemid"], "filename": name}, timeout=60)
                names = self._draft_names(sk, e)
                if names is not None and name not in names:
                    gone = True
                    break
            if not gone:
                failed.append(name)
        if failed:
            return False, "No pude confirmar el borrado de: " + ", ".join(failed)
        return True, "Borrador eliminado"

    # ---------- diagnóstico ----------
    def diagnose(self):
        out = [f"userid detectado: {self.userid}",
               f"Token web service: {'sí' if self.token else 'no (' + str(self.token_error) + ')'}"]
        pages = [("Archivos privados", self.base + "user/files.php", "files_filemanager")]
        if self.userid:
            pages.append(("Evidencias", self._evidence_url(), "files"))
            pages.append(("Perfil", f"{self.base}user/edit.php?id={self.userid}&returnto=profile", "imagefile"))
        pages.append(("Calendario", self.base + "calendar/import.php", "importfile"))
        for label, url, field in pages:
            r = self.s.get(url, timeout=30)
            html = r.text
            soup = BeautifulSoup(html, "html.parser")
            out += ["", f"=== {label} ===", f"URL final: {r.url}", f"HTTP: {r.status_code}",
                    f"Título: {soup.title.string.strip() if soup.title and soup.title.string else '-'}",
                    f"input {field}: {bool(soup.find('input', attrs={'name': field}))}",
                    f"div.filemanager: {bool(soup.find('div', class_='filemanager'))}",
                    f"<object>: {bool(soup.find('object'))}"]
            try:
                p = self._parse_fm(r, field)
                out.append(f"Lectura OK: itemid={p['itemid']} ctx={p['ctx_id']} repo={p['repo']} maxbytes={p['maxbytes']}")
            except Exception as e:
                out.append(f"Lectura FALLÓ: {e}")
            if r.status_code == 200:
                for kw in ("itemid", "client_id", "ctx_id", '"type":"upload"'):
                    for m in list(re.finditer(re.escape(kw), html))[:1]:
                        out.append(f"[{kw}] ..." + html[max(0, m.start() - 120): m.start() + 200].replace("\n", " ") + "...")
        text = "\n".join(out)
        text = re.sub(r'(sesskey["=:\s\']+)\w+', r"\1XXXX", text)
        return re.sub(r"token=\w+", "token=XXXX", text)
