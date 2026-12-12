# -*- coding: utf-8 -*-
"""
MailMii - el correo de Wii Revival, para varias personas.

Cada persona registra su cuenta MailMii (nombre + su Gmail + una contraseña de
aplicación de Google + una contraseña MailMii). Al registrarse recibe un código
de 4 dígitos al azar que nadie más usa. Las cuentas se guardan en Supabase.

En cada Wii se pueden guardar varias cuentas y cambiar entre ellas; para
agregar una cuenta nueva a una Wii se piden su código y su contraseña MailMii.

Variables de entorno del servidor:
    SUPABASE_URL      https://xxxx.supabase.co
    SUPABASE_KEY      clave secreta del proyecto (service_role o sb_secret_...). Solo en el servidor.
    MAILMII_SECRETO   frase larga y aleatoria. Cifra las contraseñas de aplicación y firma las
                      cookies. ¡No la cambies después! Si la cambias, todos tendrán que registrarse de nuevo.
    MAILMII_TABLA     (opcional) nombre de la tabla, por defecto mailmii_cuentas
    ZONA_HORARIA      (opcional) horas respecto a UTC para las fechas, por defecto -6
"""
import base64
import email
import email.policy
import email.utils
import hashlib
import hmac
import imaplib
import json
import os
import re
import secrets
import smtplib
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

IMAP_HOST, SMTP_HOST = "imap.gmail.com", "smtp.gmail.com"
POR_PAGINA = 8
MAX_CUENTAS_WII = 6
UN_ANIO = 365 * 24 * 3600
LOGO = "Mail<b>Mii</b>"
SITIO = "MailMii"

_ui = {}
_lock = threading.Lock()
_fallos = {}            # clave -> [fallos, bloqueado_hasta]
_registros = {}         # ip -> [marcas de tiempo]
_cuentas_cache = {}     # codigo -> (vence, fila)
_carpetas_cache = {}    # gmail -> {recibidos, enviados, papelera}


def configurar(pagina, boton, esc, recortar, carpeta_cache):
    _ui.update(pagina=pagina, boton=boton, esc=esc, recortar=recortar, cache=carpeta_cache)


_cfg_archivo = {}
_cfg_leido = [0, 0]


