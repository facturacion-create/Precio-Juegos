#!/usr/bin/env python3
"""
Comparador de precios de juegos: Steam, Xbox y Nintendo eShop.

Solo usa la biblioteca estándar de Python. Levanta un servidor web con una
interfaz HTML pensada para el celular.

Uso local:
    python precios_juegos.py            # abre http://localhost:8000
    PORT=5000 python precios_juegos.py  # otro puerto

En la nube (Render, etc.) el puerto llega en la variable de entorno PORT.
"""

import html
import json
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from difflib import SequenceMatcher, get_close_matches
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER_AGENT = "Mozilla/5.0 (compatible; precios-juegos/2.0)"
TIMEOUT = 12  # segundos por consulta
CACHE_TTL = 15 * 60  # 15 minutos

# País -> (idioma Xbox, moneda esperada). Nintendo usa el mismo código de país.
PAISES = {
    "AR": {"nombre": "Argentina", "locale": "es-AR"},
    "CL": {"nombre": "Chile", "locale": "es-CL"},
    "CO": {"nombre": "Colombia", "locale": "es-CO"},
    "MX": {"nombre": "México", "locale": "es-MX"},
    "BR": {"nombre": "Brasil", "locale": "pt-BR"},
    "US": {"nombre": "Estados Unidos", "locale": "en-US"},
    "ES": {"nombre": "España", "locale": "es-ES"},
}

# Países donde además de la eShop local se muestra la de EE.UU. como
# alternativa (mucha gente en Argentina usa una cuenta de EE.UU.).
NINTENDO_REFERENCIA_US = set()  # vacío: en Argentina se muestra solo la eShop local

# Claves públicas que usa la propia web de Nintendo of America para buscar.
ALGOLIA_APP = "U3B6GR4UA3"
ALGOLIA_KEY = "a29c6927638bfd8cee23993e51e721c9"

# Palabras que indican que algo NO es el juego en sí.
# Fuertes: siempre (aunque la tienda lo clasifique como juego, como hace Xbox con las mejoras).
EXTRA_FUERTES = (
    "soundtrack", "dlc", "upgrade", "demo", "season pass", "add-on", "addon", "actualizacion",
    "mejora", "guidebook", "artbook", "art book", "expansion pass", "costume", "skin",
)
# Débiles: solo si la tienda no confirma que es un juego ("Lote" en Xbox suele ser el juego completo).
EXTRA_DEBILES = ("pack", "theme", "expansion", "bundle", "lote", "tema")
PALABRAS_EXTRA = EXTRA_FUERTES + EXTRA_DEBILES


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------

_cache = {}
_cache_lock = threading.Lock()


def cacheado(clave, funcion, ttl=CACHE_TTL):
    ahora = time.time()
    with _cache_lock:
        if clave in _cache and ahora - _cache[clave][0] < ttl:
            return _cache[clave][1]
    valor = funcion()
    with _cache_lock:
        _cache[clave] = (ahora, valor)
        if len(_cache) > 500:  # limpieza simple
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:250]:
                del _cache[k]
    return valor


def http_json(url, data=None, headers=None):
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def http_texto(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                                               "Accept-Language": "es-AR,es;q=0.9"})
    with urllib.request.urlopen(req, timeout=TIMEOUT + 10) as r:
        return r.read().decode("utf-8", "ignore")


ROMANOS = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}


def normalizar(texto):
    texto = re.sub(r"[™®©]", "", texto or "")  # antes de NFKD, que convierte ™ en "TM"
    texto = unicodedata.normalize("NFKD", texto)
    texto = "".join(c for c in texto if not unicodedata.combining(c)).lower()
    texto = re.sub(r"[^a-z0-9]+", " ", texto)
    # Números romanos como números, para que 'GTA V' y 'GTA 5' sean lo mismo.
    texto = " ".join(ROMANOS.get(p, p) for p in texto.split())
    return texto.strip()


# Abreviaturas y nombres alternativos comunes -> cómo se buscan en las tiendas.
ALIAS = {
    "gta": "grand theft auto", "rdr": "red dead redemption", "rdr2": "red dead redemption 2",
    "cod": "call of duty", "botw": "zelda breath of the wild", "totk": "zelda tears of the kingdom",
    "tlou": "the last of us", "gow": "god of war", "nfs": "need for speed", "ff": "final fantasy",
    "acnh": "animal crossing new horizons", "bg3": "baldur's gate 3", "fh5": "forza horizon 5",
    "fh4": "forza horizon 4", "mk": "mortal kombat", "mk8": "mario kart 8", "ssbu": "super smash bros ultimate",
    "smash": "super smash bros", "spiderman": "marvel's spider-man", "spider-man": "marvel's spider-man", "pokemon": "pokémon", "re": "resident evil",
    "ac": "assassin's creed", "dbz": "dragon ball z", "kh": "kingdom hearts", "mgs": "metal gear solid",
    "tw3": "the witcher 3", "witcher": "the witcher", "rocket": "rocket league",
}


_A_ROMANO = {v: k.upper() for k, v in ROMANOS.items() if k != "x"}

NUMEROS_ES = {"uno": "1", "dos": "2", "tres": "3", "cuatro": "4", "cinco": "5", "seis": "6",
              "siete": "7", "ocho": "8", "nueve": "9", "diez": "10"}

# Palabras de títulos de juegos reales, para corregir errores de tipeo ('cyberpunck' -> 'cyberpunk').
# Se llena con los más vendidos de Steam, el catálogo de Nintendo y de Game Pass, y cada búsqueda.
_vocabulario = set()
_titulos_conocidos = set()  # títulos normalizados, para corregir según el contexto
_titulos_originales = {}    # normalizado -> título como lo escribe la tienda (para autocompletar)
_vocab_lock = threading.Lock()


def sumar_vocabulario(titulos):
    titulos = [t for t in titulos if t]
    norm = {normalizar(t) for t in titulos}
    nuevas = {p for t in norm for p in t.split() if len(p) >= 3 and not p.isdigit()}
    with _vocab_lock:
        _vocabulario.update(nuevas)
        _titulos_conocidos.update(norm)
        for t in titulos:
            _titulos_originales.setdefault(normalizar(t), t)


def corregir(consulta):
    """Corrige palabras que no existen en ningún título conocido. Devuelve la
    consulta corregida (o la misma si no hay nada que corregir)."""
    with _vocab_lock:
        vocab = list(_vocabulario)
        titulos = list(_titulos_conocidos)
    if not vocab:
        return consulta
    vocab_set = set(vocab)
    palabras = normalizar(consulta).split()
    salida = []
    for i, p in enumerate(palabras):
        if len(p) >= 4 and not p.isdigit() and p not in vocab_set:
            cerca = get_close_matches(p, vocab, n=8, cutoff=0.7)
            otras = [w for j, w in enumerate(palabras) if j != i and w in vocab_set]

            def en_contexto(c):  # ¿hay un título real con esta palabra y las otras buscadas?
                return any(c in t.split() and all(w in t.split() for w in otras) for t in titulos) if otras else False
            # Preferir: que aparezca junto a las otras palabras en un título real ('elden ring'),
            # mismas letras en otro orden ('rign' -> 'ring'), misma primera letra, más parecida.
            cerca.sort(key=lambda c: (not en_contexto(c), sorted(c) != sorted(p), c[0] != p[0],
                                      -SequenceMatcher(None, p, c).ratio(), abs(len(c) - len(p))))
            salida.append(cerca[0] if cerca else p)
        else:
            salida.append(p)
    return " ".join(salida)


def armar_vocabulario():
    """Títulos populares de Steam y Nintendo (para el corrector)."""
    titulos = []
    for inicio in (0, 100, 200, 300, 400):
        try:
            url = "https://store.steampowered.com/search/results/?" + urllib.parse.urlencode({
                "filter": "topsellers", "category1": 998, "cc": "AR", "l": "spanish",
                "infinite": 1, "count": 100, "start": inicio,
            })
            titulos += re.findall(r'<span class="title">(.*?)</span>', http_json(url).get("results_html", ""))
        except Exception as e:
            print(f"[vocabulario steam] {type(e).__name__}: {e}", file=sys.stderr)
    try:  # Nintendo: los 1000 más populares (la API entrega de a 500 como máximo)
        datos = http_json(
            f"https://{ALGOLIA_APP.lower()}-dsn.algolia.net/1/indexes/*/queries",
            data={"requests": [{"indexName": "store_game_en_us", "query": "",
                                "params": f"hitsPerPage=500&page={pag}&attributesToRetrieve=title"} for pag in (0, 1)]},
            headers={"x-algolia-application-id": ALGOLIA_APP, "x-algolia-api-key": ALGOLIA_KEY},
        )
        titulos += [h.get("title", "") for r in datos["results"] for h in r.get("hits", [])]
    except Exception as e:
        print(f"[vocabulario nintendo] {type(e).__name__}: {e}", file=sys.stderr)
    sumar_vocabulario(html.unescape(t) for t in titulos)


def con_romanos(consulta):
    """'grand theft auto 6' -> 'grand theft auto VI' (algunas tiendas solo
    encuentran el juego escrito como en el título). None si no cambia nada."""
    nueva = " ".join(_A_ROMANO.get(p, p) for p in consulta.split())
    return nueva if nueva != consulta else None


def expandir_consulta(consulta):
    """'gta 5' -> 'grand theft auto 5', 're4' -> 'resident evil 4'. Devuelve la
    consulta tal cual si no hay nada que expandir."""
    if re.match(r"spider\s+man\b", consulta.strip(), re.I):
        consulta = "spiderman" + consulta.strip()[len("spider man"):]
    palabras = consulta.strip().split()
    ya = set(normalizar(consulta).split())
    salida = []
    for i, p in enumerate(palabras):
        clave_ = re.sub(r"[^a-z0-9]", "", p.lower())
        m = re.fullmatch(r"([a-z]+)(\d+)", clave_)  # 're4', 'gta5', 'fh5'
        # No expandir si lo buscado ya trae el nombre completo ("Marvel's Spider-Man").
        if i > 0 and clave_ in NUMEROS_ES:  # 'the witcher tres' -> 'the witcher 3'
            salida.append(NUMEROS_ES[clave_])
        elif clave_ in ALIAS and normalizar(ALIAS[clave_]).split()[0] in ya - {clave_}:
            salida.append(p)
        elif clave_ in ALIAS and (clave_ not in ("re", "ac", "mk", "ff", "kh") or i == 0):
            salida.append(ALIAS[clave_])
        elif m and m.group(1) in ALIAS and clave_ not in ALIAS:
            salida.append(f"{ALIAS[m.group(1)]} {m.group(2)}")
        else:
            salida.append(p)
    return " ".join(salida)


EDICIONES = (
    "edicion", "edition", "deluxe", "definitive", "definitiva", "complete",
    "completa", "goty", "game of the year", "remastered", "ultimate", "standard",
    "estandar", "gold", "premium", "for windows", "para windows", "windows",
    "nintendo switch", "switch 2", "solo pc",
)


# Palabras que describen una edición (no son parte del nombre del juego)
PALABRAS_EDICION = {
    "edition", "edicion", "deluxe", "digital", "ultimate", "complete", "completa", "standard", "estandar",
    "gold", "premium", "definitive", "definitiva", "anniversary", "aniversario", "special", "especial",
    "royal", "legendary", "launch", "lanzamiento", "collector", "collectors", "coleccionista", "cut",
    "director", "directors", "goty", "year", "game", "of", "the", "enhanced", "remastered", "bundle",
    "for", "para",
}


def _sacar_descriptores(palabras):
    """['the','ivalice','chronicles','deluxe','edition'] -> ['the','ivalice','chronicles'];
    ['refantazio','atlus','35th','anniversary','edition'] -> ['refantazio']."""
    palabras = list(palabras)
    sacadas_numero = False
    sacadas = 0
    plataformas = {"nintendo", "switch", "xbox", "series", "one", "windows", "pc", "ps4", "ps5"}
    while palabras:
        ultima = re.sub(r"[™®]", "", palabras[-1].lower())
        if ultima == "2" and len(palabras) > 1 and palabras[-2].lower().startswith("switch"):
            palabras.pop()  # 'Nintendo Switch 2 Edition'
        elif ultima in PALABRAS_EDICION or ultima in plataformas or (ultima == "plus" and sacadas):
            palabras.pop()  # 'Premium Plus Edition': 'plus' cuenta solo pegado a la edición
            sacadas += 1
        elif re.search(r"\d", ultima) and re.search(r"(st|nd|rd|th)$", ultima):
            sacadas_numero = True  # '35th'
            palabras.pop()
        else:
            break
    if sacadas_numero and len(palabras) > 1:  # 'Atlus 35th Anniversary': también la marca
        palabras.pop()
    return palabras


_SEPARADOR = re.compile(r"\s*(?:[:\u2013\u2014]|\s-\s)\s*")


def sin_edicion(titulo):
    """Saca la edición y la plataforma del final, de a una parte por vez:
    'Hollow Knight: Edición Corazón Vacío' -> 'Hollow Knight'
    'Clive Barker's Hellraiser: Revival - Deluxe Edition (Switch 2)'
        -> 'Clive Barker's Hellraiser: Revival'."""
    t = titulo.strip()
    while True:
        antes = t
        # '(Switch 2)', '(solo PC)', '(PC)' al final
        m = re.search(r"\s*\(([^()]*)\)\s*$", t)
        if m and (any(e in normalizar(m.group(1)) for e in EDICIONES) or normalizar(m.group(1)) == "pc"):
            t = t[:m.start()]
        # ': Edición X', ' - Deluxe Edition', ' – Nintendo Switch 2 Edition' (la última parte)
        partes = _SEPARADOR.split(t)
        if len(partes) > 1 and any(e in normalizar(partes[-1]) for e in EDICIONES):
            ultimo = list(_SEPARADOR.finditer(t))[-1]
            parte = partes[-1]
            # 'The Ivalice Chronicles Deluxe Edition': sacar solo las palabras de la
            # edición y conservar el subtítulo real ('The Ivalice Chronicles').
            # cada palabra original con su versión normalizada (los símbolos como '&' no cuentan)
            tokens = [(o, normalizar(o)) for o in parte.split() if normalizar(o)]
            sin_tildes = [n for _, n in tokens]
            quedan = _sacar_descriptores(sin_tildes)
            empieza_con_edicion = any(normalizar(parte).startswith(e) for e in EDICIONES)
            if quedan and not empieza_con_edicion and len(quedan) < len(sin_tildes):
                t = t[:ultimo.end()] + " ".join(o for o, _ in tokens[:len(quedan)])
            else:
                t = t[:ultimo.start()]
        if t == antes or not t:
            return t or titulo


IDIOMAS = ("language", "idioma", "spanish", "english", "german", "french", "italian",
           "portuguese", "japanese", "korean", "chinese", "russian", "polish")


def clave(titulo):
    """Nombre base del juego, sin edición ni plataforma.
    'Red Dead Redemption 2: Edición Definitiva' -> 'red dead redemption 2'."""
    t = normalizar(sin_edicion(titulo))
    t = re.sub(r"^(edicion \w+|version) de ", "", t)  # 'Edición definitiva de X', 'Versión de X'
    # 'Premium Plus Edition de X' (así nombra Xbox en español): solo si todo lo de antes es edición
    m = re.match(r"^((?:\w+ ){0,3}(?:edition|edicion))(?: \w+)? de ", t)
    if m and all(w in PALABRAS_EDICION or w == "plus" for w in m.group(1).split()):
        t = t[m.end():]
    t = re.sub(r"\s+para xbox (one|series x s|series)$", "", t)
    t = re.sub(r"(\s+(para|for) (windows|pc|xbox)\b.*)$", "", t)
    if re.search(r"\b(edition|edicion)\b", t):  # 'X Digital Deluxe Edition' (sin separador)
        palabras = t.split()
        quedan = _sacar_descriptores(palabras)
        if len(palabras) - len(quedan) <= 1:  # 'ELDEN RING Tarnished Edition': una palabra suelta antes de 'Edition'
            quedan = re.sub(r"(\s+\w+)?\s+(edition|edicion)$", "", t).split()
        t = " ".join(quedan) or t
    t = re.sub(r"\s+edicion \w+$", "", t)  # 'X Edición Deluxe'
    return t.strip() or normalizar(titulo)


def es_extra_por_nombre(titulo, confirmado_juego=False):
    t = " " + normalizar(titulo) + " "
    palabras = EXTRA_FUERTES + IDIOMAS if confirmado_juego else PALABRAS_EXTRA + IDIOMAS
    return any(f" {p} " in t for p in palabras)


def puntaje(consulta, item):
    """Qué tan parecido es un resultado a lo que se buscó (más alto = mejor).
    Se compara lo buscado tal cual y también sin la edición, porque los
    resultados se comparan sin la edición ('X: Complete Edition' -> 'x')."""
    return max(_puntaje(normalizar(consulta), item), _puntaje(clave(consulta), item))


def _puntaje(q, item):
    t = item["clave"]
    if not q or not t:
        return 0.0
    s = SequenceMatcher(None, q, t).ratio()
    if t == q:
        s += 1.0
    elif set(q.split()) <= set(t.split()):  # 'silksong' en 'hollow knight silksong'
        s += 0.55 + (0.1 if t.startswith(q) else 0)
    elif q in t:
        s += 0.15
    if item["tipo"] == "extra":
        s -= 0.6
    elif item["tipo"] == "edicion":
        s -= 0.02  # a igual nombre, primero el juego base
    return round(s, 3)


def preparar(consulta, items, tipo_origen=None):
    """Completa clave, tipo y puntaje de cada resultado y los ordena."""
    for it in items:
        it["clave"] = clave(it["titulo"])
        tipo = it.pop("_tipo", None) or "juego"
        confirmado = it.pop("_es_juego", False)  # la tienda confirma que es un juego
        if tipo != "extra" and es_extra_por_nombre(it["titulo"], confirmado):
            tipo = "extra"
        if tipo == "juego" and it["clave"] != normalizar(it["titulo"]):
            tipo = "edicion"
        it["tipo"] = tipo
        it["puntaje"] = puntaje(consulta, it)
    items.sort(key=lambda it: it["puntaje"], reverse=True)
    return items


PUNTAJE_MINIMO = 0.75  # por debajo, el resultado probablemente es otro juego


def resultado_tienda(tienda, items=None, error=None, aviso=None, buscar_url=None, acepta_global=False):
    items = items or []
    return {
        "tienda": tienda,
        "ok": error is None,
        "error": error,
        "aviso": aviso,
        "resultados": items,
        "coincide": bool(items) and items[0].get("puntaje", 1) >= PUNTAJE_MINIMO,
        "buscar_url": buscar_url,
        # Tiendas que aceptan tarjeta Global (emitida afuera): sin IVA ni IIBB.
        "acepta_global": acepta_global,
    }


def describir_error(e):
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (403, 429):
            return "La tienda está limitando las consultas: probá de nuevo en un rato"
        return f"La tienda respondió con error {e.code}"
    if isinstance(e, urllib.error.URLError):
        return "No se pudo conectar con la tienda"
    if isinstance(e, TimeoutError):
        return "La tienda tardó demasiado en responder"
    if isinstance(e, RuntimeError):
        return f"{e}: probá de nuevo en un rato"
    return f"Error inesperado: {type(e).__name__}"


# --------------------------------------------------------------------------
# Steam
# --------------------------------------------------------------------------

# ---- Portadas ----
def portada_steam(appid):
    u = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/header.jpg"
    return u, u  # (banner, miniatura)


def portada_xbox(prod):
    imgs = {}
    for im in (prod.get("LocalizedProperties") or [{}])[0].get("Images") or []:
        imgs.setdefault(im.get("ImagePurpose"), "https:" + im["Uri"] if im.get("Uri", "").startswith("//") else im.get("Uri"))
    banner = imgs.get("TitledHeroArt") or imgs.get("SuperHeroArt") or imgs.get("BoxArt") or imgs.get("Poster")
    mini = imgs.get("BoxArt") or imgs.get("FeaturePromotionalSquareArt") or imgs.get("Poster") or banner
    return (banner + "?w=800" if banner else None), (mini + "?w=240&h=240" if mini else None)


def portada_nintendo(hit):
    img, cuadrada = hit.get("productImage"), hit.get("productImageSquare")
    banner = f"https://assets.nintendo.com/image/upload/ar_16:9,c_fill,w_800/f_auto/q_auto/{img}" if img else None
    if cuadrada and not cuadrada.startswith("http"):
        cuadrada = f"https://assets.nintendo.com/image/upload/c_fill,w_240,h_240/f_auto/q_auto/{cuadrada}"
    mini = cuadrada or (f"https://assets.nintendo.com/image/upload/c_fill,w_240,h_240/f_auto/q_auto/{img}" if img else None)
    return banner, mini


