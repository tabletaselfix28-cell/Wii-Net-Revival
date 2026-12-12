# -*- coding: utf-8 -*-
"""
Capas propias de Wii Revival sobre FrogFind (buscador) y 68k.news (noticias).

FrogFind y 68k.news hacen el trabajo pesado (buscar en DuckDuckGo, leer Google
News, simplificar artículos con Readability). Este módulo descarga su HTML desde
el servidor, extrae solo los datos (títulos, enlaces, texto) y los vuelve a
dibujar con el estilo de Wii Revival. La Wii nunca sale de nuestro portal.

Variables de entorno opcionales:
    FROGFIND_URL     por defecto http://frogfind.com
    NOTICIAS_URL     por defecto http://68k.news
    NOTICIAS_PAIS    edición inicial de noticias (por defecto MX)
"""
import html
import html.parser
import os
import re
import threading
import time
import urllib.parse

FROGFIND = os.environ.get("FROGFIND_URL", "http://frogfind.com").rstrip("/")
NOTICIAS = os.environ.get("NOTICIAS_URL", "http://68k.news").rstrip("/")
PAIS_INICIAL = os.environ.get("NOTICIAS_PAIS", "MX").upper()

RESULTADOS_POR_PAGINA = 5
NOTICIAS_POR_PAGINA = 8
TAM_PAGINA_ARTICULO = 9000          # caracteres de HTML por página de artículo
MAX_DESCARGA = 3 * 1024 * 1024

PAISES = [("MX", "M&eacute;xico", "es"), ("AR", "Argentina", "es"), ("US", "Estados Unidos", "en"),
          ("CA", "Canad&aacute;", "en"), ("UK", "Reino Unido", "en"), ("BR", "Brasil", "pt-419"),
          ("FR", "Francia", "fr"), ("DE", "Alemania", "de"), ("IT", "Italia", "it"),
          ("JP", "Jap&oacute;n", "ja")]
PAIS = {c: (n, l) for c, n, l in PAISES}
SECCIONES = [("", "Portada"), ("nation", "Nacional"), ("world", "Mundo"), ("business", "Negocios"),
             ("technology", "Tecnolog&iacute;a"), ("sports", "Deportes"), ("entertainment", "Espect&aacute;culos"),
             ("science", "Ciencia"), ("health", "Salud")]
SECCION = dict(SECCIONES)

LOGO_BUSCA = "Wii <b>Busca</b>"
LOGO_NOTICIAS = "Wii <b>Noticias</b>"

_ui = {}
_cache = {}
_lock = threading.Lock()


def configurar(pagina, boton, esc, recortar, pedir):
    _ui.update(pagina=pagina, boton=boton, esc=esc, recortar=recortar, pedir=pedir)


class ErrorCapa(Exception):
    pass


# ----------------------------- descarga con caché -----------------------------
def _en_cache(clave, segundos, funcion):
    ahora = time.time()
    with _lock:
        v = _cache.get(clave)
        if v and v[0] > ahora:
            return v[1]
    valor = funcion()
    with _lock:
        if len(_cache) > 300:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:100]:
                _cache.pop(k, None)
        _cache[clave] = (ahora + segundos, valor)
    return valor


def descargar(url, binario=False, maximo=MAX_DESCARGA):
    try:
        datos = _ui["pedir"](url, maximo=maximo, timeout=30)
    except Exception as e:
        raise ErrorCapa("El servicio no respondi&oacute; (%s). Int&eacute;ntalo en un momento."
                        % _ui["esc"](e.__class__.__name__))
    return datos if binario else datos.decode("utf-8", "replace")


def url_valida(u):
    u = (u or "").strip()
    return u if re.match(r"(?i)^https?://[^\s/]+", u) and len(u) < 2000 else ""


def _sin_etiquetas(t):
    t = re.sub(r"(?s)<[^>]+>", "", t or "")
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def _destino_frogfind(href):
    """'/read.php?a=https%3A%2F%2F...&amp;rut=...' -> 'https://...'"""
    href = html.unescape(href or "")
    if "read.php" not in href or "a=" not in href:
        return url_valida(href)
    valor = href.split("a=", 1)[1]
    valor = re.split(r"&rut=|&amp;rut=", valor)[0]
    if "%3A" in valor[:12].upper():          # viene codificada desde DuckDuckGo
        valor = urllib.parse.unquote(valor.split("&", 1)[0])
    return url_valida(valor)


