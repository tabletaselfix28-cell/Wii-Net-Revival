# -*- coding: utf-8 -*-
"""
Wii Correo - cliente de Gmail ligero para el Canal Internet de la Wii (Opera 9).

Gmail web no funciona en la Wii, así que este módulo habla con Gmail por IMAP
(leer) y SMTP (enviar) desde el servidor, y a la Wii le entrega HTML sencillo.

Configuración (variables de entorno del servidor):
    GMAIL_USUARIO     tu dirección de Gmail, p. ej. alguien@gmail.com
    GMAIL_CLAVE_APP   una "contraseña de aplicación" de Google (16 letras)
    CORREO_PIN        la clave con la que entrarás desde la Wii
    ZONA_HORARIA      horas respecto a UTC para mostrar fechas (por defecto -6)

Tu contraseña real de Google nunca se usa ni viaja por la red: solo la
contraseña de aplicación, que vive en el servidor y puedes revocar cuando quieras.
"""
import email
import email.policy
import email.utils
import hashlib
import hmac
import html
import imaplib
import os
import re
import secrets
import smtplib
import threading
import time
from datetime import timedelta, timezone
from email.message import EmailMessage

IMAP_HOST, SMTP_HOST = "imap.gmail.com", "smtp.gmail.com"
POR_PAGINA = 8
DURACION_SESION = 30 * 24 * 3600
MAX_INTENTOS, BLOQUEO = 5, 600

_ui = {}
_secreto = [None]
_intentos = {}
_lock = threading.Lock()
_carpetas_cache = {}


def configurar(pagina, boton, esc, recortar, carpeta_cache):
    _ui.update(pagina=pagina, boton=boton, esc=esc, recortar=recortar, cache=carpeta_cache)


def usuario():
    return os.environ.get("GMAIL_USUARIO", "").strip()


def clave_app():
    return os.environ.get("GMAIL_CLAVE_APP", "").replace(" ", "").strip()


def pin():
    return os.environ.get("CORREO_PIN", "").strip()


def configurado():
    return bool(usuario() and clave_app() and pin())


def zona():
    try:
        return timezone(timedelta(hours=float(os.environ.get("ZONA_HORARIA", "-6"))))
    except ValueError:
        return timezone(timedelta(hours=-6))


# ----------------------------- seguridad -----------------------------
def secreto():
    if _secreto[0] is None:
        ruta = os.path.join(_ui["cache"], "secreto.key")
        try:
            with open(ruta, "rb") as f:
                _secreto[0] = f.read()
        except OSError:
            _secreto[0] = secrets.token_bytes(32)
            try:
                with open(ruta, "wb") as f:
                    f.write(_secreto[0])
            except OSError:
                pass
    return _secreto[0]