def _steam_tipo(appid):
    """'game', 'dlc', 'music', 'demo'... (o None si no se pudo saber)."""
    def traer():
        try:
            d = http_json(f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=basic")
            info = d.get(str(appid)) or {}
            return (info.get("data") or {}).get("type") if info.get("success") else None
        except Exception:
            return None
    return cacheado(("steam_tipo", appid), traer, ttl=7 * 24 * 3600)


def buscar_steam(consulta, pais):
    # Steam toma ' - ' como "excluir esta palabra": 'Movierooms - Cinema Management' no encontraba nada.
    termino = re.sub(r"\s+[-–—]+\s+|[™®©:]", " ", consulta).strip()
    url = "https://store.steampowered.com/api/storesearch/?" + urllib.parse.urlencode(
        {"term": termino, "cc": pais, "l": "spanish"}
    )
    datos = http_json(url)
    items = []
    for it in datos.get("items", []):
        if it.get("type") != "app":
            continue
        if re.search(r"hentai|\b18\+|nsfw|uncensored|brothel|lewd", (it.get("name") or "").lower()):
            continue  # contenido adulto que aparece al buscar palabras comunes
        precio = it.get("price")
        if precio:
            final = precio.get("final", 0) / 100
            inicial = precio.get("initial", 0) / 100
            moneda = precio.get("currency", "")
        else:
            final = inicial = 0.0
            moneda = ""
        items.append({
            "titulo": it.get("name", ""),
            "precio": final,
            "precio_original": inicial if inicial > final else None,
            "moneda": moneda,
            "gratis": not precio,
            "url": f"https://store.steampowered.com/app/{it.get('id')}/",
            "imagen": portada_steam(it.get("id"))[0], "mini": portada_steam(it.get("id"))[1],
            "_id": it.get("id"),
        })
    # Steam no dice en la búsqueda si algo es juego o DLC: se consulta aparte, todo
    # junto en una sola llamada (tipo 0 = juego; 1 = demo, 4 = DLC, 11 = banda sonora...).
    detalles = cacheado(("steam_tipos", tuple(sorted(it["_id"] for it in items))),
                        lambda: _steam_items([it["_id"] for it in items], pais), ttl=24 * 3600) if items else {}
    for it in items:
        d = detalles.get(it.pop("_id", None))
        if d is not None and d.get("tipo") not in (0, None):
            it["_tipo"] = "extra"
        if d and d.get("imagen"):
            it["imagen"] = it["mini"] = d["imagen"]
        if d and d.get("preventa") and not it["gratis"]:
            it["preventa"] = True
        if d and d.get("termina") and it.get("precio_original"):
            it["termina"] = d["termina"]
    return resultado_tienda(
        "Steam", preparar(consulta, items)[:10],
        buscar_url="https://store.steampowered.com/search/?term=" + urllib.parse.quote(consulta),
    )


# --------------------------------------------------------------------------
# Xbox (Microsoft Store)
# --------------------------------------------------------------------------

def _xbox_ids_autosuggest(consulta, pais, locale):
    url = "https://displaycatalog.mp.microsoft.com/v7.0/productFamilies/autosuggest?" + \
        urllib.parse.urlencode({
            "market": pais, "languages": locale, "query": consulta,
            "productFamilyNames": "Games", "topProducts": 10,
        })
    ids = []
    for grupo in http_json(url).get("Results", []):
        for p in grupo.get("Products", []):
            if p.get("Type") == "Game":
                ids.append(p["ProductId"])
    return ids


def _xbox_ids_storeedge(consulta, pais, locale, familia="Windows.Xbox"):
    url = "https://storeedgefd.dsx.mp.microsoft.com/v9.0/search?" + urllib.parse.urlencode({
        "market": pais, "locale": locale, "query": consulta,
        "deviceFamily": familia,
    })
    datos = http_json(url)
    ids = []
    for r in (datos.get("Payload") or {}).get("SearchResults", [])[:10]:
        if r.get("ProductFamilyName", "Games") == "Games":
            ids.append(r["ProductId"])
    return ids


def _xbox_precio(producto):
    """Precio de compra real (ignora las entradas de Game Pass, que valen 0)."""
    for dsa in producto.get("DisplaySkuAvailabilities", []):
        for a in dsa.get("Availabilities", []):
            if "Purchase" not in a.get("Actions", []):
                continue
            if a.get("Remediations"):  # "Upsell": incluido con Game Pass
                continue
            p = (a.get("OrderManagementData") or {}).get("Price")
            if p:
                fin = ((a.get("Conditions") or {}).get("EndDate") or "")[:19]
                # fin de la oferta (la fecha 9998 = sin fin)
                return dict(p, _fin=fin + "Z" if fin and not fin.startswith("9") else None)
        break  # solo el primer SKU (el juego base)
    return None


def _xbox_preventa(producto):
    for dsa in producto.get("DisplaySkuAvailabilities", [])[:1]:
        return bool(((dsa.get("Sku") or {}).get("Properties") or {}).get("IsPreOrder"))
    return False


def _xbox_plataformas(producto):
    plat = set()
    for dsa in producto.get("DisplaySkuAvailabilities", [])[:1]:
        for a in dsa.get("Availabilities", []):
            for c in ((a.get("Conditions") or {}).get("ClientConditions") or {}).get("AllowedPlatforms", []):
                plat.add(c.get("PlatformName"))
    return plat


def buscar_xbox(consulta, pais):
    locale = PAISES.get(pais, {}).get("locale", "es-AR")
    buscar_url = f"https://www.xbox.com/{locale}/search/results/games?q=" + urllib.parse.quote(consulta)
    busquedas = [
        lambda: _xbox_ids_storeedge(consulta, pais, locale, "Windows.Xbox"),
        lambda: _xbox_ids_storeedge(consulta, pais, locale, "Windows.Desktop"),
        lambda: _xbox_ids_autosuggest(consulta, pais, locale),
    ]
    romanos = con_romanos(consulta)
    if romanos:  # 'GTA 6' solo aparece buscando 'Grand Theft Auto VI'
        busquedas.insert(0, lambda: _xbox_ids_autosuggest(romanos, pais, locale))
    ids, errores = [], []
    # Las búsquedas de Microsoft devuelven cosas distintas: se combinan.
    for futuro in [_pool_sub.submit(b) for b in busquedas]:
        try:
            for i in futuro.result():
                if i not in ids:
                    ids.append(i)
        except Exception as e:  # una puede fallar y las otras no
            errores.append(describir_error(e))
    if not ids:
        if errores:
            return resultado_tienda("Xbox", error=errores[0], buscar_url=buscar_url)
        return resultado_tienda("Xbox", buscar_url=buscar_url)

    url = "https://displaycatalog.mp.microsoft.com/v7.0/products?" + urllib.parse.urlencode({
        "bigIds": ",".join(ids[:30]), "market": pais, "languages": locale,
    })
    items = []
    for prod in http_json(url).get("Products", []):
        if prod.get("ProductKind") != "Game":
            continue
        precio = _xbox_precio(prod)
        if not precio:
            continue
        titulo = (prod.get("LocalizedProperties") or [{}])[0].get("ProductTitle", "")
        lista = float(precio.get("ListPrice") or 0)
        msrp = float(precio.get("MSRP") or 0)
        plat = _xbox_plataformas(prod)
        solo_pc = "Windows.Xbox" not in plat and "Windows.Desktop" in plat
        items.append({
            "titulo": titulo + (" (solo PC)" if solo_pc else ""),
            "imagen": portada_xbox(prod)[0], "mini": portada_xbox(prod)[1],
            "_es_juego": True,  # Microsoft dice que es un juego (ProductKind = Game), aunque se llame "Lote"
            "precio": lista,
            "precio_original": msrp if msrp > lista else None,
            "moneda": precio.get("CurrencyCode", ""),
            "gratis": lista == 0,
            "url": f"https://www.xbox.com/{locale}/games/store/x/{prod['ProductId']}",
            **({"preventa": True} if _xbox_preventa(prod) else {}),
            **({"termina": precio["_fin"]} if msrp > lista and precio.get("_fin") and not _xbox_preventa(prod) else {}),
        })
    items = preparar(consulta, items)
    # A igual parecido, preferir los que se juegan en consola.
    items.sort(key=lambda it: (it["puntaje"] - (0.05 if "(solo PC)" in it["titulo"] else 0)), reverse=True)
    return resultado_tienda("Xbox", items[:10], buscar_url=buscar_url)


# --------------------------------------------------------------------------
# Nintendo eShop
# --------------------------------------------------------------------------

def _nintendo_buscar(consulta):
    url = f"https://{ALGOLIA_APP.lower()}-dsn.algolia.net/1/indexes/*/queries"
    datos = http_json(
        url,
        data={"requests": [{
            "indexName": "store_game_en_us",
            "query": consulta,
            "params": "hitsPerPage=40",
        }]},
        headers={"x-algolia-application-id": ALGOLIA_APP, "x-algolia-api-key": ALGOLIA_KEY},
    )
    juegos = []
    for h in datos["results"][0].get("hits", []):
        nsuid = str(h.get("nsuid") or "")
        if not nsuid.isdigit() or h.get("topLevelCategoryCode") not in (None, "GAMES"):
            continue  # sin precio en la eShop (p. ej. juegos de celular)
        if "upgrade pack" in (h.get("title") or "").lower():
            continue  # mejoras gratis/pagas para Switch 2, no el juego
        plataforma = "Switch 2" if h.get("platformCode") == "NINTENDO_SWITCH_2" else "Switch"
        titulo = re.sub(r"\s+", " ", h.get("title", "")).strip()
        if plataforma == "Switch 2" and "switch 2" not in titulo.lower():
            titulo += " (Switch 2)"
        dlc = h.get("dlcType")  # None = juego, 'ROM Bundle' = edición completa, otro = DLC
        juegos.append({
            "nsuid": nsuid,
            "titulo": titulo,
            "imagen": portada_nintendo(h)[0], "mini": portada_nintendo(h)[1],
            "url": "https://www.nintendo.com" + (h.get("url") or ""),
            "_tipo": "extra" if dlc and dlc != "ROM Bundle" else None,
        })
    return juegos


def _nintendo_precios(nsuids, pais):
    url = "https://api.ec.nintendo.com/v1/price?" + urllib.parse.urlencode({
        "country": pais, "lang": "es" if pais != "US" else "en", "ids": ",".join(nsuids),
    })
    precios = {}
    for p in http_json(url).get("prices", []):
        # "preorder" = preventa (todavía no salió, pero ya se puede comprar)
        if p.get("sales_status") not in ("onsale", "preorder") or "regular_price" not in p:
            continue
        regular = float(p["regular_price"]["raw_value"])
        oferta = p.get("discount_price")
        precios[str(p["title_id"])] = {
            "precio": float(oferta["raw_value"]) if oferta else regular,
            "precio_original": regular if oferta else None,
            "moneda": p["regular_price"].get("currency", ""),
            "termina": (oferta or {}).get("end_datetime"),  # cuándo termina la oferta
            "empieza": (oferta or {}).get("start_datetime"),  # cuándo empezó (solo Nintendo lo informa)
            **({"preventa": True} if p.get("sales_status") == "preorder" else {}),
        }
    return precios


# Nintendo bloquea (error 403) si se le piden muchos precios seguidos. Por eso:
# memoria de precios (2-3 horas; hasta 24 h si Nintendo está bloqueando), una consulta
# por vez con pausa entre cada una, y si bloquea se espera 30 minutos antes de insistir.
_precios_nin = {}  # (región, nsuid) -> (cuándo, datos o None si no está a la venta)
_nin_lock = threading.Lock()
_nin_estado = {"ultima": 0.0, "bloqueado_hasta": 0.0}


def nintendo_precios(nsuids, pais, frescura=2 * 3600):
    ahora = time.time()
    faltan = [n for n in nsuids if ahora - _precios_nin.get((pais, n), (0, None))[0] > frescura]
    error = None
    for i in range(0, len(faltan), 50):
        if time.time() < _nin_estado["bloqueado_hasta"]:
            error = error or RuntimeError("Nintendo está limitando las consultas")
            break
        tanda = faltan[i:i + 50]
        try:
            with _nin_lock:
                espera = 1.0 - (time.time() - _nin_estado["ultima"])
                if espera > 0:
                    time.sleep(espera)
                try:
                    precios = _nintendo_precios(tanda, pais)
                finally:
                    _nin_estado["ultima"] = time.time()
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                _nin_estado["bloqueado_hasta"] = time.time() + 30 * 60
                print(f"[nintendo] bloqueo {e.code}: pausa de 30 minutos", file=sys.stderr)
            error = e
            break
        except Exception as e:
            error = e
            break
        cuando = time.time()
        for n in tanda:
            _precios_nin[(pais, n)] = (cuando, precios.get(n))
    salida = {}
    for n in nsuids:
        cuando, datos = _precios_nin.get((pais, n), (0, None))
        if datos and ahora - cuando < 24 * 3600:
            salida[n] = datos
    if error and not salida and not any((pais, n) in _precios_nin for n in nsuids):
        raise error  # no hay nada guardado para mostrar
    if len(_precios_nin) > 20000:  # limpieza simple
        for k in sorted(_precios_nin, key=lambda k: _precios_nin[k][0])[:5000]:
            _precios_nin.pop(k, None)
    return salida


def buscar_nintendo(consulta, pais):
    juegos = preparar(consulta, _nintendo_buscar(consulta))[:40]
    if not juegos:
        return [resultado_tienda("Nintendo eShop")]
    nsuids = [j["nsuid"] for j in juegos][:50]

    salida = []
    paises = [pais]
    if pais in NINTENDO_REFERENCIA_US:
        paises = [pais, "US"]  # primero la región local, después EE.UU.
    for p in paises:
        try:
            precios = nintendo_precios(nsuids, p, frescura=30 * 60)
        except Exception as e:
            salida.append(resultado_tienda("Nintendo eShop" if len(paises) == 1 else f"Nintendo eShop ({p})", error=describir_error(e)))
            continue
        items = []
        for j in juegos:
            if j["nsuid"] in precios:
                pr = precios[j["nsuid"]]
                items.append({
                    "titulo": j["titulo"], "url": j["url"], "puntaje": j["puntaje"],
                    "imagen": j.get("imagen"), "mini": j.get("mini"),
                    "clave": j["clave"], "tipo": j["tipo"],
                    "gratis": pr["precio"] == 0, **pr,
                })
        nombre = "Nintendo eShop"
        aviso = None
        if len(paises) > 1:
            nombre = "Nintendo eShop " + ("EE.UU." if p == "US" else PAISES[p]["nombre"])
            if p == "US":
                aviso = "Necesitás una cuenta de Nintendo de EE.UU. Acepta tarjeta Global (sin IVA ni IIBB)."
        salida.append(resultado_tienda(
            nombre, items, aviso=aviso,
            buscar_url="https://www.nintendo.com/us/search/#q=" + urllib.parse.quote(consulta),
            acepta_global=(p == "US" and pais == "AR"),
        ))
    return salida


# --------------------------------------------------------------------------
# Cotización del dólar (Argentina)
# --------------------------------------------------------------------------

# Con tarjeta argentina, las compras en dólares se convierten al dólar oficial.
# El "dólar tarjeta" (oficial + 30% de Ganancias) NO aplica a videojuegos desde
# abril de 2025 (RG ARCA 5677), así que no se usa por defecto.
# "cripto" se usa como aproximación de la cotización de las billeteras con
# tarjeta Global (emitida afuera), que cada una fija a su manera.
TIPOS_DOLAR = {"oficial": "Oficial", "bolsa": "MEP", "cripto": "Cripto"}


def cotizacion_dolar():
    def traer():
        datos = http_json("https://dolarapi.com/v1/dolares")
        salida = {}
        for d in datos:
            casa = d.get("casa")
            if casa in TIPOS_DOLAR and d.get("venta"):
                salida[casa] = {
                    "nombre": TIPOS_DOLAR[casa],
                    "venta": d["venta"],
                    "actualizado": d.get("fechaActualizacion"),
                }
        return salida
    return cacheado("dolar", traer, ttl=30 * 60)


# --------------------------------------------------------------------------
# Mega descuentos
# --------------------------------------------------------------------------

# Géneros comunes a las tres tiendas (cada una los nombra distinto).
GENEROS = {
    "Acción": ("accion", "action"),
    "Aventura": ("aventura", "adventure"),
    "Rol": ("rol", "role playing", "rpg", "jrpg"),
    "Estrategia": ("estrategia", "strategy"),
    "Disparos": ("disparos", "shooter", "shooting", "fps"),
    "Deportes": ("deportes", "sports"),
    "Carreras": ("carreras", "racing", "conduccion"),
    "Lucha": ("lucha", "fighting"),
    "Plataformas": ("plataformas", "platformer"),
    "Terror": ("terror", "horror"),
    "Puzles": ("puzles", "puzzle"),
    "Simulación": ("simulacion", "simulation"),
    "Indie": ("indie",),
    "Familiar": ("family", "familiar", "party", "fiesta", "kids"),
}


def generos_de(etiquetas):
    salida = []
    for genero, claves in GENEROS.items():
        for e in etiquetas:
            t = " " + normalizar(e) + " "
            if any(f" {c} " in t for c in claves):
                salida.append(genero)
                break
    return salida


def _etiquetas_steam():
    """{id de etiqueta de Steam: nombre}, para saber el género de cada juego."""
    def traer():
        return {d["tagid"]: d["name"] for d in http_json("https://store.steampowered.com/tagdata/populartags/spanish")}
    return cacheado("etiquetas_steam", traer, ttl=24 * 3600)


def _popularidad(items, clave, mayor_es_mejor=False):
    """Pone en cada item 'pop' entre 0 (el más popular de su tienda) y 1."""
    orden = sorted(items, key=lambda i: i.get(clave) or 0, reverse=mayor_es_mejor)
    for n, i in enumerate(orden):
        i["pop"] = round(n / max(1, len(orden) - 1), 3)
        i.pop(clave, None)


def _steam_header(assets):
    """La portada real (los juegos nuevos la tienen en una carpeta con código, no en /header.jpg)."""
    formato, archivo = assets.get("asset_url_format"), assets.get("header")
    if not (formato and archivo):
        return None
    return "https://shared.akamai.steamstatic.com/store_item_assets/" + formato.replace("${FILENAME}", archivo)


def _steam_items(appids, pais):
    """Nombre, precio, descuento, fin de la oferta y etiquetas de muchos juegos de
    Steam de una sola vez (de a 50)."""
    salida = {}
    appids = list(dict.fromkeys(int(a) for a in appids))
    for k in range(0, len(appids), 50):
        entrada = {"ids": [{"appid": a} for a in appids[k:k + 50]],
                   "context": {"language": "spanish", "country_code": pais},
                   "data_request": {"include_basic_info": True, "include_tag_count": 8, "include_assets": True,
                                    "include_release": True}}
        url = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?" + urllib.parse.urlencode(
            {"input_json": json.dumps(entrada)})
        try:
            items = http_json(url).get("response", {}).get("store_items", [])
        except Exception as e:
            print(f"[steam items] {type(e).__name__}: {e}", file=sys.stderr)
            continue
        for it in items:
            op = it.get("best_purchase_option") or {}
            fin = max([d.get("discount_end_date") or 0 for d in op.get("active_discounts") or []] or [0])
            salida[it.get("appid") or it.get("id")] = {
                "nombre": it.get("name"), "tipo": it.get("type"),
                "final": int(op["final_price_in_cents"]) / 100 if op.get("final_price_in_cents") else None,
                "original": int(op["original_price_in_cents"]) / 100 if op.get("original_price_in_cents") else None,
                "pct": op.get("discount_pct") or 0,
                "termina": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(fin)) if fin else None,
                "tags": it.get("tagids") or [],
                "imagen": _steam_header(it.get("assets") or {}),
                # "próximamente" pero con precio = preventa
                "preventa": bool((it.get("release") or {}).get("is_coming_soon") and op.get("final_price_in_cents")),
            }
    return salida


def _limpiar_evento(nombre):
    """'astragon Publisher Sale 2026 – Save Big on...' -> 'astragon Publisher Sale'."""
    n = re.split(r"\s+[–—-]\s+|!|\|", nombre or "")[0].strip()
    n = re.sub(r"\s+20\d\d\b", "", n).strip(" :")
    return n[:48]


def _eventos_steam(pais):
    """Eventos de ofertas que Steam destaca en su portada (ofertas de editor, de
    franquicia, de entre semana, grandes rebajas...): [(nombre, appids)]."""
    destacados = http_json(f"https://store.steampowered.com/api/featuredcategories?cc={pais}&l=spanish")
    urls = []
    for v in destacados.values():
        if isinstance(v, dict) and v.get("id") == "cat_spotlight":
            for it in v.get("items") or []:
                if "/sale/" in (it.get("url") or "") and it["url"] not in urls:
                    urls.append(it["url"])

    def leer(url):
        try:
            pagina = http_texto(url.split("?")[0] + f"?cc={pais}&l=spanish")
            m = re.search(r'data-partnereventstore="([^"]*)"', pagina)
            ev = json.loads(html.unescape(m.group(1)))
            ev = ev[0] if isinstance(ev, list) else ev
            datos = json.loads(ev.get("jsondata") or "{}")
            apps = [c["id"] for sec in datos.get("sale_sections", []) for c in sec.get("capsules") or []
                    if c.get("type") in ("game", "app") and c.get("id")]
            return _limpiar_evento(ev.get("event_name")), list(dict.fromkeys(apps))[:80]
        except Exception as e:
            print(f"[evento steam] {url}: {type(e).__name__}: {e}", file=sys.stderr)
            return None
    return [e for e in _pool_sub.map(leer, urls[:8]) if e and e[1]]


def _descuentos_steam(pais):
    """Los más vendidos de Steam que están en oferta (solo juegos)."""
    url = "https://store.steampowered.com/search/results/?" + urllib.parse.urlencode({
        "specials": 1, "filter": "topsellers", "category1": 998, "cc": pais,
        "l": "spanish", "infinite": 1, "count": 100,
    })
    h = http_json(url).get("results_html", "")
    try:
        etiquetas = _etiquetas_steam()
    except Exception:
        etiquetas = {}
    items = []
    for fila in h.split('<a href="')[1:]:
        appid = re.search(r'data-ds-appid="(\d+)"', fila)
        titulo = re.search(r'<span class="title">(.*?)</span>', fila, re.S)
        desc = re.search(r'data-discount="(\d+)"', fila)
        final = re.search(r'data-price-final="(\d+)"', fila)
        if not (appid and titulo and desc and final) or int(desc.group(1)) <= 0:
            continue
        pct = int(desc.group(1))
        precio = int(final.group(1)) / 100
        tags = re.search(r'data-ds-tagids="\[([\d,]*)\]"', fila)
        nombres = [etiquetas.get(int(t), "") for t in (tags.group(1).split(",") if tags and tags.group(1) else [])]
        items.append({
            "tienda": "Steam", "titulo": html.unescape(titulo.group(1)).strip(),
            "generos": generos_de(nombres), "_rango": len(items),
            "mini": portada_steam(appid.group(1))[1],
            "precio": precio, "precio_original": round(precio / (1 - pct / 100), 2) if pct < 100 else None,
            "moneda": "USD" if pais == "AR" else "", "descuento": pct,
            "url": f"https://store.steampowered.com/app/{appid.group(1)}/",
        })
    detalles = _steam_items([i["url"].rstrip("/").rsplit("/", 1)[1] for i in items], pais)
    for i in items:
        d = detalles.get(int(i["url"].rstrip("/").rsplit("/", 1)[1])) or {}
        i["termina"] = d.get("termina")
        if d.get("imagen"):
            i["mini"] = d["imagen"]
    _popularidad(items, "_rango")  # vienen ordenados por más vendidos
    return items


def _descuentos_nintendo(pais, minimo):
    """Ofertas de la eShop (EE.UU. según Algolia) con el precio de cada región."""
    # Se revisan TODAS las ofertas de EE.UU. (~4.000) y después el precio
    # real en Argentina: el porcentaje de acá puede ser distinto (o no estar en oferta).
    url = f"https://{ALGOLIA_APP.lower()}-dsn.algolia.net/1/indexes/*/queries"
    campos = "softwarePublisher,title,nsuid,url,dlcType,platformCode,gameGenreLabels,popularityRank,productImage,productImageSquare"

    # Algolia no deja pasar de 1.000 resultados por consulta: se pide por tramos de porcentaje.
    def tramo(desde, hasta, pag):
        return {"indexName": "store_game_en_us", "query": "", "params": urllib.parse.urlencode({
            "hitsPerPage": 500, "page": pag, "filters": 'topLevelFilters:"Deals"', "attributesToRetrieve": campos,
            "numericFilters": f"price.percentOff>={desde},price.percentOff<{hasta}"})}

    cortes = (0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 101)
    datos = http_json(url, data={"requests": [tramo(a, b, pag) for a, b in zip(cortes, cortes[1:]) for pag in (0, 1)]},
                      headers={"x-algolia-application-id": ALGOLIA_APP, "x-algolia-api-key": ALGOLIA_KEY})
    hits = [h for r in datos["results"] for h in r.get("hits", [])]
    juegos = {}
    for h_ in hits:
        nsuid = str(h_.get("nsuid") or "")
        if not nsuid.isdigit() or (h_.get("dlcType") and h_.get("dlcType") != "ROM Bundle"):
            continue
        titulo = re.sub(r"\s+", " ", h_.get("title", "")).strip()
        if "upgrade pack" in titulo.lower():
            continue  # mejora para quien ya tiene el juego, no es el juego
        if h_.get("platformCode") == "NINTENDO_SWITCH_2" and "switch 2" not in titulo.lower():
            titulo += " (Switch 2)"
        juegos[nsuid] = {"titulo": titulo, "url": "https://www.nintendo.com" + (h_.get("url") or ""),
                         "generos": generos_de(h_.get("gameGenreLabels") or []),
                         "mini": portada_nintendo(h_)[1],
                         "_rango": h_.get("popularityRank") or 99999,
                         "de_nintendo": "nintendo" in (h_.get("softwarePublisher") or "").lower()}
    salida = []
    regiones = [pais, "US"] if pais in NINTENDO_REFERENCIA_US else [pais]
    ids = list(juegos)
    for region in regiones:
        nombre = "Nintendo eShop " + ("EE.UU." if region == "US" else PAISES[region]["nombre"]) if len(regiones) > 1 else "Nintendo eShop"
        try:  # de a 50, una por vez y con memoria de 3 horas (ver nintendo_precios)
            precios = nintendo_precios(ids, region, frescura=3 * 3600)
        except Exception as e:
            print(f"[nintendo ofertas] {type(e).__name__}: {e}", file=sys.stderr)
            precios = {}
        for tanda in [precios]:
            for nsuid, pr in tanda.items():
                if not pr["precio_original"]:
                    continue  # en esta región no está en oferta
                pct = round((1 - pr["precio"] / pr["precio_original"]) * 100)
                salida.append({
                    "tienda": nombre, **juegos[nsuid], "precio": pr["precio"],
                    "precio_original": pr["precio_original"], "moneda": pr["moneda"], "termina": pr.get("termina"),
                    "desde": pr.get("empieza"),
                    "descuento": pct, "acepta_global": region == "US" and pais == "AR",
                })
    _popularidad(salida, "_rango")
    return salida