def enlace_leer(u):
    return "/leer?a=" + urllib.parse.quote(u, safe="")


# ----------------------------- limpieza de HTML -----------------------------
class Limpiador(html.parser.HTMLParser):
    """Deja solo etiquetas sencillas y reescribe los enlaces hacia nuestras capas."""
    PERMITIDAS = {"p", "br", "b", "i", "u", "ul", "ol", "li", "blockquote", "small",
                  "h1", "h2", "h3", "h4", "h5", "h6", "a"}
    CAMBIO = {"strong": "b", "em": "i", "h1": "h3", "h2": "h3", "h5": "h4", "h6": "h4"}
    IGNORAR = {"script", "style", "noscript", "iframe", "object", "embed", "svg", "form", "head", "title"}

    def __init__(self, reescribir):
        super().__init__(convert_charrefs=True)
        self.salida, self.abiertas, self.ignorando = [], [], 0
        self.reescribir = reescribir

    def handle_starttag(self, tag, attrs):
        if tag in self.IGNORAR:
            self.ignorando += 1
            return
        if self.ignorando:
            return
        tag = self.CAMBIO.get(tag, tag)
        if tag not in self.PERMITIDAS:
            return
        if tag == "br":
            self.salida.append("<br>")
            return
        if tag == "a":
            destino = self.reescribir(dict(attrs).get("href", ""))
            if not destino:
                self.abiertas.append("a-")
                return
            self.salida.append('<a href="%s">' % html.escape(destino, quote=True))
        else:
            self.salida.append("<%s>" % tag)
        self.abiertas.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag == "br" and not self.ignorando:
            self.salida.append("<br>")

    def handle_endtag(self, tag):
        if tag in self.IGNORAR:
            self.ignorando = max(0, self.ignorando - 1)
            return
        if self.ignorando:
            return
        tag = self.CAMBIO.get(tag, tag)
        objetivo = "a" if tag == "a" else tag
        for i in range(len(self.abiertas) - 1, -1, -1):
            t = self.abiertas[i]
            if t == objetivo or (objetivo == "a" and t == "a-"):
                for cerrar in reversed(self.abiertas[i:]):
                    if cerrar != "a-":
                        self.salida.append("</%s>" % cerrar)
                del self.abiertas[i:]
                return

    def handle_data(self, data):
        if not self.ignorando:
            self.salida.append(html.escape(data, quote=False))

    def resultado(self):
        for t in reversed(self.abiertas):
            if t != "a-":
                self.salida.append("</%s>" % t)
        self.abiertas = []
        r = "".join(self.salida)
        r = re.sub(r"(<br>\s*){3,}", "<br><br>", r)
        r = re.sub(r"<p>\s*</p>", "", r)
        return r.strip()


def limpiar(fragmento, reescribir):
    l = Limpiador(reescribir)
    try:
        l.feed(fragmento or "")
        l.close()
    except Exception:
        pass
    return l.resultado()


def reescribir_leer(href):
    destino = _destino_frogfind(href)
    return enlace_leer(destino) if destino else ""


def paginar_html(contenido, tam=TAM_PAGINA_ARTICULO):
    """Corta el artículo en páginas por párrafos para no llenar la memoria de la Wii."""
    piezas = re.split(r"(?<=</p>)|(?<=</ul>)|(?<=</ol>)|(?<=</blockquote>)|(?<=<br><br>)", contenido)
    paginas, actual = [], ""
    for pieza in piezas:
        if actual and len(actual) + len(pieza) > tam:
            paginas.append(actual)
            actual = ""
        actual += pieza
    if actual.strip() or not paginas:
        paginas.append(actual)
    return paginas


def _cuerpo_readability(doc):
    """FrogFind y 68k.news ponen el artículo en <p><font size="4">...</font></p>."""
    titulo = re.search(r"(?is)<h1>(.*?)</h1>", doc)
    ini = re.search(r'(?is)<p>\s*<font size="4">', doc)
    cuerpo = ""
    if ini:
        resto = doc[ini.end():]
        fin = resto.rfind("</font>")
        cuerpo = resto[:fin] if fin >= 0 else resto
        cuerpo = re.split(r'(?is)<small>\s*<a href="/index\.php', cuerpo)[0]
    error = re.search(r"(?is)<font color=['\"]red['\"]>(.*?)</font>", doc)
    imagenes = []
    for m in re.finditer(r"(?is)image\.php\?(?:loc=[A-Za-z]*&(?:amp;)?)?i=([^'\"]+)['\"]", doc):
        u = url_valida(html.unescape(m.group(1)))
        if u and u not in imagenes:
            imagenes.append(u)
    return (_sin_etiquetas(titulo.group(1)) if titulo else "", cuerpo,
            _sin_etiquetas(error.group(1)) if error else "", imagenes[:12])


