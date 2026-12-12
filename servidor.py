#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Wii FlashCade - tienda de juegos Flash para el Canal Internet de la Wii.

Catálogo: colección "softwarelibrary_flash_games" de Internet Archive.
El servidor hace de intermediario: genera las páginas (HTML 4, sin JavaScript, para
el Opera 9 de la Wii) y descarga miniaturas y SWF desde archive.org para entregarlos
a la Wii sin redirecciones ni dominios externos.

Uso:  python servidor.py            (puerto 8080, o el que diga la variable PORT)
      python servidor.py --puerto 8000
"""

import argparse
import html
import http.cookies
import http.server
import json
import os
import random
import re
import socket
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import zlib

import capas
import mailmii

# ======================= CONFIGURACIÓN =======================
COLECCION = "softwarelibrary_flash_games"
PUERTO = int(os.environ.get("PORT", "8080"))
SOLO_WII = False            # True: solo la Wii puede abrir la página
POR_PAGINA = 6              # juegos por página (2 columnas x 3 filas)
ESCANEO_FONDO = True        # revisar poco a poco qué juegos son compatibles (Flash <= 8)
PAUSA_ESCANEO = 1.5         # segundos entre consultas del escaneo (no saturar archive.org)
REFRESCO_HORAS = 24         # cada cuánto se vuelve a descargar el catálogo
CACHE_SWF_MB = int(os.environ.get("CACHE_SWF_MB", "500"))   # espacio máximo para SWF descargados
MAX_SWF_MB = 40             # SWF más grandes se rechazan (la Wii no podría con ellos)
# --- Portal Wii Revival ---
PORTAL = os.environ.get("PORTAL", "1") == "1"   # 1 = portal en "/" y FlashCade en PREFIJO
PREFIJO = "/flashcade"                          # dirección de FlashCade dentro del portal
VERSION_MAX_WII = 8         # el Flash Lite de la Wii llega hasta Flash 8 (ActionScript 2)
LIGERO_MB = 4               # "Solo Wii" muestra solo juegos con SWF de este tamaño o menos
PANTALLA_MAX = 1024         # y con un escenario no más ancho/alto que esto (px)
# =============================================================

UA = "WiiFlashCade/2.0 (proyecto personal; homebrew Wii)"
BASE = os.path.dirname(os.path.abspath(__file__))
ESTATICO = os.path.join(BASE, "estatico")
CACHE = os.path.join(BASE, "cache")
CACHE_IMG = os.path.join(CACHE, "img")
CACHE_SWF = os.path.join(CACHE, "swf")
ARCH_CATALOGO = os.path.join(CACHE, "catalogo.json")
ARCH_INFO = os.path.join(CACHE, "info_swf.json")
ID_VALIDO = re.compile(r"^[A-Za-z0-9._-]{1,120}$")

# Con pythonw (inicio automático en Windows) no hay consola: los mensajes van a un archivo
if sys.stdout is None or sys.stderr is None:
    os.makedirs(os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache"), exist_ok=True)
    _log = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "servidor.log"),
                "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log

try:
    from PIL import Image  # opcional: reduce las miniaturas para ahorrar memoria en la Wii
except Exception:
    Image = None

_lock = threading.RLock()
catalogo = []                       # lista de juegos
por_id = {}
ordenes = {"populares": [], "nuevos": [], "az": []}
info = {}                           # id -> datos del SWF (versión, tamaño, archivo...)
estado = {"error": "", "actualizado": 0}
_locks_descarga = {}
_cambios_info = [0]


# ----------------------------- utilidades -----------------------------
def texto(v):
    if isinstance(v, list):
        v = v[0] if v else ""
    return str(v or "").strip()


def entero(v):
    try:
        return int(float(texto(v)))
    except ValueError:
        return 0


def normal(t):
    t = unicodedata.normalize("NFD", t.lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn")


def esc(t):
    return html.escape(str(t), quote=True)


def recortar(t, n):
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def limpiar_html(t):
    t = re.sub(r"(?i)<br\s*/?>|</p>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    return re.sub(r"\s+", " ", t).strip()


def guardar_json(ruta, datos):
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False)
    os.replace(tmp, ruta)


def cargar_json(ruta, defecto):
    try:
        with open(ruta, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return defecto


def pedir(url, cabeceras=None, maximo=None, timeout=30):
    h = {"User-Agent": UA}
    h.update(cabeceras or {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return r.read(maximo) if maximo else r.read()


def descargar_a_archivo(url, destino, max_bytes):
    tmp = destino + ".parcial"
    total = 0
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        while True:
            bloque = r.read(65536)
            if not bloque:
                break
            total += len(bloque)
            if total > max_bytes:
                f.close()
                os.remove(tmp)
                raise ValueError("demasiado grande")
            f.write(bloque)
    os.replace(tmp, destino)


def url_descarga(ident, nombre):
    return "https://archive.org/download/%s/%s" % (urllib.parse.quote(ident), urllib.parse.quote(nombre))


def leer_cabecera_swf(datos):
    """(version, ancho, alto) a partir de los primeros bytes de un SWF."""
    try:
        if len(datos) < 9:
            return 0, 0, 0
        firma, version = datos[:3], datos[3]
        if firma == b"FWS":
            cuerpo = datos[8:40]
        elif firma == b"CWS":
            cuerpo = zlib.decompressobj().decompress(datos[8:], 32)
        elif firma == b"ZWS":
            return version, 0, 0
        else:
            return 0, 0, 0
        nbits = cuerpo[0] >> 3
        nbytes = (5 + nbits * 4 + 7) // 8
        bits = int.from_bytes(cuerpo[:nbytes], "big")
        v = []
        for i in range(4):
            x = (bits >> (nbytes * 8 - 5 - nbits * (i + 1))) & ((1 << nbits) - 1)
            if nbits and x & (1 << (nbits - 1)):
                x -= 1 << nbits
            v.append(x)
        return version, max(0, (v[1] - v[0]) // 20), max(0, (v[3] - v[2]) // 20)
    except Exception:
        return 0, 0, 0


# ----------------------------- catálogo -----------------------------
def descargar_catalogo():
    items, cursor = [], None
    while True:
        p = {"q": "collection:" + COLECCION, "count": "10000",
             "fields": "identifier,title,downloads,addeddate,year,date,creator,item_size"}
        if cursor:
            p["cursor"] = cursor
        datos = json.loads(pedir("https://archive.org/services/search/v1/scrape?" +
                                 urllib.parse.urlencode(p), timeout=60).decode("utf-8"))
        items.extend(datos.get("items", []))
        cursor = datos.get("cursor")
        if not cursor:
            break
    juegos = []
    for it in items:
        ident = texto(it.get("identifier"))
        if not ID_VALIDO.match(ident):
            continue
        juegos.append({
            "id": ident,
            "titulo": texto(it.get("title")) or ident,
            "descargas": entero(it.get("downloads")),
            "agregado": texto(it.get("addeddate")),
            "anio": (texto(it.get("year")) or texto(it.get("date")))[:4],
            "creador": texto(it.get("creator")),
            "peso": entero(it.get("item_size")),
        })
    return juegos


def poner_catalogo(juegos):
    global catalogo, por_id
    with _lock:
        catalogo = juegos
        por_id = {j["id"]: j for j in juegos}
        ordenes["populares"] = sorted(juegos, key=lambda j: -j["descargas"])
        ordenes["nuevos"] = sorted(juegos, key=lambda j: j["agregado"], reverse=True)
        ordenes["az"] = sorted(juegos, key=lambda j: normal(j["titulo"]))
        for j in juegos:
            j["_busca"] = normal(j["titulo"] + " " + j["creador"])


def hilo_catalogo():
    while True:
        viejo = time.time() - estado["actualizado"] > REFRESCO_HORAS * 3600
        if not catalogo or viejo:
            try:
                juegos = descargar_catalogo()
                if juegos:
                    poner_catalogo(juegos)
                    estado["actualizado"] = time.time()
                    estado["error"] = ""
                    guardar_json(ARCH_CATALOGO, {"fecha": estado["actualizado"], "juegos": juegos})
                    print("Catálogo actualizado: %d juegos" % len(juegos))
            except Exception as e:
                estado["error"] = "No se pudo descargar el catálogo (%s)" % e.__class__.__name__
                print(estado["error"], e)
                time.sleep(60)
                continue
        time.sleep(600)


# ----------------------------- información de cada SWF -----------------------------
def obtener_info(ident):
    with _lock:
        if ident in info:
            return info[ident]
    try:
        meta = json.loads(pedir("https://archive.org/metadata/" + urllib.parse.quote(ident)).decode("utf-8"))
        md = meta.get("metadata", {}) or {}
        swfs = [f for f in meta.get("files", []) if texto(f.get("name")).lower().endswith(".swf")]
        inicio = texto(md.get("emulator_start"))
        elegido = None
        for f in swfs:
            if inicio and (f["name"] == inicio or f["name"].endswith("/" + inicio)):
                elegido = f
                break
        if not elegido and swfs:
            elegido = max(swfs, key=lambda f: entero(f.get("size")))
        if not elegido:
            r = {"error": "Este elemento no tiene archivo SWF."}
        else:
            cab = pedir(url_descarga(ident, elegido["name"]), {"Range": "bytes=0-4095"}, maximo=4096)
            version, w, h = leer_cabecera_swf(cab)
            r = {"archivo": elegido["name"], "tam": entero(elegido.get("size")),
                 "version": version, "w": w, "h": h}
        r["desc"] = recortar(limpiar_html(texto(md.get("description"))), 600)
    except Exception as e:
        return {"error": "No se pudo consultar Internet Archive (%s)." % e.__class__.__name__, "temporal": True}
    with _lock:
        info[ident] = r
        _cambios_info[0] += 1
        if _cambios_info[0] % 10 == 0:
            guardar_json(ARCH_INFO, info)
    return r


def incompatible(ident):
    i = info.get(ident)
    if not i:
        return False
    return bool(i.get("error")) or i.get("version", 0) > VERSION_MAX_WII


def pesado(ident):
    """True si el juego necesita demasiada memoria para la Wii."""
    i = info.get(ident)
    if i and i.get("tam"):
        return (i["tam"] > LIGERO_MB * 1048576 or i.get("w", 0) > PANTALLA_MAX
                or i.get("h", 0) > PANTALLA_MAX)
    j = por_id.get(ident)
    # Sin revisar todavía: se usa el peso total del elemento en archive.org
    # (incluye capturas, por eso se deja 1 MB de margen).
    return bool(j and j.get("peso", 0) > (LIGERO_MB + 1) * 1048576)


def apto_wii(ident):
    return not incompatible(ident) and not pesado(ident)


def hilo_escaneo():
    while True:
        pendientes = [j["id"] for j in ordenes["populares"] if j["id"] not in info and not pesado(j["id"])]
        if not pendientes:
            time.sleep(30 if not catalogo else 300)
            continue
        for ident in pendientes:
            obtener_info(ident)
            time.sleep(PAUSA_ESCANEO)
        with _lock:
            guardar_json(ARCH_INFO, info)


# ----------------------------- caché de archivos -----------------------------
def lock_de(clave):
    with _lock:
        return _locks_descarga.setdefault(clave, threading.Lock())


def limitar_cache_swf():
    archivos = [os.path.join(CACHE_SWF, a) for a in os.listdir(CACHE_SWF) if a.endswith(".swf")]
    archivos.sort(key=os.path.getmtime)
    total = sum(os.path.getsize(a) for a in archivos)
    while archivos and total > CACHE_SWF_MB * 1024 * 1024:
        a = archivos.pop(0)
        total -= os.path.getsize(a)
        os.remove(a)


def miniatura(ident, grande):
    sufijo = "g" if grande else "c"
    ruta = os.path.join(CACHE_IMG, "%s_%s.jpg" % (ident, sufijo))
    if os.path.exists(ruta):
        return ruta
    with lock_de("img" + ident + sufijo):
        if os.path.exists(ruta):
            return ruta
        datos = pedir("https://archive.org/services/img/" + urllib.parse.quote(ident))
        if Image:
            import io
            im = Image.open(io.BytesIO(datos)).convert("RGB")
            im.thumbnail((200, 150) if grande else (100, 75))
            im.save(ruta, "JPEG", quality=82)
        else:
            with open(ruta, "wb") as f:
                f.write(datos)
    return ruta


def archivo_swf(ident):
    i = obtener_info(ident)
    if not i.get("archivo"):
        return None
    ruta = os.path.join(CACHE_SWF, ident + ".swf")
    with lock_de("swf" + ident):
        if not os.path.exists(ruta):
            descargar_a_archivo(url_descarga(ident, i["archivo"]), ruta, MAX_SWF_MB * 1024 * 1024)
            limitar_cache_swf()
        else:
            os.utime(ruta, None)
    return ruta


# ----------------------------- páginas HTML -----------------------------
def pagina(subtitulo, cuerpo, izq="", centro="", der="", refrescar=0, logo="Wii <b>FlashCade</b>", sitio="Wii FlashCade"):
    meta = '<meta http-equiv="refresh" content="%d">' % refrescar if refrescar else ""
    return """<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN">