# Listas públicas del catálogo de Game Pass (consola y PC). Incluyen casi todos
# los juegos de Xbox, Bethesda y Activision, que no están en otras tiendas.
GAMEPASS_LISTAS = ("f6f1f99f-9b49-4ccd-b3bf-4d9767a77f5e", "fdd9e2a7-0fee-49f6-ad69-4354098401ff")


def _xbox_ids_gamepass(pais):
    ids = []
    for lista in GAMEPASS_LISTAS:
        try:
            datos = http_json(f"https://catalog.gamepass.com/sigls/v2?id={lista}&language=es-ar&market={pais}")
            ids.extend(x["id"] for x in datos[1:] if isinstance(x, dict) and "id" in x)
        except Exception as e:
            print(f"[game pass] {type(e).__name__}: {e}", file=sys.stderr)
    return ids


def _descuentos_xbox(titulos, pais):
    """Microsoft no publica una lista de ofertas. Se revisan los precios de:
    - los juegos del catálogo de Game Pass (incluye los exclusivos de Xbox), y
    - los juegos en oferta en otras tiendas (las promos suelen coincidir)."""
    locale = PAISES.get(pais, {}).get("locale", "es-AR")

    def ids_de(titulo):
        try:
            return _xbox_ids_autosuggest(titulo, pais, locale)[:3]
        except Exception:
            return []
    ids = list(dict.fromkeys(_xbox_ids_gamepass(pais)))
    vistos = set(ids)
    for lista in _pool_sub.map(ids_de, titulos):
        for i in lista:
            if i not in vistos:
                vistos.add(i)
                ids.append(i)

    def lote(k):
        url = "https://displaycatalog.mp.microsoft.com/v7.0/products?" + urllib.parse.urlencode({
            "bigIds": ",".join(ids[k:k + 20]), "market": pais, "languages": locale,
        })
        try:
            return http_json(url).get("Products", [])
        except Exception:
            return []
    salida = []
    for productos in _pool_sub.map(lote, range(0, len(ids), 20)):
        sumar_vocabulario((p.get("LocalizedProperties") or [{}])[0].get("ProductTitle", "") for p in productos)
        for prod in productos:
            if prod.get("ProductKind") != "Game":
                continue
            pr = _xbox_precio(prod)
            if not pr:
                continue
            lista_, msrp = float(pr.get("ListPrice") or 0), float(pr.get("MSRP") or 0)
            if lista_ <= 0 or msrp <= lista_:
                continue
            titulo = (prod.get("LocalizedProperties") or [{}])[0].get("ProductTitle", "")
            uso = {u.get("AggregateTimeSpan"): u.get("RatingCount") or 0
                   for u in ((prod.get("MarketProperties") or [{}])[0].get("UsageData") or [])}
            salida.append({
                "tienda": "Xbox", "titulo": titulo, "precio": lista_, "precio_original": msrp,
                # 'Categories' a veces viene vacío y el género está solo en 'Category'
                "mini": portada_xbox(prod)[1],
                "generos": generos_de(((prod.get("Properties") or {}).get("Categories") or [])
                                      + [(prod.get("Properties") or {}).get("Category") or ""]),
                "_rango": uso.get("30Days", 0),
                "moneda": pr.get("CurrencyCode", ""), "descuento": round((1 - lista_ / msrp) * 100),
                "url": f"https://www.xbox.com/{locale}/games/store/x/{prod['ProductId']}",
                **({"termina": pr["_fin"]} if pr.get("_fin") else {}),
            })
    _popularidad(salida, "_rango", mayor_es_mejor=True)  # más calificaciones en 30 días = más jugado
    return salida


# Nombres en castellano de eventos conocidos de xbox.com (los demás se arman con el nombre del canal).
NOMBRES_EVENTOS_XBOX = {
    "blackfriday": "Black Friday", "cybermonday": "Cyber Monday", "publishersale": "Ofertas de editor",
    "ultimategamesale": "Ultimate Game Sale", "springsale": "Ofertas de primavera",
    "summersale": "Ofertas de verano", "holidaysale": "Ofertas de fin de año",
    "countdownsale": "Countdown Sale", "lunarnewyearsale": "Año Nuevo Lunar",
}


def _eventos_xbox(locale):
    """Eventos de ofertas que xbox.com muestra hoy en su página de ofertas
    (Black Friday, ofertas de editor...): [(ruta del canal, nombre)]."""
    try:
        pagina = http_texto(f"https://www.xbox.com/{locale}/promotions/sales/sales-and-specials")
    except Exception as e:
        print(f"[eventos xbox] {type(e).__name__}: {e}", file=sys.stderr)
        return []
    canales = {}
    for c in re.findall(r"DynamicChannel\.([A-Za-z0-9_-]+)", pagina):
        canales.setdefault(re.sub(r"[^a-z0-9]", "", c.lower()), f"DynamicChannel.{c}")
    for slug in re.findall(r"/games/browse/([a-z0-9-]+)", pagina):
        canales.setdefault(re.sub(r"[^a-z0-9]", "", slug), slug)
    canales.pop("gamedeals", None)
    titulos = [html.unescape(re.sub(r"<[^>]+>", "", t)).strip() for t in re.findall(r"<h2[^>]*>(.*?)</h2>", pagina, re.S)]
    salida = []
    for clave_, ruta in canales.items():
        nombre = NOMBRES_EVENTOS_XBOX.get(clave_)
        if not nombre and len(canales) == 1 and titulos:  # 'Oferta de Black Friday de XBOX' -> 'Black Friday'
            nombre = re.sub(r"^(ofertas?|rebajas?|promoci[oó]n(es)?) de\s+|\s+de xbox$", "", titulos[0], flags=re.I)
        if not nombre:
            nombre = re.sub(r"(?<=[a-z])(?=[A-Z])|[-_]", " ", ruta.split(".")[-1]).strip().title()
        salida.append((ruta, nombre))
    return salida
XBOX_GENEROS = ("Action & adventure", "Shooter", "Role playing", "Sports", "Racing & flying", "Strategy",
                "Fighting", "Platformer", "Simulation", "Family & kids", "Puzzle & trivia")


def _xbox_pagina(canal, orden, genero, locale):
    """Una página de un canal de ofertas de xbox.com: [(id, datos)] en el orden de la página."""
    q = {"orderby": orden}
    if genero:
        q["Genre"] = genero
    url = f"https://www.xbox.com/{locale}/games/browse/{canal}?" + urllib.parse.urlencode(q)
    try:
        s = http_texto(url)
        m = re.search(r"window\.__PRELOADED_STATE__\s*=\s*(\{.*?\})\s*;\s*\n", s, re.S)
        core = json.loads(m.group(1))["core2"]
    except Exception:
        return []
    resumenes = core.get("products", {}).get("productSummaries", {})
    ids = []
    for v in core.get("channels", {}).get("channelData", {}).values():
        ids += [x.get("productId") for x in (v.get("data") or {}).get("products", [])]
    return [(i.upper(), resumenes[i]) for i in ids if i in resumenes]


def _descuentos_xbox_web(pais):
    """Ofertas publicadas en xbox.com: cada canal ordenado por más populares y por
    mayor descuento, en general y por género (cada página trae 25 juegos)."""
    locale = PAISES.get(pais, {}).get("locale", "es-AR")
    canales = _eventos_xbox(locale) + [("DynamicChannel.GameDeals", None)]
    # Por canal: general por más populares y por mayor descuento, y cada género por mayor descuento
    tareas = [(c, o, None) for c, _ in canales for o in ("MostPopular desc", "DiscountPercentage desc")]
    tareas += [(c, "DiscountPercentage desc", g) for c, _ in canales for g in XBOX_GENEROS]
    eventos = dict(canales)
    items, rango = {}, {}
    for (canal, orden, genero), pagina in zip(tareas, _pool_sub.map(lambda t: _xbox_pagina(*t, locale), tareas)):
        for pos, (pid, x) in enumerate(pagina):
            if orden.startswith("MostPopular"):  # posición en "más populares" = popularidad
                rango[pid] = min(rango.get(pid, 9999), pos + (0 if genero is None else 25))
            if x.get("productKind") != "Game":
                continue
            compra = next((c for c in (x.get("specificPrices") or {}).get("purchaseable") or []
                           if (c.get("eligibilityInfo") or {}).get("eligibility") in (None, "None")  # no solo socios
                           and (c.get("listPrice") or 0) > 0), None)
            if not compra or (compra.get("msrp") or 0) <= compra["listPrice"]:
                continue
            it = items.get(pid)
            if not it:
                caja = ((x.get("images") or {}).get("boxArt") or (x.get("images") or {}).get("poster") or {}).get("url")
                termina = compra.get("endDateUtc")
                try:  # '12/01/2026 07:59:59' -> '2026-12-01T07:59:59Z'
                    mes, dia, resto = termina.split("/", 2)
                    anio, hora = resto.split(" ")
                    termina = f"{anio}-{mes}-{dia}T{hora}Z"
                except Exception:
                    termina = None
                it = items[pid] = {
                    "tienda": "Xbox", "titulo": x.get("title", ""), "precio": float(compra["listPrice"]),
                    "precio_original": float(compra["msrp"]), "moneda": compra.get("currency", ""),
                    "descuento": round((1 - compra["listPrice"] / compra["msrp"]) * 100),
                    "url": f"https://www.xbox.com/{locale}/games/store/x/{pid}",
                    "mini": caja + "?w=240&h=240" if caja else None,
                    "generos": generos_de(x.get("categories") or []), "termina": termina, "eventos": [],
                }
            if eventos.get(canal) and eventos[canal] not in it["eventos"]:
                it["eventos"].append(eventos[canal])
    for pid, it in items.items():
        it["_rango"] = rango.get(pid, 5000)
    return list(items.values())


MINIMO_NINTENDO = 10


def mega_descuentos(pais, minimo=20):
    def traer():
        items, errores = [], []
        for nombre, f in (("Steam", lambda: _descuentos_steam(pais)),
                          ("Nintendo eShop", lambda: _descuentos_nintendo(pais, minimo))):
            try:
                items.extend(f())
            except Exception as e:
                print(f"[descuentos {nombre}] {type(e).__name__}: {e}", file=sys.stderr)
                errores.append(f"{nombre}: {describir_error(e)}")
        # Eventos de Steam (ofertas de editor, de franquicia, grandes rebajas...)
        try:
            eventos_steam = _eventos_steam(pais)
            todos = [a for _, apps in eventos_steam for a in apps]
            detalles = _steam_items(todos, pais) if todos else {}
            etiquetas = _etiquetas_steam()
            por_url = {i["url"]: i for i in items if i["tienda"] == "Steam"}
            for nombre, apps in eventos_steam:
                for a in apps:
                    d = detalles.get(a)
                    if not d or not d["pct"] or not d["final"] or d["tipo"] not in (0, None):
                        continue
                    url = f"https://store.steampowered.com/app/{a}/"
                    it = por_url.get(url)
                    if not it:
                        it = por_url[url] = {
                            "tienda": "Steam", "titulo": d["nombre"], "precio": d["final"],
                            "precio_original": d["original"], "moneda": "USD" if pais == "AR" else "",
                            "descuento": d["pct"], "url": url, "mini": d.get("imagen") or portada_steam(a)[1],
                            "generos": generos_de([etiquetas.get(t, "") for t in d["tags"]]),
                            "termina": d["termina"], "pop": 1.0,
                        }
                        items.append(it)
                    it.setdefault("eventos", [])
                    if nombre not in it["eventos"]:
                        it["eventos"].append(nombre)
        except Exception as e:
            print(f"[eventos steam] {type(e).__name__}: {e}", file=sys.stderr)

        # Xbox: primero las ofertas publicadas en xbox.com; después, como respaldo, el
        # catálogo de Game Pass y los juegos en oferta en otras tiendas.
        xbox = {}
        try:
            for i in _descuentos_xbox_web(pais):
                xbox[i["url"].rsplit("/", 1)[1].upper()] = i
        except Exception as e:
            print(f"[descuentos Xbox web] {type(e).__name__}: {e}", file=sys.stderr)
        try:
            titulos = sorted({re.sub(r"\s*\(Switch 2\)$", "", i["titulo"]) for i in items})
            for i in _descuentos_xbox(titulos, pais):
                pid = i["url"].rsplit("/", 1)[1].upper()
                if pid not in xbox:
                    i["_rango"] = 6000 + i.pop("pop", 1) * 1000  # menos info de popularidad que las de xbox.com
                    xbox[pid] = i
        except Exception as e:
            print(f"[descuentos Xbox] {type(e).__name__}: {e}", file=sys.stderr)
            if not xbox:
                errores.append(f"Xbox: {describir_error(e)}")
        xbox = list(xbox.values())
        _popularidad(xbox, "_rango")
        items.extend(xbox)
        # Nintendo casi nunca baja mucho sus juegos: de esa tienda se muestran desde -10%.
        items = [i for i in items if i["precio"] > 0
                 and i["descuento"] >= (MINIMO_NINTENDO if i["tienda"].startswith("Nintendo") else minimo)]
        for i in items:  # 99,7% se redondea a 100%, pero no es gratis
            i["descuento"] = min(i["descuento"], 99)
        # Sin repetidos (en Xbox la versión de consola y la de PC son productos distintos).
        unicos = {}
        for i in sorted(items, key=lambda i: i["precio"]):
            unicos.setdefault((i["tienda"], normalizar(i["titulo"])), i)
        items = sorted(unicos.values(), key=lambda i: (-i["descuento"], normalizar(i["titulo"])))
        # Resumen de eventos: nombre, en qué tiendas, cuántas ofertas y cuándo termina
        eventos, fechas = {}, {}
        for i in items:
            for e in i.get("eventos") or []:
                ev = eventos.setdefault(e, {"nombre": e, "tiendas": [], "n": 0, "termina": None})
                ev["n"] += 1
                if i["tienda"] not in ev["tiendas"]:
                    ev["tiendas"].append(i["tienda"])
                if i.get("termina"):
                    fechas.setdefault(e, []).append(i["termina"][:10])
        for e, fs in fechas.items():  # la fecha de fin que comparten la mayoría de sus juegos
            eventos[e]["termina"] = max(set(fs), key=fs.count) + "T12:00:00Z"
        return {"pais": pais, "minimo": minimo, "items": items, "errores": errores,
                "eventos": sorted(eventos.values(), key=lambda e: -e["n"])}
    return cacheado(("descuentos", pais, minimo), traer, ttl=60 * 60)


# --------------------------------------------------------------------------
# Búsqueda combinada
# --------------------------------------------------------------------------

_pool = ThreadPoolExecutor(max_workers=12)
_pool_sub = ThreadPoolExecutor(max_workers=16)  # separado para evitar bloqueos


def _seguro(nombre, funcion, *args):
    try:
        # Memoria corta por tienda: la segunda vuelta y búsquedas repetidas no vuelven a preguntar.
        r = cacheado(("tienda", nombre, normalizar(str(args[0])), *args[1:]), lambda: funcion(*args), ttl=30 * 60)
        r = r if isinstance(r, list) else [r]
        return json.loads(json.dumps(r))  # copia, para que la fusión no cambie lo guardado
    except Exception as e:
        print(f"[{nombre}] {type(e).__name__}: {e}", file=sys.stderr)
        return [resultado_tienda(nombre, error=describir_error(e))]


def detectar_juegos(tiendas):
    """Agrupa los resultados de todas las tiendas por juego (clave) y devuelve
    los candidatos ordenados: el primero es el que probablemente se buscó."""
    grupos = {}
    for t in tiendas:
        for it in t["resultados"]:
            if it.get("tipo") == "extra" or it["puntaje"] < PUNTAJE_MINIMO:
                continue
            g = grupos.setdefault(it["clave"], {"clave": it["clave"], "puntaje": 0, "tiendas": set(), "titulos": [],
                                                "pago": False, "imagenes": []})
            if it.get("imagen"):
                # Preferir la portada del juego base antes que la de una edición
                # y la de Xbox o Nintendo antes que la de Steam (algunos juegos nuevos de
                # Steam tienen una imagen provisoria que dice "Header Capsule")
                fuente = 2 if "steamstatic" in it["imagen"] else 0 if "microsoft" in it["imagen"] else 1
                g["imagenes"].append((it.get("tipo") != "juego", fuente, it["imagen"], it.get("mini") or it["imagen"]))
            g["puntaje"] = max(g["puntaje"], it["puntaje"])
            g["pago"] = g["pago"] or it["precio"] > 0
            g["tiendas"].add(t["tienda"])
            g["titulos"].append((it["tipo"] != "juego", len(it["titulo"]), it["titulo"]))
    salida = []
    for g in grupos.values():
        # Nombre para mostrar: el del juego base más corto (sin edición ni plataforma).
        titulo = min(g["titulos"])[2]
        titulo = re.sub(r"\s*\((Switch 2|solo PC)\)$", "", titulo)
        img = min(g["imagenes"]) if g["imagenes"] else (False, 0, None, None)
        salida.append({"clave": g["clave"], "titulo": titulo, "puntaje": g["puntaje"],
                       "n": len(g["tiendas"]), "_pago": g["pago"], "imagen": img[2], "mini": img[3]})
    # Un juego que está en varias tiendas es más probablemente el que se buscó.
    salida.sort(key=lambda g: (g["_pago"], round(g["puntaje"] + 0.2 * (g["n"] - 1), 1), g["n"], g["puntaje"]), reverse=True)
    for g in salida:
        g.pop("_pago")
    return salida[:30]


def sugerencias(texto, pais="AR"):
    """Hasta 8 nombres de juegos para autocompletar mientras se escribe.
    Usa la búsqueda de Nintendo y la de Steam (rápidas y toleran errores) y los
    títulos que la app ya conoce."""
    q = normalizar(texto)
    if len(q) < 2:
        return []

    def nintendo():
        datos = http_json(
            f"https://{ALGOLIA_APP.lower()}-dsn.algolia.net/1/indexes/*/queries",
            data={"requests": [{"indexName": "store_game_en_us", "query": texto,
                                "params": "hitsPerPage=10&attributesToRetrieve=title,dlcType"}]},
            headers={"x-algolia-application-id": ALGOLIA_APP, "x-algolia-api-key": ALGOLIA_KEY})
        return [h["title"] for h in datos["results"][0].get("hits", []) if not h.get("dlcType") or h.get("dlcType") == "ROM Bundle"]

    def steam():
        url = "https://store.steampowered.com/search/suggest?" + urllib.parse.urlencode(
            {"term": texto, "f": "games", "cc": pais, "l": "spanish", "realm": 1})
        return [html.unescape(t) for t in re.findall(r'<div class="match_name">(.*?)</div>', http_texto(url))]

    def traer():
        nombres = []
        for f in (steam, nintendo):
            try:
                nombres += f()
            except Exception:
                pass
        with _vocab_lock:
            conocidos = [t for n, t in _titulos_originales.items() if q in n][:30]
        nombres += conocidos
        vistos, salida = set(), []
        for n in nombres:
            n = re.sub(r"\s*\((Switch 2|solo PC)\)$|[™®]", "", n).strip()
            c = clave(n)
            if not n or c in vistos or es_extra_por_nombre(n):
                continue
            vistos.add(c)
            salida.append(n)
        # Primero los que empiezan con lo escrito, después los que lo contienen
        salida.sort(key=lambda n: (not normalizar(n).startswith(q), q not in normalizar(n), len(n)))
        return salida[:8]
    return cacheado(("sugerir", q, pais), traer, ttl=30 * 60)


def estado_tiendas(pais="AR"):
    """Revisión de salud: prueba cada tienda con un juego que está en las tres
    (Hades), la cotización del dólar y la lista de ofertas. Lo usa la revisión
    diaria de GitHub para avisar por mail si algo dejó de funcionar."""
    resultado, ok = {}, True
    for nombre, f in BUSCADORES.items():
        try:
            r = f("Hades", pais)
            r = r if isinstance(r, list) else [r]
            bien = any(t["ok"] and any(x.get("clave") == "hades" and x.get("precio") is not None
                                       for x in t["resultados"]) for t in r)
            resultado[nombre] = "ok" if bien else "no encontró Hades"
        except Exception as e:
            bien = False
            resultado[nombre] = f"error: {describir_error(e)}"
        ok = ok and bien
    try:
        d = cotizacion_dolar()
        resultado["Dólar"] = "ok" if d.get("oficial", {}).get("venta") else "sin cotización oficial"
    except Exception as e:
        resultado["Dólar"] = f"error: {describir_error(e)}"
    ok = ok and resultado["Dólar"] == "ok"
    try:
        # Si la app recién arrancó, la lista se arma en segundo plano (tarda varios
        # minutos en Render): se espera un rato, pero no se la arma acá, porque la
        # revisión se cortaba por tiempo y mandaba un mail de falla sin motivo.
        limite = time.time() + 120
        ofertas = ofertas_para(pais)
        while ofertas.get("cargando") and time.time() < limite:
            time.sleep(5)
            ofertas = ofertas_para(pais)
        if ofertas.get("cargando"):
            resultado["Ofertas"] = "armando la lista (la app recién arrancó)"
            return {"ok": ok, "detalle": resultado, "hora": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}
        cuenta = {}
        for i in ofertas["items"]:
            cuenta[i["tienda"]] = cuenta.get(i["tienda"], 0) + 1
        for nombre in BUSCADORES:
            n = cuenta.get(nombre, 0)
            resultado[f"Ofertas {nombre}"] = f"ok ({n})" if n else "sin ofertas"
            ok = ok and n > 0
    except Exception as e:
        resultado["Ofertas"] = f"error: {describir_error(e)}"
        ok = False
    return {"ok": ok, "detalle": resultado, "hora": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}