# ----------------------------- buscador (FrogFind) -----------------------------
RE_RESULTADO = re.compile(
    r"<a href='(?P<href>[^']*)'>\s*<font size='4'>\s*<b>(?P<titulo>.*?)</b>\s*</font>\s*<br>\s*"
    r"<font color='#008000' size='2'>(?P<url>.*?)</font>\s*</a>\s*<br>(?P<resumen>.*?)<br>\s*<br>\s*<hr>",
    re.S | re.I)


def analizar_resultados(doc):
    resultados = []
    for m in RE_RESULTADO.finditer(doc):
        destino = _destino_frogfind(m.group("href"))
        if not destino or "duckduckgo.com/y.js" in destino:
            continue
        resultados.append({"url": destino, "titulo": _sin_etiquetas(m.group("titulo")) or destino,
                           "visible": _sin_etiquetas(m.group("url")) or destino,
                           "resumen": _sin_etiquetas(m.group("resumen"))})
    if not resultados:                       # plan B por si FrogFind cambia su HTML
        for m in re.finditer(r"(?is)<a href=['\"]([^'\"]*read\.php\?a=[^'\"]+)['\"]>(.*?)</a>", doc):
            destino = _destino_frogfind(m.group(1))
            if destino:
                resultados.append({"url": destino, "titulo": _sin_etiquetas(m.group(2))[:120] or destino,
                                   "visible": destino, "resumen": ""})
    vistos, unicos = set(), []
    for r in resultados:
        if r["url"] not in vistos:
            vistos.add(r["url"])
            unicos.append(r)
    return unicos


def buscar(q):
    def traer():
        return analizar_resultados(descargar(FROGFIND + "/?" + urllib.parse.urlencode({"q": q})))
    return _en_cache("q|" + q.lower(), 900, traer)


def caja_busqueda(q=""):
    return ('<form class="buscador" action="/buscar" method="get">'
            '<input class="caja" type="text" name="q" maxlength="200" value="%s"> '
            '<input class="b" type="submit" value="Buscar"></form>') % _ui["esc"](q)


def _pag(base, num, total):
    boton = _ui["boton"]
    ant = boton("bc", base + str(num - 1), "&laquo;", " en-linea" + (" apagado" if num <= 1 else ""))
    sig = boton("bc", base + str(num + 1), "&raquo;", " en-linea" + (" apagado" if num >= total else ""))
    return "%s &nbsp; %d / %d &nbsp; %s" % (ant, num, total, sig)