def _firma(texto):
    clave = secreto() + hashlib.sha256(pin().encode("utf-8")).digest()
    return hmac.new(clave, texto.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def crear_sesion():
    vence = str(int(time.time()) + DURACION_SESION)
    return vence + "." + _firma("sesion|" + vence)


def sesion_valida(valor):
    try:
        vence, firma = valor.split(".", 1)
        return int(vence) > time.time() and hmac.compare_digest(firma, _firma("sesion|" + vence))
    except (ValueError, AttributeError):
        return False


def token_formulario(sesion):
    return _firma("csrf|" + sesion)[:16]


def bloqueado(ip):
    with _lock:
        fallos, hasta = _intentos.get(ip, (0, 0))
        return hasta > time.time()


def registrar_fallo(ip):
    with _lock:
        fallos, _ = _intentos.get(ip, (0, 0))
        fallos += 1
        _intentos[ip] = (0, time.time() + BLOQUEO) if fallos >= MAX_INTENTOS else (fallos, 0)


# ----------------------------- Gmail (IMAP / SMTP) -----------------------------
class ErrorCorreo(Exception):
    pass


def conectar():
    try:
        m = imaplib.IMAP4_SSL(IMAP_HOST, timeout=25)
        m.login(usuario(), clave_app())
        return m
    except imaplib.IMAP4.error:
        raise ErrorCorreo("Gmail rechaz&oacute; el acceso. Revisa GMAIL_USUARIO y la contrase&ntilde;a de "
                          "aplicaci&oacute;n (GMAIL_CLAVE_APP).")
    except OSError as e:
        raise ErrorCorreo("No se pudo conectar con Gmail (%s)." % e.__class__.__name__)


def cerrar(m):
    try:
        m.logout()
    except Exception:
        pass


def carpetas(m):
    """Nombres IMAP reales de Recibidos/Enviados/Papelera (Gmail los traduce según el idioma)."""
    if _carpetas_cache:
        return _carpetas_cache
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
    _carpetas_cache.update(r)
    return r


def _q(nombre):
    return '"%s"' % nombre.replace("\\", "\\\\").replace('"', '\\"')


def seleccionar(m, clave, solo_lectura=True):
    nombre = carpetas(m).get(clave)
    if not nombre:
        raise ErrorCorreo("No encontr&eacute; esa carpeta en tu Gmail.")
    typ, _ = m.select(_q(nombre), readonly=solo_lectura)
    if typ != "OK":
        raise ErrorCorreo("No se pudo abrir la carpeta.")
    return nombre


def fecha_corta(valor):
    try:
        d = email.utils.parsedate_to_datetime(valor).astimezone(zona())
        return d.strftime("%d/%m %H:%M")
    except Exception:
        return ""


def quien(valor):
    nombre, direccion = email.utils.parseaddr(valor or "")
    return nombre or direccion or "(sin remitente)"


def listar(m, clave, num):
    seleccionar(m, clave)
    typ, datos = m.uid("SEARCH", None, "ALL")
    uids = (datos[0] or b"").split() if datos else []
    uids.reverse()                                   # los más nuevos primero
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
    t = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", "", t)
    t = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</h\d>|</li>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", t).strip()


def leer(m, clave, uid):
    seleccionar(m, clave, solo_lectura=False)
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
    adjuntos = []
    for a in msj.iter_attachments():
        adjuntos.append(a.get_filename() or "adjunto")
    return {
        "de": str(msj.get("From", "")), "para": str(msj.get("To", "")),
        "asunto": str(msj.get("Subject", "")) or "(sin asunto)",
        "fecha": fecha_corta(str(msj.get("Date", ""))),
        "id": str(msj.get("Message-ID", "")), "refs": str(msj.get("References", "")),
        "responder_a": str(msj.get("Reply-To", "")) or str(msj.get("From", "")),
        "texto": texto.strip()[:20000], "adjuntos": adjuntos,
    }


def eliminar(m, clave, uid):
    seleccionar(m, clave, solo_lectura=False)
    papelera = carpetas(m).get("papelera")
    if papelera and clave != "papelera":
        typ, _ = m.uid("MOVE", uid, _q(papelera))
        if typ == "OK":
            return
        m.uid("COPY", uid, _q(papelera))
    m.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    m.expunge()


def enviar(para, asunto, cuerpo, en_respuesta="", refs=""):
    direcciones = [d for _, d in email.utils.getaddresses([para]) if "@" in d]
    if not direcciones:
        raise ErrorCorreo("Escribe al menos una direcci&oacute;n de correo v&aacute;lida.")
    msj = EmailMessage()
    msj["From"] = usuario()
    msj["To"] = ", ".join(direcciones)
    msj["Subject"] = asunto
    msj["Date"] = email.utils.formatdate(localtime=True)
    msj["Message-ID"] = email.utils.make_msgid()
    if en_respuesta:
        msj["In-Reply-To"] = en_respuesta
        msj["References"] = (refs + " " + en_respuesta).strip()
    msj.set_content(cuerpo + "\n\n--\nEnviado desde mi Wii")
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, 465, timeout=30) as s:
            s.login(usuario(), clave_app())
            s.send_message(msj)
    except smtplib.SMTPAuthenticationError:
        raise ErrorCorreo("Gmail rechaz&oacute; el env&iacute;o: revisa la contrase&ntilde;a de aplicaci&oacute;n.")
    except (smtplib.SMTPException, OSError) as e:
        raise ErrorCorreo("No se pudo enviar (%s)." % e.__class__.__name__)