BUSCADORES = {"Steam": buscar_steam, "Xbox": buscar_xbox, "Nintendo eShop": buscar_nintendo}


def fusionar(tiendas, nuevas, consulta):
    """Suma a cada tienda los resultados nuevos (sin repetir) y los vuelve a
    puntuar contra lo que buscó el usuario."""
    for nt in nuevas:
        t = next((t for t in tiendas if t["tienda"] == nt["tienda"]), None)
        if not t or not nt.get("ok"):
            continue
        if not t["ok"]:  # la primera vez falló y ahora respondió
            t.update(ok=True, error=None)
        urls = {r["url"] for r in t["resultados"]}
        for r in nt["resultados"]:
            if r["url"] not in urls:
                urls.add(r["url"])
                t["resultados"].append(r)
        for r in t["resultados"]:
            r["puntaje"] = puntaje(consulta, r)
        t["resultados"].sort(key=lambda r: r["puntaje"], reverse=True)
        t["coincide"] = bool(t["resultados"]) and t["resultados"][0]["puntaje"] >= PUNTAJE_MINIMO


def buscar_todo(consulta, pais, parcial=None):
    """parcial(datos): si se pasa, se llama a medida que responde cada tienda
    (para mostrar resultados antes de que termine la más lenta)."""
    original = consulta
    consulta = expandir_consulta(consulta)

    corregido = [False]

    def hacer():
        nonlocal consulta
        tareas = {_pool.submit(_seguro, nombre, f, consulta, pais): nombre for nombre, f in BUSCADORES.items()}
        listas = {}
        for fut in as_completed(tareas):
            listas[tareas[fut]] = fut.result()
            if parcial and len(listas) < len(BUSCADORES):
                try:
                    vistas = [t for n in BUSCADORES if n in listas for t in listas[n]]
                    esperando = [dict(resultado_tienda(n), ok=False, cargando=True) for n in BUSCADORES if n not in listas]
                    parcial({"consulta": original, "buscado": consulta, "corregido": False, "pais": pais, "parcial": True,
                             "tiendas": vistas + esperando, "juegos": detectar_juegos(vistas)})
                except Exception as e:
                    print(f"[parcial] {type(e).__name__}: {e}", file=sys.stderr)
        tiendas = [t for n in BUSCADORES for t in listas[n]]

        # Errores de tipeo: si nada coincide bien, probar con la búsqueda corregida.
        # Las palabras que aparecen en lo que ya devolvieron las tiendas no se corrigen.
        sumar_vocabulario(r["titulo"] for t in tiendas for r in t["resultados"])
        juegos = detectar_juegos(tiendas)
        mejor_original = juegos[0]["puntaje"] if juegos else 0
        if mejor_original < 1.4:
            corregida = corregir(consulta)
            if corregida != normalizar(consulta):
                nuevas = []
                for lista in _pool.map(lambda n: _seguro(n, BUSCADORES[n], corregida, pais), BUSCADORES):
                    nuevas.extend(lista)
                prueba = json.loads(json.dumps(tiendas))
                fusionar(prueba, nuevas, corregida)
                juegos_corr = detectar_juegos(prueba)
                # Quedarse con la corrección solo si encuentra algo claramente mejor
                if juegos_corr and juegos_corr[0]["puntaje"] > mejor_original + 0.2:
                    tiendas[:] = prueba
                    consulta = corregida
                    corregido[0] = True

        # Segunda vuelta para no perder juegos que la búsqueda de una tienda escondió.
        extra = []  # (tienda, texto a buscar)
        # 1) La secuela más nueva: si aparecen las partes 3, 4 y 5, probar la 6
        #    (Microsoft solo encuentra 'Grand Theft Auto VI' escrito exacto).
        base = normalizar(consulta)
        if not re.search(r"\d", base):
            numeros = [int(m.group(1)) for t in tiendas for r in t["resultados"]
                       for m in [re.match(re.escape(base) + r"\s+(\d+)\b", r.get("clave", ""))] if m]
            if numeros and max(numeros) < 10:
                siguiente = _A_ROMANO.get(str(max(numeros) + 1))
                extra += [(n, f"{consulta} {siguiente}") for n in BUSCADORES]
        # 2) Juegos encontrados en una tienda pero no en otra: buscarlos ahí por su nombre exacto.
        for g in [g for g in detectar_juegos(tiendas) if g["puntaje"] >= 1.2][:4]:
            for t in tiendas:
                if t["ok"] and not any(r.get("clave") == g["clave"] for r in t["resultados"]):
                    nombre = next((n for n in BUSCADORES if t["tienda"].startswith(n)), None)
                    if nombre:
                        extra.append((nombre, g["titulo"]))
        extra = list(dict.fromkeys(extra))[:10]
        if extra:
            for nuevas in _pool.map(lambda e: _seguro(e[0], BUSCADORES[e[0]], e[1], pais), extra):
                fusionar(tiendas, nuevas, consulta)
        sumar_vocabulario(r["titulo"] for t in tiendas for r in t["resultados"])
        return {"consulta": original, "buscado": consulta, "corregido": corregido[0], "pais": pais,
                "tiendas": tiendas, "juegos": detectar_juegos(tiendas)}
    clave_cache = ("buscar", normalizar(consulta), pais)
    resultado = dict(cacheado(clave_cache, hacer), consulta=original)
    # No guardar en caché respuestas donde fallaron todas las tiendas.
    if not any(t["ok"] for t in resultado["tiendas"]):
        with _cache_lock:
            _cache.pop(clave_cache, None)
    return resultado


# --------------------------------------------------------------------------
# Ícono y favicon (archivos en la carpeta static/)
# --------------------------------------------------------------------------