<html><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">%s
<title>%s - %s</title>
<link rel="stylesheet" type="text/css" href="/estatico/estilo.css"></head>
<body>
<div id="cab"><div class="ancho"><span id="logo">%s</span><span id="subtitulo">%s</span></div></div>
<div class="ancho" id="contenido">%s</div>
<div id="pie"><div class="ancho"><table cellspacing="0" cellpadding="0"><tr>
<td align="left" width="150">%s</td><td align="center">%s</td><td align="right" width="150">%s</td>
</tr></table></div></div>
</body></html>""" % (meta, esc(sitio), esc(subtitulo), logo, esc(subtitulo), cuerpo, izq, centro, der)


def boton(clase, href, txt, extra=""):
    return '<a class="%s%s" href="%s">%s</a>' % (clase, extra, esc(href), txt)


def pagina_cargando():
    msg = esc(estado["error"]) if estado["error"] else "Cargando el cat&aacute;logo de Internet Archive&hellip;"
    return pagina("Cargando", '<div class="vacio">%s<br><br>La p&aacute;gina se recargar&aacute; sola.</div>' % msg,
                  refrescar=6)


def pagina_portada(musica=True):
    if not catalogo:
        return pagina_cargando()
    c = '<div class="bienvenida">Elige c&oacute;mo quieres buscar tu pr&oacute;ximo juego</div>'
    c += '<table class="menu" cellspacing="0" cellpadding="0"><tr>'
    c += '<td align="left">%s</td><td align="right">%s</td></tr><tr>' % (
        boton("bg", "/lista?orden=populares", "M&aacute;s populares"),
        boton("bg", "/lista?orden=nuevos", "Reci&eacute;n agregados"))
    c += '<td align="left">%s</td><td align="right">%s</td></tr></table>' % (
        boton("bg", "/lista?orden=az", "Todos de la A a la Z"),
        boton("bg", "/azar", "&iexcl;Sorpr&eacute;ndeme!"))
    c += ('<form class="buscador" action="/lista" method="get"><input type="hidden" name="orden" value="az">'
          '<input class="caja" type="text" name="q" maxlength="60"> '
          '<input class="b" type="submit" value="Buscar"></form>')
    revisados = len(info)
    c += '<div class="nota">%d juegos en la colecci&oacute;n &middot; %d revisados para Wii &middot; ' \
         'Fuente: Internet Archive (Flash Software Library)</div>' % (len(catalogo), revisados)
    if musica and os.path.isfile(os.path.join(ESTATICO, "musica.swf")):
        # Música de fondo: SWF de 1x1 px con el MP3 en bucle (el Opera de la Wii no tiene <audio>)
        c += ('<div class="musica"><embed src="/estatico/musica.swf" type="application/x-shockwave-flash" '
              'width="1" height="1" quality="low" menu="false" allowscriptaccess="never"></div>')
    der = boton("b", "/ajuste?musica=%d&volver=/" % (0 if musica else 1),
                "M&uacute;sica: S&iacute;" if musica else "M&uacute;sica: No")
    izq = boton("b", "__RAIZ__/", "&laquo; Revival") if PORTAL else ""
    return pagina("Inicio", c, izq=izq, centro="&iexcl;Bienvenido!", der=der)


TITULOS = {"populares": "Más populares", "nuevos": "Recién agregados", "az": "De la A a la Z"}


def ficha(j, volver):
    i = info.get(j["id"], {})
    marca = ""
    if i.get("version"):
        marca = (' &middot; <span class="alerta">Flash %d</span>' % i["version"] if i["version"] > VERSION_MAX_WII
                 else ' &middot; <span class="ok">Wii OK</span>')
    tam = i.get("tam") or j.get("peso", 0)
    meta = esc(j["anio"] or "s/f") + (" &middot; " + mb(tam) if tam else "") + marca
    return ('<a class="ficha" href="/juego/%s?v=%s"><img src="/img/%s" alt="">'
            '<span class="tit">%s</span><span class="meta">%s</span></a>') % (
        esc(j["id"]), esc(urllib.parse.quote(volver)), esc(j["id"]), esc(recortar(j["titulo"], 48)), meta)


def pagina_lista(orden, q, num, ocultar):
    if not catalogo:
        return pagina_cargando()
    orden = orden if orden in ordenes else "populares"
    lista = ordenes[orden]
    if q:
        palabras = normal(q).split()
        lista = [j for j in lista if all(p in j["_busca"] for p in palabras)]
    if ocultar:
        lista = [j for j in lista if apto_wii(j["id"])]
    total = max(1, (len(lista) + POR_PAGINA - 1) // POR_PAGINA)
    num = min(max(1, num), total)
    trozo = lista[(num - 1) * POR_PAGINA: num * POR_PAGINA]
    base = "/lista?" + urllib.parse.urlencode({"orden": orden, "q": q} if q else {"orden": orden})
    volver = base + "&p=%d" % num

    if not trozo:
        c = '<div class="vacio">No se encontraron juegos%s.</div>' % (' para &laquo;%s&raquo;' % esc(q) if q else "")
    else:
        c = '<table class="rejilla" cellspacing="0" cellpadding="0">'
        for f in range(0, POR_PAGINA, 2):
            c += "<tr>"
            for k in (f, f + 1):
                c += '<td align="%s">%s</td>' % ("left" if k % 2 == 0 else "right",
                                                  ficha(trozo[k], volver) if k < len(trozo) else '<div class="vacia"></div>')
            c += "</tr>"
        c += "</table>"

    ant = boton("bc", base + "&p=%d" % (num - 1), "&laquo;", " en-linea" + (" apagado" if num == 1 else ""))
    sig = boton("bc", base + "&p=%d" % (num + 1), "&raquo;", " en-linea" + (" apagado" if num == total else ""))
    centro = '%s &nbsp; %d / %d &nbsp; %s' % (ant, num, total, sig)
    filtro = boton("b", "/ajuste?ocultar=%d&volver=%s" % (0 if ocultar else 1, urllib.parse.quote(base)),
                   "Solo Wii: S&iacute;" if ocultar else "Solo Wii: No")
    sub = ('Buscar: ' + recortar(q, 20)) if q else TITULOS[orden]
    return pagina(sub, c, izq=boton("b", "/", "&laquo; Inicio"), centro=centro, der=filtro)


def mb(n):
    return "%.1f MB" % (n / 1048576.0) if n >= 104858 else "%d KB" % max(1, n // 1024)


def pagina_juego(ident, volver):
    j = por_id[ident]
    i = obtener_info(ident)
    filas = []
    if j["creador"]:
        filas.append("Autor: " + esc(recortar(j["creador"], 40)))
    if j["anio"]:
        filas.append("A&ntilde;o: " + esc(j["anio"]))
    if i.get("tam"):
        filas.append("Tama&ntilde;o: " + mb(i["tam"]))
    if i.get("version"):
        filas.append("Versi&oacute;n de Flash: %d" % i["version"])
    if i.get("w"):
        filas.append("Pantalla: %d &times; %d" % (i["w"], i["h"]))
    filas.append("Descargas en Internet Archive: %d" % j["descargas"])
    c = '<div class="panel"><img src="/img/%s?g=1" alt=""><div class="datos"><h1>%s</h1>' % (
        esc(ident), esc(recortar(j["titulo"], 60)))
    c += "".join('<div class="fila">%s</div>' % f for f in filas) + "</div>"
    c += '<div class="desc">%s</div></div>' % esc(recortar(i.get("desc", ""), 300))

    if i.get("error"):
        c += '<div class="aviso">%s</div>' % esc(i["error"])
    else:
        if i.get("version", 0) > VERSION_MAX_WII:
            c += ('<div class="aviso">Este juego usa Flash %d. La Wii solo soporta hasta Flash %d '
                  '(ActionScript 2), as&iacute; que lo m&aacute;s probable es que no funcione.</div>') % (
                i["version"], VERSION_MAX_WII)
        elif pesado(ident):
            c += '<div class="aviso">Es un juego pesado; la Wii podr&iacute;a quedarse sin memoria.</div>'
        c += '<div class="zona-jugar">%s</div>' % boton("bj", "/jugar/" + ident, "Jugar")
    return pagina("Detalles", c, izq=boton("b", volver, "&laquo; Volver"))


def pagina_jugar(ident, calidad, tamano):
    j = por_id[ident]
    i = obtener_info(ident)
    w, h = i.get("w") or 550, i.get("h") or 400
    if tamano == "ajustar":
        e = min(620.0 / w, 400.0 / h)
        w, h = int(w * e), int(h * e)
    otra_cal = "low" if calidad == "high" else "high"
    otro_tam = "original" if tamano == "ajustar" else "ajustar"
    aqui = urllib.parse.quote("/jugar/" + ident)
    barra = ('<table id="barra" cellspacing="0" cellpadding="0"><tr><td>%s</td><td class="nombre" width="100%%">%s</td>'
             '<td>%s</td><td>%s</td><td>%s</td></tr></table>') % (
        boton("bc", "/juego/" + ident, "&laquo; Salir"), esc(recortar(j["titulo"], 22)),
        boton("bc", "/ajuste?calidad=%s&volver=%s" % (otra_cal, aqui), "Calidad: " + ("alta" if calidad == "high" else "baja")),
        boton("bc", "/ajuste?tamano=%s&volver=%s" % (otro_tam, aqui), "Ajustado" if tamano == "ajustar" else "Original"),
        boton("bc", "/jugar/" + ident, "Reiniciar"))
    embed = ('<embed src="/swf/%s" type="application/x-shockwave-flash" width="%d" height="%d" '
             'quality="%s" bgcolor="#000000" menu="false" allowscriptaccess="never">') % (esc(ident), w, h, calidad)
    return """<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN">