# ----------------------------- páginas -----------------------------
NOMBRES = {"recibidos": "Recibidos", "enviados": "Enviados"}
LOGO = "Wii <b>Correo</b>"


def _pagina(sub, cuerpo, **kw):
    kw.setdefault("logo", LOGO)
    kw.setdefault("sitio", "Wii Correo")
    return _ui["pagina"](sub, cuerpo, **kw)


def pagina_sin_configurar():
    e = _ui["esc"]
    pasos = [
        "En tu cuenta de Google activa la <b>Verificaci&oacute;n en 2 pasos</b>.",
        "Entra a <b>myaccount.google.com/apppasswords</b>, crea una contrase&ntilde;a de "
        "aplicaci&oacute;n llamada &laquo;Wii&raquo; y copia las 16 letras.",
        "En tu hosting agrega las variables <b>GMAIL_USUARIO</b> (tu correo), <b>GMAIL_CLAVE_APP</b> "
        "(las 16 letras) y <b>CORREO_PIN</b> (la clave para entrar desde la Wii).",
        "Reinicia el servidor y vuelve a esta p&aacute;gina.",
    ]
    c = "".join('<div class="consejo"><b>%d.</b> %s</div>' % (i + 1, t) for i, t in enumerate(pasos))
    return _pagina("Configurar", c, izq=_ui["boton"]("b", "/", "&laquo; Inicio"))


def pagina_entrar(mensaje=""):
    c = '<div class="bienvenida"><b>Correo de %s</b></div>' % _ui["esc"](usuario())
    if mensaje:
        c += '<div class="aviso">%s</div>' % mensaje
    c += ('<form class="buscador" action="/correo/entrar" method="post" accept-charset="utf-8">'
          'Clave: <input class="caja" type="password" name="pin" maxlength="60" style="width:220px"> '
          '<input class="b" type="submit" value="Entrar"></form>')
    c += ('<div class="nota">La Wii no puede usar HTTPS, as&iacute; que esta clave viaja sin cifrar. '
          'Usa una clave que no uses en ning&uacute;n otro lado.</div>')
    return _pagina("Entrar", c, izq=_ui["boton"]("b", "/", "&laquo; Inicio"))


def pagina_error(msg, volver="/correo"):
    return _pagina("Error", '<div class="aviso">%s</div>' % msg,
                   izq=_ui["boton"]("b", volver, "&laquo; Volver"))


def pagina_bandeja(clave, num):
    esc, rec, boton = _ui["esc"], _ui["recortar"], _ui["boton"]
    m = conectar()
    try:
        mensajes, num, total, cantidad = listar(m, clave, num)
    finally:
        cerrar(m)
    pest = ""
    for k in ("recibidos", "enviados"):
        pest += '<a class="pestana%s" href="/correo?c=%s">%s</a>' % (" activa" if k == clave else "", k, NOMBRES[k])
    pest += '<a class="pestana" href="/correo/salir">Salir</a>'
    c = '<div class="pestanas">%s</div>' % pest
    if not mensajes:
        c += '<div class="vacio">No hay mensajes.</div>'
    else:
        c += '<table class="correos" cellspacing="0" cellpadding="0">'
        for msj in mensajes:
            persona = msj["para"] if clave == "enviados" else msj["de"]
            clase = "" if msj["leido"] else ' class="nuevo"'
            c += ('<tr%s><td class="quien"><a href="/correo/ver?c=%s&amp;u=%s&amp;p=%d">%s</a></td>'
                  '<td class="asunto"><a href="/correo/ver?c=%s&amp;u=%s&amp;p=%d">%s</a></td>'
                  '<td class="fecha">%s</td></tr>') % (
                clase, clave, esc(msj["uid"]), num, esc(rec(persona, 20)),
                clave, esc(msj["uid"]), num, esc(rec(msj["asunto"], 38)), esc(msj["fecha"]))
        c += "</table>"
    base = "/correo?c=%s&p=" % clave
    ant = boton("bc", base + str(num - 1), "&laquo;", " en-linea" + (" apagado" if num == 1 else ""))
    sig = boton("bc", base + str(num + 1), "&raquo;", " en-linea" + (" apagado" if num == total else ""))
    return _pagina(NOMBRES[clave], c, izq=boton("b", "/", "&laquo; Inicio"),
                   centro="%s &nbsp; %d / %d &nbsp; %s" % (ant, num, total, sig),
                   der=boton("b", "/correo/escribir", "Escribir"))