def pagina_buscar(q, num):
    esc, boton, rec = _ui["esc"], _ui["boton"], _ui["recortar"]
    inicio = boton("b", "/", "&laquo; Inicio")
    if not q:
        c = '<div class="bienvenida"><b>Wii Busca</b> &middot; la web en versi&oacute;n ligera</div>' + caja_busqueda()
        c += ('<div class="nota">Los resultados vienen de FrogFind y cada p&aacute;gina se abre '
              'simplificada para que tu Wii la pueda mostrar.</div>')
        return _ui["pagina"]("Buscar", c, izq=inicio, logo=LOGO_BUSCA, sitio="Wii Busca")
    try:
        resultados = buscar(q)
    except ErrorCapa as e:
        return _ui["pagina"]("Buscar", caja_busqueda(q) + '<div class="aviso">%s</div>' % e,
                             izq=inicio, logo=LOGO_BUSCA, sitio="Wii Busca")
    total = max(1, (len(resultados) + RESULTADOS_POR_PAGINA - 1) // RESULTADOS_POR_PAGINA)
    num = min(max(1, num), total)
    c = caja_busqueda(q)
    if not resultados:
        c += '<div class="vacio">No encontr&eacute; nada para &laquo;%s&raquo;.</div>' % esc(q)
    for r in resultados[(num - 1) * RESULTADOS_POR_PAGINA: num * RESULTADOS_POR_PAGINA]:
        enlace = enlace_leer(r["url"])
        c += '<div class="resultado"><a class="titulo" href="%s">%s</a>' % (esc(enlace), esc(rec(r["titulo"], 90)))
        c += '<div class="direccion">%s</div>' % esc(rec(r["visible"], 70))
        if r["resumen"]:
            c += '<div class="resumen">%s</div>' % esc(rec(r["resumen"], 220))
        c += "</div>"
    base = "/buscar?q=%s&p=" % urllib.parse.quote_plus(q)
    return _ui["pagina"]("Resultados", c, izq=inicio, centro=_pag(base, num, total) if resultados else "",
                         logo=LOGO_BUSCA, sitio="Wii Busca")


def leer_pagina_web(url):
    def traer():
        doc = descargar(FROGFIND + "/read.php?" + urllib.parse.urlencode({"a": url}))
        titulo, cuerpo, error, imagenes = _cuerpo_readability(doc)
        return {"titulo": titulo, "paginas": paginar_html(limpiar(cuerpo, reescribir_leer)),
                "error": error, "imagenes": imagenes}
    return _en_cache("a|" + url, 1800, traer)


def _bloque_imagenes(imagenes):
    if not imagenes:
        return ""
    enlaces = " ".join('<a href="%s">[%d]</a>' % (_ui["esc"]("/imagen?i=" + urllib.parse.quote(u, safe="")), i + 1)
                       for i, u in enumerate(imagenes))
    return '<div class="imagenes">Im&aacute;genes: %s</div>' % enlaces


def pagina_leer(url, num, volver_q=""):
    esc, boton, rec = _ui["esc"], _ui["boton"], _ui["recortar"]
    url = url_valida(url)
    atras = boton("b", "/buscar?q=" + urllib.parse.quote_plus(volver_q) if volver_q else "/buscar", "&laquo; Buscar")
    if not url:
        return _ui["pagina"]("Leer", '<div class="aviso">Esa direcci&oacute;n no es v&aacute;lida.</div>',
                             izq=atras, logo=LOGO_BUSCA, sitio="Wii Busca")
    try:
        d = leer_pagina_web(url)
    except ErrorCapa as e:
        return _ui["pagina"]("Leer", '<div class="aviso">%s</div>' % e, izq=atras, logo=LOGO_BUSCA, sitio="Wii Busca")
    total = len(d["paginas"])
    num = min(max(1, num), total)
    c = '<div class="articulo-cab"><div class="articulo-titulo">%s</div>' % esc(d["titulo"] or rec(url, 60))
    c += '<div class="direccion">%s</div>' % esc(rec(url, 80))
    if num == 1:
        c += _bloque_imagenes(d["imagenes"])
    c += "</div>"
    if d["error"] and not d["paginas"][0].strip():
        c += '<div class="aviso">No se pudo simplificar esta p&aacute;gina: %s</div>' % esc(d["error"])
    c += '<div class="articulo">%s</div>' % (d["paginas"][num - 1] or "<i>(Esta p&aacute;gina no tiene texto que mostrar.)</i>")
    base = "/leer?a=%s&p=" % urllib.parse.quote(url, safe="")
    return _ui["pagina"]("Leer", c, izq=atras, centro=_pag(base, num, total) if total > 1 else "",
                         der=boton("b", "/", "Inicio"), logo=LOGO_BUSCA, sitio="Wii Busca")


def pagina_imagen(url):
    boton, esc = _ui["boton"], _ui["esc"]
    url = url_valida(url)
    if not url:
        return _ui["pagina"]("Imagen", '<div class="aviso">Imagen no v&aacute;lida.</div>',
                             izq=boton("b", "/", "&laquo; Inicio"), logo=LOGO_BUSCA, sitio="Wii Busca")
    c = '<div class="imagen-grande"><img src="%s" alt=""></div>' % esc("/imagen/ver?i=" + urllib.parse.quote(url, safe=""))
    c += '<div class="nota">%s</div>' % esc(_ui["recortar"](url, 90))
    return _ui["pagina"]("Imagen", c, izq='<a class="b" href="javascript:history.back()">&laquo; Volver</a>',
                         logo=LOGO_BUSCA, sitio="Wii Busca")


def imagen_comprimida(url):
    """La imagen ya reducida por FrogFind (image_compressed.php); así la Wii no carga fotos enormes."""
    url = url_valida(url)
    if not url:
        raise ErrorCapa("imagen no valida")
    return _en_cache("i|" + url, 1800, lambda: descargar(
        FROGFIND + "/image_compressed.php?" + urllib.parse.urlencode({"i": url}), binario=True, maximo=2 * 1024 * 1024))


# ----------------------------- noticias (68k.news) -----------------------------
RE_NOTICIA = re.compile(
    r'<h3>\s*<font size="5">\s*<a href="article\.php\?loc=[^&"]*&(?:amp;)?a=(?P<a>[^"]+)">(?P<titulo>.*?)</a>\s*</font>\s*</h3>'
    r'(?P<desc>.*?)<p>\s*<small>\s*Posted on (?P<fecha>.*?)</small>', re.S | re.I)


def _url_google(a):
    a = html.unescape(a or "").strip()
    return a if a.startswith("https://news.google.com/") and len(a) < 2000 else ""


def analizar_noticias(doc):
    noticias = []
    for m in RE_NOTICIA.finditer(doc):
        url = _url_google(m.group("a"))
        if not url:
            continue
        titulo = _sin_etiquetas(m.group("titulo"))
        fuente = ""
        if " - " in titulo:
            titulo, fuente = titulo.rsplit(" - ", 1)
        relacionadas = []
        for r in re.finditer(r'(?is)<a href="article\.php\?loc=[^&"]*&(?:amp;)?a=([^"]+)"[^>]*>(.*?)</a>'
                             r'(?:[^<]|&nbsp;)*(?:<font[^>]*>(.*?)</font>)?', m.group("desc")):
            ru, rt = _url_google(r.group(1)), _sin_etiquetas(r.group(2))
            if ru and ru != url and rt and rt != titulo:
                relacionadas.append({"url": ru, "titulo": rt, "fuente": _sin_etiquetas(r.group(3) or "")})
        noticias.append({"url": url, "titulo": titulo.strip(), "fuente": fuente.strip(),
                         "fecha": _sin_etiquetas(m.group("fecha")), "relacionadas": relacionadas[:3]})
    return noticias


def obtener_noticias(pais, seccion):
    nombre, lang = PAIS.get(pais, PAIS["MX"])
    params = {"loc": pais, "lang": lang.split("-")[0]}
    if seccion:
        params["section"] = seccion

    def traer():
        return analizar_noticias(descargar(NOTICIAS + "/index.php?" + urllib.parse.urlencode(params)))
    return _en_cache("n|%s|%s" % (pais, seccion), 600, traer)


def enlace_articulo(url, pais, seccion=""):
    return "/noticias/articulo?" + urllib.parse.urlencode({"a": url, "pais": pais, "s": seccion})


def _menu_secciones(pais, actual):
    enlaces = []
    for clave, nombre in SECCIONES:
        destino = "/noticias?s=%s" % clave if clave else "/noticias"
        clase = "seccion activa" if clave == actual else "seccion"
        enlaces.append('<a class="%s" href="%s">%s</a>' % (clase, _ui["esc"](destino), nombre))
    return '<div class="secciones">%s</div>' % " ".join(enlaces)


def pagina_noticias(pais, seccion, num):
    esc, boton, rec = _ui["esc"], _ui["boton"], _ui["recortar"]
    pais = pais if pais in PAIS else PAIS_INICIAL if PAIS_INICIAL in PAIS else "MX"
    seccion = seccion if seccion in SECCION else ""
    c = _menu_secciones(pais, seccion)
    try:
        noticias = obtener_noticias(pais, seccion)
    except ErrorCapa as e:
        noticias = []
        c += '<div class="aviso">%s</div>' % e
    total = max(1, (len(noticias) + NOTICIAS_POR_PAGINA - 1) // NOTICIAS_POR_PAGINA)
    num = min(max(1, num), total)
    if not noticias and "aviso" not in c:
        c += '<div class="vacio">No hay noticias por ahora.</div>'
    for n in noticias[(num - 1) * NOTICIAS_POR_PAGINA: num * NOTICIAS_POR_PAGINA]:
        c += '<div class="noticia"><a class="titulo" href="%s">%s</a>' % (
            esc(enlace_articulo(n["url"], pais, seccion)), esc(rec(n["titulo"], 120)))
        datos = " &middot; ".join(esc(x) for x in (n["fuente"], n["fecha"]) if x)
        if datos:
            c += '<div class="direccion">%s</div>' % datos
        for r in n["relacionadas"]:
            c += '<div class="relacionada">&raquo; <a href="%s">%s</a>%s</div>' % (
                esc(enlace_articulo(r["url"], pais, seccion)), esc(rec(r["titulo"], 80)),
                " <i>(%s)</i>" % esc(r["fuente"]) if r["fuente"] else "")
        c += "</div>"
    base = "/noticias?s=%s&p=" % seccion
    return _ui["pagina"](html.unescape("%s - %s" % (SECCION[seccion], PAIS[pais][0])), c,
                         izq=boton("b", "/", "&laquo; Inicio"),
                         centro=_pag(base, num, total) if noticias else "",
                         der=boton("b", "/noticias/pais", "Pa&iacute;s"),
                         logo=LOGO_NOTICIAS, sitio="Wii Noticias")


def pagina_paises(actual):
    boton = _ui["boton"]
    c = '<div class="bienvenida">Elige la edici&oacute;n de noticias</div><table class="menu" cellspacing="0" cellpadding="0">'
    for i in range(0, len(PAISES), 2):
        c += "<tr>"
        for codigo, nombre, _ in PAISES[i:i + 2]:
            marca = " &#10003;" if codigo == actual else ""
            c += '<td align="center">%s</td>' % boton("b", "/noticias/pais?c=" + codigo, nombre + marca)
        c += "</tr>"
    c += "</table>"
    return _ui["pagina"]("País", c, izq=boton("b", "/noticias", "&laquo; Noticias"),
                         logo=LOGO_NOTICIAS, sitio="Wii Noticias")


def leer_noticia(url, pais):
    def traer():
        doc = descargar(NOTICIAS + "/article.php?" + urllib.parse.urlencode({"loc": pais, "a": url}))
        titulo, cuerpo, error, imagenes = _cuerpo_readability(doc)
        original = re.search(r'(?is)<a href="([^"]+)"[^>]*>\s*Original source', doc)
        return {"titulo": titulo, "paginas": paginar_html(limpiar(cuerpo, lambda h: "")),
                "error": error, "imagenes": imagenes,
                "original": url_valida(html.unescape(original.group(1))) if original else ""}
    return _en_cache("na|%s|%s" % (pais, url), 1800, traer)


def pagina_articulo(url, pais, seccion, num):
    esc, boton = _ui["esc"], _ui["boton"]
    pais = pais if pais in PAIS else "MX"
    seccion = seccion if seccion in SECCION else ""
    atras = boton("b", "/noticias?s=" + seccion if seccion else "/noticias", "&laquo; Noticias")
    url = _url_google(url)
    if not url:
        return _ui["pagina"]("Noticia", '<div class="aviso">Esa noticia no es v&aacute;lida.</div>', izq=atras,
                             logo=LOGO_NOTICIAS, sitio="Wii Noticias")
    try:
        d = leer_noticia(url, pais)
    except ErrorCapa as e:
        return _ui["pagina"]("Noticia", '<div class="aviso">%s</div>' % e, izq=atras,
                             logo=LOGO_NOTICIAS, sitio="Wii Noticias")
    total = len(d["paginas"])
    num = min(max(1, num), total)
    c = '<div class="articulo-cab"><div class="articulo-titulo">%s</div>' % esc(d["titulo"] or "Noticia")
    if num == 1:
        c += _bloque_imagenes(d["imagenes"])
    c += "</div>"
    vacio = not d["paginas"][0].strip()
    if vacio:
        c += '<div class="aviso">No se pudo simplificar esta noticia%s.</div>' % (
            ": " + esc(d["error"]) if d["error"] else "")
        if d["original"]:
            c += '<div class="vacio">%s</div>' % boton("b", enlace_leer(d["original"]), "Probar con Wii Busca")
    else:
        c += '<div class="articulo">%s</div>' % d["paginas"][num - 1]
    base = enlace_articulo(url, pais, seccion) + "&p="
    der = boton("b", enlace_leer(d["original"]), "Ver original") if d["original"] and not vacio else ""
    return _ui["pagina"]("Noticia", c, izq=atras, centro=_pag(base, num, total) if total > 1 else "",
                         der=der, logo=LOGO_NOTICIAS, sitio="Wii Noticias")