def _archivo_cfg():
    """Lee mailmii.env (CLAVE=valor por línea) junto al programa. Se relee si cambia."""
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mailmii.env")
    try:
        mt = os.path.getmtime(ruta)
    except OSError:
        _cfg_archivo.clear()
        return False
    if mt != _cfg_leido[0]:
        _cfg_archivo.clear()
        try:
            with open(ruta, "r", encoding="utf-8-sig") as f:
                for linea in f:
                    linea = linea.strip()
                    if not linea or linea.startswith("#") or "=" not in linea:
                        continue
                    k, v = linea.split("=", 1)
                    _cfg_archivo[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            pass
        _cfg_leido[0] = mt
    return True


def cfg(nombre, defecto=""):
    """Variable de entorno; si no llega, el archivo mailmii.env."""
    v = os.environ.get(nombre, "").strip().strip('"').strip("'")
    if not v and _archivo_cfg():
        v = _cfg_archivo.get(nombre, "")
    return v or defecto


def sb_url():
    return cfg("SUPABASE_URL").rstrip("/")


def sb_clave():
    return cfg("SUPABASE_KEY")


def tabla():
    t = cfg("MAILMII_TABLA", "mailmii_cuentas")
    return t if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", t) else "mailmii_cuentas"


def secreto_base():
    return cfg("MAILMII_SECRETO")


def faltantes():
    f = []
    if not sb_url():
        f.append("SUPABASE_URL")
    if not sb_clave():
        f.append("SUPABASE_KEY")
    if len(secreto_base()) < 16:
        f.append("MAILMII_SECRETO (m&iacute;nimo 16 caracteres)")
    return f


def zona():
    try:
        return timezone(timedelta(hours=float(cfg("ZONA_HORARIA", "-6"))))
    except ValueError:
        return timezone(timedelta(hours=-6))


class ErrorCorreo(Exception):
    pass


# ----------------------------- criptografía -----------------------------
def _clave_hmac():
    return hashlib.sha256(b"mailmii-hmac|" + secreto_base().encode("utf-8")).digest()


def _claves_cifrado():
    base = secreto_base().encode("utf-8")
    return (hashlib.sha256(b"mailmii-enc|" + base).digest(), hashlib.sha256(b"mailmii-mac|" + base).digest())


def _flujo(clave, nonce, largo):
    salida, n = b"", 0
    while len(salida) < largo:
        salida += hmac.new(clave, nonce + n.to_bytes(8, "big"), hashlib.sha256).digest()
        n += 1
    return salida[:largo]


def cifrar(texto):
    ke, km = _claves_cifrado()
    datos = texto.encode("utf-8")
    nonce = secrets.token_bytes(16)
    cifrado = bytes(a ^ b for a, b in zip(datos, _flujo(ke, nonce, len(datos))))
    etiqueta = hmac.new(km, nonce + cifrado, hashlib.sha256).digest()
    return "v2:" + base64.urlsafe_b64encode(nonce + cifrado + etiqueta).decode("ascii")


def descifrar(texto):
    try:
        if not texto.startswith("v2:"):
            raise ValueError
        crudo = base64.urlsafe_b64decode(texto[3:].encode("ascii"))
        nonce, cifrado, etiqueta = crudo[:16], crudo[16:-32], crudo[-32:]
        ke, km = _claves_cifrado()
        if not hmac.compare_digest(etiqueta, hmac.new(km, nonce + cifrado, hashlib.sha256).digest()):
            raise ValueError
        return bytes(a ^ b for a, b in zip(cifrado, _flujo(ke, nonce, len(cifrado)))).decode("utf-8")
    except (ValueError, TypeError, UnicodeDecodeError):
        raise ErrorCorreo("No se pudo leer la contrase&ntilde;a de aplicaci&oacute;n guardada "
                          "(&iquest;cambi&oacute; MAILMII_SECRETO?). Reg&iacute;strate de nuevo con tu Gmail.")


def hash_clave(clave):
    sal = secrets.token_bytes(16)
    h = hashlib.scrypt(clave.encode("utf-8"), salt=sal, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$16384$8$1$%s$%s" % (base64.b64encode(sal).decode(), base64.b64encode(h).decode())


def clave_correcta(clave, guardado):
    try:
        _, n, r, p, sal, h = guardado.split("$")
        calc = hashlib.scrypt(clave.encode("utf-8"), salt=base64.b64decode(sal), n=int(n), r=int(r),
                              p=int(p), dklen=32)
        return hmac.compare_digest(calc, base64.b64decode(h))
    except (ValueError, TypeError, AttributeError):
        return False


def _firma(texto, largo=24):
    return hmac.new(_clave_hmac(), texto.encode("utf-8"), hashlib.sha256).hexdigest()[:largo]


def firma_cuenta(fila):
    """Firma guardada en la Wii. Incluye el hash de la contraseña: si cambia, la Wii la olvida."""
    return _firma("wii|%s|%s" % (fila["codigo"], fila["clave_hash"]))


def token_formulario(codigo, firma):
    return _firma("csrf|%s|%s" % (codigo, firma), 16)


# ----------------------------- límites de intentos -----------------------------
def bloqueado(*claves):
    ahora = time.time()
    with _lock:
        return any(_fallos.get(k, [0, 0])[1] > ahora for k in claves)


def registrar_fallo(*claves, maximo=8, espera=900):
    with _lock:
        for k in claves:
            f = _fallos.setdefault(k, [0, 0])
            f[0] += 1
            if f[0] >= maximo:
                _fallos[k] = [0, time.time() + espera]


def limpiar_fallos(*claves):
    with _lock:
        for k in claves:
            _fallos.pop(k, None)


def puede_registrar(ip, maximo=6, ventana=3600):
    ahora = time.time()
    with _lock:
        marcas = [t for t in _registros.get(ip, []) if t > ahora - ventana]
        if len(marcas) >= maximo:
            _registros[ip] = marcas
            return False
        marcas.append(ahora)
        _registros[ip] = marcas
        return True


# ----------------------------- Supabase (REST, sin SDK) -----------------------------
def _sb(metodo, consulta, cuerpo=None, prefer=None):
    url = "%s/rest/v1/%s%s" % (sb_url(), tabla(), consulta)
    cab = {"apikey": sb_clave(), "Content-Type": "application/json", "Accept": "application/json"}
    if sb_clave().startswith("eyJ"):               # claves antiguas (JWT) también van en Authorization
        cab["Authorization"] = "Bearer " + sb_clave()
    if prefer:
        cab["Prefer"] = prefer
    datos = json.dumps(cuerpo).encode("utf-8") if cuerpo is not None else None
    req = urllib.request.Request(url, data=datos, headers=cab, method=metodo)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            texto = r.read().decode("utf-8") or "null"
            return r.status, json.loads(texto)
    except urllib.error.HTTPError as e:
        try:
            info = json.loads(e.read().decode("utf-8") or "{}")
        except ValueError:
            info = {}
        if e.code in (401, 403):
            raise ErrorCorreo("Supabase rechaz&oacute; la clave del servidor (revisa SUPABASE_KEY).")
        if e.code == 404:
            raise ErrorCorreo("No existe la tabla <b>%s</b> en Supabase. Ejecuta el SQL de SUPABASE.txt." % tabla())
        return e.code, info
    except (OSError, ValueError) as e:
        raise ErrorCorreo("No se pudo conectar con la base de datos (%s)." % e.__class__.__name__)


def _q(v):
    return urllib.parse.quote(str(v), safe="")


def obtener_cuenta(codigo, fresca=False):
    if not re.match(r"^\d{4}$", codigo or ""):
        return None
    ahora = time.time()
    if not fresca:
        with _lock:
            v = _cuentas_cache.get(codigo)
            if v and v[0] > ahora:
                return v[1]
    st, datos = _sb("GET", "?codigo=eq.%s&select=*" % codigo)
    fila = datos[0] if st == 200 and isinstance(datos, list) and datos else None
    with _lock:
        _cuentas_cache[codigo] = (ahora + 60, fila)
    return fila


def obtener_varias(codigos):
    codigos = [c for c in codigos if re.match(r"^\d{4}$", c)]
    faltan = []
    ahora = time.time()
    with _lock:
        for c in codigos:
            v = _cuentas_cache.get(c)
            if not v or v[0] <= ahora:
                faltan.append(c)
    if faltan:
        st, datos = _sb("GET", "?codigo=in.(%s)&select=*" % ",".join(faltan))
        encontradas = {f["codigo"]: f for f in datos} if st == 200 and isinstance(datos, list) else {}
        with _lock:
            for c in faltan:
                _cuentas_cache[c] = (ahora + 60, encontradas.get(c))
    with _lock:
        return {c: _cuentas_cache.get(c, (0, None))[1] for c in codigos}


def olvidar_cache(codigo):
    with _lock:
        _cuentas_cache.pop(codigo, None)


def cuenta_por_gmail(gmail):
    st, datos = _sb("GET", "?gmail=eq.%s&select=*" % _q(gmail))
    return datos[0] if st == 200 and isinstance(datos, list) and datos else None


def codigos_usados():
    usados, desde = set(), 0
    while True:                                  # Supabase entrega como máximo 1000 filas por consulta
        st, datos = _sb("GET", "?select=codigo&order=codigo&limit=1000&offset=%d" % desde)
        if st != 200 or not isinstance(datos, list):
            raise ErrorCorreo("No se pudieron revisar los c&oacute;digos en uso.")
        usados.update(f["codigo"] for f in datos)
        if len(datos) < 1000:
            return usados
        desde += 1000


def crear_cuenta(nombre, gmail, clave_app, clave):
    fila = {"nombre": nombre, "gmail": gmail, "clave_app_cifrada": cifrar(clave_app),
            "clave_hash": hash_clave(clave)}
    for _ in range(8):
        libres = sorted(set("%04d" % i for i in range(10000)) - codigos_usados())
        if not libres:
            raise ErrorCorreo("Ya no quedan c&oacute;digos libres en MailMii.")
        fila["codigo"] = secrets.choice(libres)
        st, datos = _sb("POST", "", fila, prefer="return=representation")
        if st in (200, 201) and isinstance(datos, list) and datos:
            olvidar_cache(fila["codigo"])
            return datos[0]
        if st == 409:
            if "gmail" in json.dumps(datos).lower():
                raise ErrorCorreo("Ese Gmail ya tiene cuenta MailMii.")
            continue                             # otra persona tomó ese código justo ahora: probar otro
        raise ErrorCorreo("Supabase no guard&oacute; la cuenta (error %d)." % st)
    raise ErrorCorreo("No se pudo asignar un c&oacute;digo. Int&eacute;ntalo otra vez.")


def actualizar_cuenta(codigo, campos):
    st, datos = _sb("PATCH", "?codigo=eq.%s" % codigo, campos, prefer="return=representation")
    olvidar_cache(codigo)
    if st not in (200, 204):
        raise ErrorCorreo("No se pudo actualizar la cuenta (error %d)." % st)
    return datos[0] if isinstance(datos, list) and datos else None


def borrar_cuenta(codigo):
    st, _ = _sb("DELETE", "?codigo=eq.%s" % codigo)
    olvidar_cache(codigo)
    if st not in (200, 204):
        raise ErrorCorreo("No se pudo borrar la cuenta (error %d)." % st)


def marcar_acceso(codigo):
    def tarea():
        try:
            _sb("PATCH", "?codigo=eq.%s" % codigo, {"ultimo_acceso": datetime.now(timezone.utc).isoformat()})
        except Exception:
            pass
    threading.Thread(target=tarea, daemon=True).start()


# ----------------------------- cuentas guardadas en la Wii (cookies) -----------------------------
def leer_lista(valor):
    lista = []
    for trozo in (valor or "").split("_"):
        m = re.match(r"^(\d{4})-([0-9a-f]{24})$", trozo)
        if m and m.group(1) not in [c for c, _ in lista]:
            lista.append((m.group(1), m.group(2)))
    return lista[:MAX_CUENTAS_WII]


def escribir_lista(lista):
    return "_".join("%s-%s" % e for e in lista[:MAX_CUENTAS_WII])


class Wii:
    """Las cuentas de esta Wii: 'recordadas' (1 año) y 'temporal' (hasta cerrar el navegador)."""

    def __init__(self, ck):
        self.recordadas = leer_lista(ck.get("mm_cuentas", ""))
        self.temporal = leer_lista(ck.get("mm_temp", ""))[:1]
        self.activa = ck.get("mm_activa", "")
        self.cambios = []

    def todas(self):
        vistos, r = set(), []
        for c, f in self.temporal + self.recordadas:
            if c not in vistos:
                vistos.add(c)
                r.append((c, f))
        return r

    def firma_de(self, codigo):
        return dict(self.todas()).get(codigo)

    def agregar(self, fila, recordar):
        codigo, firma = fila["codigo"], firma_cuenta(fila)
        self.recordadas = [e for e in self.recordadas if e[0] != codigo]
        self.temporal = [e for e in self.temporal if e[0] != codigo]
        if recordar:
            self.recordadas = ([(codigo, firma)] + self.recordadas)[:MAX_CUENTAS_WII]
        else:
            self.temporal = [(codigo, firma)]
        self.activa = codigo
        self._guardar()

    def quitar(self, codigo):
        self.recordadas = [e for e in self.recordadas if e[0] != codigo]
        self.temporal = [e for e in self.temporal if e[0] != codigo]
        if self.activa == codigo:
            restantes = self.todas()
            self.activa = restantes[0][0] if restantes else ""
        self._guardar()

    def usar(self, codigo):
        if self.firma_de(codigo):
            self.activa = codigo
            self._guardar()
            return True
        return False

    def _guardar(self):
        def galleta(nombre, valor, edad):
            if not valor:
                return "%s=; path=/; max-age=0" % nombre
            return "%s=%s; path=/;%s HttpOnly" % (nombre, valor, " max-age=%d;" % edad if edad else "")
        self.cambios = [galleta("mm_cuentas", escribir_lista(self.recordadas), UN_ANIO),
                        galleta("mm_temp", escribir_lista(self.temporal), 0),
                        galleta("mm_activa", self.activa, UN_ANIO)]

    def cuenta_activa(self):
        """Devuelve (fila, firma) si la cuenta activa sigue siendo válida."""
        firma = self.firma_de(self.activa)
        if not firma:
            return None, None
        fila = obtener_cuenta(self.activa)
        if not fila or not hmac.compare_digest(firma, firma_cuenta(fila)):
            self.quitar(self.activa)              # borrada o cambió su contraseña
            return None, None
        return fila, firma


# ----------------------------- Gmail (IMAP / SMTP) -----------------------------
def conectar(gmail, clave_app):
    try:
        m = imaplib.IMAP4_SSL(IMAP_HOST, timeout=25)
        m.login(gmail, clave_app)
        return m
    except imaplib.IMAP4.error:
        raise ErrorCorreo("Gmail rechaz&oacute; el acceso: revisa el correo y la contrase&ntilde;a de "
                          "aplicaci&oacute;n (16 letras). Tu contrase&ntilde;a normal de Google no sirve aqu&iacute;.")
    except OSError as e:
        raise ErrorCorreo("No se pudo conectar con Gmail (%s)." % e.__class__.__name__)


def conectar_cuenta(fila):
    return conectar(fila["gmail"], descifrar(fila["clave_app_cifrada"]))


def cerrar(m):
    try:
        m.logout()
    except Exception:
        pass


def carpetas(m, gmail):
    """Nombres IMAP reales de Recibidos/Enviados/Papelera (Gmail los traduce según el idioma)."""
    if gmail in _carpetas_cache:
        return _carpetas_cache[gmail]
    r = {"recibidos": "INBOX"}
    typ, datos = m.list()
    for linea in datos or []:
        if not isinstance(linea, bytes):
            continue
        mo = re.match(rb'\((?P<f>[^)]*)\) "(?P<s>[^"]*)" (?P<n>.+)$', linea)
        if not mo:
            continue
        banderas = mo.group("f").decode("ascii", "replace")
        nombre = mo.group("n").decode("ascii", "replace").strip()
        if nombre.startswith('"') and nombre.endswith('"'):
            nombre = nombre[1:-1]
        if "\\Sent" in banderas:
            r["enviados"] = nombre
        elif "\\Trash" in banderas:
            r["papelera"] = nombre
    _carpetas_cache[gmail] = r
    return r


def _qi(nombre):
    return '"%s"' % nombre.replace("\\", "\\\\").replace('"', '\\"')


def seleccionar(m, gmail, clave, solo_lectura=True):
    nombre = carpetas(m, gmail).get(clave)
    if not nombre:
        raise ErrorCorreo("No encontr&eacute; esa carpeta en tu Gmail.")
    typ, _ = m.select(_qi(nombre), readonly=solo_lectura)
    if typ != "OK":
        raise ErrorCorreo("No se pudo abrir la carpeta.")
    return nombre


def fecha_corta(valor):
    try:
        return email.utils.parsedate_to_datetime(valor).astimezone(zona()).strftime("%d/%m %H:%M")
    except Exception:
        return ""


def quien(valor):
    nombre, direccion = email.utils.parseaddr(valor or "")
    return nombre or direccion or "(sin remitente)"


def listar(m, gmail, clave, num):
    seleccionar(m, gmail, clave)
    typ, datos = m.uid("SEARCH", None, "ALL")
    uids = (datos[0] or b"").split() if datos else []
    uids.reverse()
    total = max(1, (len(uids) + POR_PAGINA - 1) // POR_PAGINA)
    num = min(max(1, num), total)
    trozo = uids[(num - 1) * POR_PAGINA: num * POR_PAGINA]
    mensajes = []
    if trozo:
        typ, datos = m.uid("FETCH", b",".join(trozo).decode(),
                           "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)])")
        actual = None
        for item in datos or []:
            if isinstance(item, tuple):
                actual = {"meta": item[0], "cab": item[1]}
                mensajes.append(actual)
            elif isinstance(item, bytes) and actual is not None:
                actual["meta"] += item
        for msj in mensajes:
            meta = msj.pop("meta")
            cab = email.message_from_bytes(msj.pop("cab") or b"", policy=email.policy.default)
            mo = re.search(rb"UID (\d+)", meta)
            msj["uid"] = mo.group(1).decode() if mo else ""
            fl = re.search(rb"FLAGS \(([^)]*)\)", meta)
            msj["leido"] = bool(fl and b"\\Seen" in fl.group(1))
            msj["de"] = quien(str(cab.get("From", "")))
            msj["para"] = quien(str(cab.get("To", "")))
            msj["asunto"] = str(cab.get("Subject", "")) or "(sin asunto)"
            msj["fecha"] = fecha_corta(str(cab.get("Date", "")))
        orden = {u.decode(): i for i, u in enumerate(trozo)}
        mensajes.sort(key=lambda x: orden.get(x["uid"], 0))
    return mensajes, num, total, len(uids)


def html_a_texto(t):
    import html as _h
    t = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", "", t)
    t = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</h\d>|</li>", "\n", t)
    t = _h.unescape(re.sub(r"<[^>]+>", "", t))
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", t).strip()


def leer(m, gmail, clave, uid):
    seleccionar(m, gmail, clave, solo_lectura=False)
    typ, datos = m.uid("FETCH", uid, "(BODY.PEEK[])")
    crudo = next((x[1] for x in (datos or []) if isinstance(x, tuple)), None)
    if not crudo:
        raise ErrorCorreo("Ese mensaje ya no existe.")
    m.uid("STORE", uid, "+FLAGS", "(\\Seen)")
    msj = email.message_from_bytes(crudo, policy=email.policy.default)
    texto = ""
    try:
        parte = msj.get_body(preferencelist=("plain", "html"))
        if parte is not None:
            try:
                contenido = parte.get_content()
            except Exception:
                contenido = (parte.get_payload(decode=True) or b"").decode("utf-8", "replace")
            texto = html_a_texto(contenido) if parte.get_content_type() == "text/html" else contenido
    except Exception:
        texto = "(No se pudo leer el contenido de este mensaje.)"
    adjuntos = [a.get_filename() or "adjunto" for a in msj.iter_attachments()]
    return {
        "de": str(msj.get("From", "")), "para": str(msj.get("To", "")),
        "asunto": str(msj.get("Subject", "")) or "(sin asunto)",
        "fecha": fecha_corta(str(msj.get("Date", ""))),
        "id": str(msj.get("Message-ID", "")), "refs": str(msj.get("References", "")),
        "responder_a": str(msj.get("Reply-To", "")) or str(msj.get("From", "")),
        "texto": texto.strip()[:20000], "adjuntos": adjuntos,
    }


def eliminar(m, gmail, clave, uid):
    seleccionar(m, gmail, clave, solo_lectura=False)
    papelera = carpetas(m, gmail).get("papelera")
    if papelera and clave != "papelera":
        typ, _ = m.uid("MOVE", uid, _qi(papelera))
        if typ == "OK":
            return
        m.uid("COPY", uid, _qi(papelera))
    m.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    m.expunge()


def enviar(fila, para, asunto, cuerpo, en_respuesta="", refs=""):
    direcciones = [d for _, d in email.utils.getaddresses([para]) if "@" in d]
    if not direcciones:
        raise ErrorCorreo("Escribe al menos una direcci&oacute;n de correo v&aacute;lida.")
    if len(direcciones) > 20:
        raise ErrorCorreo("M&aacute;ximo 20 destinatarios por mensaje.")
    msj = EmailMessage()
    msj["From"] = email.utils.formataddr((fila["nombre"], fila["gmail"]))
    msj["To"] = ", ".join(direcciones)
    msj["Subject"] = asunto
    msj["Date"] = email.utils.formatdate(localtime=True)
    msj["Message-ID"] = email.utils.make_msgid()
    if en_respuesta:
        msj["In-Reply-To"] = en_respuesta
        msj["References"] = (refs + " " + en_respuesta).strip()
    msj.set_content(cuerpo + "\n\n--\nEnviado desde mi Wii con MailMii")
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, 465, timeout=30) as s:
            s.login(fila["gmail"], descifrar(fila["clave_app_cifrada"]))
            s.send_message(msj)
    except smtplib.SMTPAuthenticationError:
        raise ErrorCorreo("Gmail rechaz&oacute; el env&iacute;o: la contrase&ntilde;a de aplicaci&oacute;n ya no sirve. "
                          "Vuelve a registrarte con tu Gmail para actualizarla (conservas tu c&oacute;digo).")
    except (smtplib.SMTPException, OSError) as e:
        raise ErrorCorreo("No se pudo enviar (%s)." % e.__class__.__name__)


# ----------------------------- páginas -----------------------------
NOMBRES = {"recibidos": "Recibidos", "enviados": "Enviados"}
AVISO_HTTP = ('<div class="nota">La Wii no puede usar HTTPS: lo que escribes viaja sin cifrar. '
              'Usa una contrase&ntilde;a MailMii que no uses en ning&uacute;n otro lado.</div>')


def _pagina(sub, cuerpo, **kw):
    kw.setdefault("logo", LOGO)
    kw.setdefault("sitio", SITIO)
    return _ui["pagina"](sub, cuerpo, **kw)


def _inicio():
    return _ui["boton"]("b", "/", "&laquo; Inicio")


def diagnostico():
    """Qué ve el servidor (sin mostrar nunca los valores secretos)."""
    import sys
    esc = _ui["esc"]
    def estado(nombre, minimo=1):
        v = cfg(nombre)
        if not v:
            return "NO llega (vac&iacute;a o no existe)"
        return "llega (%d caracteres)%s" % (len(v), "" if len(v) >= minimo else " &mdash; muy corta")
    url = sb_url()
    filas = [("SUPABASE_URL", estado("SUPABASE_URL") + ("" if not url or url.startswith("https://") else
                                                          " &mdash; debe empezar con https://")),
             ("SUPABASE_KEY", estado("SUPABASE_KEY")),
             ("MAILMII_SECRETO", estado("MAILMII_SECRETO", 16)),
             ("Archivo mailmii.env", "encontrado" if _archivo_cfg() else "no existe (es opcional)"),
             ("Python del sitio", esc(sys.version.split()[0]) + " &middot; " + esc(sys.executable)),
             ("Carpeta del programa", esc(os.path.dirname(os.path.abspath(__file__))))]
    return ('<div class="titulo-seccion">Diagn&oacute;stico (lo que ve el servidor)</div>' +
            "".join('<div class="consejo"><b>%s:</b> %s</div>' % f for f in filas))


def pagina_sin_configurar():
    pasos = ["Crea un proyecto gratis en <b>supabase.com</b> y ejecuta el SQL del archivo "
             "<b>SUPABASE.txt</b> en el <i>SQL Editor</i>.",
             "En tu hosting agrega las variables que faltan: <b>%s</b>." % ", ".join(faltantes()),
             "Reinicia el servidor y vuelve a esta p&aacute;gina."]
    c = '<div class="bienvenida">MailMii a&uacute;n no est&aacute; configurado</div>'
    c += "".join('<div class="consejo"><b>%d.</b> %s</div>' % (i + 1, t) for i, t in enumerate(pasos))
    c += diagnostico()
    return _pagina("Configurar", c, izq=_inicio())


def pagina_error(msg, volver="/mailmii"):
    return _pagina("Aviso", '<div class="aviso">%s</div>' % msg, izq=_ui["boton"]("b", volver, "&laquo; Volver"))


def pagina_cuentas(wii, mensaje="", codigo_previo=""):
    """Elegir cuenta de esta Wii, entrar con código o crear una cuenta."""
    esc, boton = _ui["esc"], _ui["boton"]
    c = ""
    if mensaje:
        c += '<div class="aviso">%s</div>' % mensaje
    guardadas = wii.todas()
    if guardadas:
        filas = obtener_varias([cod for cod, _ in guardadas])
        c += '<div class="titulo-seccion">Cuentas en esta Wii</div><table class="cuentas" cellspacing="0" cellpadding="0">'
        for cod, firma in guardadas:
            fila = filas.get(cod)
            if not fila or not hmac.compare_digest(firma, firma_cuenta(fila)):
                nombre, valida = "(cuenta ya no v&aacute;lida)", False
            else:
                nombre, valida = esc(fila["nombre"]), True
            activa = cod == wii.activa
            c += '<tr%s><td class="codigo">%s</td><td class="nombre">%s%s</td><td class="acc">%s %s</td></tr>' % (
                ' class="activa"' if activa else "", cod, nombre,
                " <i>(temporal)</i>" if cod in [x for x, _ in wii.temporal] else "",
                (boton("bc", "/mailmii/usar?c=" + cod, "Usar", " en-linea") if valida and not activa
                 else ('<span class="en-uso">En uso</span>' if activa and valida else "")),
                boton("bc", "/mailmii/quitar?c=" + cod, "Quitar", " en-linea"))
        c += "</table>"
    c += ('<div class="titulo-seccion">Entrar con tu c&oacute;digo</div>'
          '<form action="/mailmii/entrar" method="post" accept-charset="utf-8">'
          '<table class="formulario reg" cellspacing="0" cellpadding="0">'
          '<tr><td class="et">C&oacute;digo:</td><td><input class="caja corta" type="text" name="codigo" '
          'maxlength="4" value="%s"></td></tr>'
          '<tr><td class="et">Contrase&ntilde;a:</td><td><input class="caja" type="password" name="clave" maxlength="100"></td></tr>'
          '<tr><td></td><td><input type="checkbox" name="recordar" value="1" checked id="rec"> '
          '<label for="rec">Guardar en esta Wii</label></td></tr>'
          '<tr><td></td><td><input class="b" type="submit" value="Entrar"></td></tr></table></form>') % esc(codigo_previo)
    c += AVISO_HTTP
    hay_activa = bool(wii.firma_de(wii.activa))
    return _pagina("Cuentas", c, izq=_inicio(),
                   centro=boton("b", "/mailmii", "Bandeja") if hay_activa else "",
                   der=boton("b", "/mailmii/registro", "Crear cuenta"))


def pagina_registro(datos=None, mensaje=""):
    esc = _ui["esc"]
    d = datos or {}
    c = '<div class="aviso">%s</div>' % mensaje if mensaje else (
        '<div class="bienvenida">Crea tu cuenta <b>MailMii</b> y recibe tu c&oacute;digo de 4 d&iacute;gitos</div>')
    c += ('<form action="/mailmii/registro" method="post" accept-charset="utf-8">'
          '<table class="formulario reg" cellspacing="0" cellpadding="0">'
          '<tr><td class="et">Tu nombre:</td><td><input class="caja" type="text" name="nombre" maxlength="30" value="%s"></td></tr>'
          '<tr><td class="et">Tu Gmail:</td><td><input class="caja" type="text" name="gmail" maxlength="120" value="%s"></td></tr>'
          '<tr><td class="et">Clave de app:</td><td><input class="caja" type="password" name="clave_app" maxlength="40"></td></tr>'
          '<tr><td class="et">Contrase&ntilde;a MailMii:</td><td><input class="caja" type="password" name="clave" maxlength="100"></td></tr>'
          '<tr><td class="et">Rep&iacute;tela:</td><td><input class="caja" type="password" name="clave2" maxlength="100"></td></tr>'
          '<tr><td></td><td><input class="b" type="submit" value="Registrar"></td></tr></table></form>') % (
        esc(d.get("nombre", "")), esc(d.get("gmail", "")))
    pasos = [("Clave de app", "En Google activa la <b>Verificaci&oacute;n en 2 pasos</b> y crea una "
                              "contrase&ntilde;a de aplicaci&oacute;n en <b>myaccount.google.com/apppasswords</b> "
                              "(16 letras). Es m&aacute;s c&oacute;modo hacerlo desde un celular."),
             ("Tu contrase&ntilde;a de Google", "Nunca la pongas aqu&iacute;. MailMii solo usa la clave de app, "
                                                "que puedes revocar cuando quieras."),
             ("&iquest;Olvidaste tu c&oacute;digo o contrase&ntilde;a?", "Reg&iacute;strate otra vez con el mismo "
                                                                          "Gmail: conservas tu c&oacute;digo y eliges una contrase&ntilde;a nueva.")]
    c += "".join('<div class="consejo"><b>%s.</b> %s</div>' % t for t in pasos)
    c += AVISO_HTTP
    return _pagina("Registro", c, izq=_ui["boton"]("b", "/mailmii/cuentas", "&laquo; Cuentas"))


def pagina_setup(wii):
    """Página de configuración: se abre igual en Wii, celular y PC."""
    boton = _ui["boton"]
    c = '<div class="bienvenida"><b>Configura tu MailMii</b></div>'
    pasos = [("1", "Crea tu <b>contrase&ntilde;a de aplicaci&oacute;n</b> de Google: activa la Verificaci&oacute;n en 2 pasos y entra a "
                   "<b>myaccount.google.com/apppasswords</b> (16 letras). Es m&aacute;s f&aacute;cil desde un celular o PC."),
             ("2", "Toca <b>Crear cuenta</b>, escribe tu nombre, tu Gmail, esa clave de 16 letras y una contrase&ntilde;a MailMii."),
             ("3", "Recibir&aacute;s tu <b>c&oacute;digo de 4 d&iacute;gitos</b>. Con &eacute;l y tu contrase&ntilde;a entras desde cualquier Wii, celular o PC."),
             ("4", "Para usar varias cuentas en un mismo aparato, ve a <b>Mis cuentas</b>: ah&iacute; cambias de cuenta o agregas otra.")]
    c += "".join('<div class="consejo"><b>%s.</b> %s</div>' % t for t in pasos)
    c += '<table class="menu" cellspacing="0" cellpadding="0" style="margin-top:10px"><tr><td align="left">%s</td><td align="right">%s</td></tr></table>' % (
        boton("bg", "/mailmii/registro", "Crear cuenta"), boton("bg", "/mailmii/cuentas", "Mis cuentas"))
    c += AVISO_HTTP
    return _pagina("Configuraci&oacute;n".replace("&oacute;", "ó"), c, izq=_inicio(),
                   der=boton("b", "/mailmii", "Mi correo"))


def pagina_codigo(fila, ya_existia):
    esc, boton = _ui["esc"], _ui["boton"]
    titulo = "Tu Gmail ya ten&iacute;a cuenta: actualizamos tu contrase&ntilde;a" if ya_existia else \
        "&iexcl;Listo, %s! Tu cuenta MailMii est&aacute; creada" % esc(fila["nombre"])
    c = '<div class="bienvenida">%s</div>' % titulo
    c += '<div class="codigo-grande">%s</div>' % esc(fila["codigo"])
    c += ('<div class="nota" style="font-size:16px">Este es tu c&oacute;digo MailMii. An&oacute;talo: con &eacute;l y tu '
          'contrase&ntilde;a entras desde cualquier Wii.<br>Correo: <b>%s</b></div>') % esc(fila["gmail"])
    return _pagina("Tu código", c, izq=boton("b", "/mailmii/cuentas", "Cuentas"),
                   der=boton("b", "/mailmii", "Ir a mi correo"))


def _pestanas(clave, fila):
    pest = ""
    for k in ("recibidos", "enviados"):
        pest += '<a class="pestana%s" href="/mailmii?c=%s">%s</a>' % (" activa" if k == clave else "", k, NOMBRES[k])
    pest += '<a class="pestana" href="/mailmii/cuentas">Cuentas</a>'
    return '<div class="pestanas">%s<span class="quien-soy">%s &middot; %s</span></div>' % (
        pest, _ui["esc"](_ui["recortar"](fila["nombre"], 14)), fila["codigo"])


def pagina_bandeja(fila, clave, num):
    esc, rec, boton = _ui["esc"], _ui["recortar"], _ui["boton"]
    m = conectar_cuenta(fila)
    try:
        mensajes, num, total, cantidad = listar(m, fila["gmail"], clave, num)
    finally:
        cerrar(m)
    c = _pestanas(clave, fila)
    if not mensajes:
        c += '<div class="vacio">No hay mensajes.</div>'
    else:
        c += '<table class="correos" cellspacing="0" cellpadding="0">'
        for msj in mensajes:
            persona = msj["para"] if clave == "enviados" else msj["de"]
            enlace = "/mailmii/ver?c=%s&amp;u=%s&amp;p=%d" % (clave, esc(msj["uid"]), num)
            c += ('<tr%s><td class="quien"><a href="%s">%s</a></td><td class="asunto"><a href="%s">%s</a></td>'
                  '<td class="fecha">%s</td></tr>') % (
                "" if msj["leido"] else ' class="nuevo"', enlace, esc(rec(persona, 20)),
                enlace, esc(rec(msj["asunto"], 38)), esc(msj["fecha"]))
        c += "</table>"
    base = "/mailmii?c=%s&p=" % clave
    ant = boton("bc", base + str(num - 1), "&laquo;", " en-linea" + (" apagado" if num == 1 else ""))
    sig = boton("bc", base + str(num + 1), "&raquo;", " en-linea" + (" apagado" if num == total else ""))
    return _pagina(NOMBRES[clave], c, izq=_inicio(), centro="%s &nbsp; %d / %d &nbsp; %s" % (ant, num, total, sig),
                   der=boton("b", "/mailmii/escribir", "Escribir"))


def pagina_ver(fila, clave, uid, num, token):
    esc, boton = _ui["esc"], _ui["boton"]
    m = conectar_cuenta(fila)
    try:
        d = leer(m, fila["gmail"], clave, uid)
    finally:
        cerrar(m)
    c = '<div class="mensaje-cab"><div class="mensaje-asunto">%s</div>' % esc(d["asunto"])
    c += '<div><b>De:</b> %s</div><div><b>Para:</b> %s</div><div><b>Fecha:</b> %s</div>' % (
        esc(d["de"]), esc(_ui["recortar"](d["para"], 80)), esc(d["fecha"]))
    if d["adjuntos"]:
        c += '<div><b>Adjuntos:</b> %s <i>(&aacute;brelos en otro dispositivo)</i></div>' % esc(", ".join(d["adjuntos"]))
    c += '</div><div class="mensaje-texto">%s</div>' % (esc(d["texto"]).replace("\n", "<br>") or "<i>(vac&iacute;o)</i>")
    acciones = boton("bc", "/mailmii/escribir?c=%s&u=%s" % (clave, uid), "Responder", " en-linea")
    acciones += " " + boton("bc", "/mailmii/eliminar?c=%s&u=%s&t=%s" % (clave, uid, token), "Eliminar", " en-linea")
    return _pagina("Mensaje", c, izq=boton("b", "/mailmii?c=%s&p=%d" % (clave, num), "&laquo; Volver"), der=acciones)


def pagina_escribir(fila, token, para="", asunto="", cuerpo="", en_resp="", refs="", aviso=""):
    esc = _ui["esc"]
    c = '<div class="aviso">%s</div>' % aviso if aviso else ""
    c += '<div class="nota" style="margin:0 0 6px 0;text-align:left">De: <b>%s</b> &lt;%s&gt;</div>' % (
        esc(fila["nombre"]), esc(fila["gmail"]))
    c += ('<form action="/mailmii/enviar" method="post" accept-charset="utf-8">'
          '<input type="hidden" name="t" value="%s"><input type="hidden" name="irt" value="%s">'
          '<input type="hidden" name="refs" value="%s">'
          '<table class="formulario" cellspacing="0" cellpadding="0">'
          '<tr><td class="et">Para:</td><td><input class="caja ancha" type="text" name="para" value="%s"></td></tr>'
          '<tr><td class="et">Asunto:</td><td><input class="caja ancha" type="text" name="asunto" value="%s"></td></tr>'
          '<tr><td colspan="2"><textarea class="texto" name="cuerpo" rows="9" cols="60">%s</textarea></td></tr>'
          '<tr><td colspan="2" align="center"><input class="b" type="submit" value="Enviar"></td></tr>'
          '</table></form>') % (esc(token), esc(en_resp), esc(refs), esc(para), esc(asunto), esc(cuerpo))
    return _pagina("Escribir", c, izq=_ui["boton"]("b", "/mailmii", "&laquo; Cancelar"))


def pagina_borrar(fila, mensaje=""):
    esc = _ui["esc"]
    c = '<div class="aviso">%s</div>' % mensaje if mensaje else ""
    c += ('<div class="bienvenida">Borrar la cuenta MailMii <b>%s</b> (%s)</div>'
          '<div class="consejo">Se borra de MailMii para siempre y el c&oacute;digo queda libre. '
          'Tu Gmail no se toca. Escribe tu contrase&ntilde;a MailMii para confirmar.</div>'
          '<form class="buscador" action="/mailmii/borrar" method="post" accept-charset="utf-8">'
          '<input class="caja" type="password" name="clave" maxlength="100"> '
          '<input class="b" type="submit" value="Borrar"></form>') % (esc(fila["nombre"]), fila["codigo"])
    return _pagina("Borrar cuenta", c, izq=_ui["boton"]("b", "/mailmii/cuentas", "&laquo; Cancelar"))


# ----------------------------- validaciones -----------------------------
def validar_registro(f):
    nombre = re.sub(r"\s+", " ", f.get("nombre", "")).strip()[:30]
    gmail = f.get("gmail", "").strip().lower()
    clave_app = re.sub(r"\s+", "", f.get("clave_app", "")).lower()
    clave, clave2 = f.get("clave", ""), f.get("clave2", "")
    if not nombre:
        return None, "Escribe tu nombre."
    if not re.match(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$", gmail):
        return None, "Ese correo no parece v&aacute;lido."
    if "@" in gmail and gmail.split("@")[1] == "googlemail.com":
        gmail = gmail.split("@")[0] + "@gmail.com"
    if not re.match(r"^[a-z]{16}$", clave_app):
        return None, "La contrase&ntilde;a de aplicaci&oacute;n son 16 letras (los espacios no importan)."
    if len(clave) < 6:
        return None, "La contrase&ntilde;a MailMii debe tener al menos 6 caracteres."
    if clave != clave2:
        return None, "Las dos contrase&ntilde;as MailMii no coinciden."
    if re.match(r"^\d{4}$", clave):
        return None, "No uses 4 n&uacute;meros como contrase&ntilde;a: se confundir&iacute;a con un c&oacute;digo."
    return {"nombre": nombre, "gmail": gmail, "clave_app": clave_app, "clave": clave}, ""


# ----------------------------- enrutado -----------------------------
def ip_cliente(h):
    reenviada = h.headers.get("X-Forwarded-For", "")
    if reenviada:                         # detrás del proxy del hosting: la última IP la puso el proxy
        return reenviada.split(",")[-1].strip()
    return h.client_address[0]


def _redir(h, destino, cookies=()):
    extra = [("Location", destino)] + [("Set-Cookie", c) for c in cookies]
    h.responder(302, "text/html", "", extra)


def _html(h, wii, cuerpo):
    if wii.cambios:
        h.responder(200, "text/html; charset=utf-8", cuerpo,
                    [("Cache-Control", "no-cache")] + [("Set-Cookie", c) for c in wii.cambios])
    else:
        h.html(cuerpo)


def _num(p):
    try:
        return max(1, int(p("p", "1")))
    except ValueError:
        return 1


def manejar(h, metodo, ruta, p, ck, form):
    """Atiende /mailmii... ; h es el manejador HTTP del servidor."""
    if ruta in ("/correo", "/mailmii/"):
        return _redir(h, "/mailmii")
    if ruta == "/mailmiisetup/":
        return _redir(h, "/mailmiisetup")
    if faltantes():
        return h.html(pagina_sin_configurar())
    wii = Wii(ck)
    ip = ip_cliente(h)
    try:
        # ---------- páginas sin cuenta activa ----------
        if ruta == "/mailmiisetup":
            return _html(h, wii, pagina_setup(wii))
        if ruta == "/mailmii/registro":
            if metodo != "POST":
                return h.html(pagina_registro())
            datos, error = validar_registro(form)
            if error:
                return h.html(pagina_registro(form, error))
            if not puede_registrar(ip):
                return h.html(pagina_registro(form, "Demasiados registros desde aqu&iacute;. Espera una hora."))
            m = conectar(datos["gmail"], datos["clave_app"])       # comprueba que el Gmail es suyo
            cerrar(m)
            existente = cuenta_por_gmail(datos["gmail"])
            if existente:
                fila = actualizar_cuenta(existente["codigo"], {
                    "nombre": datos["nombre"], "clave_app_cifrada": cifrar(datos["clave_app"]),
                    "clave_hash": hash_clave(datos["clave"])}) or obtener_cuenta(existente["codigo"], True)
            else:
                fila = crear_cuenta(datos["nombre"], datos["gmail"], datos["clave_app"], datos["clave"])
            _carpetas_cache.pop(fila["gmail"], None)
            wii.agregar(fila, True)
            return _html(h, wii, pagina_codigo(fila, bool(existente)))

        if ruta == "/mailmii/entrar" and metodo == "POST":
            codigo = form.get("codigo", "").strip()
            recordar = form.get("recordar") == "1"
            if bloqueado("ip:" + ip, "cod:" + codigo):
                return h.html(pagina_cuentas(wii, "Demasiados intentos. Espera 15 minutos.", codigo))
            fila = obtener_cuenta(codigo, fresca=True) if re.match(r"^\d{4}$", codigo) else None
            if not fila or not clave_correcta(form.get("clave", ""), fila["clave_hash"]):
                registrar_fallo("ip:" + ip, maximo=10)
                if re.match(r"^\d{4}$", codigo):
                    registrar_fallo("cod:" + codigo, maximo=6)
                return h.html(pagina_cuentas(wii, "C&oacute;digo o contrase&ntilde;a incorrectos.", codigo))
            limpiar_fallos("cod:" + codigo)
            wii.agregar(fila, recordar)
            marcar_acceso(codigo)
            return _redir(h, "/mailmii", wii.cambios)

        if ruta == "/mailmii/usar":
            if wii.usar(p("c")):
                return _redir(h, "/mailmii", wii.cambios)
            return _redir(h, "/mailmii/cuentas")

        if ruta == "/mailmii/quitar":
            wii.quitar(p("c"))
            return _redir(h, "/mailmii/cuentas", wii.cambios)

        if ruta == "/mailmii/cuentas":
            fila, _ = wii.cuenta_activa()
            cuerpo = pagina_cuentas(wii)
            if fila:
                cuerpo = cuerpo.replace('<div class="nota">La Wii', '<div class="nota"><a href="/mailmii/borrar">'
                                        'Borrar mi cuenta MailMii (%s)</a></div><div class="nota">La Wii'
                                        % fila["codigo"], 1)
            return _html(h, wii, cuerpo)

        # ---------- a partir de aquí hace falta una cuenta activa ----------
        fila, firma = wii.cuenta_activa()
        if not fila:
            if metodo == "POST":
                return _html(h, wii, pagina_cuentas(wii, "Tu sesi&oacute;n termin&oacute;. Entra otra vez."))
            return _html(h, wii, pagina_cuentas(wii))
        token = token_formulario(fila["codigo"], firma)
        clave = p("c", "recibidos")
        if clave not in NOMBRES:
            clave = "recibidos"

        if ruta == "/mailmii":
            return _html(h, wii, pagina_bandeja(fila, clave, _num(p)))
        if ruta == "/mailmii/ver":
            uid = p("u")
            if not uid.isdigit():
                return h.html(pagina_error("Mensaje no v&aacute;lido."))
            return h.html(pagina_ver(fila, clave, uid, _num(p), token))
        if ruta == "/mailmii/escribir":
            uid = p("u")
            if uid.isdigit():
                m = conectar_cuenta(fila)
                try:
                    d = leer(m, fila["gmail"], clave, uid)
                finally:
                    cerrar(m)
                asunto = d["asunto"] if d["asunto"].lower().startswith("re:") else "Re: " + d["asunto"]
                citado = "\n".join("> " + l for l in d["texto"][:3000].splitlines())
                cuerpo = "\n\n%s escribió:\n%s" % (d["de"], citado)
                return h.html(pagina_escribir(fila, token, d["responder_a"], asunto, cuerpo, d["id"], d["refs"]))
            return h.html(pagina_escribir(fila, token, p("para")))
        if ruta == "/mailmii/enviar" and metodo == "POST":
            if not hmac.compare_digest(form.get("t", ""), token):
                return h.html(pagina_error("El formulario caduc&oacute;. Vuelve a intentarlo."))
            datos = {k: form.get(k, "") for k in ("para", "asunto", "cuerpo", "irt", "refs")}
            try:
                enviar(fila, datos["para"], datos["asunto"][:300], datos["cuerpo"][:50000], datos["irt"], datos["refs"])
            except ErrorCorreo as e:
                return h.html(pagina_escribir(fila, token, datos["para"], datos["asunto"], datos["cuerpo"],
                                              datos["irt"], datos["refs"], aviso=str(e)))
            return h.html(_pagina("Enviado", '<div class="vacio">&iexcl;Mensaje enviado!</div>',
                                  izq=_ui["boton"]("b", "/mailmii", "&laquo; Bandeja"),
                                  der=_ui["boton"]("b", "/mailmii?c=enviados", "Enviados")))
        if ruta == "/mailmii/eliminar":
            uid = p("u")
            if not uid.isdigit() or not hmac.compare_digest(p("t"), token):
                return h.html(pagina_error("No se pudo eliminar."))
            m = conectar_cuenta(fila)
            try:
                eliminar(m, fila["gmail"], clave, uid)
            finally:
                cerrar(m)
            return _redir(h, "/mailmii?c=" + clave)
        if ruta == "/mailmii/borrar":
            if metodo != "POST":
                return h.html(pagina_borrar(fila))
            if bloqueado("cod:" + fila["codigo"]) or not clave_correcta(form.get("clave", ""), fila["clave_hash"]):
                registrar_fallo("cod:" + fila["codigo"], maximo=6)
                return h.html(pagina_borrar(fila, "Contrase&ntilde;a incorrecta."))
            borrar_cuenta(fila["codigo"])
            _carpetas_cache.pop(fila["gmail"], None)
            wii.quitar(fila["codigo"])
            return _html(h, wii, _pagina("Cuenta borrada", '<div class="vacio">Tu cuenta MailMii fue borrada.</div>',
                                         izq=_inicio(), der=_ui["boton"]("b", "/mailmii/cuentas", "Cuentas")))
        return h.no_encontrado()
    except ErrorCorreo as e:
        if ruta == "/mailmii/registro" and metodo == "POST":
            return h.html(pagina_registro(form, str(e)))
        return _html(h, wii, pagina_error(str(e), "/mailmii/cuentas" if ruta == "/mailmii" else "/mailmii"))
    except imaplib.IMAP4.error as e:
        return h.html(pagina_error("Gmail respondi&oacute; con un error (%s)." % _ui["esc"](str(e)[:80])))