def pagina_ver(clave, uid, num, token):
    esc, boton = _ui["esc"], _ui["boton"]
    m = conectar()
    try:
        d = leer(m, clave, uid)
    finally:
        cerrar(m)
    c = '<div class="mensaje-cab"><div class="mensaje-asunto">%s</div>' % esc(d["asunto"])
    c += '<div><b>De:</b> %s</div><div><b>Para:</b> %s</div><div><b>Fecha:</b> %s</div>' % (
        esc(d["de"]), esc(_ui["recortar"](d["para"], 80)), esc(d["fecha"]))
    if d["adjuntos"]:
        c += '<div><b>Adjuntos:</b> %s <i>(&aacute;brelos en otro dispositivo)</i></div>' % esc(", ".join(d["adjuntos"]))
    c += '</div><div class="mensaje-texto">%s</div>' % (esc(d["texto"]).replace("\n", "<br>") or "<i>(vac&iacute;o)</i>")
    acciones = boton("bc", "/correo/escribir?c=%s&u=%s" % (clave, uid), "Responder", " en-linea")
    acciones += " " + boton("bc", "/correo/eliminar?c=%s&u=%s&t=%s" % (clave, uid, token), "Eliminar", " en-linea")
    return _pagina("Mensaje", c, izq=boton("b", "/correo?c=%s&p=%d" % (clave, num), "&laquo; Volver"), der=acciones)


def pagina_escribir(token, para="", asunto="", cuerpo="", en_resp="", refs="", aviso=""):
    esc = _ui["esc"]
    c = '<div class="aviso">%s</div>' % aviso if aviso else ""
    c += ('<form action="/correo/enviar" method="post" accept-charset="utf-8">'
          '<input type="hidden" name="t" value="%s"><input type="hidden" name="irt" value="%s">'
          '<input type="hidden" name="refs" value="%s">'
          '<table class="formulario" cellspacing="0" cellpadding="0">'
          '<tr><td class="et">Para:</td><td><input class="caja ancha" type="text" name="para" value="%s"></td></tr>'
          '<tr><td class="et">Asunto:</td><td><input class="caja ancha" type="text" name="asunto" value="%s"></td></tr>'
          '<tr><td colspan="2"><textarea class="texto" name="cuerpo" rows="9" cols="60">%s</textarea></td></tr>'
          '<tr><td colspan="2" align="center"><input class="b" type="submit" value="Enviar"></td></tr>'
          '</table></form>') % (esc(token), esc(en_resp), esc(refs), esc(para), esc(asunto), esc(cuerpo))
    return _pagina("Escribir", c, izq=_ui["boton"]("b", "/correo", "&laquo; Cancelar"))


# ----------------------------- enrutado -----------------------------
def _redir(h, destino, cookie=None):
    extra = [("Location", destino)]
    if cookie:
        extra.append(("Set-Cookie", cookie))
    h.responder(302, "text/html", "", extra)