CARPETA_STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
ICONOS = {  # ruta pedida -> (archivo, tipo)
    "/favicon.ico": ("icon-32.png", "image/png"),
    "/favicon.png": ("icon-32.png", "image/png"),
    "/apple-touch-icon.png": ("icon-180.png", "image/png"),
    "/apple-touch-icon-precomposed.png": ("icon-180.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
_iconos = {}


def icono(ruta):
    """Devuelve (bytes, tipo) del ícono pedido, o None si no existe."""
    if ruta not in ICONOS:
        return None
    archivo, tipo = ICONOS[ruta]
    if archivo not in _iconos:
        try:
            with open(os.path.join(CARPETA_STATIC, archivo), "rb") as f:
                _iconos[archivo] = f.read()
        except OSError:
            return None
    return _iconos[archivo], tipo


# Service worker: guarda la app en el celular para que abra al instante (aunque el
# servidor esté dormido o no haya señal) y se actualiza sola cuando hay conexión.
SERVICE_WORKER = r"""
const CACHE = "precios-v4";
self.addEventListener("install", e => { self.skipWaiting(); e.waitUntil(caches.open(CACHE).then(c => c.addAll(["/", "/icon-192.png?v=2"]))) });
self.addEventListener("activate", e => e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim())));
self.addEventListener("fetch", e => {
  const u = new URL(e.request.url);
  if (e.request.method !== "GET" || u.origin !== location.origin) return;
  if (u.pathname === "/") {
    // La versión nueva si llega rápido; si no, la guardada (y se actualiza para la próxima).
    const red = fetch(e.request).then(r => { if (r.ok) { const c = r.clone(); caches.open(CACHE).then(k => k.put("/", c)) } return r });
    e.respondWith(caches.match("/").then(guardada => guardada
      ? Promise.race([red.catch(() => guardada), new Promise(ok => setTimeout(() => ok(guardada), 2500))])
      : red));
  } else if (/\.(png|svg)$|manifest/.test(u.pathname)) {
    e.respondWith(caches.match(e.request).then(g => g || fetch(e.request).then(r => { const c = r.clone(); caches.open(CACHE).then(k => k.put(e.request, c)); return r })));
  }
});
"""


MANIFEST = {
    "name": "Precios de Juegos",
    "short_name": "Precios",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#0f0f14",
    "theme_color": "#7c3aed",
    "icons": [
        {"src": "/icon-192.png?v=2", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "/icon-512.png?v=2", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
    ],
}


# --------------------------------------------------------------------------
# Interfaz HTML
# --------------------------------------------------------------------------

HTML = r"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Precios de Juegos</title>
<meta name="theme-color" content="#6d28d9">
<link rel="manifest" href="/manifest.json?v=2">
<link rel="icon" type="image/png" sizes="32x32" href="/favicon.png?v=2">
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png?v=2">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Precios">
<style>
:root{--bg:#f3f2f8;--card:#fff;--txt:#17171c;--sub:#6b6b78;--borde:#e6e4ee;--chip:#efedf6;--acento:#7c3aed;--acento2:#4f46e5;--ok:#0f9d58;--okbg:#e7f6ee;--warn:#c2410c;--err:#dc2626;--barra:rgba(255,255,255,.86);--sombra:0 1px 2px rgba(20,10,50,.06),0 4px 14px rgba(20,10,50,.06);--campo:#fff;--campo-txt:#17171c}
@media (prefers-color-scheme: dark){:root{--bg:#0d0c12;--card:#18171f;--txt:#ececf1;--sub:#9d9cab;--borde:#2a2935;--chip:#24232e;--acento:#a78bfa;--acento2:#818cf8;--ok:#34d399;--okbg:#0f2a20;--warn:#fb923c;--err:#f87171;--barra:rgba(20,19,27,.86);--sombra:0 1px 2px rgba(0,0,0,.4),0 4px 14px rgba(0,0,0,.25);--campo:#232230;--campo-txt:#ececf1}}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{overflow-x:clip;max-width:100%;overscroll-behavior-y:none}
body{margin:0;background:var(--bg);color:var(--txt);font:16px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;overflow-wrap:anywhere}
a{color:inherit}
input,select,button{font:inherit;color:inherit}
button{cursor:pointer;border:none;background:none;padding:0}
details>summary{cursor:pointer;list-style:none}
details>summary::-webkit-details-marker{display:none}
img{max-width:100%}
/* ---------- Encabezado ---------- */
.top{position:sticky;top:0;z-index:30;background:linear-gradient(135deg,#7c3aed 0%,#5b21b6 55%,#4338ca 100%);color:#fff;padding:calc(env(safe-area-inset-top) + 8px) 16px 12px;border-radius:0 0 22px 22px;box-shadow:0 6px 20px rgba(76,29,149,.25)}
.top-in{max-width:960px;margin:0 auto}
.fila1{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:8px}
h1{font-size:1.12rem;margin:0;cursor:pointer;font-weight:800;letter-spacing:-.01em;white-space:nowrap}
.buscador{position:relative;display:block}
.buscador input{width:100%;border:none;border-radius:16px;background:var(--campo);color:var(--campo-txt);padding:13px 52px 13px 42px;font-size:16px;box-shadow:0 2px 10px rgba(0,0,0,.12);outline:none;-webkit-appearance:none;appearance:none}
.buscador input::-webkit-search-cancel-button{display:none}
.buscador .lupa{position:absolute;left:14px;top:50%;transform:translateY(-50%);opacity:.55;font-size:1rem;pointer-events:none;color:var(--campo-txt)}
.buscador .ir{position:absolute;right:6px;top:6px;bottom:6px;width:40px;border-radius:12px;background:linear-gradient(135deg,var(--acento),var(--acento2));color:#fff;font-weight:800;font-size:1.05rem}
.sugerencias{position:absolute;left:0;right:0;top:calc(100% + 6px);background:var(--card);color:var(--txt);border:1px solid var(--borde);border-radius:14px;z-index:20;overflow:hidden;box-shadow:0 12px 30px rgba(0,0,0,.2)}
.sug{display:block;width:100%;text-align:left;border-bottom:1px solid var(--borde);padding:12px 14px;font-size:.95rem}
.sug:last-child{border-bottom:none}
.sug::before{content:"🔍 ";opacity:.5}
/* ---------- Contenido ---------- */
main{max-width:960px;margin:0 auto;padding:6px 16px calc(92px + env(safe-area-inset-bottom))}
.angosto{max-width:680px;margin:0 auto}
.titulo-seccion{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:16px 0 8px}
.titulo-seccion h2{font-size:1.4rem;margin:0;font-weight:800;letter-spacing:-.02em}
h2.sub{font-size:.78rem;text-transform:uppercase;letter-spacing:.07em;color:var(--sub);margin:20px 0 8px;font-weight:700}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;border-radius:12px;padding:9px 14px;font-weight:700;font-size:.9rem;background:linear-gradient(135deg,var(--acento),var(--acento2));color:#fff;text-decoration:none}
.btn.sec{background:var(--card);color:var(--acento);border:1px solid var(--borde);box-shadow:var(--sombra)}
.btn.chico{padding:6px 11px;font-size:.82rem}
.btn[disabled]{opacity:.5}
.link-btn{color:var(--acento);font-weight:700;font-size:inherit}
.vacio,.cargando{color:var(--sub);text-align:center;padding:30px 12px}
.vacio .ico{font-size:2.6rem;display:block;margin-bottom:8px}
.error{color:var(--err)}
.pie{color:var(--sub);font-size:.75rem;margin:26px auto 0;max-width:680px}
.nota-chica{font-size:.8rem;color:var(--sub);margin-top:10px}
.nota-chica a{color:var(--acento)}
/* Etiquetas */
.etq{display:inline-block;font-size:.66rem;font-weight:800;padding:2px 6px;border-radius:6px;background:var(--chip);color:var(--txt);white-space:nowrap;letter-spacing:.01em}
.etq.gp{background:#107c10;color:#fff}
.etq.min{background:#fbbf24;color:#1c1917}
.etq.nueva{background:var(--acento);color:#fff}
.etq.mejor{background:var(--ok);color:#fff}
.vence{color:var(--warn);font-weight:700}
.logo-t{flex:none;display:inline-grid;place-items:center;width:30px;height:30px;border-radius:9px;color:#fff;font-weight:900;font-size:.8rem}
.st-steam{background:linear-gradient(135deg,#1b2838,#2a475e)}.st-xbox{background:#107c10}.st-nintendo{background:#e60012}
/* Esqueletos de carga */
.esq{background:linear-gradient(90deg,var(--chip) 25%,var(--borde) 50%,var(--chip) 75%);background-size:200% 100%;animation:brillo 1.3s linear infinite;border-radius:12px}
@keyframes brillo{from{background-position:200% 0}to{background-position:-200% 0}}
.esq-hero{aspect-ratio:16/9;border-radius:20px;margin:10px 0 14px}
.esq-fila{height:62px;margin:8px 0;border-radius:16px}
.esq-tile{aspect-ratio:3/4;border-radius:16px}
/* ---------- Ofertas ---------- */
.barra-filtros{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0 8px}
.pill{position:relative;display:inline-flex;align-items:center;max-width:100%;border:1px solid var(--borde);background:var(--card);border-radius:99px;padding:7px 26px 7px 12px;font-size:.84rem;color:var(--txt);box-shadow:var(--sombra)}
.pill span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pill::after{content:"▾";position:absolute;right:10px;color:var(--sub);font-size:.72rem}
.pill.activa{border-color:var(--acento);color:var(--acento);font-weight:700}
.pill select{position:absolute;inset:0;width:100%;height:100%;opacity:0;font-size:16px;cursor:pointer}
.resumen-filtros{display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:.8rem;color:var(--sub);margin:2px 0 10px}
.modo{display:inline-flex;background:var(--chip);border-radius:10px;padding:3px;flex:none}
.modo button{padding:4px 9px;border-radius:8px;font-size:.85rem;color:var(--sub)}
.modo button.activa{background:var(--card);color:var(--txt);box-shadow:var(--sombra)}
.grilla-ofertas{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px}
@media (min-width:720px){.grilla-ofertas{grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:14px}}
.grupo-titulo{grid-column:1/-1;font-size:.76rem;font-weight:800;text-transform:uppercase;letter-spacing:.07em;color:var(--sub);margin:10px 0 -4px}
.tile{background:var(--card);border-radius:16px;overflow:hidden;box-shadow:var(--sombra);cursor:pointer;display:flex;flex-direction:column;min-width:0;transition:transform .12s}
.tile:active{transform:scale(.97)}
.media{position:relative;aspect-ratio:16/11;overflow:hidden;background:linear-gradient(135deg,#ddd6fe,#c7d2fe)}
@media (prefers-color-scheme: dark){.media{background:linear-gradient(135deg,#2e1065,#1e1b4b)}}
.media .fondo{position:absolute;inset:-12%;width:124%;height:124%;max-width:none;object-fit:cover;filter:blur(16px) saturate(1.4);opacity:.75}
.media .frente{position:relative;display:block;width:100%;height:100%;object-fit:contain}
.badge-pct{position:absolute;left:8px;bottom:8px;background:var(--ok);color:#fff;font-weight:900;font-size:.82rem;padding:3px 7px;border-radius:8px;box-shadow:0 2px 6px rgba(0,0,0,.25)}
.media .logo-t{position:absolute;right:8px;top:8px;width:24px;height:24px;border-radius:7px;font-size:.7rem;box-shadow:0 2px 6px rgba(0,0,0,.25)}
.media .etqs-top{position:absolute;left:8px;top:8px;display:flex;flex-wrap:wrap;gap:4px;right:40px}
.cuerpo{padding:9px 10px 11px;display:flex;flex-direction:column;gap:4px;flex:1;min-width:0}
.cuerpo .nom{font-weight:700;font-size:.86rem;line-height:1.25;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.cuerpo .precio{margin-top:auto;font-weight:900;color:var(--ok);font-size:1.02rem;line-height:1.15}
.cuerpo .precio s{display:block;color:var(--sub);font-weight:500;font-size:.72rem}
.cuerpo .meta{font-size:.72rem;color:var(--sub)}
/* Lista de ofertas */
.lista-ofertas{background:var(--card);border-radius:18px;overflow:hidden;box-shadow:var(--sombra)}
.oferta{display:flex;align-items:center;gap:12px;padding:10px 14px;border-bottom:1px solid var(--borde);cursor:pointer}
.oferta:last-child{border-bottom:none}
.oferta .info{flex:1;min-width:0}
.oferta .nom{font-weight:700;font-size:.92rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.oferta .meta{font-size:.76rem;color:var(--sub)}
.oferta .p{text-align:right;white-space:nowrap;font-weight:800;color:var(--ok)}
.oferta .p small{display:block;font-weight:500;font-size:.72rem;color:var(--sub);text-decoration:line-through}
.lista-ofertas .grupo-titulo{margin:0;padding:10px 14px 6px;background:var(--chip)}
.logo-t.chico{width:16px;height:16px;border-radius:5px;font-size:.55rem;vertical-align:-3px}
.mini-wrap{position:relative;flex:none;display:flex;width:52px;height:52px;border-radius:12px;background:var(--chip)}
.mini{flex:none;width:52px;height:52px;object-fit:cover;border-radius:12px;background:var(--chip)}
.mini-wrap .pct{position:absolute;left:-5px;bottom:-5px;background:var(--ok);color:#fff;font-size:.66rem;font-weight:900;padding:2px 5px;border-radius:7px}
.mas{display:flex;justify-content:center;margin:16px 0 4px}
/* ---------- Resultados de búsqueda ---------- */
.volver{color:var(--acento);padding:10px 0 2px;font-weight:700;font-size:.95rem}
.corregido{font-size:.88rem;color:var(--sub);margin:4px 0}
.buscando{display:flex;align-items:center;gap:8px;font-size:.82rem;color:var(--sub);background:var(--card);border-radius:12px;padding:8px 12px;margin:8px 0;box-shadow:var(--sombra)}
.girador{width:14px;height:14px;border-radius:50%;border:2px solid var(--borde);border-top-color:var(--acento);animation:gira .8s linear infinite;flex:none}
@keyframes gira{to{transform:rotate(360deg)}}
.hero{position:relative;border-radius:22px;overflow:hidden;margin:10px 0 12px;background:#222;box-shadow:var(--sombra)}
.hero img{display:block;width:100%;aspect-ratio:16/9;object-fit:cover}
.hero .sombra{position:absolute;inset:0;background:linear-gradient(180deg,rgba(0,0,0,0) 40%,rgba(0,0,0,.78) 100%)}
.hero .info{position:absolute;left:14px;right:14px;bottom:12px;color:#fff}
.hero h3{margin:0;font-size:1.45rem;line-height:1.15;font-weight:800;text-shadow:0 2px 8px rgba(0,0,0,.4)}
.hero .etqs{display:flex;gap:5px;flex-wrap:wrap;margin-top:6px}
.titulo-juego{display:flex;justify-content:space-between;align-items:flex-start;gap:10px;margin:8px 0}
.titulo-juego h3{font-size:1.45rem;line-height:1.15;margin:0;font-weight:800}
.acciones-juego{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 4px}
.lista{background:var(--card);border-radius:18px;overflow:hidden;box-shadow:var(--sombra)}
.fila{border-bottom:1px solid var(--borde)}
.fila:last-child{border-bottom:none}
.fila>summary{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:12px 14px}
.fila .quien{flex:1;min-width:0;display:flex;flex-direction:column;gap:2px}
.fila .tienda{font-weight:700}
.fila .nota{font-size:.76rem;color:var(--sub)}
.fila .etqs{display:flex;gap:4px;flex-wrap:wrap}
.fila .precio{font-weight:900;font-size:1.12rem;white-space:nowrap;text-align:right}
.fila .precio.rebajado{color:var(--ok)}
.fila .precio small{display:block;font-size:.72rem;font-weight:600;color:var(--sub)}
.fila .precio small s{margin-right:4px}
.fila .precio small b{color:var(--ok)}
.fila>summary::after{content:"›";color:var(--sub);font-size:1.3rem;transition:transform .15s}
.fila[open]>summary::after{transform:rotate(90deg)}
.fila.mejor{background:linear-gradient(90deg,var(--okbg),transparent 70%)}
.det{padding:0 14px 14px 56px;font-size:.86rem;color:var(--sub)}
.det p{margin:6px 0}
.det .link{color:var(--acento);font-weight:700}
.det ul{margin:6px 0 0;padding-left:18px}
.det li{margin:3px 0}
.det .warn{color:var(--warn)}
.rebajado{color:var(--ok);font-weight:700}
.tachado{text-decoration:line-through}
.extras{margin-top:12px;font-size:.9rem}
.extras>summary{color:var(--acento);padding:6px 0;font-weight:700}
.extras ul{list-style:none;padding:0;margin:4px 0 0;background:var(--card);border-radius:14px;box-shadow:var(--sombra)}
.extras li{display:flex;justify-content:space-between;gap:10px;padding:9px 12px;border-bottom:1px solid var(--borde)}
.extras li:last-child{border-bottom:none}
.extras li span:last-child{white-space:nowrap;font-weight:700}
.extras .t{display:block;font-size:.74rem;color:var(--sub)}
.jcard{background:var(--card);border-radius:18px;margin:10px 0;overflow:hidden;box-shadow:var(--sombra)}
.jcard>summary{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px 14px 10px 10px}
.jcard>summary::after{content:"›";color:var(--sub);font-size:1.3rem;transition:transform .15s}
.jcard[open]>summary::after{transform:rotate(90deg)}
.jcard[open]>summary{border-bottom:1px solid var(--borde)}
.jtit{flex:1;min-width:0;font-weight:700}
.jprecio{font-weight:900;white-space:nowrap;text-align:right}
.jprecio.rebajado{color:var(--ok)}
.jprecio small{display:block;font-size:.72rem;font-weight:600;color:var(--sub)}
.jprecio small b{color:var(--ok)}
.jbody{padding:10px 12px 14px}
.portada-chica{display:block;width:100%;aspect-ratio:21/8;object-fit:cover;border-radius:14px;margin-bottom:10px;background:var(--chip)}
/* ---------- Mis juegos ---------- */
.bib{background:var(--card);border-radius:18px;overflow:hidden;box-shadow:var(--sombra)}
.bib-item{display:flex;align-items:center;gap:12px;padding:11px 12px 11px 14px;border-bottom:1px solid var(--borde)}
.bib-item:last-child{border-bottom:none}
.bib-item .info{flex:1;min-width:0;cursor:pointer}
.bib-item .nom{font-weight:700}
.bib-item .meta{font-size:.78rem;color:var(--sub)}
.bib-item .p{font-weight:800;white-space:nowrap;text-align:right}
.bib-item .p small{display:block;font-size:.72rem;font-weight:700}
.baja{color:var(--ok)}.sube{color:var(--err)}
.enoferta{color:var(--ok);font-weight:700}
.x{color:var(--sub);font-size:1rem;padding:6px}
.acciones{display:flex;justify-content:space-between;align-items:center;margin-top:10px;gap:8px}
.alerta{background:linear-gradient(135deg,#059669,#0d9488);color:#fff;border-radius:18px;padding:12px 14px;margin-top:14px;box-shadow:0 6px 18px rgba(5,150,105,.25)}
.alerta>b{display:block;margin-bottom:4px}
.alerta-item{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:8px 0;border-top:1px solid rgba(255,255,255,.2);cursor:pointer}
.alerta-item:first-of-type{border-top:none}
.alerta-item .t{display:block;font-size:.8rem;opacity:.9;font-weight:600}
.alerta-item .p{font-weight:900;white-space:nowrap}
.alerta .mini{width:44px;height:44px}
.alerta .etq.nueva{background:#fff;color:#047857}
.avisos{background:var(--card);border-radius:18px;padding:14px;margin-top:16px;box-shadow:var(--sombra)}
.avisos .sub{font-size:.85rem;color:var(--sub);margin-top:4px}
/* ---------- Ajustes ---------- */
.tarjeta{background:var(--card);border-radius:18px;padding:14px;box-shadow:var(--sombra);margin-bottom:12px}
.campos{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.campos label{display:flex;flex-direction:column;gap:5px;font-size:.78rem;font-weight:700;color:var(--sub)}
.campos label.ancho{grid-column:1/-1}
.campos select{width:100%;padding:11px;border-radius:12px;border:1px solid var(--borde);background:var(--bg);font-size:16px}
@media (max-width:380px){.campos{grid-template-columns:1fr}}
.cot{font-size:.82rem;color:var(--sub);margin-top:10px}
.tarjeta p{margin:6px 0;font-size:.86rem;color:var(--sub)}
/* ---------- Barra de abajo ---------- */
.tabbar{position:fixed;left:0;right:0;bottom:0;z-index:40;background:var(--barra);-webkit-backdrop-filter:blur(18px) saturate(1.6);backdrop-filter:blur(18px) saturate(1.6);border-top:1px solid var(--borde);padding:6px 10px calc(6px + env(safe-area-inset-bottom))}
.tabbar-in{max-width:520px;margin:0 auto;display:flex;justify-content:space-around}
.tabbar button{flex:1;display:flex;flex-direction:column;align-items:center;gap:2px;font-size:.68rem;font-weight:700;padding:5px 4px;border-radius:14px;color:var(--sub);position:relative}
.tabbar .ico{font-size:1.4rem;line-height:1;filter:grayscale(1);opacity:.7;transition:transform .15s}
.tabbar button.activa{color:var(--acento)}
.tabbar button.activa .ico{filter:none;opacity:1;transform:translateY(-1px) scale(1.08)}
.tabbar .badge{position:absolute;top:1px;left:calc(50% + 6px);background:var(--err);color:#fff;font-size:.62rem;font-weight:900;min-width:17px;height:17px;border-radius:99px;display:grid;place-items:center;padding:0 4px}
</style>
</head>
<body>
<header class="top"><div class="top-in">
  <div class="fila1"><h1 id="logo">🎮 Precios de Juegos</h1></div>
  <form id="f" class="buscador" autocomplete="off">
    <span class="lupa">🔍</span>
    <input id="q" type="search" placeholder="¿Qué juego buscás?" autocomplete="off" autocorrect="off" spellcheck="false" enterkeyhint="search" required>
    <button type="submit" class="ir" aria-label="Buscar">→</button>
    <div id="sug" class="sugerencias" hidden></div>
  </form>
</div></header>
<main>
<section id="ajustes" class="angosto" hidden>
  <div class="titulo-seccion"><h2>⚙️ Ajustes</h2></div>
  <div class="tarjeta">
    <div class="campos">
      <label class="ancho">Impuestos
        <select id="imp">
          <option value="23">IVA 21% + IIBB 2% (CABA / Bs. As.)</option>
          <option value="24">IVA 21% + IIBB 3%</option>
          <option value="26">IVA 21% + IIBB 5%</option>
          <option value="21">Solo IVA 21%</option>
          <option value="0">Sin impuestos</option>
        </select>
      </label>
      <label>Cómo pagás los dólares
        <select id="tipoDolar"></select>
      </label>
      <label>País
        <select id="pais"></select>
      </label>
    </div>
    <div class="cot" id="cot"></div>
  </div>
  <div class="tarjeta">
    <b>Qué significa cada etiqueta</b>
    <p><span class="etq mejor">Más barato</span> la tienda más conveniente para ese juego.</p>
    <p><span class="etq min">🏆 Mínimo histórico</span> el precio más bajo que vimos (se cuenta desde diciembre de 2026).</p>
    <p><span class="etq gp">Game Pass</span> incluido en la suscripción de Xbox: capaz no hace falta comprarlo.</p>
    <p><span class="etq nueva">NUEVA</span> oferta que apareció en las últimas 24 horas.</p>
  </div>
</section>
<div id="res"></div>
<div class="pie" id="pie"></div>
</main>
<nav class="tabbar"><div class="tabbar-in" id="tabbar">
  <button data-tab="ofertas"><span class="ico">🔥</span>Ofertas</button>
  <button data-tab="mis"><span class="ico">⭐</span>Mis juegos</button>
  <button data-tab="ajustes"><span class="ico">⚙️</span>Ajustes</button>
</div></nav>
<script>
const PAISES = __PAISES__;
const $ = s => document.querySelector(s);
const leer = (k, d) => { try { return localStorage.getItem(k) ?? d } catch { return d } };
const guardar = (k, v) => { try { localStorage.setItem(k, v) } catch {} };
let ultimo = null, dolar = null;

for (const [c, p] of Object.entries(PAISES)) $("#pais").add(new Option(p.nombre, c));
$("#pais").value = leer("pais", "AR");
$("#imp").value = leer("imp2", "23");

const esAR = () => $("#pais").value === "AR";
function fmt(valor, moneda) {
  if (valor === 0) return "Gratis";
  try { return new Intl.NumberFormat("es-AR", {style: "currency", currency: moneda || "USD", maximumFractionDigits: moneda === "ARS" && valor >= 1000 ? 0 : 2}).format(valor) }
  catch { return (moneda || "") + " " + valor.toFixed(2) }
}
function esc(s) { return String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])) }
// Imagen que se oculta sola si no carga (algunas tiendas no tienen portada para todo).
const img = (src, cls) => src ? `<img class="${cls}" src="${esc(src)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.style.display='none'">` : "";
const claseTienda = t => /^steam/i.test(t) ? "steam" : /^xbox/i.test(t) ? "xbox" : "nintendo";
const logo = t => `<span class="logo-t st-${claseTienda(t)}" title="${esc(t)}">${{steam: "S", xbox: "X", nintendo: "N"}[claseTienda(t)]}</span>`;
const mesCorto = iso => { try { return new Date(iso + "T12:00:00").toLocaleDateString("es-AR", {month: "short", year: "numeric"}) } catch { return "" } };

/* ---------- Dólar y ajustes ---------- */
function aplicarDolar(d) {
  dolar = d;
  const sel = $("#tipoDolar"); sel.innerHTML = "";
  const etiquetas = {oficial: "Tarjeta (oficial)", bolsa: "Tus dólares (MEP)"};
  for (const [k, nombre] of Object.entries(etiquetas)) if (dolar[k]) sel.add(new Option(nombre, k));
  const g = leer("tipoDolar2", "oficial");
  sel.value = dolar[g] ? g : "oficial";
}
// La última cotización queda guardada: los precios salen bien desde el primer momento.
try { const d = JSON.parse(leer("dolarGuardado", "null")); if (d && d.oficial) aplicarDolar(d) } catch {}
async function cargarDolar() {
  try {
    const texto = await (await fetch("/api/dolar")).text();
    const d = JSON.parse(texto);
    if (d.error) throw 0;
    if (texto === leer("dolarGuardado", "")) return;  // igual que la guardada: no hace falta redibujar
    guardar("dolarGuardado", texto); aplicarDolar(d);
  } catch { if (dolar) return; dolar = null }
  actualizarAjustes(); pintar();
}

function actualizarAjustes() {
  const ar = esAR();
  $("#imp").closest("label").style.display = ar ? "" : "none";
  $("#tipoDolar").closest("label").style.display = ar ? "" : "none";
  const d = dolar && dolar[$("#tipoDolar").value];
  if (!ar) $("#cot").textContent = "Precios en la moneda de cada tienda, sin impuestos locales.";
  else if (!dolar) $("#cot").textContent = "No se pudo obtener la cotización del dólar.";
  else if (d) {
    const f = d.actualizado ? new Date(d.actualizado).toLocaleString("es-AR", {dateStyle: "short", timeStyle: "short"}) : "";
    $("#cot").textContent = `1 US$ = ${fmt(d.venta, "ARS")} (dólar ${d.nombre}${f ? ", " + f : ""})`;
  }
  $("#pie").textContent = ar
    ? "Precios finales con tarjeta argentina: precio de la tienda + IVA 21% + Ingresos Brutos (los juegos no pagan la percepción de Ganancias desde abril de 2025). Confirmá siempre en la tienda antes de comprar."
    : "Precios de las APIs de cada tienda, sin impuestos locales. Confirmá en la tienda antes de comprar.";
}

/* ---------- Cálculo de precios ---------- */
function calcular(it) {
  const r = {valor: it.precio, original: it.precio_original, moneda: it.moneda, partes: []};
  if (!esAR()) return r;
  const d = dolar && dolar[$("#tipoDolar").value];
  let cambio;
  if (it.moneda === "ARS") cambio = 1;
  else if (it.moneda === "USD" && d) cambio = d.venta;
  else return r;
  const tasa = Number($("#imp").value) / 100;
  const base = it.precio * cambio;
  r.valor = base * (1 + tasa);
  r.original = it.precio_original ? it.precio_original * cambio * (1 + tasa) : null;
  r.moneda = "ARS";
  if (it.precio > 0) {
    r.partes.push(it.moneda === "USD" ? `${fmt(it.precio, "USD")} en la tienda = ${fmt(base, "ARS")}` : `Precio en la tienda: ${fmt(base, "ARS")}`);
    if (tasa > 0) r.partes.push(`IVA 21%: ${fmt(base * 0.21, "ARS")}`);
    if (tasa > 0.21) r.partes.push(`IIBB ${Math.round((tasa - 0.21) * 100)}%: ${fmt(base * (tasa - 0.21), "ARS")}`);
  }
  return r;
}
// "Estuvo a $X (mar. 2026)" con los mismos impuestos que el precio actual
const precioMinimo = it => it.minimo ? fmt(calcular({precio: it.minimo.precio, moneda: it.moneda}).valor, calcular({precio: it.minimo.precio, moneda: it.moneda}).moneda) : "";

// El resultado de una tienda que corresponde al juego elegido (el juego base,
// no una edición ni un DLC), más las otras ediciones del mismo juego.
function elegir(t, clave) {
  const mismos = t.resultados.filter(r => r.clave === clave && r.tipo !== "extra");
  if (!mismos.length) return null;
  const hayPago = mismos.some(r => r.precio > 0);
  mismos.sort((a, b) => (a.tipo !== "juego") - (b.tipo !== "juego") || (hayPago ? (a.precio <= 0) - (b.precio <= 0) : 0) || a.precio - b.precio || !a.precio_original - !b.precio_original);
  // Si otra edición (ej. Deluxe) está en oferta y sale lo mismo o menos, conviene más: va primero.
  const i = mismos.findIndex(r => r.precio_original && r.precio > 0 && r.precio <= mismos[0].precio);
  if (i > 0) mismos.unshift(mismos.splice(i, 1)[0]);
  return {it: mismos[0], otras: mismos.slice(1)};
}

// Todas las formas de comprar el juego, ordenadas por precio final.
function opciones(datos, clave) {
  const filas = [], faltan = [];
  for (const t of datos.tiendas) {
    if (t.cargando) continue;
    const e = t.ok ? elegir(t, clave) : null;
    if (!e) { faltan.push(t); continue; }
    const c = calcular(e.it);
    filas.push({t, ...e, c, nombre: t.tienda});
    if (esAR() && t.acepta_global && e.it.moneda === "USD" && e.it.precio > 0 && dolar && dolar.cripto) {
      filas.push({t, it: e.it, otras: [], global: true, nombre: t.tienda.replace("Nintendo eShop", "eShop") + " · tarjeta Global",
                  c: {valor: e.it.precio * dolar.cripto.venta, moneda: "ARS", partes: [`${fmt(e.it.precio, "USD")} al dólar cripto (≈ cotización de billeteras Global)`, "Sin IVA ni IIBB"]}});
    }
  }
  const monedas = new Set(filas.map(f => f.c.moneda));
  if (monedas.size <= 1) filas.sort((a, b) => (a.c.valor <= 0) - (b.c.valor <= 0) || a.c.valor - b.c.valor);
  return {filas, faltan, comparables: monedas.size <= 1};
}
const enGamePass = (datos, clave) => datos.tiendas.some(t => t.resultados.some(r => r.clave === clave && r.gamepass));

/* ---------- Mis juegos (se guarda en este celular) ---------- */
function biblioteca() { try { return JSON.parse(leer("biblioteca", "[]")) } catch { return [] } }
function guardarBiblioteca(b) { guardar("biblioteca", JSON.stringify(b)) }
const enBiblioteca = clave => biblioteca().some(j => j.clave === clave && j.pais === $("#pais").value);

function mejorOpcion(datos, clave) {
  const {filas, comparables} = opciones(datos, clave);
  const f = filas.find(f => f.c.valor > 0);
  return f && comparables ? {tienda: f.nombre, valor: f.c.valor, moneda: f.c.moneda} : null;
}

// La oferta más barata del juego entre todas las tiendas (o null si no está en oferta).
function mejorOferta(datos, clave) {
  const {filas} = opciones(datos, clave);
  const f = filas.find(f => f.c.valor > 0 && f.c.original);
  return f ? {tienda: f.nombre, valor: f.c.valor, moneda: f.c.moneda, pct: Math.round((1 - f.c.valor / f.c.original) * 100), termina: f.it.termina || null} : null;
}

// Las ofertas del juego en cada tienda (una por tienda, la más barata).
function todasOfertas(datos, clave) {
  const salida = [];
  for (const f of opciones(datos, clave).filas) {
    if (f.global || !(f.c.valor > 0 && f.c.original) || salida.some(o => o.tienda === f.nombre)) continue;
    salida.push({tienda: f.nombre, valor: f.c.valor, moneda: f.c.moneda, pct: Math.round((1 - f.c.valor / f.c.original) * 100), termina: f.it.termina || null});
  }
  return salida;
}
const ofertasDe = j => j.ofertas || (j.oferta ? [j.oferta] : []);

function actualizarEnBiblioteca(datos, clave) {
  const b = biblioteca(); const j = b.find(j => j.clave === clave && j.pais === datos.pais);
  if (!j) return;
  const m = mejorOpcion(datos, clave);
  if (m && (!j.mejor || Math.round(m.valor) !== Math.round(j.mejor.valor))) j.anterior = j.mejor;
  if (m) j.mejor = m;
  const g = (datos.juegos || []).find(g => g.clave === clave);
  if (g && g.mini) j.mini = g.mini;
  const o = mejorOferta(datos, clave);
  // "nueva" = la oferta no estaba la última vez que se revisó (para resaltarla)
  if (o) o.nueva = !j.oferta || j.oferta.tienda !== o.tienda || j.oferta.pct !== o.pct || !!j.oferta.nueva;
  j.oferta = o;
  j.ofertas = todasOfertas(datos, clave);
  j.fecha = Date.now();
  guardarBiblioteca(b);
}

function alternarGuardado(clave) {
  const g = ultimo.juegos.find(g => g.clave === clave);
  let b = biblioteca();
  if (enBiblioteca(clave)) b = b.filter(j => !(j.clave === clave && j.pais === $("#pais").value));
  else b.unshift({clave, titulo: g.titulo, mini: g.mini, pais: $("#pais").value, mejor: mejorOpcion(ultimo, clave), oferta: mejorOferta(ultimo, clave), ofertas: todasOfertas(ultimo, clave), fecha: Date.now()});
  guardarBiblioteca(b); pintar(); sincronizarAvisos();
}

let vista = leer("vista", "ofertas"), ofertas = null, filtroPct = Number(leer("pctMin", "") || 10), filtroTienda = leer("filtroTienda", "") || "todas", mostrarOfertas = 40;
let ordenOfertas = leer("ordenOfertas", "") || "recientes", filtroGenero = leer("filtroGenero", "") || "todos", filtroEvento = leer("filtroEvento", "") || "todos";
let modoOfertas = leer("modoOfertas", "") || "grilla", filtroEditor = leer("filtroEditor", "") || "todos", filtroMis = leer("filtroMis", "") || "todos";
if (!["ofertas", "mis", "ajustes"].includes(vista)) vista = "ofertas";

// "Termina el 25/11" si la oferta vence en los próximos 15 días
function terminaTexto(iso) {
  if (!iso) return "";
  const f = new Date(iso), dias = (f - Date.now()) / 864e5;
  if (isNaN(dias) || dias < 0 || dias > 15) return "";
  if (dias < 1) return "⏰ Termina hoy";
  if (dias < 2) return "⏰ Termina mañana";
  return "Termina el " + f.toLocaleDateString("es-AR", {day: "numeric", month: "numeric"});
}

// "⏰ Hasta el 4/1" (o "Termina hoy / mañana") para la oferta de cada tienda en la búsqueda
function hastaTexto(iso) {
  if (!iso) return "";
  const f = new Date(iso), dias = (f - Date.now()) / 864e5;
  if (isNaN(dias) || dias < 0 || dias > 365) return "";
  if (dias < 1) return "⏰ Termina hoy";
  if (dias < 2) return "⏰ Termina mañana";
  return "⏰ Hasta el " + f.toLocaleDateString("es-AR", {day: "numeric", month: "numeric"});
}

function pintarInicio() {
  if (vista === "ajustes") return "";
  if (vista === "ofertas") return pintarAlertas() + `<div class="titulo-seccion"><h2>🔥 Ofertas</h2>${ofertas && ofertas.items ? `<div class="modo"><button data-modo="grilla" class="${modoOfertas === "grilla" ? "activa" : ""}" aria-label="Grilla">▦</button><button data-modo="lista" class="${modoOfertas === "lista" ? "activa" : ""}" aria-label="Lista">☰</button></div>` : ""}</div>` + pintarOfertas();
  return `<div class="angosto">${pintarAlertas()}<div class="titulo-seccion"><h2>⭐ Mis juegos</h2></div>${pintarBiblioteca()}</div>`;
}

// Muestra al instante la última lista guardada en el celular y, mientras tanto,
// le pide al servidor la actual. Si el servidor se acaba de despertar, la lista se
// arma en segundo plano: se vuelve a preguntar cada 4 segundos, sin cortar.
function expandir(d) {
  const pref = d.prefijos || {};
  for (const i of d.items || []) { const p = i.mini && pref[i.mini.slice(0, 2)]; if (p) i.mini = p + i.mini.slice(2) }
  return d;
}
async function cargarOfertas() {
  const pais = $("#pais").value;
  let guardada = null;
  try { guardada = JSON.parse(leer("ofertasGuardadas2", "null")) } catch {}
  ofertas = guardada && guardada.pais === pais && guardada.items ? {...expandir(guardada), vieja: true} : {cargando: true, pais};
  pintar();
  for (let intento = 0; intento < 40; intento++) {
    try {
      const texto = await (await fetch(`/api/descuentos?pais=${pais}`)).text();
      const r = JSON.parse(texto);
      if (r.items) {
        if (ofertas.vieja && texto === leer("ofertasGuardadas2", "")) {  // no cambió nada: solo sacar el "Actualizando…"
          ofertas.vieja = false; document.querySelector(".actualizando")?.remove(); return;
        }
        try { localStorage.removeItem("ofertasGuardadas"); localStorage.setItem("ofertasGuardadas2", texto) } catch {}
        ofertas = expandir(r); pintar();
        return;
      }
    } catch {}
    if (!ofertas.items) { ofertas = {cargando: true, pais, esperando: true}; pintar() }
    await new Promise(ok => setTimeout(ok, 4000));
  }
  if (!ofertas.items) { ofertas = {error: true, pais}; pintar() }
}

const icono = n => /black friday/i.test(n) ? "🖤" : /cyber/i.test(n) ? "💻" : /editor|publisher/i.test(n) ? "🏷️" : /franquicia|serie|franchise/i.test(n) ? "🎮" : "🎉";
const corto = t => t.replace("Nintendo eShop", "eShop");

function esqueletoOfertas() {
  return `<div class="grilla-ofertas">${'<div class="esq esq-tile"></div>'.repeat(6)}</div>`;
}

function pintarOfertas() {
  if (!ofertas || ofertas.pais !== $("#pais").value) { ofertas = {cargando: true, pais: $("#pais").value}; setTimeout(cargarOfertas); return esqueletoOfertas() }
  if (ofertas.cargando) return (ofertas.esperando ? '<div class="buscando"><span class="girador"></span>Preparando las ofertas… la app se acaba de despertar y puede tardar hasta un minuto.</div>' : "") + esqueletoOfertas();
  if (ofertas.error) return '<div class="vacio error">No se pudieron cargar las ofertas. Probá de nuevo en un rato.</div>';
  const tiendas = [...new Set(ofertas.items.map(i => i.tienda))];
  if (filtroTienda === "propios") { filtroTienda = "todas"; filtroEditor = "nintendo" }  // opción vieja
  if (filtroTienda !== "todas" && !tiendas.includes(filtroTienda)) filtroTienda = "todas";
  // "Hechos por Nintendo" es un filtro aparte: solo tiene sentido con todas las tiendas o con Nintendo.
  const hayPropios = ofertas.items.some(i => i.de_nintendo) && (filtroTienda === "todas" || /nintendo/i.test(filtroTienda));
  if (!hayPropios) filtroEditor = "todos";
  const cuenta = {};
  for (const i of ofertas.items) for (const g of i.generos || []) cuenta[g] = (cuenta[g] || 0) + 1;
  const generos = Object.keys(cuenta).sort((a, b) => cuenta[b] - cuenta[a]);
  // Eventos de la tienda elegida. Si el evento elegido no es de esa tienda (o terminó), se deja de filtrar por él.
  const eventos = (ofertas.eventos || []).filter(e => filtroTienda === "todas" || e.tiendas.includes(filtroTienda));
  if (filtroEvento !== "todos" && !eventos.some(e => e.nombre === filtroEvento)) filtroEvento = "todos";
  let lista = ofertas.items.filter(i => i.descuento >= filtroPct && (filtroTienda === "todas" || i.tienda === filtroTienda) && (filtroEditor === "todos" || i.de_nintendo)
    && (filtroGenero === "todos" || (i.generos || []).includes(filtroGenero))
    && (filtroEvento === "todos" || (i.eventos || []).includes(filtroEvento)));
  if (ordenOfertas === "recientes") lista = [...lista].sort((a, b) => (b.desde || "") > (a.desde || "") ? 1 : (b.desde || "") < (a.desde || "") ? -1 : (a.pop ?? 1) - (b.pop ?? 1));
  if (ordenOfertas === "populares") lista = [...lista].sort((a, b) => (a.pop ?? 1) - (b.pop ?? 1) || b.descuento - a.descuento);
  if (ordenOfertas === "descuento") lista = [...lista].sort((a, b) => b.descuento - a.descuento || (a.pop ?? 1) - (b.pop ?? 1));
  if (ordenOfertas === "termina") lista = [...lista].sort((a, b) => (a.termina || "9") < (b.termina || "9") ? -1 : (a.termina || "9") > (b.termina || "9") ? 1 : b.descuento - a.descuento);
  if (ordenOfertas === "barato") lista = [...lista].sort((a, b) => calcular(a).valor - calcular(b).valor);
  if (ordenOfertas === "minimos") lista = lista.filter(i => i.es_minimo).sort((a, b) => (a.pop ?? 1) - (b.pop ?? 1));

  // Filtros minimalistas: "pastillas" que se acomodan en varias líneas (nunca hay que deslizar de costado).
  const pastilla = (filtro, actual, defecto, opciones) => {
    const sel = opciones.find(o => String(o[0]) === String(actual)) || opciones[0];
    return `<label class="pill${String(actual) !== String(defecto) ? " activa" : ""}"><span>${esc(sel[1])}</span>
      <select data-filtro="${filtro}">${opciones.map(o => `<option value="${esc(o[0])}"${String(o[0]) === String(actual) ? " selected" : ""}>${esc(o[2] || o[1])}</option>`).join("")}</select></label>`;
  };
  const evSel = eventos.find(e => e.nombre === filtroEvento);
  const hayFiltros = filtroPct != 10 || filtroTienda !== "todas" || filtroEditor !== "todos" || filtroGenero !== "todos" || filtroEvento !== "todos";
  const ordenes = [["recientes", "🆕 Recientes"], ["populares", "⭐ Más vendidos"], ["descuento", "🔥 Mayor descuento"], ["termina", "⏰ Terminan pronto"], ["barato", "💲 Más baratos"], ["minimos", "🏆 Mínimos históricos"]];
  let html = `<div class="barra-filtros">
    ${pastilla("orden", ordenOfertas, "recientes", ordenes)}
    ${eventos.length ? pastilla("evento", filtroEvento, "todos", [["todos", "🎉 Eventos", "Todos los eventos"], ...eventos.map(e => [e.nombre, `${icono(e.nombre)} ${e.nombre}`, `${icono(e.nombre)} ${e.nombre} · ${e.tiendas.map(corto).join(", ")} (${e.n})`])]) : ""}
    ${pastilla("pct", filtroPct, 10, [[10, "Descuento", "Todos (Nintendo desde -10%, el resto desde -20%)"], ...[20, 30, 50, 70, 90].map(p => [p, `-${p}% o más`])])}
    ${pastilla("tienda", filtroTienda, "todas", [["todas", "Tiendas", "Todas las tiendas"], ...tiendas.map(t => [t, /nintendo/i.test(t) ? "Nintendo" : corto(t), t])])}
    ${hayPropios ? pastilla("editor", filtroEditor, "todos", [["todos", "Juegos", "Todos los juegos"], ["nintendo", "🍄 Hechos por Nintendo", "🍄 Solo los hechos por Nintendo (Mario, Zelda, Pokémon…)"]]) : ""}
    ${pastilla("genero", filtroGenero, "todos", [["todos", "Géneros", "Todos los géneros"], ...generos.map(g => [g, g])])}
  </div>
  <div class="resumen-filtros"><span>${ofertas.vieja ? '<span class="actualizando">Actualizando… · </span>' : ""}${lista.length} ofertas${evSel && terminaTexto(evSel.termina) ? ` · <span class="vence">${esc(terminaTexto(evSel.termina))}</span>` : ""}</span>${hayFiltros ? `<button class="link-btn" id="limpiarFiltros">Limpiar filtros</button>` : ""}</div>`;

  // En "Recientes", separar por Hoy / Ayer / Esta semana / Antes
  const grupoDe = i => {
    if (!i.desde) return "Antes";
    const d = new Date(i.desde), hoy = new Date(); hoy.setHours(0, 0, 0, 0);
    const dias = Math.floor((hoy - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 864e5);
    return dias <= 0 ? "Hoy" : dias === 1 ? "Ayer" : dias < 7 ? "Esta semana" : "Antes";
  };
  let grupoActual = null;
  const items = lista.slice(0, mostrarOfertas).map(i => {
    let titulo = "";
    if (ordenOfertas === "recientes") {
      const g = grupoDe(i);
      if (g !== grupoActual) { grupoActual = g; titulo = `<div class="grupo-titulo">${g}</div>` }
    }
    const c = calcular(i), vence = terminaTexto(i.termina);
    const nueva = i.desde && Date.now() - new Date(i.desde) < 864e5;
    const etqs = [nueva ? '<span class="etq nueva">NUEVA</span>' : "", i.es_minimo ? '<span class="etq min">🏆 Mínimo</span>' : "", i.gamepass ? '<span class="etq gp">Game Pass</span>' : ""].join("");
    const buscar = esc(i.titulo.replace(/\s*\(Switch 2\)$/, ""));
    const meta = [vence ? `<span class="vence">${esc(vence)}</span>` : "", ...(i.eventos || []).map(e => icono(e) + " " + esc(e))].filter(Boolean).join(" · ");
    if (modoOfertas === "lista") return titulo + `<div class="oferta" data-buscar="${buscar}">
        <span class="mini-wrap">${img(i.mini, "mini")}<span class="pct">-${i.descuento}%</span></span>
        <span class="info"><div class="nom">${esc(i.titulo)}</div><div class="meta">${logo(i.tienda).replace("logo-t", "logo-t chico")} ${esc(corto(i.tienda))}${meta ? " · " + meta : ""} ${etqs}</div></span>
        <span class="p">${fmt(c.valor, c.moneda)}${c.original ? `<small>${fmt(c.original, c.moneda)}</small>` : ""}</span></div>`;
    return titulo + `<div class="tile" data-buscar="${buscar}">
        <div class="media">${i.mini ? img(i.mini, "fondo") + img(i.mini, "frente") : ""}${logo(i.tienda)}<span class="badge-pct">-${i.descuento}%</span>${etqs ? `<span class="etqs-top">${etqs}</span>` : ""}</div>
        <div class="cuerpo"><div class="nom">${esc(i.titulo)}</div>${meta ? `<div class="meta">${meta}</div>` : ""}
          <div class="precio">${c.original ? `<s>${fmt(c.original, c.moneda)}</s>` : ""}${fmt(c.valor, c.moneda)}</div></div></div>`;
  }).join("");
  html += lista.length ? (modoOfertas === "lista" ? `<div class="lista-ofertas">${items}</div>` : `<div class="grilla-ofertas">${items}</div>`)
    + (lista.length > mostrarOfertas ? `<div class="mas"><button class="btn sec" id="masOfertas">Ver más (${lista.length - mostrarOfertas})</button></div>` : "")
    : `<div class="vacio"><span class="ico">🔎</span>${ordenOfertas === "minimos" ? "Todavía no hay mínimos históricos: se calculan con al menos un mes de precios guardados." : "No hay ofertas con estos filtros."}</div>`;
  html += `<div class="nota-chica">Tocá un juego para comparar su precio en todas las tiendas. Se actualiza cada una hora.${ofertas.errores?.length ? " (" + esc(ofertas.errores.join(", ")) + ")" : ""}</div>`;
  return html;
}

function pintarBiblioteca() {
  const b = biblioteca();
  if (!b.length) return `<div class="vacio"><span class="ico">⭐</span>Buscá un juego arriba y tocá <b>☆ Guardar</b> para seguir su precio.<br>Te avisa cuando entra en oferta.</div>${pintarAvisos()}`;
  // Filtro: todos / en oferta / en oferta en una consola
  const opcionesMis = [["todos", "Todos mis juegos"], ["oferta", "🔥 En oferta"], ["Steam", "🔥 En oferta en Steam"], ["Xbox", "🔥 En oferta en Xbox"], ["Nintendo eShop", "🔥 En oferta en Nintendo"]];
  if (!opcionesMis.some(o => o[0] === filtroMis)) filtroMis = "todos";
  const cuantos = k => b.filter(j => k === "oferta" ? ofertasDe(j).length : ofertasDe(j).some(o => o.tienda === k)).length;
  const sel = opcionesMis.find(o => o[0] === filtroMis);
  const barra = `<div class="barra-filtros"><label class="pill${filtroMis !== "todos" ? " activa" : ""}"><span>${esc(sel[1])}</span>
    <select data-filtro="mis">${opcionesMis.map(o => `<option value="${esc(o[0])}"${o[0] === filtroMis ? " selected" : ""}>${esc(o[1])}${o[0] === "todos" ? ` (${b.length})` : ` (${cuantos(o[0])})`}</option>`).join("")}</select></label></div>`;
  const lista = b.map((j, i) => [j, i]).filter(([j]) => filtroMis === "todos" || (filtroMis === "oferta" ? ofertasDe(j).length : ofertasDe(j).some(o => o.tienda === filtroMis)));
  if (!lista.length) return `${barra}<div class="vacio"><span class="ico">🔍</span>Ninguno de tus juegos está en oferta ${filtroMis === "oferta" ? "ahora" : "en " + esc(sel[1].replace("🔥 En oferta en ", ""))}.<br>Te avisamos cuando entre alguno.</div>${pintarAvisos()}`;
  return `${barra}<div class="bib">${lista.map(([j, i]) => {
    // Con una consola elegida, se muestra la oferta de esa consola
    const of = filtroMis !== "todos" && filtroMis !== "oferta" ? ofertasDe(j).find(o => o.tienda === filtroMis) : j.oferta;
    let cambio = "";
    if (j.anterior && j.mejor && j.anterior.moneda === j.mejor.moneda) {
      const dif = j.mejor.valor - j.anterior.valor;
      cambio = `<small class="${dif < 0 ? "baja" : "sube"}">${dif < 0 ? "▼ bajó" : "▲ subió"} ${fmt(Math.abs(dif), j.mejor.moneda)}</small>`;
    }
    const f = new Date(j.fecha).toLocaleDateString("es-AR", {day: "numeric", month: "short"});
    return `<div class="bib-item">${img(j.mini, "mini")}
      <div class="info" data-buscar="${esc(j.titulo)}" data-clave="${esc(j.clave)}" data-pais="${esc(j.pais)}"><div class="nom">${esc(j.titulo)}</div>
        <div class="meta">${of ? `<span class="enoferta">🔥 -${of.pct}% en ${esc(corto(of.tienda))}</span>${hastaTexto(of.termina) ? ` · <span class="vence">${esc(hastaTexto(of.termina))}</span>` : ""}` : j.mejor ? `Más barato en ${esc(corto(j.mejor.tienda))}` : "Sin precio"} · ${f}${j.pais !== "AR" ? " · " + esc(PAISES[j.pais]?.nombre || j.pais) : ""}</div></div>
      <div class="p${of ? " baja" : ""}">${of && of !== j.oferta ? fmt(of.valor, of.moneda) : j.mejor ? fmt(j.mejor.valor, j.mejor.moneda) : "—"}${of && of !== j.oferta ? "" : cambio}</div>
      <button class="x" data-borrar="${i}" aria-label="Quitar">✕</button></div>`;
  }).join("")}</div>
  <div class="acciones"><span style="font-size:.78rem;color:var(--sub)">${revisando ? esc(revisando) : "Se revisan solos al abrir la app."}</span><button class="btn sec chico" id="actualizarTodo"${revisando ? " disabled" : ""}>↻ Actualizar</button></div>
  ${pintarAvisos()}`;
}

/* ---------- Avisos por Telegram ---------- */
let avisosServidor = null, avisosMsg = "";  // ver pintarAvisos más abajo
async function estadoAvisos() {
  try { avisosServidor = (await (await fetch("/api/alertas/estado")).json()).configurado } catch { avisosServidor = false }
  if (!ultimo && vista === "mis") pintar();
}
function pintarAvisos() {
  if (avisosServidor === null) return "";
  const llave = leer("avisosLlave", "");
  let cuerpo;
  if (!avisosServidor) cuerpo = `<div class="sub">Todavía no están configurados en el servidor.</div>`;
  else if (llave) cuerpo = `<div class="sub">✅ Activos: al momento cuando un juego de tu lista entra en oferta o arranca un evento, y a las 10, 16 y 22 con las ofertas nuevas.</div>
      <div class="acciones"><button class="link-btn" id="avisosPrueba">Mandar mensaje de prueba</button><button class="link-btn" id="avisosApagar">Desactivar</button></div>`;
  else if (avisosVinculo) cuerpo = `<div class="sub">1. Tocá el botón: se abre Telegram en el chat de tu bot.<br>2. Tocá <b>Iniciar</b> (o "Start").<br>3. Volvé acá: se conecta solo.</div>
      <div class="acciones"><a class="btn sec chico" href="${esc(avisosVinculo.link)}" target="_blank" rel="noopener">Abrir Telegram</a><span class="sub">Esperando… (código ${esc(avisosVinculo.codigo)})</span></div>`;
  else cuerpo = `<div class="sub">Recibí en Telegram las ofertas de tus juegos y los eventos nuevos al momento, y las ofertas nuevas 3 veces por día.</div>
      <div class="acciones"><span></span><button class="btn chico" id="avisosActivar">Activar</button></div>`;
  return `<div class="avisos"><b>🔔 Avisos por Telegram</b>${cuerpo}${avisosMsg ? `<div class="sub" style="margin-top:6px">${esc(avisosMsg)}</div>` : ""}</div>`;
}
let avisosVinculo = null;
async function avisosEnviar(ruta, extra = {}) {
  const r = await fetch(ruta, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({llave: leer("avisosLlave", ""), ...extra})});
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || "No se pudo");
  return d;
}
const listaParaAvisos = () => biblioteca().map(j => ({clave: j.clave, titulo: j.titulo, pais: j.pais}));
// Manda la lista de Mis juegos al servidor (si los avisos están activos)
async function sincronizarAvisos() {
  if (!leer("avisosLlave", "") || !avisosServidor) return;
  try { await avisosEnviar("/api/alertas", {juegos: listaParaAvisos()}) } catch {}
}
// Después de tocar "Activar": pregunta cada 3 segundos si ya tocaste Iniciar en Telegram
async function esperarVinculo() {
  for (let i = 0; i < 200 && avisosVinculo; i++) {
    await new Promise(ok => setTimeout(ok, 3000));
    if (!avisosVinculo) return;
    try {
      const d = await avisosEnviar("/api/alertas/confirmar", {codigo: avisosVinculo.codigo, juegos: listaParaAvisos()});
      if (d.llave) { guardar("avisosLlave", d.llave); avisosVinculo = null; avisosMsg = "¡Listo! Te mandé un mensaje en Telegram."; pintar(); return }
    } catch (e) { avisosVinculo = null; avisosMsg = "❌ " + e.message; pintar(); return }
  }
}

/* ---------- Alertas de ofertas de Mis juegos ---------- */
let revisando = "";

async function revisarBiblioteca() {
  const b = biblioteca();
  if (!b.length || revisando) return;
  for (let i = 0; i < b.length; i++) {
    revisando = `Revisando precios ${i + 1}/${b.length}…`; if (!ultimo && vista === "mis") pintar();
    try {
      const r = await fetch(`/api/buscar?q=${encodeURIComponent(b[i].titulo)}&pais=${b[i].pais}`);
      actualizarEnBiblioteca(await r.json(), b[i].clave);
    } catch {}
  }
  revisando = ""; guardar("ultimaRevision", String(Date.now()));
  if (!ultimo) pintar(); else actualizarBarra();
}
async function actualizarTodo() { await revisarBiblioteca() }

// Al abrir la app (o volver a ella), revisar Mis juegos si pasó más de media hora.
function revisarSiHaceFalta() {
  if (Date.now() - Number(leer("ultimaRevision", "0")) > 30 * 60 * 1000) revisarBiblioteca();
}
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") revisarSiHaceFalta() });

function pintarAlertas() {
  const enOferta = biblioteca().filter(j => j.oferta && j.pais === $("#pais").value);
  if (!enOferta.length) return "";
  return `<div class="alerta"><b>🔥 ${enOferta.length === 1 ? "Un juego de tu lista está" : enOferta.length + " juegos de tu lista están"} en oferta</b>${enOferta.map(j =>
    `<div class="alerta-item" data-buscar="${esc(j.titulo)}" data-clave="${esc(j.clave)}" data-pais="${esc(j.pais)}">${img(j.mini, "mini")}<span style="flex:1;min-width:0">${esc(j.titulo)}${j.oferta.nueva ? ' <span class="etq nueva">NUEVO</span>' : ""}<span class="t">-${j.oferta.pct}% en ${esc(corto(j.oferta.tienda))}${hastaTexto(j.oferta.termina) ? " · " + esc(hastaTexto(j.oferta.termina)) : ""}</span></span><span class="p">${fmt(j.oferta.valor, j.oferta.moneda)}</span></div>`).join("")}</div>`;
}

// Cuando abrís un juego en oferta, deja de marcarse como "NUEVO".
function marcarVista(clave) {
  const b = biblioteca(); const j = b.find(j => j.clave === clave);
  if (j && j.oferta && j.oferta.nueva) { j.oferta.nueva = false; guardarBiblioteca(b) }
}

/* ---------- Pantalla ---------- */
// Detalle de un juego: lo que pagarías en cada tienda, dónde no está y sus DLC.
function pintarDetalle(g) {
  const {filas, faltan, comparables} = opciones(ultimo, g.clave);
  const mejor = comparables && filas.length > 1 && filas[0].c.valor > 0 ? filas[0] : null;
  let html = filas.length ? `<div class="lista">${filas.map(f => {
    const {it, c, otras} = f;
    const nota = it.titulo.toLowerCase() !== g.titulo.toLowerCase() ? it.titulo : "";
    const pct = c.original ? Math.round((1 - c.valor / c.original) * 100) : 0;
    const etqs = [f === mejor ? '<span class="etq mejor">Más barato</span>' : "", it.es_minimo ? '<span class="etq min">🏆 Mínimo histórico</span>' : "", it.gamepass ? '<span class="etq gp">Game Pass</span>' : "", it.preventa ? '<span class="etq">Preventa</span>' : ""].join("");
    const det = [`<p><a class="link" href="${esc(it.url)}" target="_blank" rel="noopener">Ver en la tienda ↗</a></p>`];
    if (c.original) det.push(`<p>En oferta: antes <span class="tachado">${fmt(c.original, c.moneda)}</span>${pct && hastaTexto(it.termina) ? ` · termina el ${esc(new Date(it.termina).toLocaleDateString("es-AR", {weekday: "long", day: "numeric", month: "long"}))}` : ""}</p>`);
    if (it.minimo) det.push(`<p>📉 Estuvo a <b>${precioMinimo(it)}</b> en ${esc(mesCorto(it.minimo.fecha))}.</p>`);
    if (it.gamepass) det.push(`<p>🎮 Incluido en Game Pass: si tenés la suscripción, lo jugás sin comprarlo.</p>`);
    if (c.partes.length) det.push(`<p>${c.partes.map(esc).join("<br>")}</p>`);
    if (otras.length) det.push(`<p>Otras ediciones en esta tienda:</p><ul>${otras.map(o => `<li><a href="${esc(o.url)}" target="_blank" rel="noopener">${esc(o.titulo)}</a>: ${o.precio_original ? `<span class="rebajado">${fmt(calcular(o).valor, calcular(o).moneda)} <b>-${Math.round((1 - o.precio / o.precio_original) * 100)}%</b></span>` : fmt(calcular(o).valor, calcular(o).moneda)}</li>`).join("")}</ul>`);
    if (f.t.aviso) det.push(`<p class="warn">${esc(f.t.aviso)}</p>`);
    return `<details class="fila${f === mejor ? " mejor" : ""}"><summary>${logo(f.nombre)}
      <span class="quien"><span class="tienda">${esc(f.nombre)}</span>${nota ? `<span class="nota">${esc(nota)}</span>` : ""}${it.minimo && !pct ? `<span class="nota">📉 Estuvo a ${precioMinimo(it)}</span>` : ""}${pct && hastaTexto(it.termina) ? `<span class="nota vence">${esc(hastaTexto(it.termina))}</span>` : ""}${etqs ? `<span class="etqs">${etqs}</span>` : ""}</span>
      <span class="precio${pct ? " rebajado" : ""}">${fmt(c.valor, c.moneda)}${pct ? `<small><s>${fmt(c.original, c.moneda)}</s> <b>-${pct}%</b></small>` : ""}</span>
    </summary><div class="det">${det.join("")}</div></details>`;
  }).join("")}</div>` : "";
  const esperando = ultimo.tiendas.filter(t => t.cargando);
  if (esperando.length) html += `<div class="buscando"><span class="girador"></span>Buscando en ${esperando.map(t => esc(t.tienda)).join(" y ")}…</div>`;
  if (faltan.length) html += `<div class="nota-chica">No está en: ${faltan.map(t => t.buscar_url
    ? `<a href="${esc(t.buscar_url)}" target="_blank" rel="noopener">${esc(t.tienda)}</a>` : esc(t.tienda)).join(", ")}${faltan.some(t => !t.ok) ? " (alguna tienda no respondió)" : ""}</div>`;
  const extras = [];
  for (const t of ultimo.tiendas) for (const r of t.resultados)
    if (r.tipo === "extra" && r.clave.startsWith(g.clave)) extras.push({t, r, c: calcular(r)});
  if (extras.length) html += `<details class="extras"><summary>DLC y extras (${extras.length})</summary><ul>${extras.map(x =>
    `<li><span><a href="${esc(x.r.url)}" target="_blank" rel="noopener">${esc(x.r.titulo)}</a><span class="t">${esc(x.t.tienda)}</span></span><span>${fmt(x.c.valor, x.c.moneda)}</span></li>`).join("")}</ul></details>`;
  return html;
}

const botonGuardar = clave => `<button class="btn sec chico" data-guardar="${esc(clave)}">${enBiblioteca(clave) ? "★ Guardado" : "☆ Guardar"}</button>`;
let abiertos = new Set();  // juegos desplegados en la lista de resultados
let verTodos = false;

function actualizarBarra() {
  const n = biblioteca().filter(j => j.oferta).length;
  for (const b of document.querySelectorAll("#tabbar button")) {
    b.classList.toggle("activa", !ultimo && b.dataset.tab === vista);
    const badge = b.querySelector(".badge");
    if (b.dataset.tab === "mis") { if (n && !badge) b.insertAdjacentHTML("beforeend", `<span class="badge">${n}</span>`); else if (badge) n ? badge.textContent = n : badge.remove() }
  }
  $("#ajustes").hidden = !!ultimo || vista !== "ajustes";
}

// Solo se reemplaza la pantalla si cambió algo (si no, las imágenes titilan).
let htmlAnterior = "";
function poner(res, html) { if (html !== htmlAnterior) { htmlAnterior = html; res.innerHTML = html } }
function pintar() {
  actualizarBarra();
  const res = $("#res");
  if (!ultimo) { poner(res, pintarInicio()); return }
  const volver = '<button class="volver" id="volver">← Volver</button>';
  if (ultimo.cargando) { poner(res, `<div class="angosto">${volver}<div class="esq esq-hero"></div><div class="esq esq-fila"></div><div class="esq esq-fila"></div><div class="esq esq-fila"></div></div>`); return }
  if (ultimo.error) { poner(res, `<div class="angosto">${volver}<div class="vacio error">${esc(ultimo.error)}</div></div>`); return }
  if (!ultimo.juegos.length) {
    poner(res, `<div class="angosto">${volver}` + (ultimo.parcial
      ? '<div class="buscando"><span class="girador"></span>Buscando en las tiendas…</div><div class="esq esq-fila"></div><div class="esq esq-fila"></div>'
      : `<div class="vacio"><span class="ico">🤷</span>No encontré "${esc(ultimo.consulta)}" en ninguna tienda.<br>Probá con menos palabras o con el nombre en inglés.</div>`) + "</div>");
    return;
  }
  const conImp = esAR() && $("#imp").value !== "0";
  let html = volver;
  if (ultimo.corregido) html += `<div class="corregido">Mostrando resultados para <b>${esc(ultimo.buscado)}</b></div>`;
  if (ultimo.juegos.length === 1) {
    const g = ultimo.juegos[0];
    const etqs = enGamePass(ultimo, g.clave) ? '<span class="etq gp">🎮 Incluido en Game Pass</span>' : "";
    html += g.imagen
      ? `<div class="hero">${img(g.imagen, "")}<div class="sombra"></div><div class="info"><h3>${esc(g.titulo)}</h3>${etqs ? `<div class="etqs">${etqs}</div>` : ""}</div></div>`
      : `<div class="titulo-juego"><h3>${esc(g.titulo)}</h3></div>${etqs}`;
    html += `<div class="acciones-juego"><h2 class="sub" style="margin:8px 0">Lo que pagarías${conImp ? " (con impuestos)" : ""}</h2>${botonGuardar(g.clave)}</div>${pintarDetalle(g)}`;
  } else {
    // Varios juegos (una saga, nombres parecidos): todos a la vista con su precio más barato.
    const visibles = verTodos ? ultimo.juegos : ultimo.juegos.slice(0, 12);
    html += `<h2 class="sub">Encontré ${ultimo.juegos.length} juegos${conImp ? " · precios con impuestos" : ""}</h2>`;
    const esperando = ultimo.tiendas.filter(t => t.cargando);
    if (esperando.length) html += `<div class="buscando"><span class="girador"></span>Buscando en ${esperando.map(t => esc(t.tienda)).join(" y ")}…</div>`;
    html += visibles.map(g => {
      const m = mejorOpcion(ultimo, g.clave), o = mejorOferta(ultimo, g.clave);
      const enOferta = o && o.tienda === m?.tienda;
      const precio = m ? `<span class="jprecio${enOferta ? " rebajado" : ""}">${fmt(m.valor, m.moneda)}<small>${enOferta ? `<b>-${o.pct}%</b> · ` : ""}${esc(corto(m.tienda))}</small></span>` : `<span class="jprecio"><small>sin precio</small></span>`;
      const gp = enGamePass(ultimo, g.clave) ? ' <span class="etq gp">Game Pass</span>' : "";
      return `<details class="jcard" data-clave="${esc(g.clave)}"${abiertos.has(g.clave) ? " open" : ""}>
        <summary>${img(g.mini, "mini")}<span class="jtit">${esc(g.titulo)}${enBiblioteca(g.clave) ? " ★" : ""}${gp}</span>${precio}</summary>
        <div class="jbody">${img(g.imagen, "portada-chica")}<div class="acciones-juego"><span></span>${botonGuardar(g.clave)}</div>${pintarDetalle(g)}</div></details>`;
    }).join("");
    if (visibles.length < ultimo.juegos.length) html += `<div class="mas"><button class="btn sec" id="verTodos">Ver todos (${ultimo.juegos.length})</button></div>`;
  }
  poner(res, `<div class="angosto">${html}</div>`);
  if (!ultimo.parcial) for (const g of ultimo.juegos) if (enBiblioteca(g.clave)) { actualizarEnBiblioteca(ultimo, g.clave); marcarVista(g.clave) }
}

/* ---------- Eventos ---------- */
function irAlInicio() { $("#q").value = ""; ultimo = null; pintar(); window.scrollTo({top: 0}) }

// Búsqueda "en vivo": el servidor manda lo de cada tienda apenas responde.
let pedidoBusqueda = 0;
async function buscarEnVivo(url, n) {
  const r = await fetch(url + "&stream=1");
  if (!r.ok || !r.body || !r.body.getReader) throw new Error("sin stream");
  const lector = r.body.getReader(), dec = new TextDecoder();
  let buf = "", final = null;
  for (;;) {
    const {done, value} = await lector.read();
    if (done) break;
    buf += dec.decode(value, {stream: true});
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const linea = buf.slice(0, i); buf = buf.slice(i + 2);
      if (!linea.startsWith("data: ")) continue;
      const d = JSON.parse(linea.slice(6));
      if (n !== pedidoBusqueda) { lector.cancel().catch(() => {}); return null }
      if (!d.parcial) final = d;
      else if (ultimo && !ultimo.cargando && !ultimo.parcial) continue;
      ultimo = d; pintar();
    }
  }
  if (!final) throw new Error("incompleto");
  return final;
}

async function buscar(q, desdeHistorial, abrir) {
  // Guardar en el historial, así el gesto/botón "atrás" del celular vuelve al inicio.
  if (!desdeHistorial) { try { history.pushState({q}, "", "#" + encodeURIComponent(q)) } catch {} }
  $("#q").value = q; $("#q").blur();
  const n = ++pedidoBusqueda;
  ultimo = {cargando: true}; abiertos = new Set(abrir ? [abrir] : []); verTodos = false; ocultarSugerencias(); pintar(); window.scrollTo({top: 0});
  const url = `/api/buscar?q=${encodeURIComponent(q)}&pais=${$("#pais").value}`;
  try {
    if (await buscarEnVivo(url, n) === null) return;
  } catch {
    try {
      const d = await (await fetch(url)).json();
      if (n !== pedidoBusqueda) return;
      ultimo = d;
    } catch { if (n === pedidoBusqueda) ultimo = {error: "No se pudo conectar con el servidor. Si recién lo abriste, esperá un minuto y probá de nuevo."} }
  }
  if (n === pedidoBusqueda) pintar();
}
$("#res").addEventListener("change", e => {
  const f = e.target.dataset && e.target.dataset.filtro;
  if (!f) return;
  const v = e.target.value;
  if (f === "orden") { ordenOfertas = v; guardar("ordenOfertas", v) }
  if (f === "evento") { filtroEvento = v; guardar("filtroEvento", v) }
  if (f === "pct") { filtroPct = Number(v); guardar("pctMin", v) }
  if (f === "tienda") { filtroTienda = v; guardar("filtroTienda", v) }
  if (f === "editor") { filtroEditor = v; guardar("filtroEditor", v) }
  if (f === "genero") { filtroGenero = v; guardar("filtroGenero", v) }
  if (f === "mis") { filtroMis = v; guardar("filtroMis", v) }
  mostrarOfertas = 40; pintar();
});
$("#res").addEventListener("toggle", e => {
  const c = e.target.closest && e.target.closest(".jcard");
  if (c && e.target === c) c.open ? abiertos.add(c.dataset.clave) : abiertos.delete(c.dataset.clave);
}, true);
$("#f").addEventListener("submit", e => { e.preventDefault(); const q = $("#q").value.trim(); if (q) buscar(q) });
$("#q").addEventListener("input", () => {
  if (!$("#q").value && ultimo && !ultimo.cargando) { ultimo = null; pintar() }
  pedirSugerencias();
});
/* ---------- Autocompletar ---------- */
let timerSug = null, pedidoSug = 0;
function ocultarSugerencias() { $("#sug").hidden = true; $("#sug").innerHTML = "" }
function pedirSugerencias() {
  clearTimeout(timerSug);
  const q = $("#q").value.trim();
  if (q.length < 2) { ocultarSugerencias(); return }
  timerSug = setTimeout(async () => {
    const n = ++pedidoSug;
    try {
      const r = await (await fetch(`/api/sugerir?q=${encodeURIComponent(q)}`)).json();
      if (n !== pedidoSug || document.activeElement !== $("#q")) return;  // llegó tarde o ya se buscó
      const lista = r.sugerencias || [];
      if (!lista.length) { ocultarSugerencias(); return }
      $("#sug").innerHTML = lista.map(t => `<button type="button" class="sug" data-sug="${esc(t)}">${esc(t)}</button>`).join("");
      $("#sug").hidden = false;
    } catch {}
  }, 250);
}
$("#sug").addEventListener("pointerdown", e => e.preventDefault());  // que el campo no pierda el foco antes del toque
$("#sug").addEventListener("click", e => { const b = e.target.closest("[data-sug]"); if (b) buscar(b.dataset.sug) });
$("#q").addEventListener("blur", () => setTimeout(ocultarSugerencias, 150));
$("#res").addEventListener("click", e => {
  const el = e.target.closest("[data-guardar],[data-buscar],[data-borrar],[data-modo],#actualizarTodo,#masOfertas,#volver,#limpiarFiltros,#verTodos,#avisosActivar,#avisosPrueba,#avisosApagar");
  if (!el) return;
  if (el.dataset.modo) { modoOfertas = el.dataset.modo; guardar("modoOfertas", modoOfertas); pintar() }
  else if (el.id === "verTodos") { verTodos = true; pintar() }
  else if (el.id === "limpiarFiltros") {
    filtroPct = 10; filtroTienda = "todas"; filtroGenero = "todos"; filtroEvento = "todos"; filtroEditor = "todos";
    for (const k of ["pctMin", "filtroTienda", "filtroEditor", "filtroGenero", "filtroEvento"]) guardar(k, "");
    mostrarOfertas = 40; pintar();
  }
  else if (el.id === "masOfertas") { mostrarOfertas += 40; pintar() }
  else if (el.dataset.buscar) { if (el.dataset.pais && el.dataset.pais !== $("#pais").value) { $("#pais").value = el.dataset.pais; actualizarAjustes() } buscar(el.dataset.buscar, false, el.dataset.clave) }
  else if (el.dataset.borrar) { const b = biblioteca(); b.splice(Number(el.dataset.borrar), 1); guardarBiblioteca(b); pintar(); sincronizarAvisos() }
  else if (el.id === "avisosActivar") {
    avisosMsg = ""; pintar();
    avisosEnviar("/api/alertas/vincular").then(d => { avisosVinculo = d; pintar(); esperarVinculo() })
      .catch(e => { avisosMsg = "❌ " + e.message; pintar() });
  }
  else if (el.id === "avisosPrueba") {
    avisosMsg = "Enviando…"; pintar();
    avisosEnviar("/api/alertas/prueba").then(() => { avisosMsg = "Mensaje de prueba enviado." }).catch(e => { avisosMsg = "❌ " + e.message }).finally(pintar);
  }
  else if (el.id === "avisosApagar") {
    avisosEnviar("/api/alertas/desactivar").catch(() => {});
    guardar("avisosLlave", ""); avisosMsg = "Avisos desactivados."; pintar();
  }
  else if (el.dataset.guardar) alternarGuardado(el.dataset.guardar);
  else if (el.id === "volver") { if (history.state && history.state.q) history.back(); else irAlInicio() }
  else if (el.id === "actualizarTodo") actualizarTodo();
});
$("#tabbar").addEventListener("click", e => {
  const b = e.target.closest("[data-tab]");
  if (!b) return;
  const misma = !ultimo && vista === b.dataset.tab;
  vista = b.dataset.tab; guardar("vista", vista);
  if (ultimo) { pedidoBusqueda++; $("#q").value = ""; ultimo = null }
  pintar(); window.scrollTo({top: 0, behavior: misma ? "smooth" : "auto"});
});
$("#pais").addEventListener("change", () => { guardar("pais", $("#pais").value); actualizarAjustes(); pintar() });
$("#imp").addEventListener("change", () => { guardar("imp2", $("#imp").value); actualizarAjustes(); pintar() });
$("#tipoDolar").addEventListener("change", () => { guardar("tipoDolar2", $("#tipoDolar").value); actualizarAjustes(); pintar() });
$("#logo").addEventListener("click", () => { if (history.state && history.state.q) history.back(); else irAlInicio() });
window.addEventListener("popstate", e => { if (e.state && e.state.q) buscar(e.state.q, true); else irAlInicio() });
// Al bajar, el encabezado se achica (queda solo el buscador)
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
actualizarAjustes(); pintar(); cargarDolar().then(revisarSiHaceFalta); estadoAvisos();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------
# Servidor
# --------------------------------------------------------------------------

class Manejador(BaseHTTPRequestHandler):
    server_version = "PreciosJuegos/2.0"

    def _enviar(self, codigo, cuerpo, tipo, cache=None):
        if isinstance(cuerpo, str):
            cuerpo = cuerpo.encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        if cache:
            self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(cuerpo)

    def _json(self, datos, codigo=200):
        self._enviar(codigo, json.dumps(datos, ensure_ascii=False), "application/json; charset=utf-8")

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        ruta = urllib.parse.urlparse(self.path).path
        try:
            largo = min(int(self.headers.get("Content-Length") or 0), 200_000)
            datos = json.loads(self.rfile.read(largo) or b"{}")
        except Exception:
            return self._json({"error": "Pedido inválido"}, 400)
        if ruta.startswith("/api/alertas"):
            if not alertas_configuradas():
                return self._json({"error": "Los avisos todavía no están configurados en el servidor"}, 503)
            try:
                if ruta == "/api/alertas/vincular":
                    return self._json(vincular_inicio())
                if ruta == "/api/alertas/confirmar":
                    llave = vincular_confirmar(str(datos.get("codigo", "")))
                    if not llave:
                        return self._json({"esperando": True})
                    actualizar_lista_alertas(datos.get("juegos") or [])
                    estado, _ = leer_alertas()
                    enviar_aviso("✅ *Avisos de Precios de Juegos activados.* Te voy a escribir cuando un juego de tu lista entre en oferta y cuando arranque un evento de ofertas (al momento), y a las 10, 16 y 22 con las ofertas nuevas.", estado["chat_id"])
                    return self._json({"ok": True, "llave": llave})
                if not llave_valida(str(datos.get("llave", ""))):
                    return self._json({"error": "Los avisos no están conectados en este celular. Tocá Activar."}, 403)
                if ruta == "/api/alertas/prueba":
                    estado, _ = leer_alertas()
                    enviar_aviso("🔔 Mensaje de prueba de *Precios de Juegos*. ¡Funciona!", estado["chat_id"])
                    return self._json({"ok": True})
                if ruta == "/api/alertas":
                    n = actualizar_lista_alertas(datos.get("juegos") or [])
                    return self._json({"ok": True, "juegos": n})
                if ruta == "/api/alertas/desactivar":
                    with _alertas_lock:
                        estado, sha = leer_alertas()
                        estado.update(chat_id=None, llave="", juegos=[])
                        guardar_alertas(estado, sha)
                    return self._json({"ok": True})
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:
                print(f"[avisos] {type(e).__name__}: {e}", file=sys.stderr)
                return self._json({"error": f"No se pudo: {describir_error(e)}"}, 502)
        self._json({"error": "No encontrado"}, 404)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        args = urllib.parse.parse_qs(url.query)
        ruta = url.path

        if ruta == "/":
            pagina = HTML.replace("__PAISES__", json.dumps(PAISES, ensure_ascii=False))
            return self._enviar(200, pagina, "text/html; charset=utf-8")
        if ruta == "/api/buscar":
            q = (args.get("q") or [""])[0].strip()[:100]
            pais = (args.get("pais") or ["AR"])[0].upper()
            if pais not in PAISES:
                pais = "AR"
            if not q:
                return self._json({"error": "Falta el nombre del juego"}, 400)
            if not (args.get("stream") or [""])[0]:
                return self._json(enriquecer(buscar_todo(q, pais), pais))
            # Resultados en vivo: cada tienda se manda apenas responde (formato "event-stream").
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            cortado = [False]

            def mandar(datos):
                if cortado[0]:
                    return
                try:
                    texto = json.dumps(enriquecer(datos, pais), ensure_ascii=False)
                    self.wfile.write(f"data: {texto}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except OSError:
                    cortado[0] = True  # cerraron la app o buscaron otra cosa
            mandar(buscar_todo(q, pais, parcial=mandar))
            return
        if ruta == "/api/alertas/estado":
            return self._json({"configurado": alertas_configuradas()})
        if ruta == "/api/estado":
            r = estado_tiendas()
            return self._json(r, 200 if r["ok"] else 503)  # 503 hace fallar la revisión de GitHub
        if ruta == "/api/sugerir":
            q = (args.get("q") or [""])[0].strip()[:60]
            return self._json({"sugerencias": sugerencias(q)})
        if ruta == "/api/descuentos":
            pais = (args.get("pais") or ["AR"])[0].upper()
            pais = pais if pais in PAISES else "AR"
            datos = ofertas_para(pais)
            if pais in _ofertas_json and not datos.get("cargando"):
                return self._enviar(200, _ofertas_json[pais], "application/json; charset=utf-8")
            return self._json(datos)
        if ruta == "/api/dolar":
            try:
                return self._json(cotizacion_dolar())
            except Exception as e:
                return self._json({"error": describir_error(e)}, 502)
        if ruta == "/manifest.json":
            return self._enviar(200, json.dumps(MANIFEST), "application/manifest+json", "public, max-age=86400")
        ic = icono(ruta)
        if ic:
            return self._enviar(200, ic[0], ic[1], "public, max-age=604800")
        if ruta == "/sw.js":
            return self._enviar(200, SERVICE_WORKER, "text/javascript; charset=utf-8", "no-cache")
        if ruta == "/healthz":
            return self._enviar(200, "ok", "text/plain")
        self._enviar(404, "No encontrado", "text/plain; charset=utf-8")

    def log_message(self, formato, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), formato % args))


# --------------------------------------------------------------------------
# Avisos por Telegram
# --------------------------------------------------------------------------
# Configuración, en variables de entorno de Render (nunca en el código, que es público):
#   TELEGRAM_TOKEN         el código del bot que da @BotFather en Telegram
#   GITHUB_TOKEN_ALERTAS   token de GitHub con permiso de escribir el repositorio
# La conexión con tu chat se hace desde la app ("Activar" -> se abre Telegram -> Iniciar).
# La lista de juegos, el chat y lo ya avisado se guardan en el archivo alertas.json de
# la rama "datos-alertas" del repositorio (así no se pierde cuando Render reinicia).
# Para probar en la compu: ALERTAS_ARCHIVO=archivo.json y TELEGRAM_PRUEBA=1.

REPO_ALERTAS = os.environ.get("REPO_ALERTAS", "facturacion-create/Precio-Juegos")
HORARIOS_OFERTAS_NUEVAS = (10, 16, 22)  # horas (Argentina) del aviso de ofertas nuevas


def _hay_donde_guardar():
    return bool(os.environ.get("GITHUB_TOKEN_ALERTAS") or os.environ.get("ALERTAS_ARCHIVO"))


def _leer_archivo(nombre):
    """(datos, sha) de un archivo JSON de la rama datos-alertas (o (None, None) si no existe)."""
    local = os.environ.get("ALERTAS_ARCHIVO")
    if local:
        try:
            with open(os.path.join(os.path.dirname(local) or ".", nombre)) as f:
                return json.load(f), None
        except OSError:
            return None, None
    try:
        import base64
        r = _github("GET", f"contents/{nombre}?ref={RAMA_ALERTAS}")
        return json.loads(base64.b64decode(r["content"]).decode()), r["sha"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, None
        raise


def _guardar_archivo(nombre, datos, sha):
    local = os.environ.get("ALERTAS_ARCHIVO")
    texto = json.dumps(datos, ensure_ascii=False, separators=(",", ":"))
    if local:
        with open(os.path.join(os.path.dirname(local) or ".", nombre), "w") as f:
            f.write(texto)
        return None
    import base64
    try:
        _github("GET", f"git/ref/heads/{RAMA_ALERTAS}")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        base = _github("GET", "git/ref/heads/main")["object"]["sha"]
        _github("POST", "git/refs", {"ref": f"refs/heads/{RAMA_ALERTAS}", "sha": base})
    cuerpo = {"message": f"Actualizar {nombre}", "branch": RAMA_ALERTAS,
              "content": base64.b64encode(texto.encode()).decode()}
    if sha:
        cuerpo["sha"] = sha
    try:
        return _github("PUT", f"contents/{nombre}", cuerpo).get("content", {}).get("sha")
    except urllib.error.HTTPError as e:
        if e.code not in (409, 422):
            raise
        # No sabíamos la versión actual del archivo: buscarla y reintentar una vez
        cuerpo["sha"] = _github("GET", f"contents/{nombre}?ref={RAMA_ALERTAS}")["sha"]
        return _github("PUT", f"contents/{nombre}", cuerpo).get("content", {}).get("sha")


# --- Game Pass: qué juegos de Xbox están incluidos en la suscripción ---
def ids_gamepass(pais):
    return cacheado(("gamepass", pais), lambda: set(_xbox_ids_gamepass(pais)), ttl=6 * 3600)


def marcar_gamepass(tienda, r, ids):
    if tienda.startswith("Xbox") and r.get("url", "").rsplit("/", 1)[-1] in ids:
        r["gamepass"] = True


# --- Mínimo histórico: el precio más bajo visto de cada juego en cada tienda ---
# historial.json (rama datos-alertas): {clave: [precio mínimo, fecha, moneda, desde cuándo se sigue]}
_hist = {"datos": None, "sha": None, "cambio": False, "guardado": 0}
_hist_lock = threading.Lock()
DIAS_PARA_MINIMO = 30  # recién con un mes de datos se puede decir "precio más bajo"


def _hist_datos():
    if _hist["datos"] is None:
        with _hist_lock:
            if _hist["datos"] is None:
                datos = None
                if _hay_donde_guardar():
                    try:
                        datos, _hist["sha"] = _leer_archivo("historial.json")
                    except Exception as e:
                        print(f"[historial] {type(e).__name__}: {e}", file=sys.stderr)
                _hist["datos"] = datos or {}
    return _hist["datos"]


def _dias(desde, hasta):
    try:
        return (date.fromisoformat(hasta) - date.fromisoformat(desde)).days
    except ValueError:
        return 0


def historial_anotar(tienda, r):
    """Suma al resultado 'minimo' (estuvo más barato) o 'es_minimo' (es el más bajo
    visto) y registra el precio de hoy."""
    precio, moneda = r.get("precio") or 0, r.get("moneda") or ""
    if precio <= 0 or r.get("tipo") == "extra":
        return
    hoy = time.strftime("%Y-%m-%d", time.gmtime())
    k = hashlib.sha1(f'{tienda.split()[0]}|{normalizar(r.get("titulo", ""))}'.encode()).hexdigest()[:12]
    datos = _hist_datos()
    reg = datos.get(k)
    if reg and reg[2] != moneda:
        reg = None
    if reg:
        minimo, fecha, _, desde = reg
        if minimo < precio * 0.97:
            r["minimo"] = {"precio": minimo, "fecha": fecha}
        elif r.get("precio_original") and precio <= minimo * 1.001 and _dias(desde, hoy) >= DIAS_PARA_MINIMO:
            r["es_minimo"] = True
    # Los mínimos de hace más de 6 meses se renuevan (los precios en pesos suben con la inflación).
    if not reg or precio < reg[0] or _dias(reg[1], hoy) > 180:
        with _hist_lock:
            datos[k] = [precio, hoy, moneda, reg[3] if reg else hoy]
            _hist["cambio"] = True


def historial_guardar():
    """Guarda en GitHub como mucho cada 6 horas, y solo si hubo cambios."""
    if not _hist["cambio"] or not _hay_donde_guardar() or time.time() - _hist["guardado"] < 6 * 3600:
        return
    try:
        with _hist_lock:
            copia = dict(_hist["datos"])
            _hist["cambio"] = False
        _hist["sha"] = _guardar_archivo("historial.json", copia, _hist["sha"])
        _hist["guardado"] = time.time()
    except Exception as e:
        _hist["cambio"] = True
        print(f"[historial] {type(e).__name__}: {e}", file=sys.stderr)


def enriquecer(datos, pais):
    """Agrega Game Pass y mínimo histórico a los resultados de una búsqueda."""
    try:
        ids = ids_gamepass(pais)
        for t in datos.get("tiendas", []):
            for r in t.get("resultados", []):
                marcar_gamepass(t["tienda"], r, ids)
                historial_anotar(t["tienda"], r)
    except Exception as e:
        print(f"[enriquecer] {type(e).__name__}: {e}", file=sys.stderr)
    return datos


# Cuándo se vio cada oferta por primera vez (Steam y Xbox no lo informan; Nintendo sí).
_primera_vez = {"datos": None, "sha": None}


def marcar_recientes(items):
    """Pone en cada oferta 'desde' = cuándo empezó (Nintendo) o cuándo la vimos por
    primera vez. La primera vez de todas no se sabe: queda sin fecha ('antes')."""
    import hashlib
    marca = lambda i: hashlib.sha1(f'{i["url"]}|{i["descuento"]}'.encode()).hexdigest()[:10]
    if _primera_vez["datos"] is None:
        try:
            _primera_vez["datos"], _primera_vez["sha"] = _leer_archivo("primera_vez.json") if _hay_donde_guardar() else (None, None)
        except Exception as e:
            print(f"[recientes] {type(e).__name__}: {e}", file=sys.stderr)
        punto_de_partida = _primera_vez["datos"] is None
        _primera_vez["datos"] = _primera_vez["datos"] or {}
    else:
        punto_de_partida = False
    vistos = _primera_vez["datos"]
    ahora = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    nuevos = {}
    for i in items:
        m = marca(i)
        cuando = vistos.get(m, "")
        if m not in vistos:
            cuando = "" if punto_de_partida else ahora  # la primera vez no sabemos desde cuándo
        nuevos[m] = cuando
        if not i.get("desde"):  # Nintendo ya trae la fecha real
            i["desde"] = cuando or None
    cambio = set(nuevos) != set(vistos)
    _primera_vez["datos"] = nuevos  # solo las ofertas vigentes: el archivo no crece
    if cambio and _hay_donde_guardar():
        try:
            _primera_vez["sha"] = _guardar_archivo("primera_vez.json", nuevos, _primera_vez["sha"])
        except Exception as e:
            print(f"[recientes] {type(e).__name__}: {e}", file=sys.stderr)
            _primera_vez["sha"] = None
RAMA_ALERTAS = "datos-alertas"
_alertas_lock = threading.Lock()


def alertas_configuradas():
    return bool(os.environ.get("TELEGRAM_TOKEN")
                and (os.environ.get("GITHUB_TOKEN_ALERTAS") or os.environ.get("ALERTAS_ARCHIVO")))


def _telegram(metodo, **params):
    if os.environ.get("TELEGRAM_PRUEBA"):
        if metodo == "getMe":
            return {"result": {"username": "PreciosDeJuegosPruebaBot"}}
        if metodo == "getUpdates":
            return {"result": [{"update_id": 1, "message": {"chat": {"id": 999}, "text": f"/start {c}"}} for c in _codigos]}
        print(f"[TELEGRAM {metodo}]\n{params.get('text', '')}", file=sys.stderr)
        return {"result": {}}
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/{metodo}"
    req = urllib.request.Request(url, data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode())


_codigos = {}  # código de vinculación -> momento en que se pidió


def vincular_inicio():
    """Genera un código para conectar tu chat de Telegram (vale 10 minutos)."""
    import secrets
    ahora = time.time()
    for c, t in list(_codigos.items()):
        if ahora - t > 600:
            _codigos.pop(c, None)
    codigo = "".join(secrets.choice("0123456789") for _ in range(6))
    _codigos[codigo] = ahora
    bot = _telegram("getMe")["result"]["username"]
    return {"codigo": codigo, "bot": bot, "link": f"https://t.me/{bot}?start={codigo}"}


def vincular_confirmar(codigo):
    """Busca en los mensajes del bot el '/start <código>' y guarda ese chat.
    Devuelve la llave para que la app pueda actualizar la lista (o None si todavía no llegó)."""
    import secrets
    if codigo not in _codigos:
        raise ValueError("El código venció: tocá Activar de nuevo")
    for u in reversed(_telegram("getUpdates", timeout=0, allowed_updates=["message"]).get("result", [])):
        m = u.get("message") or {}
        if (m.get("text") or "").strip() in (f"/start {codigo}", codigo):
            with _alertas_lock:
                estado, sha = leer_alertas()
                estado["chat_id"] = m["chat"]["id"]
                estado["llave"] = secrets.token_urlsafe(24)
                guardar_alertas(estado, sha)
            _codigos.pop(codigo, None)
            _telegram("getUpdates", offset=u["update_id"] + 1, timeout=0)  # marcar como leído
            return estado["llave"]
    return None


def llave_valida(llave):
    estado, _ = leer_alertas()
    return bool(llave) and llave == estado.get("llave")


def _github(metodo, ruta, datos=None):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO_ALERTAS}/{ruta}", method=metodo,
        data=json.dumps(datos).encode() if datos is not None else None,
        headers={"Authorization": f"Bearer {os.environ.get('GITHUB_TOKEN_ALERTAS', '')}",
                 "Accept": "application/vnd.github+json", "User-Agent": USER_AGENT,
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode() or "{}")


def leer_alertas():
    """(estado, sha). Estado vacío si todavía no existe."""
    vacio = {"juegos": [], "avisados": {}, "eventos_vistos": [], "ofertas_pct": {}, "ultimo_turno": None,
             "chat_id": None, "llave": ""}
    archivo = os.environ.get("ALERTAS_ARCHIVO")
    if archivo:
        try:
            with open(archivo) as f:
                return {**vacio, **json.load(f)}, None
        except OSError:
            return vacio, None
    try:
        r = _github("GET", f"contents/alertas.json?ref={RAMA_ALERTAS}")
        import base64
        return {**vacio, **json.loads(base64.b64decode(r["content"]).decode())}, r["sha"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return vacio, None
        raise


def guardar_alertas(estado, sha):
    archivo = os.environ.get("ALERTAS_ARCHIVO")
    texto = json.dumps(estado, ensure_ascii=False, indent=1)
    if archivo:
        with open(archivo, "w") as f:
            f.write(texto)
        return None
    import base64
    try:
        _github("GET", f"git/ref/heads/{RAMA_ALERTAS}")
    except urllib.error.HTTPError as e:  # crear la rama la primera vez
        if e.code != 404:
            raise
        base = _github("GET", "git/ref/heads/main")["object"]["sha"]
        _github("POST", "git/refs", {"ref": f"refs/heads/{RAMA_ALERTAS}", "sha": base})
    datos = {"message": "Actualizar avisos de ofertas", "branch": RAMA_ALERTAS,
             "content": base64.b64encode(texto.encode()).decode()}
    if sha:
        datos["sha"] = sha
    return _github("PUT", "contents/alertas.json", datos).get("content", {}).get("sha")


def enviar_aviso(texto, chat_id):
    """Manda el aviso por Telegram (negritas con *texto*; divide si es muy largo)."""
    if not chat_id:
        return
    partes, actual = [], ""
    for linea in texto.split("\n"):
        if len(actual) + len(linea) > 3500:
            partes.append(actual)
            actual = ""
        actual += linea + "\n"
    partes.append(actual)
    for parte in (p.strip() for p in partes if p.strip()):
        cuerpo = html.escape(parte)
        cuerpo = re.sub(r"\*(.+?)\*", r"<b>\1</b>", cuerpo)
        _telegram("sendMessage", chat_id=chat_id, text=cuerpo, parse_mode="HTML", disable_web_page_preview=True)


def _precio_final(precio, moneda):
    """Precio con impuestos (IVA 21% + IIBB 2%) en pesos, con el dólar oficial."""
    if moneda == "USD":
        try:
            precio *= cotizacion_dolar()["oficial"]["venta"]
        except Exception:
            return f"US$ {precio:.2f}"
    elif moneda != "ARS":
        return f"{moneda} {precio:.2f}"
    return "$ " + f"{precio * 1.23:,.0f}".replace(",", ".")


CONSOLAS = (("Steam", "🖥️ *Steam* (PC)"), ("Xbox", "🟢 *Xbox*"), ("Nintendo", "🔴 *Nintendo Switch*"))


def _por_consola(filas, maximo=None):
    """Agrupa renglones (tienda, texto) bajo un título por consola: Steam, Xbox, Nintendo."""
    salida = []
    for prefijo, titulo in CONSOLAS:
        suyas = [txt for tienda, txt in filas if tienda.startswith(prefijo)]
        if not suyas:
            continue
        salida += ["", titulo]
        salida += suyas[:maximo] if maximo else suyas
        if maximo and len(suyas) > maximo:
            salida.append(f"   …y {len(suyas) - maximo} más en la app")
    return salida


def _fecha_corta(iso):
    try:
        return f"{int(iso[8:10])}/{int(iso[5:7])}"
    except Exception:
        return ""


def revisar_alertas(pais="AR"):
    """Arma un mensaje con lo nuevo desde la última revisión y lo manda por Telegram."""
    if not alertas_configuradas():
        return None
    with _alertas_lock:
        estado, sha = leer_alertas()
        if not estado.get("chat_id"):
            return None  # todavía no se conectó el chat desde la app
        antes = json.dumps(estado, sort_keys=True)
        lineas, mis_ofertas = [], []
        hoy = int(time.time() // 86400)
        estado.setdefault("sin_oferta", {})
        # 1) Juegos de la lista en oferta
        for j in estado.get("juegos", []):
            try:
                datos = buscar_todo(j["titulo"], j.get("pais", pais))
            except Exception:
                continue
            for t in datos["tiendas"]:
                mismos = [r for r in t["resultados"] if r.get("clave") == j["clave"] and r.get("tipo") != "extra"
                          and r.get("precio_original") and r["precio"] > 0]
                clave_aviso = f'{j["clave"]}|{t["tienda"]}'
                if not mismos:
                    # Puede ser que la tienda no contestó bien esta vez: se olvida lo avisado
                    # recién cuando la oferta falta por más de un día (si no, se repetía el aviso).
                    if clave_aviso in estado["avisados"]:
                        desde = estado["sin_oferta"].setdefault(clave_aviso, int(time.time()))
                        if time.time() - desde >= 24 * 3600:
                            estado["avisados"].pop(clave_aviso, None)
                            estado["sin_oferta"].pop(clave_aviso, None)
                    continue
                estado["sin_oferta"].pop(clave_aviso, None)
                r = min(mismos, key=lambda r: r["precio"])
                pct = round((1 - r["precio"] / r["precio_original"]) * 100)
                if estado["avisados"].get(clave_aviso, 0) >= pct:
                    continue  # ya avisado (o era mejor oferta)
                estado["avisados"][clave_aviso] = pct
                fin = f' · hasta el {_fecha_corta(r["termina"])}' if r.get("termina") else ""
                mis_ofertas.append((t["tienda"], f'• *{j["titulo"]}*  -{pct}% → {_precio_final(r["precio"], r["moneda"])}{fin}'))
        if mis_ofertas:
            lineas += ["⭐ *TUS JUEGOS EN OFERTA*"] + _por_consola(mis_ofertas)
        # 2) Eventos nuevos
        ofertas = _ofertas_listas.get(pais) or {}
        nuevos = [e for e in ofertas.get("eventos", []) if e["nombre"] not in estado["eventos_vistos"]]
        if nuevos:
            if lineas:
                lineas += ["", "━━━━━━━━━━", ""]
            filas = []
            for e in nuevos:
                fin = f' · hasta el {_fecha_corta(e["termina"])}' if e.get("termina") else ""
                for tienda in e["tiendas"]:
                    filas.append((tienda, f'• {e["nombre"]} ({e["n"]} ofertas{fin})'))
                estado["eventos_vistos"].append(e["nombre"])
            lineas += ["🎉 *EVENTOS DE OFERTAS NUEVOS*"] + _por_consola(filas)
        vigentes = {e["nombre"] for e in ofertas.get("eventos", [])}
        if ofertas.get("eventos") is not None:  # olvidar los que terminaron (por si vuelven)
            estado["eventos_vistos"] = [n for n in estado["eventos_vistos"] if n in vigentes]
        # 3) Ofertas nuevas: 3 veces por día, las que aparecieron desde el aviso anterior
        #    (detecta cuando una tienda libera varias ofertas o bajan precios de golpe).
        ahora_ar = time.gmtime(time.time() - 3 * 3600)
        turnos = [h for h in HORARIOS_OFERTAS_NUEVAS if h <= ahora_ar.tm_hour]
        turno = f'{time.strftime("%Y-%m-%d", ahora_ar)}-{turnos[-1]}' if turnos else None
        items = ofertas.get("items") or []
        if items:
            import hashlib
            # Memoria de 30 días por oferta (url -> [mayor % visto, día en que se vio por última vez]):
            # una oferta que vuelve a aparecer no se avisa de nuevo, salvo que haya bajado más.
            marca = lambda i: hashlib.sha1(i["url"].encode()).hexdigest()[:10]
            memoria = estado.get("ofertas_pct")
            if not memoria:
                estado["ofertas_pct"] = {marca(i): [i["descuento"], hoy] for i in items}  # punto de partida
                estado.pop("ofertas_vistas", None)
                estado["ultimo_turno"] = turno
            elif turno and estado.get("ultimo_turno") != turno:
                nuevas, juegos_vistos = [], set()
                candidatas = []
                for i in items:
                    antes_pct = (memoria.get(marca(i)) or [0])[0]
                    if i["descuento"] > antes_pct and (i["descuento"] >= 40 or i.get("de_nintendo")):
                        candidatas.append(dict(i, _antes=antes_pct))
                for i in sorted(candidatas, key=lambda i: (i.get("pop", 1), -i["descuento"])):
                    c = (clave(i["titulo"]), i["tienda"].split()[0])  # un renglón por juego en cada consola
                    if c not in juegos_vistos:
                        juegos_vistos.add(c)
                        nuevas.append(i)
                if len(nuevas) > 300:
                    nuevas = []  # cambio grande en la lista (ej. se suman tiendas): se toma como nuevo punto de partida
                if nuevas:
                    if lineas:
                        lineas += ["", "━━━━━━━━━━", ""]
                    filas = []
                    for i in nuevas:
                        fin = f' · hasta el {_fecha_corta(i["termina"])}' if i.get("termina") else ""
                        mas = f' (bajó más: antes -{i["_antes"]}%)' if i["_antes"] else ""
                        filas.append((i["tienda"], f'• {i["titulo"]}  -{i["descuento"]}% → {_precio_final(i["precio"], i["moneda"])}{mas}{fin}'))
                    lineas += [f"🆕 *OFERTAS NUEVAS* ({len(nuevas)})"] + _por_consola(filas, maximo=6)
                for i in items:
                    m = marca(i)
                    previo = memoria.get(m)
                    # si la oferta había terminado (no se vio ayer), se guarda el % de ahora
                    memoria[m] = [max(i["descuento"], previo[0]) if previo and hoy - previo[1] <= 1 else i["descuento"], hoy]
                estado["ofertas_pct"] = {m: v for m, v in memoria.items() if hoy - v[1] <= 30}
                estado["ultimo_turno"] = turno
        estado.pop("resumenes", None)
        estado.pop("ultimo_resumen", None)
        if lineas:
            lineas += ["", "👉 Ver todo en la app: https://precio-juegos.onrender.com"]
            enviar_aviso("\n".join(lineas).strip(), estado["chat_id"])
        if json.dumps(estado, sort_keys=True) != antes:  # guardar en GitHub solo si algo cambió
            guardar_alertas(estado, sha)
        return "\n".join(lineas)


def actualizar_lista_alertas(juegos):
    with _alertas_lock:
        estado, sha = leer_alertas()
        antes = json.dumps(estado, sort_keys=True)
        claves = {j.get("clave") for j in juegos}
        estado["juegos"] = [{"clave": j["clave"], "titulo": j["titulo"], "pais": j.get("pais", "AR")}
                            for j in juegos if j.get("clave") and j.get("titulo")][:100]
        # olvidar lo avisado de juegos que se sacaron de la lista
        estado["avisados"] = {k: v for k, v in estado["avisados"].items() if k.split("|")[0] in claves}
        estado["sin_oferta"] = {k: v for k, v in (estado.get("sin_oferta") or {}).items() if k in estado["avisados"]}
        if json.dumps(estado, sort_keys=True) != antes:
            guardar_alertas(estado, sha)
        return len(estado["juegos"])


_ofertas_listas = {}       # país -> última lista de ofertas terminada
_armando = set()
_armando_lock = threading.Lock()


def armar_ofertas(pais):
    """Arma la lista de ofertas (tarda: en el servidor gratis puede pasar el minuto)
    y la deja lista para los próximos pedidos."""
    with _armando_lock:
        if pais in _armando:
            return
        _armando.add(pais)
    try:
        with _cache_lock:
            _cache.pop(("descuentos", pais, 20), None)
        datos = dict(mega_descuentos(pais), actualizado=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        marcar_recientes(datos["items"])
        try:
            ids = ids_gamepass(pais)
            for i in datos["items"]:
                marcar_gamepass(i["tienda"], i, ids)
                historial_anotar(i["tienda"], i)
            historial_guardar()
        except Exception as e:
            print(f"[historial] {type(e).__name__}: {e}", file=sys.stderr)
        _ofertas_listas[pais] = datos
        _ofertas_json[pais] = compactar_ofertas(datos)
    except Exception as e:
        print(f"[ofertas {pais}] {type(e).__name__}: {e}", file=sys.stderr)
    finally:
        with _armando_lock:
            _armando.discard(pais)


_ofertas_json = {}  # la lista ya convertida a texto liviano, lista para mandar
CAMPOS_OFERTA = ("titulo", "tienda", "mini", "descuento", "precio", "precio_original", "moneda", "termina",
                 "desde", "pop", "generos", "eventos", "de_nintendo", "gamepass", "minimo", "es_minimo")


def compactar_ofertas(datos):
    """Solo los datos que muestra la app (sin links ni campos vacíos): pesa ~3 veces menos."""
    items = []
    for i in datos["items"]:
        c = {k: i[k] for k in CAMPOS_OFERTA if i.get(k) not in (None, False, [], "")}
        if "pop" in c:
            c["pop"] = round(c["pop"], 3)
        for corto, largo in PREFIJOS_IMAGEN.items():  # el comienzo de las imágenes se repite: se abrevia
            if c.get("mini", "").startswith(largo):
                c["mini"] = corto + c["mini"][len(largo):]
        items.append(c)
    resto = {k: v for k, v in datos.items() if k != "items"}
    return json.dumps({**resto, "items": items, "prefijos": PREFIJOS_IMAGEN}, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


PREFIJOS_IMAGEN = {
    "x:": "https://store-images.s-microsoft.com/image/",
    "n:": "https://assets.nintendo.com/image/upload/c_fill,w_240,h_240/f_auto/q_auto/",
    "s:": "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/",
}


def ofertas_para(pais):
    """La lista lista, o {'cargando': True} si todavía se está armando (se arma en
    segundo plano, así el pedido no queda colgado hasta que se corta)."""
    if pais in _ofertas_listas:
        return _ofertas_listas[pais]
    threading.Thread(target=armar_ofertas, args=(pais,), daemon=True).start()
    return {"cargando": True, "pais": pais}


def precalentar_descuentos():
    """Arma la lista de ofertas apenas arranca el servidor y la renueva cada hora,
    para que la pestaña Mega descuentos abra rápido. También arma el vocabulario
    del corrector de errores de tipeo."""
    primera = True
    while True:
        armar_ofertas("AR")  # primero las ofertas, que es lo que más tarda
        historial_guardar()  # precios vistos en búsquedas
        try:
            revisar_alertas("AR")  # avisos por Telegram (si están configurados)
        except Exception as e:
            print(f"[avisos] {type(e).__name__}: {e}", file=sys.stderr)
        if primera:
            primera = False
            try:
                armar_vocabulario()
            except Exception as e:
                print(f"[vocabulario] {type(e).__name__}: {e}", file=sys.stderr)
        time.sleep(55 * 60)


def mantener_despierta():
    """En Render (plan gratis) la app se duerme tras 15 minutos sin visitas. El
    aviso externo (cron-job.org) a veces falla, así que la app también se visita
    sola cada 10 minutos, de 8 a 1 hora argentina (para no pasar las horas gratis)."""
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        return
    while True:
        time.sleep(10 * 60)
        hora_ar = (time.gmtime().tm_hour - 3) % 24
        if hora_ar >= 8 or hora_ar < 1:
            try:
                urllib.request.urlopen(url.rstrip("/") + "/healthz", timeout=30).read()
            except Exception as e:
                print(f"[despierta] {type(e).__name__}: {e}", file=sys.stderr)


def main():
    threading.Thread(target=precalentar_descuentos, daemon=True).start()
    threading.Thread(target=mantener_despierta, daemon=True).start()
    puerto = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    servidor = ThreadingHTTPServer((host, puerto), Manejador)
    print(f"Servidor listo en http://localhost:{puerto}  (Ctrl+C para cortar)", flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