<html><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8">
<title>%s - Wii FlashCade</title><link rel="stylesheet" type="text/css" href="/estatico/estilo.css"></head>
<body>%s<div id="escenario">%s</div></body></html>""" % (esc(j["titulo"]), barra, embed)


def pagina_estado():
    with _lock:
        incomp = sum(1 for k in info if incompatible(k))
        pesados = sum(1 for j in catalogo if pesado(j["id"]))
        aptos = sum(1 for j in catalogo if apto_wii(j["id"]))
        ok = sum(1 for v in info.values() if v.get("version") and v["version"] <= VERSION_MAX_WII)
    cache = sum(os.path.getsize(os.path.join(CACHE_SWF, a)) for a in os.listdir(CACHE_SWF))
    filas = ["Juegos en el cat&aacute;logo: %d" % len(catalogo),
             "Revisados: %d (compatibles: %d, no compatibles: %d)" % (len(info), ok, incomp),
             "Demasiado pesados (m&aacute;s de %d MB): %d" % (LIGERO_MB, pesados),
             "Visibles con Solo Wii: %d" % aptos,
             "SWF en cach&eacute;: %s" % mb(cache),
             "Miniaturas reducidas: %s" % ("s&iacute;" if Image else "no (instala Pillow)"),
             "Error: %s" % (esc(estado["error"]) or "ninguno")]
    c = '<div class="vacio" style="text-align:left">%s</div>' % "<br>".join(filas)
    return pagina("Estado", c, izq=boton("b", "/", "&laquo; Inicio"))


# ----------------------------- portal Wii Revival -----------------------------
LOGO_REVIVAL = "Wii <b>Revival</b>"


def portal_inicio():
    c = '<div class="bienvenida"><b>&iexcl;Bienvenido a Wii Revival!</b> ' \
        'Una nueva puerta a la web desde tu Wii.</div>'
    c += ('<form class="buscador" action="/buscar" method="get">'
          '<input class="caja" type="text" name="q" maxlength="200"> '
          '<input class="b" type="submit" value="Buscar"></form>')
    c += '<table class="menu" cellspacing="0" cellpadding="0" style="margin-top:12px"><tr>'
    filas = [(boton("bg", PREFIJO + "/", "Wii FlashCade"), boton("bg", "/mailmii", "MailMii")),
             (boton("bg", "/noticias", "Wii Noticias"), boton("bg", "/buscar", "Wii Busca")),
             (boton("bg", "/compatibilidad", "Consejos para tu Wii"), boton("bg", "/mailmii/registro", "Crear cuenta MailMii"))]
    for i, (a, b) in enumerate(filas):
        c += '<td align="left">%s</td><td align="right">%s</td></tr>%s' % (a, b, "<tr>" if i < len(filas) - 1 else "")
    c += "</table>"
    return pagina("Tu portal para Wii", c, centro="Proyecto independiente",
                  logo=LOGO_REVIVAL, sitio="Wii Revival")


def portal_compatibilidad():
    consejos = [
        ("El navegador", "El Canal Internet usa Opera 9.30 (2008). Por eso este portal usa HTML sencillo, "
                         "sin efectos modernos ni JavaScript pesado."),
        ("Sitios HTTPS", "La Wii no puede abrir la mayor&iacute;a de los sitios HTTPS actuales. Busca sitios que "
                         "funcionen con <b>http://</b>, como los de este portal."),
        ("Juegos Flash", "La Wii trae Flash Lite 3.1: funciona con juegos de <b>Flash 8 o anterior</b> "
                         "(ActionScript 2). Los de Flash 9 en adelante no cargan."),
        ("Memoria", "La Wii tiene poca memoria. Prefiere juegos ligeros (FlashCade ya los filtra) y, si uno va "
                    "lento, baja la calidad con el bot&oacute;n del juego."),
        ("Controles", "El puntero del Wii Remote funciona como rat&oacute;n. Para juegos de teclado puedes "
                      "conectar un teclado USB a la consola."),
        ("Zoom", "Con los botones + y &minus; del Wii Remote acercas o alejas la p&aacute;gina."),
        ("Favoritos", "Guarda este portal en Favoritos del Canal Internet para entrar m&aacute;s r&aacute;pido."),
    ]
    c = "".join('<div class="consejo"><b>%s.</b> %s</div>' % t for t in consejos)
    return pagina("Compatibilidad", c, izq=boton("b", "/", "&laquo; Inicio"),
                  logo=LOGO_REVIVAL, sitio="Wii Revival")


# ----------------------------- servidor -----------------------------
class Manejador(http.server.BaseHTTPRequestHandler):
    server_version = "WiiFlashCade/2.0"
    TIPOS = {".css": "text/css", ".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif",
             ".swf": "application/x-shockwave-flash"}

    def cookies(self):
        c = http.cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except Exception:
            pass
        return {k: m.value for k, m in c.items()}

    def responder(self, codigo, tipo, datos, extra=None):
        if isinstance(datos, str):
            datos = datos.encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(datos)))
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(datos)

    def html(self, cuerpo, codigo=200):
        if getattr(self, "_prefijar", False):
            for viejo in ('href="/', 'src="/', 'action="/'):
                cuerpo = cuerpo.replace(viejo, viejo[:-1] + PREFIJO + "/")
        cuerpo = cuerpo.replace("__RAIZ__/", "/")
        self.responder(codigo, "text/html; charset=utf-8", cuerpo, [("Cache-Control", "no-cache")])

    def redirigir(self, destino, cookies=()):
        if getattr(self, "_prefijar", False) and destino.startswith("/"):
            destino = PREFIJO + destino
        extra = [("Location", destino)] + [("Set-Cookie", "%s=%s; path=/; max-age=31536000" % c) for c in cookies]
        self.responder(302, "text/html", "", extra)

    def archivo(self, ruta, tipo, cache=True):
        with open(ruta, "rb") as f:
            datos = f.read()
        self.responder(200, tipo, datos, [("Cache-Control", "max-age=86400")] if cache else None)

    def no_encontrado(self):
        self.html(pagina("No encontrado", '<div class="vacio">Esa p&aacute;gina no existe.</div>',
                         izq=boton("b", "/", "&laquo; Inicio")), 404)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        partes = urllib.parse.urlsplit(self.path)
        ruta = urllib.parse.unquote(partes.path)
        qs = urllib.parse.parse_qs(partes.query)
        p = lambda n, d="": qs.get(n, [d])[0]
        ck = self.cookies()
        es_wii = "wii" in self.headers.get("User-Agent", "").lower()
        self._prefijar = False
        try:
            if PORTAL:
                if ruta == "/":
                    return self.html(portal_inicio())
                if ruta == "/compatibilidad":
                    return self.html(portal_compatibilidad())
                if ruta == "/buscar":
                    return self.html(capas.pagina_buscar(p("q").strip()[:200], entero(p("p", "1")) or 1))
                if ruta == "/leer":
                    return self.html(capas.pagina_leer(p("a"), entero(p("p", "1")) or 1))
                if ruta == "/imagen":
                    return self.html(capas.pagina_imagen(p("i")))
                if ruta == "/imagen/ver":
                    try:
                        return self.responder(200, "image/jpeg", capas.imagen_comprimida(p("i")),
                                              [("Cache-Control", "max-age=3600")])
                    except capas.ErrorCapa:
                        return self.archivo(os.path.join(ESTATICO, "sin-imagen.png"), "image/png", cache=False)
                if ruta == "/noticias":
                    return self.html(capas.pagina_noticias(ck.get("pais_noticias", capas.PAIS_INICIAL),
                                                           p("s"), entero(p("p", "1")) or 1))
                if ruta == "/noticias/pais":
                    codigo = p("c").upper()
                    if codigo in capas.PAIS:
                        return self.redirigir("/noticias", [("pais_noticias", codigo)])
                    return self.html(capas.pagina_paises(ck.get("pais_noticias", capas.PAIS_INICIAL)))
                if ruta == "/noticias/articulo":
                    return self.html(capas.pagina_articulo(p("a"), p("pais"), p("s"), entero(p("p", "1")) or 1))
                if ruta in ("/correo", "/mailmii", "/mailmiisetup") or ruta.startswith(("/correo/", "/mailmii/", "/mailmiisetup/")):
                    if ruta.startswith("/correo"):
                        return self.redirigir("/mailmii")
                    return mailmii.manejar(self, "GET", ruta, p, ck, None)
                if ruta == "/salud":
                    return self.responder(200, "application/json",
                                          json.dumps({"estado": "ok", "servicio": "Wii Revival",
                                                      "juegos": len(catalogo)}))
                if ruta == PREFIJO:
                    return self.redirigir(PREFIJO + "/")
                if ruta.startswith(PREFIJO + "/"):
                    ruta = ruta[len(PREFIJO):]
                    self._prefijar = True
                elif not ruta.startswith("/estatico/"):
                    return self.no_encontrado()
            if SOLO_WII and not es_wii and not ruta.startswith(("/swf/", "/img/", "/estatico/")):
                return self.html(pagina("Solo Wii", '<div class="vacio">Esta p&aacute;gina es exclusiva para el '
                                                    'Canal Internet de la Wii.</div>'), 403)
            if ruta == "/":
                return self.html(pagina_portada(ck.get("musica", "1") == "1"))
            if ruta == "/lista":
                return self.html(pagina_lista(p("orden", "populares"), p("q").strip()[:60],
                                              entero(p("p", "1")) or 1, ck.get("ocultar", "1") == "1"))
            if ruta == "/azar":
                ocultar = ck.get("ocultar", "1") == "1"
                candidatos = [j for j in catalogo if not ocultar or apto_wii(j["id"])]
                if not candidatos:
                    return self.redirigir("/")
                return self.redirigir("/juego/" + random.choice(candidatos)["id"])
            if ruta == "/ajuste":
                volver = p("volver", "/")
                if not volver.startswith("/") or volver.startswith("//"):
                    volver = "/"
                cambios = [(k, p(k)) for k, permitidos in (("ocultar", ("0", "1")), ("musica", ("0", "1")), ("calidad", ("high", "low")),
                                                           ("tamano", ("ajustar", "original"))) if p(k) in permitidos]
                return self.redirigir(volver, cambios)
            if ruta == "/estado":
                return self.html(pagina_estado())
            if ruta.startswith("/estatico/"):
                nombre = os.path.basename(ruta)
                destino = os.path.join(ESTATICO, nombre)
                ext = os.path.splitext(nombre)[1].lower()
                if ext in self.TIPOS and os.path.isfile(destino):
                    return self.archivo(destino, self.TIPOS[ext])
                return self.no_encontrado()

            m = re.match(r"^/(juego|jugar|img|swf)/([^/]+)$", ruta)
            if not m or m.group(2) not in por_id:
                return self.no_encontrado()
            tipo, ident = m.groups()
            if tipo == "juego":
                volver = p("v", "/")
                if not volver.startswith("/") or volver.startswith("//"):
                    volver = "/"
                return self.html(pagina_juego(ident, volver))
            if tipo == "jugar":
                return self.html(pagina_jugar(ident, ck.get("calidad", "high"), ck.get("tamano", "ajustar")))
            if tipo == "img":
                try:
                    return self.archivo(miniatura(ident, p("g") == "1"), "image/jpeg")
                except Exception:
                    return self.archivo(os.path.join(ESTATICO, "sin-imagen.png"), "image/png", cache=False)
            if tipo == "swf":
                try:
                    ruta_swf = archivo_swf(ident)
                except Exception as e:
                    print("Error al descargar SWF", ident, e)
                    ruta_swf = None
                if not ruta_swf:
                    return self.responder(502, "text/plain", "No se pudo obtener el juego.")
                return self.archivo(ruta_swf, "application/x-shockwave-flash")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        partes = urllib.parse.urlsplit(self.path)
        ruta = urllib.parse.unquote(partes.path)
        self._prefijar = False
        if not (PORTAL and ruta.startswith("/mailmii/")):
            return self.responder(405, "text/plain", "Metodo no permitido")
        try:
            largo = min(int(self.headers.get("Content-Length") or 0), 200000)
            datos = self.rfile.read(largo).decode("utf-8", "replace")
            form = {k: v[0] for k, v in urllib.parse.parse_qs(datos, keep_blank_values=True).items()}
            qs = urllib.parse.parse_qs(partes.query)
            p = lambda n, d="": qs.get(n, [d])[0]
            return mailmii.manejar(self, "POST", ruta, p, self.cookies(), form)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, formato, *args):
        quien = "Wii" if "wii" in self.headers.get("User-Agent", "").lower() else self.client_address[0]
        sys.stdout.write("[%s] %s\n" % (quien, formato % args))


def ip_local():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def preparar():
    for d in (CACHE, CACHE_IMG, CACHE_SWF):
        os.makedirs(d, exist_ok=True)
    guardado = cargar_json(ARCH_CATALOGO, {})
    if guardado.get("juegos"):
        poner_catalogo(guardado["juegos"])
        estado["actualizado"] = guardado.get("fecha", 0)
    info.update(cargar_json(ARCH_INFO, {}))
    mailmii.configurar(pagina, boton, esc, recortar, CACHE)
    capas.configurar(pagina, boton, esc, recortar, pedir)


def main():
    ap = argparse.ArgumentParser(description="Wii FlashCade")
    ap.add_argument("--puerto", type=int, default=PUERTO)
    a = ap.parse_args()
    preparar()
    threading.Thread(target=hilo_catalogo, daemon=True).start()
    if ESCANEO_FONDO:
        threading.Thread(target=hilo_escaneo, daemon=True).start()
    ip = os.environ.get("IP", "0.0.0.0")      # alwaysdata y otros indican la IP a usar
    clase = http.server.ThreadingHTTPServer
    if ":" in ip:                              # dirección IPv6
        class ServidorV6(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6
        clase = ServidorV6
    servidor = clase((ip, a.puerto), Manejador)
    servidor.daemon_threads = True
    print("=" * 58)
    print("  WII REVIVAL + WII FLASHCADE")
    print("=" * 58)
    print("  En tu red local, abre en la Wii:  http://%s:%d" % (ip_local(), a.puerto))
    print("  Estado del servidor:              /estado")
    print("  Ctrl+C para detener")
    print("=" * 58)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        with _lock:
            guardar_json(ARCH_INFO, info)
        print("\nServidor detenido.")


if __name__ == "__main__":
    main()