def manejar(h, metodo, ruta, p, ck, form):
    """Atiende /correo... ; h es el manejador HTTP del servidor."""
    if not configurado():
        return h.html(pagina_sin_configurar())
    ip = h.client_address[0]
    sesion = ck.get("correo", "")
    dentro = sesion_valida(sesion)
    try:
        if ruta == "/correo/entrar" and metodo == "POST":
            if bloqueado(ip):
                return h.html(pagina_entrar("Demasiados intentos. Espera 10 minutos."))
            if hmac.compare_digest(form.get("pin", "").encode("utf-8"), pin().encode("utf-8")):
                return _redir(h, "/correo", "correo=%s; path=/; max-age=%d; HttpOnly" % (crear_sesion(), DURACION_SESION))
            registrar_fallo(ip)
            return h.html(pagina_entrar("Clave incorrecta."))
        if ruta == "/correo/salir":
            return _redir(h, "/", "correo=; path=/; max-age=0")
        if not dentro:
            return h.html(pagina_entrar())

        token = token_formulario(sesion)
        clave = p("c", "recibidos")
        if clave not in NOMBRES:
            clave = "recibidos"
        if ruta == "/correo":
            try:
                num = int(p("p", "1"))
            except ValueError:
                num = 1
            return h.html(pagina_bandeja(clave, num))
        if ruta == "/correo/ver":
            uid = p("u")
            if not uid.isdigit():
                return h.html(pagina_error("Mensaje no v&aacute;lido."))
            try:
                num = int(p("p", "1"))
            except ValueError:
                num = 1
            return h.html(pagina_ver(clave, uid, num, token))
        if ruta == "/correo/escribir":
            uid = p("u")
            if uid.isdigit():
                m = conectar()
                try:
                    d = leer(m, clave, uid)
                finally:
                    cerrar(m)
                asunto = d["asunto"] if d["asunto"].lower().startswith("re:") else "Re: " + d["asunto"]
                citado = "\n".join("> " + l for l in d["texto"][:3000].splitlines())
                cuerpo = "\n\n%s escribió:\n%s" % (d["de"], citado)
                return h.html(pagina_escribir(token, d["responder_a"], asunto, cuerpo, d["id"], d["refs"]))
            return h.html(pagina_escribir(token, p("para")))
        if ruta == "/correo/enviar" and metodo == "POST":
            if not hmac.compare_digest(form.get("t", ""), token):
                return h.html(pagina_error("El formulario caduc&oacute;. Vuelve a intentarlo."))
            datos = {k: form.get(k, "") for k in ("para", "asunto", "cuerpo", "irt", "refs")}
            try:
                enviar(datos["para"], datos["asunto"][:300], datos["cuerpo"][:50000], datos["irt"], datos["refs"])
            except ErrorCorreo as e:
                return h.html(pagina_escribir(token, datos["para"], datos["asunto"], datos["cuerpo"],
                                              datos["irt"], datos["refs"], aviso=str(e)))
            return h.html(_pagina("Enviado", '<div class="vacio">&iexcl;Mensaje enviado!</div>',
                                  izq=_ui["boton"]("b", "/correo", "&laquo; Bandeja"),
                                  der=_ui["boton"]("b", "/correo?c=enviados", "Enviados")))
        if ruta == "/correo/eliminar":
            uid = p("u")
            if not uid.isdigit() or not hmac.compare_digest(p("t"), token):
                return h.html(pagina_error("No se pudo eliminar."))
            m = conectar()
            try:
                eliminar(m, clave, uid)
            finally:
                cerrar(m)
            return _redir(h, "/correo?c=" + clave)
        return h.no_encontrado()
    except ErrorCorreo as e:
        return h.html(pagina_error(str(e), "/"))
    except imaplib.IMAP4.error as e:
        return h.html(pagina_error("Gmail respondi&oacute; con un error (%s)." % _ui["esc"](str(e)[:80]), "/"))
