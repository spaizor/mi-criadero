#!/usr/bin/env python3
"""Trabajo mecanico de las rutinas de noticias.

Todo lo que no requiere criterio vive aqui y no en el prompt: una instruccion
del prompt se paga en cada ejecucion, y ademas puede olvidarse. Un script no.

    python3 scripts/noticias.py candidatos <seccion> [--horas N] [--por-medio N]
    python3 scripts/noticias.py titulares  <seccion> [--maximo N] [--probar]
    python3 scripts/noticias.py anteriores <seccion> [--turnos N]
    python3 scripts/noticias.py leer       <url> [--maximo N]
    python3 scripts/noticias.py validar    <seccion>
    python3 scripts/noticias.py archivar   <seccion>
    python3 scripts/noticias.py publicar   "mensaje de commit"
    python3 scripts/noticias.py estado     [--dias N] [--local]
    python3 scripts/noticias.py hecho      <seccion>

Solo biblioteca estandar: las rutinas corren en un entorno que no controlamos.
"""

import argparse
import contextlib
import functools
import gzip
import io
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
HISTORICO = RAIZ / "data" / "historico"
MEDIOS = Path(__file__).resolve().parent / "medios.json"

# Las secciones de la web. En assets/ y no en data/ por lo mismo que medios.json:
# 'publicar' hace git add solo de data/, y ahi una rutina podria publicarlo sin
# querer.
SECCIONES = RAIZ / "assets" / "secciones.json"

# Turnos del historico que se miran para detectar noticias ya publicadas.
# 4 son dos dias: repetir algo de anteayer tambien es repetir.
TURNOS_ANTERIORES = 4

FORMATO_FECHA_HORA = "%d-%m-%Y %H:%M"
FORMATO_FECHA = "%d-%m-%Y"

# Limites de reparto. Son los del prompt: si se cambian ahi, cambiarlos aqui.
#
# Las destacadas pasaron de 5 a 7 el 27-08-2026 y de 7 a 8 el 02-10-2026. Con
# el maximo de 2 por medio las 8 siguen pidiendo 4 medios distintos, que las
# secciones anchas cubren de sobra: tecnologia trae 84 candidatos por turno de
# 11 medios, y sus destacadas ya salian de 5,1 medios de media.
DESTACADAS = 8
MAX_DESTACADAS_POR_MEDIO = 2
MAX_TITULARES_POR_MEDIO = 5
MAX_TITULARES = 25
# Una destacada mas vieja que esto se avisa. Medido el 01-10-2026 sobre las
# 1.989 destacadas del historico: salta en 14, repartidas en 6 turnos de 328.
HORAS_DESTACADA_VIEJA = 48

# Minimos por turno. El turno de tarde solo puede coger lo publicado desde la
# manana, asi que exigirle lo mismo solo consigue que se rellene con paja.
MIN_TITULARES = {"M": 15, "T": 8}
MIN_MEDIOS_TITULARES = {"M": 5, "T": 3}

# Y los de las secciones que no dan para tanto. Una seccion estrecha no es una
# seccion mal hecha: 'ia' se midio antes de abrirla y da 18 candidatos por turno
# contra los 50 de tecnologia, asi que pedirle 25 titulares solo conseguiria que
# 'validar' avisara en todas las ejecuciones y se dejara de leer. Los avisos
# valen para algo mientras signifiquen que ha pasado algo raro.
CUPOS = {
    "ia": {
        # 7 y no las 8 de las demas: 'ia' da 18 candidatos por turno y sus
        # mananas se han quedado en 13-14 noticias en total. Fueron 6 hasta el
        # 02-10-2026, cuando subieron todas las secciones. Ojo con lo que eso
        # le hace al aviso de 'validar': del 01-09 al 02-10 solo 37 de 57
        # turnos llegaron a 6, asi que "Solo N destacadas de 7" va a salir a
        # menudo, sobre todo en fin de semana. Si acaba saliendo siempre, lo
        # que sobra es el numero y no el aviso.
        "destacadas": 7,
        "max_titulares": 15,
        "min_titulares": {"M": 8, "T": 5},
        "min_medios": {"M": 4, "T": 3},
        # En tecnologia exigir una destacada espanola es razonable: sus medios
        # espanoles dan 25 candidatos por turno. Aqui dan 2, asi que habra
        # turnos sin ninguna noticia espanola de IA, y eso no es un fallo de la
        # ejecucion ni algo que pueda arreglar. Un ERROR que quien lo recibe no
        # puede corregir solo ensena a saltarse los errores.
        "destacada_espanola": "aviso",
    },
    "geopolitica": {
        # Al reves que 'ia': aqui el numero lo permite lo que hay. Es la
        # seccion mas ancha del proyecto con diferencia (236 candidatos por
        # turno de 32 medios, medido el 28-08-2026, contra los 84 de
        # tecnologia), asi que las destacadas de mas no salen de rascar el
        # fondo. Fueron 8 hasta el 02-10-2026. Las 10 piden 5 medios distintos
        # y las 8 ya salian de 7,2 de media.
        "destacadas": 10,
        # 8 medios distintos y no 5. El tope de 5 titulares por medio ya
        # reparte, pero con 32 medios cubriendo las mismas cinco noticias del
        # dia se puede cumplir con TASS, RT y tres mas y dejar la seccion
        # contada por un solo bloque. Exigir 8 es gratis teniendo 32 vivos, y
        # es lo unico que vigila que la seccion siga siendo variada.
        "min_medios": {"M": 8, "T": 5},
    },
}


def cupo(seccion, cual, por_defecto):
    return CUPOS.get(seccion, {}).get(cual, por_defecto)

# Horas hacia atras que mira 'candidatos' cuando no hay turno anterior.
HORAS_POR_DEFECTO = 18

# Hora a partir de la cual 'estado' da por perdido un turno que no esta. Las
# rutinas salen a las 4:00 y las 16:30 (una hora menos en invierno), asi que
# esto es margen de sobra: antes de su limite un turno que falta esta pendiente,
# no perdido, y avisar de el seria una falsa alarma cada manana.
LIMITE_TURNO = {"M": 9, "T": 21}

AGENTE = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# Titulares que no son noticia: guias, ofertas, listas y analisis. Se descartan
# antes de ensenarlos para que no acaben de relleno un dia flojo.
#
# El segundo bloque salio de medir las 1.211 noticias publicadas entre el
# 08-08-2026 y el 21-08-2026: son las formulas exactas que se colaron, no
# terminos imaginados. Cada una se probo contra ese historico y ninguna toca
# una noticia de verdad, que es el criterio de esta lista: aqui el peligro es
# colar de mas, no quedarse corto.
#
# Dos cosas que parecian obvias y se cayeron al medirlas:
# - "rebaja" a secas tira "Digi rebaja el roaming en cuatro paises", que es
#   noticia de telecos; y "rebaja el precio" no aparecio ni una vez.
# - "por menos de N" tira "Xiaomi lanza una lavadora un 30% mas eficiente por
#   menos de 450 euros", que es un lanzamiento. "por solo N" no falla.
RUIDO = re.compile(
    r"^(como |cómo |guia|guía|analisis|análisis|review|top \d|los mejores|"
    r"las mejores|mejores |ofertas|chollo|ver online|donde ver|dónde ver)"
    r"|oferta|descuento|rebajad|precio m[ií]nimo|cupon|cupón"
    # Formulas de compra que se colaban por no ir al principio del titular.
    r"|,\s*(analisis|análisis|review)\s*:"
    r"|(desploma|hunde|tumba|derrumba)[^.]{0,20}precio"
    r"|ah[óo]rrate|cons[íi]guelo|hazte con [ée]l|por s[óo]?lo \d"
    # En primera persona es el medio quien regala: publirreportaje, no noticia.
    r"|\bsorteo\b|\bsorteamos\b|\bregalamos\b|patrocinad",
    re.IGNORECASE,
)


def ruta_actual(seccion):
    return RAIZ / "data" / f"{seccion}.json"


def carpeta_historico(seccion):
    return HISTORICO / seccion


def leer_json(ruta):
    return json.loads(ruta.read_text(encoding="utf-8"))


def escribir_json(ruta, datos):
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(
        json.dumps(datos, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def partir_actualizado(actualizado):
    """'08-08-2026 06:15' -> ('2026-08-08', 'M', datetime)"""
    momento = datetime.strptime(actualizado, FORMATO_FECHA_HORA)
    turno = "M" if momento.hour < 12 else "T"
    return momento.strftime("%Y-%m-%d"), turno, momento


def leer_indice(seccion):
    ruta = carpeta_historico(seccion) / "indice.json"
    if not ruta.exists():
        return {"seccion": seccion, "entradas": []}
    return leer_json(ruta)


def zona_espanola():
    """Europe/Madrid, o el desfase de verano/invierno si no hay tzdata."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Europe/Madrid")
    except Exception:
        mes = datetime.now().month
        return timezone(timedelta(hours=2 if 4 <= mes <= 10 else 1))


ESPANA = zona_espanola()


def sellar_actualizado(seccion, datos, quien):
    """Pone en 'actualizado' la hora real de esta ejecucion. Devuelve el valor.

    El campo lo escribia el modelo, y con eso el dato mas estructural del
    fichero (de que turno es) dependia de que acertara una hora que no tiene
    por que saber. No la acerto: en septiembre de 2026 los turnos de la manana
    de nintendo llegaron con '14:30' dentro, asi que 'partir_actualizado' los
    archivo como turno de tarde y 'estado' dio por perdida la manana que si se
    habia publicado. Un dato que el script puede leer del reloj no se le pide
    al modelo, que es la misma regla por la que los titulares espanoles salen
    del feed y no de una traduccion.

    Se sella en 'titulares' y en 'archivar', no en 'validar': validar solo
    mira. Que 'archivar' lo repita es lo que cierra el agujero el dia que
    'titulares' no llegue a correr (una seccion sin medios espanoles, un feed
    caido que lo tumbe), porque archivar lo lanzan todas las secciones siempre
    y es justo el que decide el nombre del fichero del turno.
    """
    antes = str(datos.get("actualizado", ""))
    ahora = datetime.now(ESPANA).strftime(FORMATO_FECHA_HORA)
    datos["actualizado"] = ahora
    escribir_json(ruta_actual(seccion), datos)
    if antes != ahora:
        print(f"# {quien}: 'actualizado' pasa a {ahora} (la hora de esta "
              f"ejecucion; el fichero traia {antes or 'nada'}).")
    return ahora


def leer_medios(seccion, solo_utiles=True):
    """Medios de la seccion. Utiles = con feed y comprobado; el resto, a mano."""
    if not MEDIOS.exists():
        return []
    secciones = leer_json(MEDIOS).get("secciones", {})
    medios = secciones.get(seccion, {}).get("medios", [])
    if not solo_utiles:
        return medios
    return [m for m in medios if m.get("feed") and m.get("comprobado")]


def sin_tildes(texto):
    return "".join(c for c in unicodedata.normalize("NFD", texto)
                   if unicodedata.category(c) != "Mn")


def patron_de(terminos):
    """Regex que caza cualquiera de los terminos como palabra suelta."""
    if not terminos:
        return None
    # Sin tildes en los dos lados: un feed que escriba 'Pokemon' tiene que
    # cazar igual que uno que escriba 'Pokemon' con tilde.
    partes = sorted((re.escape(sin_tildes(t)) for t in terminos),
                    key=len, reverse=True)
    return re.compile(r"(?<!\w)(" + "|".join(partes) + r")(?!\w)", re.IGNORECASE)


def leer_tema(seccion):
    """Terminos que hacen que un titular sea de esta seccion, o None."""
    if not MEDIOS.exists():
        return None
    tema = leer_json(MEDIOS).get("secciones", {}).get(seccion, {}).get("tema")
    return patron_de((tema or {}).get("propio"))


def leer_tema_ajeno(seccion):
    """Terminos que mandan un titular a OTRA seccion, o None.

    Existe porque al abrir 'ia' habia que decidir que pasaba con las noticias de
    IA de tecnologia, que eran el 29% de lo que publicaba. Dejarlas en las dos
    secciones significa que quien entra en Tecnologia y luego en IA se encuentra
    los mismos titulares dos veces: el lector no gana una seccion, pierde media.

    La lista no se copia, se apunta a la de la otra seccion con
    'tema_ajeno': {"de_la_seccion": "ia"}. Dos listas iguales en dos sitios
    empiezan iguales y acaban distintas, y el dia que se desincronizan aparece
    justo el fallo que esto evita: una noticia que ni entra en una ni en otra.
    """
    if not MEDIOS.exists():
        return None
    secciones = leer_json(MEDIOS).get("secciones", {})
    ajeno = secciones.get(seccion, {}).get("tema_ajeno")
    if not ajeno:
        return None
    otra = secciones.get(ajeno.get("de_la_seccion"), {}).get("tema", {})
    return patron_de(otra.get("propio"))


def enlaces_de_la_hermana(seccion, medios):
    """Enlaces que el propio medio ha colgado en su feed de la seccion hermana.

    Es 'de_otra_seccion' llevado a las secciones hermanas: alli la categoria se
    lee en la URL y aqui en de que feed viene la noticia. En los dos casos se
    lee donde la ha puesto el medio en vez de adivinarlo por el titular, que es
    lo que no puede dar falsos positivos.

    Existe porque el filtro por titular ('tema_ajeno') no llega a todo, y se
    vio en las dos primeras ejecuciones con la seccion de IA ya abierta: el
    21-08-2026 y el 22-08-2026 salio una noticia repetida en las dos secciones,
    una por turno. Las dos eran de TechCrunch, que publica la misma entrada en
    su feed general y en el de IA, y ninguna decia en el titular una palabra de
    la lista 'propio': 'Nvidia partners with data center developer Cloverleaf' y
    'Starcloud raises $250 million for orbital data centers'. 'Nvidia' esta
    fuera de esa lista a proposito (vende tarjetas graficas de juego) y 'data
    center' no esta, asi que por titular no habia forma de cazarlas.

    Medido sobre los feeds del 22-08-2026: de las 8 noticias que estaban en los
    dos feeds a la vez, el titular cazaba 6 y se escapaban esas 2.

    Solo mira los medios que publican un feed aparte para la hermana (ahora
    Hipertextual, TechCrunch, The Verge y Ars Technica). Si ese feed no
    responde no se descarta nada suyo y se avisa en el parte: dejar de publicar
    a un medio entero por un fallo de red seria mucho peor que la repetida
    ocasional que esto evita.
    """
    if not MEDIOS.exists():
        return set(), []
    secciones = leer_json(MEDIOS).get("secciones", {})
    ajeno = secciones.get(seccion, {}).get("tema_ajeno")
    if not ajeno:
        return set(), []
    hermana = {m["nombre"].strip().lower(): m
               for m in secciones.get(ajeno.get("de_la_seccion"), {}).get("medios", [])
               if m.get("feed") and m.get("comprobado")}

    enlaces, fallos = set(), []
    for medio in medios:
        otro = hermana.get(medio["nombre"].strip().lower())
        # Que las dos secciones usen el mismo feed no dice nada de la noticia:
        # lo que la clasifica es que el medio tenga un feed aparte para la
        # hermana y la haya puesto ahi.
        if not otro or otro["feed"] == medio.get("feed"):
            continue
        contenido, error = descargar(otro["feed"])
        if contenido is None:
            fallos.append(f"{medio['nombre']}: {error}")
            continue
        try:
            enlaces.update(enlace for _, enlace, _, _
                           in entradas_del_feed(contenido, medio.get("web")))
        except ET.ParseError as e:
            fallos.append(f"{medio['nombre']}: el feed no es XML valido ({e})")
    return enlaces, fallos


def fuera_de_tema(titulo, tema, medio):
    """Titular de un medio generalista que no menciona el tema de la seccion.

    Se exige el tema propio en vez de descartar por plataforma ajena, que era
    lo primero que se probo. Dos motivos, los dos medidos sobre los feeds:

    - Descartar por 'PS5, Xbox, Steam' deja pasar todo lo que no nombra ninguna
      plataforma, que en un medio generalista es medio feed de anime, manga y
      cine. Se colaban 20 de 30 de Areajugones.
    - Y no se pierden los multiplataforma, que es lo que se temia: 'Silksong
      llega a Switch, PS5 y Xbox' nombra Switch, asi que entra igual.

    Solo se aplica a los medios marcados con 'filtrar_tema'. En los de Nintendo
    seria contraproducente: sus noticias dan la consola por sabida y no la
    nombran, asi que exigirsela tiraria la mitad (Nintenderos, 5 de 9).
    """
    if tema is None or not medio.get("filtrar_tema"):
        return False
    return not tema.search(sin_tildes(titulo))


def de_otra_seccion(enlace, medio):
    """Titular que el propio medio ha metido en una categoria que no es la nuestra.

    Se filtra por el enlace, no por el titular, y por eso no puede haber falsos
    positivos: no se adivina de que va la noticia, se lee la seccion en la que
    el medio la ha colgado. Sale de mirar las 1.211 publicadas hasta el
    21-08-2026, donde este era el ruido que quedaba en tecnologia:

    - hipertextual.com/cine-television/ puso 23 titulares, todos de cine y
      series ('Las cinco mejores sitcom de los 2000'). Es el 28% de lo que
      aporta Hipertextual.
    - adslzone.net/ofertas/ puso 8, todos de compra ('AliExpress hunde el
      precio...'). RUIDO no los cazaba porque no dicen 'oferta' ni 'descuento'.

    Ninguno de los 31 era noticia de la seccion, asi que no se pierde nada.
    Solo sirve donde el medio pone la categoria en la URL: en los de Nintendo
    no la ponen (GoNintendo cuelga todo de /contents/) y ahi filtra 'tema'.
    """
    rutas = medio.get("excluir_rutas")
    if not rutas:
        return False
    enlace = enlace.lower()
    return any(ruta.lower() in enlace for ruta in rutas)


def de_categoria_excluida(categorias, medio):
    """Titular que el propio medio ha marcado en su feed con una categoria ajena.

    Es 'de_otra_seccion' para los medios que no categorizan en la URL: la
    categoria no se lee en el enlace sino en el <category> del feed, pero sigue
    siendo la clasificacion del redactor y no una adivinanza sobre el titular.
    Nacio en geopolitica, donde los medios en espanol no pasan por el modelo y
    ninguno pone la categoria en la URL. Medido el 23-09-2026 sobre los 237
    titulares suyos publicados desde el 28-08: 36 eran ruido, y los 8 que
    llevaban 'Deporte' (teleSUR) o 'Deportes' (Prensa Latina) eran los 8 ruido.
    En la portada de la categoria de teleSUR, 30 de 30 eran deporte.

    Se compara el nombre entero y sin tildes, no un trozo: WordPress mete en
    <category> las etiquetas junto a las categorias, y un trozo como 'deporte'
    cazaria cualquier etiqueta que lo contenga.
    """
    excluir = medio.get("excluir_categorias")
    if not excluir or not categorias:
        return False
    propias = {sin_tildes(c).strip().lower() for c in categorias}
    return any(sin_tildes(c).strip().lower() in propias for c in excluir)


@functools.lru_cache(maxsize=None)
def _patron_de_ruta(terminos):
    return patron_de(list(terminos))


def ruido_de_la_ruta(titulo, enlace, medio):
    """Ruido dentro de una categoria que el medio no separa sola.

    'excluir_rutas' tira una categoria entera y por eso no puede equivocarse.
    Pero hay categorias que mezclan dos cosas, y ahi tirarla entera cuesta
    noticias buenas: adslzone.net/noticias/streaming-tv/ trae los estrenos de
    las plataformas (ruido) junto al negocio de esas mismas plataformas
    (noticia). Por eso se probo excluirla el 22-08-2026 y se descarto.

    Medido el 27-08-2026 sobre las 57 entradas que tenia la portada de esa
    categoria, unos cinco dias: 54 eran estrenos y programacion y 3 eran
    noticia de tecnologia ('YouTube Premium sube otra vez de precio en
    Espana', 'Se acaba el chollo de compartir YouTube Premium', 'Los nuevos
    Fire TV de Amazon volveran a permitir instalar aplicaciones externas').
    Con la lista de terminos de la ruta caen 34 de los 37 ruidos de los que se
    tenia el titular entero, y ninguna de las 3 buenas.

    Esto SI mira el titular, o sea que puede equivocarse, y de ahi que vaya
    atado a una ruta concreta en vez de al medio entero. La misma lista sobre
    las otras rutas de ADSLZone se llevaba 16 de 104 publicadas, y entre ellas
    'Movistar, Orange o DAZN: compara cuanto pagaras por ver todo el futbol' y
    'Digi tendra la tele con menos futbol de toda Espana', que son noticias de
    telecos de pleno derecho. Dentro de /streaming-tv/ 'futbol' es
    programacion; en /operadores/ es el negocio. La lista no se puede sacar de
    su ruta.
    """
    rutas = medio.get("excluir_en_ruta")
    if not rutas:
        return False
    minuscula = enlace.lower()
    for ruta, terminos in rutas.items():
        if ruta.lower() not in minuscula:
            continue
        patron = _patron_de_ruta(tuple(terminos))
        if patron and patron.search(sin_tildes(titulo)):
            return True
    return False


def es_de_otra_seccion(titulo, ajeno):
    """Titular que le toca a la seccion hermana. Se aplica a todos los medios.

    Al reves que 'fuera_de_tema', aqui no se distingue entre medios
    especializados y generalistas: lo que decide no es de quien viene la
    noticia sino de que va. Un medio de IA puro no se pone en tecnologia.
    """
    if ajeno is None:
        return False
    return bool(ajeno.search(sin_tildes(titulo)))


def medios_espanoles(seccion):
    # Todos, no solo los que tienen feed: que a un medio le falle el RSS no lo
    # vuelve extranjero, y sus noticias se pueden haber sacado a mano.
    return {m["nombre"].strip().lower()
            for m in leer_medios(seccion, solo_utiles=False)
            if m.get("idioma") == "es"}


def publicados_antes(seccion, turnos=TURNOS_ANTERIORES, excluir=(None, None)):
    """Enlaces ya publicados en los ultimos turnos -> fecha en que salieron."""
    previos = [e for e in leer_indice(seccion).get("entradas", [])
               if (e.get("fecha"), e.get("turno")) != excluir]
    vistos = {}
    for entrada in previos[:turnos]:
        ruta = carpeta_historico(seccion) / entrada["fichero"]
        if not ruta.exists():
            continue
        datos = leer_json(ruta)
        for clave in ("destacadas", "titulares", "noticias"):
            for noticia in datos.get(clave, []):
                if noticia.get("enlace"):
                    vistos.setdefault(noticia["enlace"], entrada["fecha"])
    return vistos


# --------------------------------------------------------------------------
# candidatos: descarga los feeds de medios.json y saca lo publicado desde el
# turno anterior. Es la materia prima de los titulares: titulo, enlace y fecha
# salen del feed, no del criterio de nadie.
# --------------------------------------------------------------------------

def descomprimir(datos, cabeceras):
    """Deshace el gzip o el deflate de una respuesta que venga comprimida.

    Hay servidores que comprimen aunque no se les pida: Vandal manda gzip a
    pelo. Sin esto, lo que llega son bytes binarios que 'entradas_del_feed'
    rechaza como XML invalido, y el medio parecia estar bloqueando a los
    scripts cuando en realidad respondia perfectamente. Se estuvo dando por
    caido por esto, asi que ante la duda se mira tambien el numero magico y no
    solo la cabecera, que no todos la mandan bien.
    """
    codificacion = (cabeceras.get("Content-Encoding") or "").lower()
    if "gzip" in codificacion or datos[:2] == b"\x1f\x8b":
        return gzip.decompress(datos)
    if "deflate" in codificacion:
        try:
            return zlib.decompress(datos)
        except zlib.error:  # deflate crudo, sin la cabecera de zlib
            return zlib.decompress(datos, -zlib.MAX_WBITS)
    return datos


def descargar(url, intentos=3):
    # Varios medios espanoles cortan la conexion al primer intento y responden
    # al segundo, asi que se espera un poco entre intentos en vez de insistir.
    cabeceras = {
        "User-Agent": AGENTE,
        "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
    }
    for intento in range(1, intentos + 1):
        try:
            peticion = urllib.request.Request(url, headers=cabeceras)
            with urllib.request.urlopen(peticion, timeout=25) as respuesta:
                return descomprimir(respuesta.read(), respuesta.headers), None
        except Exception as e:  # red, timeout, 404, certificados...
            if intento == intentos:
                return None, str(e)
            time.sleep(2 * intento)
    return None, "sin intentos"


def sin_espacio(tag):
    return tag.rsplit("}", 1)[-1]


def texto_hijo(elemento, nombre):
    for hijo in elemento:
        if sin_espacio(hijo.tag) == nombre and hijo.text:
            return unescape(hijo.text).strip()
    return ""


def enlace_de(elemento):
    """RSS lo pone como texto; Atom, en el atributo href de <link rel=alternate>."""
    directo = texto_hijo(elemento, "link")
    if directo:
        return directo
    for hijo in elemento:
        if sin_espacio(hijo.tag) == "link":
            rel = hijo.attrib.get("rel", "alternate")
            if rel == "alternate" and hijo.attrib.get("href"):
                return hijo.attrib["href"]
    return ""


def fecha_de(elemento):
    for nombre in ("pubDate", "published", "updated", "date"):
        valor = texto_hijo(elemento, nombre)
        if not valor:
            continue
        try:
            momento = parsedate_to_datetime(valor)
        except (TypeError, ValueError):
            try:
                momento = datetime.fromisoformat(valor.replace("Z", "+00:00"))
            except ValueError:
                continue
        if momento.tzinfo is None:
            momento = momento.replace(tzinfo=timezone.utc)
        return momento.astimezone(ESPANA)
    return None


def categorias_de(elemento):
    """Los <category> de RSS (texto) y de Atom (atributo term)."""
    salida = []
    for hijo in elemento:
        if sin_espacio(hijo.tag) != "category":
            continue
        valor = hijo.text or hijo.attrib.get("term") or ""
        if valor.strip():
            salida.append(unescape(valor).strip())
    return salida


def entradas_del_feed(contenido, base=None):
    """Titulo, enlace, fecha y categorias de cada entrada del feed.

    'base' es la portada del medio, y sirve para los feeds que publican el
    enlace relativo: TRT World da /article/e12d692b1e86 en sus 100 entradas, y
    sin resolverlo el enlace se publicaba roto en la web. Lo caza 'validar',
    pero para entonces la noticia ya esta escrita; mejor no dejarlo entrar.
    urljoin no toca los que ya son absolutos, asi que vale para todos.
    """
    raiz = ET.fromstring(contenido)
    piezas = [e for e in raiz.iter() if sin_espacio(e.tag) in ("item", "entry")]
    salida = []
    for pieza in piezas:
        titulo = texto_hijo(pieza, "title")
        enlace = enlace_de(pieza)
        if base and enlace:
            enlace = urllib.parse.urljoin(base, enlace)
        if titulo and enlace:
            salida.append((titulo, enlace, fecha_de(pieza), categorias_de(pieza)))
    return salida


def url_de_pagina(feed, pagina):
    """La pagina N de un feed de WordPress: '?paged=N', o '&paged=N'."""
    return f"{feed}{'&' if '?' in feed else '?'}paged={pagina}"


def entradas_del_medio(medio, corte=None):
    """Las entradas de un medio, leyendo las paginas del feed que diga 'paginas'.

    Devuelve (entradas, error, aviso). Sin entradas es que la primera pagina
    no ha respondido, y eso es un FEED CAIDO. El aviso es de las siguientes:
    si fallan, se sigue con lo que haya, que es lo que habia antes de esto.

    Hay feeds que solo traen las ultimas 10 entradas, y en un medio que publica
    mucho eso son dos o tres horas de una ventana de 12. Medido el 15-10-2026
    a las 18:00: Nintendo Everything cubria 2,9 horas, Nintenderos 2,3 y Prensa
    Latina 0,7. Lo de antes no llegaba a 'candidatos', y a las destacadas que
    ya no estaban en el feed 'titulares' no les podia poner la hora: dos de
    las cuatro que salieron a las 00:00 en Nintendo del 02 al 15-10 eran de
    Nintendo Everything.

    Con 'corte' (el turno anterior), no se pide una pagina mas si la ultima ya
    llega a el: de madrugada se publica poco y la primera suele bastar.
    """
    contenido, error = descargar(medio["feed"])
    if contenido is None:
        return None, str(error), None
    try:
        entradas = entradas_del_feed(contenido, medio.get("web"))
    except ET.ParseError as e:
        return None, f"el feed no es XML valido ({e})", None

    vistos = {enlace for _, enlace, _, _ in entradas}
    for pagina in range(2, int(medio.get("paginas", 1)) + 1):
        fechas = [fecha for _, _, fecha, _ in entradas if fecha]
        if corte and fechas and min(fechas) < corte:
            break
        contenido, error = descargar(url_de_pagina(medio["feed"], pagina),
                                     intentos=2)
        try:
            nuevas = (None if contenido is None else
                      [e for e in entradas_del_feed(contenido, medio.get("web"))
                       if e[1] not in vistos])
        except ET.ParseError:
            nuevas = None
        if nuevas is None:
            return entradas, None, (
                f"PAGINA {pagina} CAIDA {medio['nombre']}: solo se ha podido "
                f"leer hasta la pagina {pagina - 1} del feed. No hace falta "
                f"reintentar: lo que trae esta bien, solo cubre menos horas.")
        if not nuevas:
            # Ha dejado de paginar (o nunca lo hizo): devuelve la primera otra
            # vez. Hay que quitarle 'paginas' en medios.json.
            return entradas, None, (
                f"SIN PAGINA {pagina} {medio['nombre']}: el feed devuelve lo "
                f"mismo que en la pagina anterior. Hay que quitarle 'paginas' "
                f"en scripts/medios.json; no afecta a este turno.")
        entradas += nuevas
        vistos.update(enlace for _, enlace, _, _ in nuevas)
    return entradas, None, None


def ventana_del_turno(seccion, horas=0):
    """Desde cuando se cogen noticias, y como explicarselo a quien mire."""
    ahora = datetime.now(ESPANA)
    if horas:
        return ahora - timedelta(hours=horas), f"ultimas {horas} h"
    entradas = leer_indice(seccion).get("entradas", [])
    previo = (validar_fecha(entradas[0]["actualizado"], FORMATO_FECHA_HORA)
              if entradas else None)
    if previo:
        return (previo.replace(tzinfo=ESPANA),
                f"turno anterior ({entradas[0]['actualizado']})")
    return (ahora - timedelta(hours=HORAS_POR_DEFECTO),
            f"ultimas {HORAS_POR_DEFECTO} h (no hay turno anterior)")


def cmd_candidatos(args):
    medios = leer_medios(args.seccion)
    if not medios:
        print(f"ERROR: no hay medios comprobados para '{args.seccion}' en "
              f"scripts/medios.json. Repasa ese fichero.")
        return 1

    # Antes de leer el historico: de el salen la ventana y lo ya publicado.
    al_dia = poner_al_dia()
    if al_dia:
        print(f"# {al_dia}")

    corte, desde = ventana_del_turno(args.seccion, args.horas)
    ahora = datetime.now(ESPANA)
    ya_publicado = publicados_antes(args.seccion)
    tema = leer_tema(args.seccion)
    ajeno = leer_tema_ajeno(args.seccion)
    de_la_hermana, fallos_hermana = enlaces_de_la_hermana(args.seccion, medios)

    candidatos, fallos, descartes, vistos = [], [], Counter(), set()
    avisos_paginas = []
    for medio in medios:
        entradas, error, aviso = entradas_del_medio(medio, corte)
        if entradas is None:
            fallos.append(f"{medio['nombre']}: {error}")
            continue
        if aviso:
            avisos_paginas.append(aviso)

        del_medio, repetidos = [], set()
        for titulo, enlace, fecha, categorias in entradas:
            if fecha is None or fecha < corte:
                descartes["viejas o sin fecha"] += 1
                continue
            # Un reloj mal puesto en el medio, o un articulo programado:
            # 'validar' lo daria por error y el modelo no puede corregirlo. Si
            # era de verdad, entra en el turno siguiente.
            if fecha > ahora:
                descartes["fecha futura en el feed"] += 1
                continue
            # Hay feeds que traen la misma noticia dos veces (HobbyConsolas lo
            # hace), asi que no basta con mirar lo ya publicado.
            clave = sin_tildes(titulo).strip().lower()
            if enlace in ya_publicado or enlace in vistos or clave in repetidos:
                descartes["ya publicadas o repetidas"] += 1
                continue
            vistos.add(enlace)
            repetidos.add(clave)
            if RUIDO.search(titulo):
                descartes["guias, ofertas y analisis"] += 1
                continue
            if de_otra_seccion(enlace, medio):
                descartes["de otra seccion del propio medio"] += 1
                continue
            if de_categoria_excluida(categorias, medio):
                descartes["de una categoria del medio que no es de la seccion"] += 1
                continue
            if ruido_de_la_ruta(titulo, enlace, medio):
                descartes["ruido de una categoria del medio (cine, series, supermercados)"] += 1
                continue
            if fuera_de_tema(titulo, tema, medio):
                descartes["de otra plataforma"] += 1
                continue
            if es_de_otra_seccion(titulo, ajeno):
                descartes["le tocan a la seccion hermana"] += 1
                continue
            if enlace in de_la_hermana:
                descartes["colgadas por el medio en su feed de la hermana"] += 1
                continue
            # 'idioma' para que el prompt no tenga que nombrar los medios: los
            # nombraba, y la lista de nintendo siguio diciendo que Vandal y
            # 3DJuegos no tenian feed casi dos meses despues de recuperarlos.
            del_medio.append({
                "titulo_original": titulo,
                "fuente": medio["nombre"],
                "idioma": medio.get("idioma"),
                "enlace": enlace,
                "fecha": fecha.strftime(FORMATO_FECHA),
                "publicado": fecha.strftime(FORMATO_FECHA_HORA),
                "_publicado": fecha,
            })
        # Por la fecha y no por 'publicado', que es texto DD-MM-AAAA: el dia 1
        # "31-12" iba por delante de "01-01" y el tope cortaba lo nuevo.
        del_medio.sort(key=lambda c: c["_publicado"], reverse=True)
        candidatos.extend(del_medio[: args.por_medio])

    candidatos.sort(key=lambda c: c["_publicado"], reverse=True)
    for candidato in candidatos:
        candidato.pop("_publicado")

    print(f"# {len(candidatos)} candidatos de {len(medios) - len(fallos)} medios, "
          f"desde el {desde}.")
    print("# 'titulo_original' viene del feed TAL CUAL: hay que reescribirlo en "
          "espanol antes de publicarlo.")
    print("# La fecha sale del propio feed, no se toca.")
    print(f"# Los candidatos con \"idioma\": \"es\" son de medios espanoles: "
          f"valen para destacadas, pero sus titulares los pone solo 'titulares "
          f"{args.seccion}'. De esta lista salen las destacadas y los titulares "
          f"de los medios de fuera, que si hay que traducir.")
    for motivo, veces in descartes.most_common():
        print(f"# Descartadas {veces} por {motivo}.")
    for fallo in fallos:
        print(f"# FEED CAIDO {fallo}")
    for aviso in avisos_paginas:
        print(f"# {aviso}")
    for fallo in fallos_hermana:
        print(f"# FEED HERMANO CAIDO {fallo}: no se ha podido comprobar si sus "
              f"noticias le tocan a la otra seccion, asi que puede colarse "
              f"alguna repetida.")
    utiles = {m["nombre"] for m in medios}
    for medio in leer_medios(args.seccion, solo_utiles=False):
        # 'descartado' es una decision ya tomada, no una tarea: sacarla en el
        # parte de las dos ejecuciones diarias es un aviso que sale siempre y
        # no significa nada, o sea uno que se deja de leer. SIN FEED queda para
        # lo que si hay que resolver: buscarle el RSS o abrirlo a mano.
        if medio["nombre"] not in utiles and not medio.get("descartado"):
            print(f"# SIN FEED {medio['nombre']} ({medio['web']}): "
                  f"{medio.get('nota') or 'no tiene RSS utilizable'}")
    if len(medios) - len(fallos) < 2:
        print("# Han fallado casi todos los feeds: puede que no haya salida a "
              "internet. Busca los titulares a mano abriendo cada medio.")
    print(json.dumps(candidatos, ensure_ascii=False, indent=2))
    return 0


# --------------------------------------------------------------------------
# titulares: rellena el bloque de titulares con los medios espanoles, sin que
# pase por el modelo. En un medio espanol no hay nada que traducir: el titulo
# del feed ya es publicable, y copiarlo es justo donde se inventaban las horas
# y las fuentes. El modelo se queda con las destacadas y los medios de fuera.
# De las destacadas solo se le toca la fecha, que tambien sale del feed.
# --------------------------------------------------------------------------

def leer_feed(medio, feeds):
    """Las entradas del feed de un medio, o None y el motivo.

    'feeds' guarda lo ya bajado en esta ejecucion: un medio espanol con una
    destacada se lee para ponerle la hora y otra vez para sus titulares.
    """
    if medio["feed"] not in feeds:
        entradas, error, _ = entradas_del_medio(medio)
        feeds[medio["feed"]] = (entradas, error)
    return feeds[medio["feed"]]


def poner_horas_del_feed(seccion, destacadas, feeds):
    """Pone a cada destacada la fecha y hora de publicacion que da su feed.

    La hora la buscaba el modelo en el articulo, y es un dato que el script
    puede leer. El 02-10-2026 nintendo salio con 6 de sus 7 destacadas a las
    00:00: el articulo decia "hace 8 horas" y el prompt mandaba poner 00:00 si
    no habia hora. Medido ese dia sobre las 39 destacadas de los ultimos turnos
    que seguian en el feed: 34 coincidian al minuto, y en las 5 que no la buena
    era la del feed (las 3 de las 00:00 y dos de medios britanicos con la hora
    de la pagina sin convertir, una hora menos).

    Solo toca las que tienen el enlace en el feed de su medio. Lo que el modelo
    ha traido de fuera, o un titular viejo que asciende, se queda como venia.
    """
    medios = {m["nombre"].strip().lower(): m for m in leer_medios(seccion)}
    ahora = datetime.now(ESPANA)
    cambios = []
    for i, noticia in enumerate(destacadas):
        if not isinstance(noticia, dict):
            continue
        fuente = str(noticia.get("fuente", ""))
        medio = medios.get(fuente.strip().lower())
        if medio is None:
            continue
        entradas, error = leer_feed(medio, feeds)
        if entradas is None:
            cambios.append(f"destacada {i + 1}: no se ha podido leer el feed de "
                           f"{fuente} ({error}), se queda con la fecha que traia.")
            continue
        for _, enlace, fecha, _ in entradas:
            # Una fecha del feed posterior a ahora es un reloj mal puesto en el
            # medio, y 'validar' la daria por error sin que nadie pueda
            # corregirla: se deja la del modelo.
            if enlace == noticia.get("enlace") and fecha and fecha <= ahora:
                del_feed = fecha.strftime(FORMATO_FECHA_HORA)
                if noticia.get("fecha") != del_feed:
                    cambios.append(f"destacada {i + 1} ({fuente}): la fecha "
                                   f"pasa de {noticia.get('fecha') or 'nada'} a "
                                   f"{del_feed}, la del feed.")
                    noticia["fecha"] = del_feed
                break
    return cambios


def limpiar_titulo(titulo):
    """El titulo del feed tal cual, pero sin restos del XML."""
    # unescape otra vez porque hay feeds que escapan dos veces (&amp;amp;), y
    # sin saltos de linea ni espacios dobles, que en el JSON cantan mucho.
    return " ".join(unescape(titulo).split())


def turno_ya_archivado(seccion, datos):
    """True si el JSON que hay en data/ es un turno ya archivado.

    Protege del caso feo: el modelo no ha llegado a escribir su fichero y en
    data/<seccion>.json sigue el del turno pasado. Sin esto, 'titulares' le
    anadiria las noticias de hoy al turno de ayer y lo publicaria como suyo.
    """
    try:
        fecha, turno, _ = partir_actualizado(str(datos.get("actualizado", "")))
    except ValueError:
        return False
    return any(e.get("fecha") == fecha and e.get("turno") == turno
               for e in leer_indice(seccion).get("entradas", []))


def cmd_titulares(args):
    if args.maximo is None:
        args.maximo = cupo(args.seccion, "max_titulares", MAX_TITULARES)
    ruta = ruta_actual(args.seccion)
    try:
        datos = leer_json(ruta)
    except FileNotFoundError:
        print(f"ERROR: no existe {ruta.relative_to(RAIZ)}. Este comando rellena "
              f"los titulares de un fichero que ya tiene sus destacadas: "
              f"escribelo primero y lanzalo despues.")
        return 1
    except json.JSONDecodeError as e:
        print(f"ERROR: {ruta.relative_to(RAIZ)} no es JSON valido: {e}")
        return 1

    if turno_ya_archivado(args.seccion, datos):
        print(f"ERROR: data/{args.seccion}.json es del turno "
              f"{datos.get('actualizado')}, que ya esta archivado. Parece el "
              f"fichero del turno anterior: escribe el de este turno (con su "
              f"'actualizado' y sus destacadas) antes de rellenar titulares.")
        return 1

    # Despues de la comprobacion de arriba y no antes: esa comprobacion mira el
    # 'actualizado' que trae el fichero para saber si es el del turno pasado, y
    # sellarlo primero borraria justo la pista que necesita.
    # Con --probar no, que ese modo promete no tocar el fichero.
    if not args.probar:
        sellar_actualizado(args.seccion, datos, "titulares")

    # Antes de todo lo demas, que tiene varias salidas sin escribir (no hay
    # medios espanoles, no cabe ninguno, no hay nada nuevo) y las horas hay que
    # ponerlas igual.
    feeds = {}
    if isinstance(datos.get("destacadas"), list):
        horas = poner_horas_del_feed(args.seccion, datos["destacadas"], feeds)
        for linea in horas:
            print(f"# {linea}")
        if horas and not args.probar:
            escribir_json(ruta, datos)

    espanoles = [m for m in leer_medios(args.seccion) if m.get("idioma") == "es"]
    if not espanoles:
        print(f"ERROR: no hay ningun medio espanol comprobado en "
              f"'{args.seccion}' dentro de scripts/medios.json, asi que no hay "
              f"nada que rellenar sin pasar por el modelo.")
        return 1

    destacadas = datos.get("destacadas") or []
    ya_estan = datos.get("titulares") or []
    if not isinstance(destacadas, list) or not isinstance(ya_estan, list):
        print("ERROR: 'destacadas' y 'titulares' tienen que ser listas.")
        return 1

    corte, desde = ventana_del_turno(args.seccion, args.horas)
    ahora = datetime.now(ESPANA)
    tema = leer_tema(args.seccion)
    ajeno = leer_tema_ajeno(args.seccion)
    de_la_hermana, fallos_hermana = enlaces_de_la_hermana(args.seccion, espanoles)
    # Lo de turnos pasados y lo que el modelo ya haya puesto en este.
    vetados = set(publicados_antes(args.seccion))
    vetados.update(n.get("enlace") for n in destacadas + ya_estan if n.get("enlace"))
    # Normalizado: si el modelo escribe 'xataka' y el catalogo 'Xataka', sin
    # esto no se le contarian los que ya ha puesto y se pasaria del maximo.
    hueco = Counter(str(n.get("fuente", "")).strip().lower() for n in ya_estan)

    tope = args.maximo - len(ya_estan)
    if tope <= 0:
        print(f"El fichero ya trae {len(ya_estan)} titulares y el tope es "
              f"{args.maximo}: no cabe ninguno mas. Este comando pone los de "
              f"los medios espanoles, asi que al modelo le tocan solo los de "
              f"fuera; si ha llenado el cupo el, no queda sitio para ellos.")
        return 0

    por_medio, fallos, descartes = {}, [], Counter()
    for medio in espanoles:
        entradas, error = leer_feed(medio, feeds)
        if entradas is None:
            fallos.append(f"{medio['nombre']}: {error}")
            continue

        nuevos, repetidos = [], set()
        for titulo, enlace, fecha, categorias in entradas:
            # Hay feeds que traen la misma noticia dos veces (HobbyConsolas lo
            # hace), asi que ademas del enlace se mira el titulo del medio.
            clave = sin_tildes(titulo).strip().lower()
            if fecha is None or fecha < corte:
                descartes["viejas o sin fecha"] += 1
            elif fecha > ahora:
                descartes["fecha futura en el feed"] += 1
            elif enlace in vetados or clave in repetidos:
                descartes["ya publicadas, ya puestas o repetidas"] += 1
            elif RUIDO.search(titulo):
                descartes["guias, ofertas y analisis"] += 1
            elif de_otra_seccion(enlace, medio):
                descartes["de otra seccion del propio medio"] += 1
            elif de_categoria_excluida(categorias, medio):
                descartes["de una categoria del medio que no es de la seccion"] += 1
            elif ruido_de_la_ruta(titulo, enlace, medio):
                descartes["ruido de una categoria del medio (cine, series, supermercados)"] += 1
            elif fuera_de_tema(titulo, tema, medio):
                descartes["de otra plataforma"] += 1
            elif es_de_otra_seccion(titulo, ajeno):
                descartes["le tocan a la seccion hermana"] += 1
            elif enlace in de_la_hermana:
                descartes["colgadas por el medio en su feed de la hermana"] += 1
            else:
                vetados.add(enlace)
                repetidos.add(clave)
                nuevos.append({
                    "titulo": limpiar_titulo(titulo),
                    "fuente": medio["nombre"],
                    "enlace": enlace,
                    # Sin hora a proposito: no se abre el articulo. La del feed
                    # es la de publicacion, pero el formato de los titulares no
                    # la lleva y anadirla aqui solo la haria parecer verificada.
                    "fecha": fecha.strftime(FORMATO_FECHA),
                    "_publicado": fecha,
                })
        nuevos.sort(key=lambda n: n["_publicado"], reverse=True)
        sitio = MAX_TITULARES_POR_MEDIO - hueco[medio["nombre"].strip().lower()]
        if sitio > 0 and nuevos:
            por_medio[medio["nombre"]] = nuevos[:sitio]

    # Uno de cada medio por vuelta y no los 5 del primero: si un feed largo se
    # lleva todo el hueco, el reparto queda con dos medios y 'validar' avisa.
    elegidos, ronda = [], 0
    while len(elegidos) < tope:
        quedan = [lista for lista in por_medio.values() if len(lista) > ronda]
        if not quedan:
            break
        for lista in quedan:
            if len(elegidos) >= tope:
                break
            elegidos.append(lista[ronda])
        ronda += 1

    print(f"# {len(elegidos)} titulares de {len(espanoles) - len(fallos)} "
          f"medios espanoles, desde el {desde}.")
    print(f"# Titulo, enlace y fecha salen del feed sin tocar: no hay nada que "
          f"traducir ni que resumir en un medio espanol.")
    for motivo, veces in descartes.most_common():
        print(f"# Descartadas {veces} por {motivo}.")
    for fallo in fallos:
        print(f"# FEED CAIDO {fallo}")
    for fallo in fallos_hermana:
        print(f"# FEED HERMANO CAIDO {fallo}: no se ha podido comprobar si sus "
              f"noticias le tocan a la otra seccion, asi que puede colarse "
              f"alguna repetida.")
    for nombre, lista in sorted(por_medio.items()):
        puestos = len([n for n in elegidos if n["fuente"] == nombre])
        if puestos < len(lista):
            print(f"# {nombre}: {puestos} de {len(lista)} (no cabian mas).")

    if not elegidos:
        print("\nNo hay nada nuevo que anadir. Si es la primera ejecucion del "
              "dia, revisa los feeds caidos de arriba antes de darlo por bueno.")
        return 0

    for noticia in elegidos:
        noticia.pop("_publicado")
    # Por dia y estable: dentro del mismo dia se respeta el orden con el que
    # llegaron, que es lo mas parecido a 'lo mas reciente primero' que se puede
    # decir sin hora. Los titulares no la llevan a proposito.
    salida = ya_estan + elegidos
    salida.sort(key=lambda n: validar_fecha(str(n.get("fecha", "")), FORMATO_FECHA)
                or datetime.min, reverse=True)

    if args.probar:
        print("\n--probar: no se ha escrito nada. Se anadirian:")
        for noticia in elegidos:
            print(f"- [{noticia['fuente']}] {noticia['titulo']}")
        return 0

    datos["titulares"] = salida
    escribir_json(ruta, datos)
    print(f"\ndata/{args.seccion}.json: {len(ya_estan)} titulares del modelo + "
          f"{len(elegidos)} de los feeds espanoles = {len(salida)}. Ahora "
          f"'validar {args.seccion}'.")
    return 0


# --------------------------------------------------------------------------
# anteriores: que se publico en los ultimos turnos, para no repetirlo
# --------------------------------------------------------------------------
#
# La salida se lee entera (PASO 1 de los prompts) y Bash en Claude Code la corta
# hacia los 30.000 caracteres. Medido el 11-12-2026: geopolitica llega a 28.700.
# Los parametros de seguimiento (utm_* de RT, CGTN y SCMP; traffic_source de Al
# Jazeera) no cambian la noticia, asi que aqui no se ensenan. Solo en esta
# salida: el historico y `validar` siguen con el enlace tal cual.

def quitar_seguimiento(enlace):
    partes = urllib.parse.urlsplit(enlace)
    if not partes.query:
        return enlace
    # Se corta el texto tal cual, sin parse_qsl/urlencode, para que lo que
    # queda no cambie de codificacion.
    quedan = [trozo for trozo in partes.query.split("&")
              if not trozo.lower().startswith("utm_")
              and not trozo.lower().startswith("traffic_source=")]
    return urllib.parse.urlunsplit(partes._replace(query="&".join(quedan)))


def cmd_anteriores(args):
    al_dia = poner_al_dia()
    if al_dia:
        print(f"{al_dia}\n")
    entradas = leer_indice(args.seccion).get("entradas", [])[: args.turnos]
    if not entradas:
        print("No hay ejecuciones anteriores: no hay nada que evitar.")
        return 0

    titulos = {}
    for entrada in entradas:
        ruta = carpeta_historico(args.seccion) / entrada["fichero"]
        if not ruta.exists():
            continue
        datos = leer_json(ruta)
        for clave in ("destacadas", "titulares", "noticias"):
            for noticia in datos.get(clave, []):
                if noticia.get("enlace"):
                    titulos.setdefault(quitar_seguimiento(noticia["enlace"]),
                                       noticia.get("titulo", ""))

    print(f"Ya publicado en los ultimos {len(entradas)} turnos "
          f"({len(titulos)} noticias). No repitas nada de esto, ni la misma "
          f"noticia contada por otro medio con otro titular:\n")
    for enlace, titulo in titulos.items():
        print(f"- {titulo}\n  {enlace}")
    return 0


# --------------------------------------------------------------------------
# leer: el texto de un articulo, cuando WebFetch no puede abrirlo
# --------------------------------------------------------------------------
#
# WebFetch se niega con theverge.com, arstechnica.com, wired.com y
# computerhoy.20minutos.es ("Claude Code is unable to fetch from ..."). No son
# las webs: con urllib y un User-Agent de navegador las cuatro dan el articulo
# entero. Es una lista de la herramienta, no nuestra, y puede cambiar cualquier
# dia. Medido del 02-10 al 15-10-2026 en los logs: de los 13 turnos de
# tecnologia que se quedaron cortos, 8 fueron por esto (siempre 7 de 8), y en IA
# los tres cortos de entre semana que se miraron. Con WebFetch fallando el
# modelo solo probo curl en 3 de 13 turnos, y el 09-10 el curl le devolvio el
# menu de la pagina. Leer un articulo es un dato que el script puede sacar.

# Lo que se ensena. Para resumir en tres frases sobra, y un articulo largo de
# Xataka (14.000 caracteres) no tiene por que entrar entero en el turno.
MAXIMO_LEER = 8000
# Con menos texto que esto no se ha encontrado el articulo, sino un trozo de la
# pagina: Sputnik da 279 caracteres de "suscribete a nuestros canales".
MINIMO_LEER = 400
# Un parrafo mas corto no cuenta para decidir donde esta el articulo: "See All
# Tech", "Comparte este articulo"...
MINIMO_PARRAFO = 40
# Al subir al bloque de arriba, lo que entra tiene que parecer articulo.
MEDIA_PARA_SUBIR = 150
# Un articleBody de este tamano es el articulo, no la entradilla.
JSONLD_LARGO = 1500

ETIQUETAS_VACIAS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
                    "link", "meta", "param", "source", "track", "wbr"}
ETIQUETAS_SIN_TEXTO = {"script", "style", "noscript", "svg", "template",
                       "button", "form"}


class Pagina(HTMLParser):
    """Los <p> de la pagina, cada uno con los elementos que lo contienen.

    Tolera el HTML de verdad: <p> sin cerrar, cierres de etiquetas que no
    estaban abiertas. Cada elemento lleva un numero por orden de aparicion, y
    eso basta para saber que parrafos comparten bloque.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pila = []
        self.contador = 0
        self.abierto = None
        self.parrafos = []
        self.callado = 0
        self.metas = {}
        self.titulo = []
        self.en_titulo = False

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            datos = dict(attrs)
            clave = datos.get("property") or datos.get("name")
            if clave and datos.get("content"):
                self.metas.setdefault(clave.lower(), datos["content"])
        if tag in ETIQUETAS_VACIAS:
            return
        if tag == "p" and self.abierto is not None:
            self.handle_endtag("p")
        self.contador += 1
        self.pila.append((tag, self.contador))
        if tag in ETIQUETAS_SIN_TEXTO:
            self.callado += 1
        if tag == "p":
            self.abierto = (tuple(n for _, n in self.pila[:-1]), [])
        self.en_titulo = tag == "title"

    def handle_endtag(self, tag):
        self.en_titulo = False
        if tag in ETIQUETAS_VACIAS or all(t != tag for t, _ in self.pila):
            return
        while self.pila:
            t, _ = self.pila.pop()
            if t in ETIQUETAS_SIN_TEXTO:
                self.callado -= 1
            if t == "p" and self.abierto is not None:
                texto = " ".join("".join(self.abierto[1]).split())
                if texto:
                    self.parrafos.append((self.abierto[0], texto))
                self.abierto = None
            if t == tag:
                break

    def handle_data(self, data):
        if self.en_titulo:
            self.titulo.append(data)
        if self.abierto is not None and not self.callado:
            self.abierto[1].append(data)


def cuerpo_por_bloques(pagina):
    """El bloque de la pagina con mas texto en parrafos largos.

    Coger todos los <p> de la pagina no vale: es lo que hizo la rutina con curl
    el 09-10-2026, y le salio el menu. Cada parrafo largo puntua para el
    elemento que lo contiene y la mitad para el de encima (asi The Verge, que
    mete cada parrafo en su propio div, sigue sumando en un mismo bloque).

    Del mejor se sube para juntar sus bloques hermanos: Ars Technica parte el
    articulo en dos y Wired en cinco, y quedarse en uno perdia el principio o
    casi todo. Un bloque solo entra si:

    - sus parrafos estan a la misma profundidad que los del articulo, que es
      lo que tienen los trozos hechos con la misma plantilla;
    - son parrafos de articulo y no lineas cortas ("Posts from this author
      will be added to your daily email digest");
    - y esta pegado a lo que ya se tiene, sin otros parrafos largos en medio.
      Los comentarios de Nintendo Life cumplen lo otro, pero entre ellos y el
      articulo estan los enlaces a noticias relacionadas, y eso corta.
    """
    largos = [(n, antes, texto) for n, (antes, texto) in enumerate(pagina.parrafos)
              if antes and len(texto) >= MINIMO_PARRAFO]
    if not largos:
        return ""
    # La descripcion de la pagina suele ser el principio del articulo. Con
    # noticias de un solo parrafo, como las de My Nintendo News, los
    # comentarios suman mas texto, y sin esto ganaban ellos.
    descripcion = " ".join(unescape(pagina.metas.get("og:description")
                                    or pagina.metas.get("description") or "").split())
    puntos = Counter()
    for _, antes, texto in largos:
        peso = len(texto)
        if len(descripcion) >= MINIMO_PARRAFO and descripcion[:60] in texto:
            peso *= 5
        puntos[antes[-1]] += peso
        if len(antes) > 1:
            puntos[antes[-2]] += peso / 2
    mejor = puntos.most_common(1)[0][0]

    dentro = {n for n, antes, _ in largos if mejor in antes}
    profundidades = {len(antes) for n, antes, _ in largos if n in dentro}

    def pegado(grupo):
        desde, hasta = min(dentro), max(dentro)
        primero, ultimo = min(grupo), max(grupo)
        if ultimo < desde:
            hueco = (ultimo, desde)
        elif primero > hasta:
            hueco = (hasta, primero)
        else:
            return True
        return not any(hueco[0] < n < hueco[1] and n not in dentro
                       for n, _, _ in largos)

    antes = next(a for n, a, _ in largos if n == min(dentro))
    for padre in reversed(antes[:antes.index(mejor)]):
        grupos = {}
        for n, a, texto in largos:
            if padre in a and n not in dentro and len(a) in profundidades:
                grupos.setdefault(a[-1], []).append((n, len(texto)))
        if not grupos:
            continue
        crecio = otra_vuelta = False
        while grupos and (otra_vuelta or not crecio):
            otra_vuelta = False
            for clave, grupo in list(grupos.items()):
                posiciones = [n for n, _ in grupo]
                media = sum(largo for _, largo in grupo) / len(grupo)
                if media >= MEDIA_PARA_SUBIR and pegado(posiciones):
                    dentro.update(posiciones)
                    del grupos[clave]
                    crecio = otra_vuelta = True
            if not crecio:
                break
        if not crecio:
            break

    # Se ensena todo lo que hay en los bloques elegidos, tambien las lineas
    # cortas de dentro ("Key Features"), pero nada de fuera de ellos. Menos el
    # pie de copyright, que en Wired va pegado al final del articulo.
    bloques = {antes[-1] for n, antes, _ in largos if n in dentro}
    return "\n\n".join(texto for a, texto in pagina.parrafos
                       if a and a[-1] in bloques and not texto.startswith("©"))


def objetos_jsonld(html):
    """Los objetos de los <script type="application/ld+json">, aplanados."""
    for bloque in re.findall(
            r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>",
            html, re.S | re.I):
        try:
            pila = [json.loads(bloque.strip())]
        except ValueError:
            continue
        while pila:
            objeto = pila.pop()
            if isinstance(objeto, list):
                pila.extend(objeto)
            elif isinstance(objeto, dict):
                yield objeto
                pila.extend(v for v in objeto.values()
                            if isinstance(v, (list, dict)))


def a_hora_espanola(valor):
    try:
        fecha = datetime.fromisoformat(str(valor).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if fecha.tzinfo is None:
        return None
    return fecha.astimezone(ESPANA).strftime(FORMATO_FECHA_HORA)


def descargar_pagina(url, intentos=2):
    cabeceras = {
        "User-Agent": AGENTE,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip",
    }
    for intento in range(1, intentos + 1):
        try:
            peticion = urllib.request.Request(url, headers=cabeceras)
            with urllib.request.urlopen(peticion, timeout=25) as respuesta:
                datos = descomprimir(respuesta.read(), respuesta.headers)
                juego = respuesta.headers.get_content_charset()
            if not juego:
                meta = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", datos[:4096], re.I)
                juego = meta.group(1).decode() if meta else "utf-8"
            try:
                return datos.decode(juego, errors="replace"), None
            except LookupError:
                return datos.decode("utf-8", errors="replace"), None
        except Exception as e:  # red, timeout, 403, 404...
            if intento == intentos:
                return None, str(e)
            time.sleep(2)
    return None, "sin intentos"


def no_se_puede_leer(motivo):
    # Codigo 0 tambien aqui, como en 'hecho': lo lee el modelo, que toma un
    # codigo 1 por un comando roto y se pone a buscar otra forma de abrir la
    # pagina. Lo que tiene que hacer va en el texto.
    print(f"NO SE PUEDE LEER: {motivo}\nEsta noticia no puede ser destacada: "
          f"cambiala por otra. No la resumas a partir del titular ni de una "
          f"busqueda.")
    return 0


def cmd_leer(args):
    html, error = descargar_pagina(args.url)
    if html is None:
        return no_se_puede_leer(f"no se ha podido descargar {args.url} ({error}).")

    pagina = Pagina()
    try:
        pagina.feed(html)
        pagina.close()
    except Exception:  # un HTML roto a mitad deja lo leido hasta ahi
        pass

    # El articleBody es lo que el medio declara como texto del articulo, sin
    # menus ni anuncios: va primero. Pero hay medios que meten ahi solo la
    # entradilla (Anadolu, 96 caracteres), asi que si es corto y el bloque de
    # parrafos es mas del doble, manda el bloque. Si es largo manda siempre:
    # en The Diplomat y Common Dreams el bloque salia mas largo porque traia
    # el articulo repetido y los avisos de suscripcion.
    objetos = list(objetos_jsonld(html))
    jsonld = max((o["articleBody"] for o in objetos
                  if isinstance(o.get("articleBody"), str)), key=len, default="")
    jsonld = " ".join(unescape(re.sub(r"<[^>]+>", " ", jsonld)).split())
    bloques = cuerpo_por_bloques(pagina)
    if len(jsonld) >= MINIMO_LEER and (len(jsonld) >= JSONLD_LARGO
                                       or len(jsonld) * 2 >= len(bloques)):
        texto, de_donde = jsonld, "el articleBody del JSON-LD de la pagina"
        # Wired deja fuera del articleBody la entradilla, que es donde van los
        # datos de la noticia. Si los parrafos de la pagina empiezan antes, lo
        # que va delante se le pone al principio.
        hueco = bloques.find(jsonld[:80])
        if 0 < hueco <= JSONLD_LARGO:
            texto = bloques[:hueco] + jsonld
    else:
        texto, de_donde = bloques, "el bloque de parrafos principal de la pagina"

    if len(texto) < MINIMO_LEER:
        return no_se_puede_leer(f"en {args.url} no se encuentra el texto del "
                                f"articulo (solo {len(texto)} caracteres).")

    con_titular = [o for o in objetos if o.get("headline")]
    titulo = (str(con_titular[0]["headline"]) if con_titular
              else pagina.metas.get("og:title") or "".join(pagina.titulo))
    publicado = next((a_hora_espanola(o["datePublished"]) for o in objetos
                      if o.get("datePublished")), None)
    publicado = publicado or a_hora_espanola(
        pagina.metas.get("article:published_time", ""))

    print(f"Titulo: {' '.join(unescape(titulo).split())}")
    print(f"Publicado: {publicado + ' (hora espanola)' if publicado else 'la pagina no lo dice'}")
    print(f"Texto sacado de {de_donde}: {len(texto)} caracteres"
          + (f", se ensenan los primeros {args.maximo}." if len(texto) > args.maximo
             else "."))
    print()
    print(texto[: args.maximo])
    return 0


# --------------------------------------------------------------------------
# validar: comprueba lo comprobable del JSON recien escrito
# --------------------------------------------------------------------------

class Revision:
    def __init__(self):
        self.errores = []
        self.avisos = []

    def error(self, texto):
        self.errores.append(texto)

    def aviso(self, texto):
        self.avisos.append(texto)


def validar_fecha(valor, formato):
    try:
        return datetime.strptime(valor, formato)
    except (TypeError, ValueError):
        return None


def es_vieja(fecha, momento):
    """Si una destacada se publico mas de HORAS_DESTACADA_VIEJA antes del turno.

    Las 00:00 son "el articulo no dice la hora", no medianoche: se cuenta desde
    el final de ese dia, o una noticia de anteayer por la tarde saldria como
    vieja solo por no traer hora.
    """
    if fecha.hour == 0 and fecha.minute == 0:
        fecha += timedelta(days=1)
    return momento - fecha > timedelta(hours=HORAS_DESTACADA_VIEJA)


def validar_noticia(rev, noticia, indice, es_destacada, momento):
    etiqueta = f"{'destacada' if es_destacada else 'titular'} {indice + 1}"
    campos = ["titulo", "fuente", "enlace", "fecha"]
    if es_destacada:
        campos.append("resumen")

    for campo in campos:
        if not str(noticia.get(campo, "")).strip():
            rev.error(f"{etiqueta}: le falta el campo '{campo}' o esta vacio.")

    if not es_destacada and "resumen" in noticia:
        rev.error(f"{etiqueta}: los titulares no llevan 'resumen'. Se quita.")

    enlace = str(noticia.get("enlace", ""))
    if enlace and not enlace.startswith(("http://", "https://")):
        rev.error(f"{etiqueta}: el enlace no es una URL completa: {enlace}")

    fuente = str(noticia.get("fuente", ""))
    if "/" in fuente or " y " in fuente.lower() or "segun" in fuente.lower():
        rev.error(f"{etiqueta}: 'fuente' es el nombre de UN medio, tal cual. "
                  f"Ni dos medios, ni formulas: {fuente!r}")

    valor = str(noticia.get("fecha", ""))
    if not valor:
        return

    if es_destacada:
        fecha = validar_fecha(valor, FORMATO_FECHA_HORA)
        if fecha is None:
            rev.error(f"{etiqueta}: la fecha debe ser 'DD-MM-AAAA HH:MM' "
                      f"(fecha y hora de publicacion del articulo): {valor!r}")
        elif momento and fecha > momento:
            rev.error(
                f"{etiqueta}: fecha posterior a la hora de ejecucion ({valor}). "
                f"Has cogido la fecha de lo que se cuenta dentro (un lanzamiento, "
                f"un evento) en vez de la fecha en que se publico el articulo."
            )
        elif momento and es_vieja(fecha, momento):
            # Aviso y no error: una noticia de hace tres dias puede merecer el
            # sitio. 'candidatos' ya descarta lo viejo, asi que esto solo salta
            # con lo que se ha buscado por fuera, que no pasa por ese filtro.
            rev.aviso(f"{etiqueta}: el articulo es del {valor}, mas de "
                      f"{HORAS_DESTACADA_VIEJA} horas antes de este turno. Si "
                      f"no es un tema que siga vivo, cambiala por una de las "
                      f"que te dio 'candidatos'.")
    else:
        if validar_fecha(valor, FORMATO_FECHA) is None:
            if validar_fecha(valor, FORMATO_FECHA_HORA):
                rev.error(f"{etiqueta}: los titulares llevan la fecha SIN hora, "
                          f"en formato DD-MM-AAAA: {valor!r}. Como no abres el "
                          f"articulo no puedes saber la hora de publicacion.")
            else:
                rev.error(f"{etiqueta}: la fecha debe ser 'DD-MM-AAAA': {valor!r}")
        elif momento and validar_fecha(valor, FORMATO_FECHA).date() > momento.date():
            rev.error(f"{etiqueta}: fecha posterior al dia de ejecucion ({valor}).")


def dominio_de(url):
    """El dominio registrable, a ojo: 'vandal.elespanol.com' -> 'elespanol.com'.

    Sin lista de sufijos publicos, que no esta en la biblioteca estandar: vale
    con saber que en 'aa.com.tr' o 'bbc.co.uk' el dominio son tres trozos.
    """
    try:
        trozos = (urllib.parse.urlparse(url).hostname or "").lower().split(".")
    except ValueError:
        return ""
    generico = len(trozos) >= 3 and len(trozos[-1]) == 2 and trozos[-2] in (
        "co", "com", "org", "net", "gob", "gov", "edu", "ac")
    return ".".join(trozos[-3:] if generico else trozos[-2:])


def validar_enlaces(rev, seccion, destacadas, titulares):
    """Enlaces que no llevan a un articulo, o que no son del medio que dicen.

    'validar_noticia' solo mira que el enlace empiece por http, y con eso se
    publicaron tres destacadas cuyo enlace era la portada del medio: la rutina
    no habia podido abrir el articulo y puso lo que tenia. Las dos pruebas de
    aqui no abren nada, asi que no dependen de que el medio responda.
    """
    dominios = {}
    for medio in leer_medios(seccion, solo_utiles=False):
        propios = {dominio_de(medio.get(campo) or "") for campo in ("web", "feed")}
        # El medio cuyo feed trae enlaces de otro dominio suyo (RT, que mezcla
        # rt.com y rt-english.com): sin esto la rutina reescribia a mano un
        # enlace bueno a otro que no habia podido abrir, solo por pasar aqui.
        propios |= {dominio_de(f"https://{d}/")
                    for d in medio.get("otros_dominios", [])}
        dominios[medio["nombre"].strip().lower()] = propios - {""}

    for es_destacada, noticias in ((True, destacadas), (False, titulares)):
        for i, noticia in enumerate(noticias):
            etiqueta = f"{'destacada' if es_destacada else 'titular'} {i + 1}"
            enlace = str(noticia.get("enlace", ""))
            if not enlace.startswith(("http://", "https://")):
                continue  # ya lo ha dicho validar_noticia

            try:
                partes = urllib.parse.urlparse(enlace)
            except ValueError:
                rev.error(f"{etiqueta}: el enlace no es una URL valida: {enlace}")
                continue
            if not partes.path.strip("/") and not partes.query:
                rev.error(f"{etiqueta}: el enlace es la portada del medio, no "
                          f"un articulo: {enlace}. Pon la URL del articulo que "
                          f"has leido; si no has podido abrirlo, esa noticia no "
                          f"puede ser destacada: cambiala por otra.")
                continue

            # Solo se puede comprobar con los medios de medios.json. Lo que se
            # ha buscado por fuera no tiene con que compararse.
            fuente = str(noticia.get("fuente", ""))
            propios = dominios.get(fuente.strip().lower())
            if propios and dominio_de(enlace) not in propios:
                # En los titulares es aviso: su enlace sale del feed, no del
                # modelo, y si un medio cambia de dominio un error obligaria a
                # quitar titulares buenos hasta que alguien corrija medios.json.
                (rev.error if es_destacada else rev.aviso)(
                    f"{etiqueta}: el enlace es de {dominio_de(enlace)} y "
                    f"{fuente} publica en {' o '.join(sorted(propios))}. O la "
                    f"fuente no es esa (copia el nombre tal cual viene en "
                    f"'candidatos') o el enlace no es el del articulo: {enlace}")


def validar_reparto(rev, seccion, destacadas, titulares, turno):
    espanoles = medios_espanoles(seccion)
    min_medios = cupo(seccion, "min_medios", MIN_MEDIOS_TITULARES).get(turno, 5)

    def es_espanol(fuente):
        return str(fuente).strip().lower() in espanoles

    cuenta = Counter(n.get("fuente", "") for n in destacadas)
    for fuente, veces in cuenta.items():
        if veces > MAX_DESTACADAS_POR_MEDIO:
            rev.error(f"{veces} destacadas de {fuente}: el maximo es "
                      f"{MAX_DESTACADAS_POR_MEDIO}. Sustituye las que sobren por "
                      f"noticias de otros medios que hayas encontrado.")

    if destacadas and espanoles and not any(es_espanol(n.get("fuente")) for n in destacadas):
        aviso = cupo(seccion, "destacada_espanola", "error") == "aviso"
        (rev.aviso if aviso else rev.error)(
            "Ninguna destacada viene de un medio espanol. Tiene que haber "
            "al menos una." if not aviso else
            "Ninguna destacada viene de un medio espanol. En esta seccion es "
            "un aviso y no un error: sus medios espanoles publican poco y hay "
            "turnos en los que no hay ninguna. Comprueba que no se ha quedado "
            "un feed espanol caido antes de darlo por bueno.")

    cuenta = Counter(n.get("fuente", "") for n in titulares)
    for fuente, veces in cuenta.items():
        if veces > MAX_TITULARES_POR_MEDIO:
            rev.aviso(f"{veces} titulares de {fuente} (recomendado: "
                      f"{MAX_TITULARES_POR_MEDIO} como mucho). Suele significar "
                      f"que has consultado pocos medios.")

    if titulares and len(cuenta) < min_medios:
        plural = "medio distinto" if len(cuenta) == 1 else "medios distintos"
        rev.aviso(f"Solo {len(cuenta)} {plural} entre los titulares "
                  f"(esperados {min_medios} en el turno {turno}). Comprueba que "
                  f"'candidatos' no ha dejado feeds caidos sin mirar. Si de "
                  f"verdad no hay mas, se publica con lo que haya: es preferible "
                  f"a rellenar con guias u ofertas.")

    if titulares and espanoles and not any(es_espanol(n.get("fuente")) for n in titulares):
        rev.aviso("Ningun titular viene de un medio espanol.")


def validar_horas_inventadas(rev, destacadas):
    horas = [validar_fecha(str(n.get("fecha", "")), FORMATO_FECHA_HORA)
             for n in destacadas]
    horas = [h for h in horas if h and not (h.hour == 0 and h.minute == 0)]
    if len(horas) >= 3 and all(h.minute == 0 for h in horas):
        rev.aviso("Todas las destacadas con hora la tienen en punto. Suele ser "
                  "senal de que se estan inventando: usa la hora que pone el "
                  "articulo, y 00:00 si no la indica.")


def cmd_validar(args):
    ruta = ruta_actual(args.seccion)
    rev = Revision()

    try:
        datos = leer_json(ruta)
    except FileNotFoundError:
        print(f"ERROR: no existe {ruta.relative_to(RAIZ)}")
        return 1
    except json.JSONDecodeError as e:
        print(f"ERROR: {ruta.relative_to(RAIZ)} no es JSON valido: {e}")
        return 1

    if datos.get("seccion") != args.seccion:
        rev.error(f"El campo 'seccion' deberia ser '{args.seccion}' y es "
                  f"{datos.get('seccion')!r}.")

    momento = None
    actualizado = str(datos.get("actualizado", ""))
    momento = validar_fecha(actualizado, FORMATO_FECHA_HORA)
    if momento is None:
        rev.error(f"'actualizado' debe ser 'DD-MM-AAAA HH:MM' con la hora de "
                  f"ejecucion en hora espanola: {actualizado!r}")
    elif abs((datetime.now(ESPANA).replace(tzinfo=None)
              - momento).total_seconds()) > 2 * 3600:
        # Aviso y no error: 'archivar' lo sella con la hora real, asi que el
        # fichero que se publique ira bien de todas formas. Lo que si dice este
        # desfase es que 'titulares' no ha corrido (ahi se sella tambien), o
        # que lo que hay en data/ es de otro turno.
        rev.aviso(f"'actualizado' dice {actualizado} y son las "
                  f"{datetime.now(ESPANA).strftime(FORMATO_FECHA_HORA)}. Lo "
                  f"pone el script, no tu: si no coincide es que no ha llegado "
                  f"a correr 'titulares', o que este fichero es de otro turno.")

    destacadas = datos.get("destacadas")
    titulares = datos.get("titulares")
    if not isinstance(destacadas, list) or not isinstance(titulares, list):
        print("ERROR: 'destacadas' y 'titulares' tienen que ser listas.")
        return 1

    for i, noticia in enumerate(destacadas):
        validar_noticia(rev, noticia, i, True, momento)
    for i, noticia in enumerate(titulares):
        validar_noticia(rev, noticia, i, False, momento)

    enlaces = [n.get("enlace") for n in destacadas + titulares if n.get("enlace")]
    for enlace, veces in Counter(enlaces).items():
        if veces > 1:
            rev.error(f"El enlace {enlace} aparece {veces} veces. Una noticia "
                      f"puede ser destacada o titular, no las dos.")

    # El turno propio se excluye: si esta ejecucion ya se archivo (o se esta
    # repitiendo el mismo turno), su copia esta en el historico y si no se
    # descarta sale el fichero entero marcado como repetido.
    propio = partir_actualizado(actualizado)[:2] if momento else (None, None)
    publicados = publicados_antes(args.seccion, excluir=propio)
    for enlace in enlaces:
        if enlace in publicados:
            rev.error(f"Ya se publico el {publicados[enlace]}: {enlace}")

    turno = propio[1] or "M"
    validar_enlaces(rev, args.seccion, destacadas, titulares)
    validar_reparto(rev, args.seccion, destacadas, titulares, turno)
    validar_horas_inventadas(rev, destacadas)

    esperadas = cupo(args.seccion, "destacadas", DESTACADAS)
    if len(destacadas) < esperadas:
        rev.aviso(f"Solo {len(destacadas)} destacadas de {esperadas}.")
    minimo = cupo(args.seccion, "min_titulares", MIN_TITULARES).get(turno, 15)
    tope = cupo(args.seccion, "max_titulares", MAX_TITULARES)
    if len(titulares) < minimo:
        rev.aviso(f"Solo {len(titulares)} titulares (esperados {minimo} en el "
                  f"turno {turno}, tope {tope}). Repasa la salida de "
                  f"'candidatos': si algun feed fallo, vuelve a lanzarlo antes "
                  f"de darlo por bueno.")

    for texto in rev.errores:
        print(f"ERROR: {texto}")
    for texto in rev.avisos:
        print(f"AVISO: {texto}")

    if rev.errores:
        print(f"\n{len(rev.errores)} errores. Corrige el JSON y vuelve a validar.")
        return 1

    print(f"JSON correcto: {len(destacadas)} destacadas, {len(titulares)} "
          f"titulares." + (f" {len(rev.avisos)} avisos que revisar."
                           if rev.avisos else ""))
    return 0


# --------------------------------------------------------------------------
# archivar: copia del turno + entrada en el indice. Nunca borra
# --------------------------------------------------------------------------

def cmd_archivar(args):
    datos = leer_json(ruta_actual(args.seccion))
    sellar_actualizado(args.seccion, datos, "archivar")
    try:
        fecha, turno, _ = partir_actualizado(str(datos.get("actualizado", "")))
    except ValueError:
        print("ERROR: 'actualizado' no tiene el formato 'DD-MM-AAAA HH:MM', "
              "asi que no se puede saber de que dia y turno es. Corrige "
              f"data/{args.seccion}.json y repite.")
        return 1

    nombre = f"{fecha}_{turno}.json"
    escribir_json(carpeta_historico(args.seccion) / nombre, datos)

    indice = leer_indice(args.seccion)
    entradas = [e for e in indice.get("entradas", [])
                if not (e.get("fecha") == fecha and e.get("turno") == turno)]
    repetido = len(entradas) != len(indice.get("entradas", []))
    entradas.insert(0, {
        "fecha": fecha,
        "turno": turno,
        "actualizado": datos["actualizado"],
        "fichero": nombre,
    })
    entradas.sort(key=lambda e: (e["fecha"], e["turno"]), reverse=True)
    indice["seccion"] = args.seccion
    indice["entradas"] = entradas
    escribir_json(carpeta_historico(args.seccion) / "indice.json", indice)

    # El indice de busqueda del mes al que pertenece este turno. Va aqui y no
    # en un comando aparte porque un buscador que no encuentra lo de hoy no es
    # medio buscador: es uno en el que se deja de confiar.
    indexadas = escribir_busqueda(args.seccion, mes_de(fecha))

    print(f"Archivado en data/historico/{args.seccion}/{nombre} "
          f"({'entrada actualizada' if repetido else 'entrada nueva'}). "
          f"El historico tiene {len(entradas)} turnos. "
          f"Buscador: {indexadas} noticias en {mes_de(fecha)}.")
    return 0


# --------------------------------------------------------------------------
# busqueda: el indice que hace consultable el historico
# --------------------------------------------------------------------------

def carpeta_busqueda(seccion):
    return carpeta_historico(seccion) / "busqueda"


def mes_de(fecha):
    """'2026-08-21' -> '2026-08'"""
    return str(fecha)[:7]


def escribir_busqueda(seccion, mes):
    """Rehace el indice de busqueda de un mes leyendo sus turnos archivados.

    Un fichero por mes y no uno solo con los 90 dias, y esto se midio: el
    indice crece a 24 KB al dia entre las tres secciones. Con un fichero unico,
    cada turno reescribe los 90 dias enteros y el repo engorda ~1,5 GB al ano;
    por meses solo se reescribe el mes en curso y baja a ~0,2 GB. La otra mitad
    de la razon es que un mes cerrado no se vuelve a tocar nunca.

    Se rehace entero en vez de anadir al final: leer los turnos del mes cuesta
    milisegundos, y asi el fichero se repara solo si un dia sale mal. Por eso
    mismo no lleva marca de tiempo dentro: sin ella, rehacerlo sin cambios deja
    el fichero identico y git no ve un cambio donde no lo hay.
    """
    entradas = [e for e in leer_indice(seccion).get("entradas", [])
                if mes_de(e.get("fecha", "")) == mes]
    entradas.sort(key=lambda e: (e["fecha"], e["turno"]), reverse=True)

    noticias, vistos = [], set()
    for entrada in entradas:
        ruta = carpeta_historico(seccion) / entrada["fichero"]
        if not ruta.exists():
            continue
        datos = leer_json(ruta)
        turno = f"{entrada['fecha']}_{entrada['turno']}"
        for noticia in ((datos.get("destacadas") or []) +
                        (datos.get("titulares") or [])):
            enlace = noticia.get("enlace") or ""
            # Si la misma noticia salio en dos turnos se queda la del mas
            # reciente: el buscador esta para encontrarla, no para contar
            # cuantas veces se publico.
            if enlace and enlace in vistos:
                continue
            if enlace:
                vistos.add(enlace)
            noticias.append({
                "titulo": noticia.get("titulo", ""),
                "fuente": noticia.get("fuente", ""),
                "fecha": noticia.get("fecha", ""),
                "enlace": enlace,
                "turno": turno,
            })

    escribir_json(carpeta_busqueda(seccion) / f"{mes}.json",
                  {"seccion": seccion, "mes": mes, "noticias": noticias})
    return len(noticias)


def cmd_indexar(args):
    """Rehace los indices de busqueda de una seccion, mes a mes.

    'archivar' ya mantiene el mes del turno que archiva, asi que esto es para
    sembrar una seccion que viene de antes del buscador, o para reparar.
    """
    meses = sorted({mes_de(e.get("fecha", ""))
                    for e in leer_indice(args.seccion).get("entradas", [])})
    if not meses:
        print(f"ERROR: '{args.seccion}' no tiene historico del que sacar un "
              "indice de busqueda. Comprueba que la seccion existe y que "
              f"data/historico/{args.seccion}/indice.json tiene entradas.")
        return 1

    total = 0
    for mes in meses:
        cuantas = escribir_busqueda(args.seccion, mes)
        total += cuantas
        print(f"  {mes}: {cuantas} noticias")
    print(f"{total} noticias indexadas en {len(meses)} "
          f"{'mes' if len(meses) == 1 else 'meses'} "
          f"({args.seccion}).")
    return 0


# --------------------------------------------------------------------------
# comprobar: que una seccion este dada de alta en todos los sitios
# --------------------------------------------------------------------------

def leer_secciones():
    return leer_json(SECCIONES).get("secciones", [])


def cmd_comprobar(args):
    """Cruza assets/secciones.json con el resto del repo.

    Dar de alta una seccion toca ocho sitios, y olvidarse de uno no rompe nada
    de forma visible: sin su bloque en historico.html la seccion funciona pero
    no tiene dias anteriores, y sin el 'desde' de su indice 'estado' reclama
    turnos de antes de que existiera. Los dos fallos aparecen semanas despues.
    Esto los convierte en un mensaje.
    """
    secciones = leer_secciones()
    if not secciones:
        print(f"ERROR: {SECCIONES.name} no tiene ninguna seccion. Sin esa "
              "lista, el historico se queda sin pestanas y el icono sin "
              "colores.")
        return 1

    rev = Revision()
    portada = (RAIZ / "index.html").read_text(encoding="utf-8")
    barra = (RAIZ / "assets" / "barra.js").read_text(encoding="utf-8")
    css = (RAIZ / "assets" / "estilo.css").read_text(encoding="utf-8")
    medios = leer_json(MEDIOS).get("secciones", {})

    for seccion in secciones:
        ident = seccion.get("id", "")
        acento = seccion.get("acento", "")
        quien = f"'{ident}'"

        if not (RAIZ / f"{ident}.html").exists():
            rev.error(f"{quien}: falta {ident}.html. Copia el de otra seccion, "
                      "cambia el titulo, el data-seccion del <body> y la ruta "
                      "del JSON.")

        if not ruta_actual(ident).exists():
            rev.error(f"{quien}: falta data/{ident}.json, que es lo que pinta "
                      "la pagina. Hasta que la rutina escriba el primero, vale "
                      'uno con los dos arrays vacios.')

        if f'href="{ident}.html"' not in portada:
            rev.error(f"{quien}: index.html no la enlaza. Sin su entrada, la "
                      "portada no ensena su ultimo turno.")

        # La pastilla de la barra de arriba, que sale en todas las paginas.
        if f"id: '{ident}'" not in barra:
            rev.error(f"{quien}: falta en la lista de assets/barra.js, asi que "
                      "no sale en la barra de arriba de ninguna pagina.")

        for trozo, donde in ((f"--acento-{acento}:", "la variable de color"),
                             (f'body[data-seccion="{acento}"]', "el acento de la pagina"),
                             (f".{acento} ", "la clase de la portada")):
            if trozo not in css:
                rev.error(f"{quien}: falta {donde} en assets/estilo.css "
                          f"({trozo}). El CSS no lee este JSON, hay que "
                          "escribirlo a mano.")

        if seccion.get("tipo") == "noticias" and ident not in medios:
            rev.error(f"{quien}: no tiene medios en scripts/medios.json, asi "
                      "que 'candidatos' no sabria de donde sacar noticias.")

        turnos = seccion.get("turnos")
        if turnos and (not isinstance(turnos, list)
                       or any(t not in ("M", "T") for t in turnos) or not turnos):
            rev.error(f"{quien}: 'turnos' tiene que ser una lista con \"M\", "
                      "\"T\" o las dos, y es lo que 'estado' exige cada dia.")
        elif seccion.get("historico") and not turnos:
            rev.aviso(f"{quien}: no declara 'turnos', asi que 'estado' le pedira "
                      "manana y tarde. Si su rutina solo sale una vez al dia, "
                      'ponle "turnos": ["M"] o dara un turno por perdido cada '
                      "noche.")

        if seccion.get("historico"):
            indice = carpeta_historico(ident) / "indice.json"
            if not indice.exists():
                rev.error(f"{quien}: falta data/historico/{ident}/indice.json. "
                          "Crealo con 'seccion', 'entradas': [] y un 'desde'.")
            else:
                datos = leer_json(indice)
                if not datos.get("entradas") and not datos.get("desde"):
                    rev.error(f"{quien}: su indice no tiene turnos ni 'desde'. "
                              "Sin 'desde', 'estado' reclama todos los turnos "
                              "anteriores a que la seccion existiera, y un "
                              "aviso que sale siempre se deja de leer.")

    # Y al reves: lo que hay en el repo y no en la lista.
    conocidas = {s.get("id") for s in secciones}
    for ident in medios:
        if ident not in conocidas:
            rev.aviso(f"scripts/medios.json tiene medios de '{ident}', que no "
                      f"esta en {SECCIONES.name}: nadie los va a leer.")

    if HISTORICO.exists():
        for carpeta in sorted(HISTORICO.iterdir()):
            if carpeta.is_dir() and carpeta.name not in conocidas:
                rev.aviso(f"data/historico/{carpeta.name}/ guarda turnos de una "
                          f"seccion que no esta en {SECCIONES.name}: no sale en "
                          "el historico de la web.")

    for texto in rev.errores:
        print(f"ERROR: {texto}")
    for texto in rev.avisos:
        print(f"AVISO: {texto}")

    if rev.errores:
        print(f"\n{len(rev.errores)} errores en el alta de las secciones.")
        return 1

    nombres = ", ".join(s.get("id", "?") for s in secciones)
    print(f"Las {len(secciones)} secciones estan completas: {nombres}." +
          (f" {len(rev.avisos)} avisos que revisar." if rev.avisos else ""))
    return 0


# --------------------------------------------------------------------------
# publicar: commit y push, con reintento si la rama ha avanzado
# --------------------------------------------------------------------------

def git(*args, comprobar=True):
    # encoding fijo y no el del sistema: 'estado' lee por aqui JSON con acentos,
    # y en Windows la salida saldria en cp1252 y los reventaria.
    return subprocess.run(["git", "-C", str(RAIZ)] + list(args),
                          capture_output=True, text=True, check=comprobar,
                          encoding="utf-8", errors="replace")


def falta_archivar(seccion):
    """Devuelve el motivo por el que la seccion no esta bien archivada, o None."""
    actual = ruta_actual(seccion)
    if not actual.exists():
        return None
    if not carpeta_historico(seccion).exists():
        # No todas las secciones llevan historico: ofertas, por ejemplo, guarda
        # su minimo dentro del propio JSON. Sin carpeta no hay nada que exigir.
        return None
    datos = leer_json(actual)
    try:
        fecha, turno, _ = partir_actualizado(str(datos.get("actualizado", "")))
    except ValueError:
        return "su campo 'actualizado' no tiene el formato 'DD-MM-AAAA HH:MM'"
    copia = carpeta_historico(seccion) / f"{fecha}_{turno}.json"
    if not copia.exists():
        return f"no existe su copia {copia.name} en el historico"
    if leer_json(copia) != datos:
        return f"su copia {copia.name} no coincide con lo que se va a publicar"
    return None


# Segundos antes de cada reintento del push. Suman 50 a proposito: Bash en Claude
# Code corta un comando a los 120, y ahi se perderia tambien el mensaje.
ESPERAS_PUSH = (5, 15, 30)


def commits_sin_subir():
    """(cuantos commits de HEAD no estan en origin/main, ficheros que tocan)."""
    # Sin red vale lo ultimo que se supo de origin/main: el push dira el resto.
    remoto = traer_remoto() or "origin/main"
    cuenta = git("rev-list", "--count", f"{remoto}..HEAD", comprobar=False)
    if cuenta.returncode != 0:
        return 0, []
    tocados = git("log", "--name-only", "--format=", f"{remoto}..HEAD",
                  comprobar=False).stdout.split("\n")
    return int(cuenta.stdout.strip() or 0), sorted({t for t in tocados if t})


def rebase_a_medias():
    """Si git ha dejado un rebase parado, que es lo que deja un conflicto."""
    return any((RAIZ / git("rev-parse", "--git-path", carpeta).stdout.strip())
               .exists() for carpeta in ("rebase-merge", "rebase-apply"))


def cmd_publicar(args):
    # Solo data/: el HTML y el CSS no se tocan nunca, y asi no puede pasar
    # aunque una ejecucion los haya modificado por error.
    git("add", "--", "data")
    if not git("diff", "--cached", "--quiet", comprobar=False).returncode:
        # Sin cambios no quiere decir publicado: si un push anterior fallo, el
        # commit sigue aqui. Decir "no hay cambios" sonaba a "ya esta".
        pendientes, tocados = commits_sin_subir()
        if not pendientes:
            print("No hay cambios en data/ que publicar.")
            return 0
        ajenos = [t for t in tocados if not t.startswith("data/")]
        if ajenos:
            print(f"ERROR: no hay cambios nuevos en data/, pero hay "
                  f"commits sin subir ({pendientes}) que tocan cosas de fuera "
                  f"({', '.join(ajenos[:3])}). Este comando solo sube data/: "
                  f"hay que subirlos a mano con git push.")
            return 1
        print(f"No hay cambios nuevos, pero queda sin subir lo de un intento "
              f"anterior ({pendientes} commit). Se sube ahora.")
        return subir_a_main()

    # Publicar sin archivar deja la web actualizada y el historico con un hueco,
    # y el hueco ya no se puede rellenar: la noticia vieja se ha sobrescrito.
    cambiados = git("diff", "--cached", "--name-only").stdout.split()
    for fichero in cambiados:
        partes = fichero.split("/")
        if len(partes) == 2 and partes[0] == "data" and partes[1].endswith(".json"):
            seccion = partes[1][: -len(".json")]
            motivo = falta_archivar(seccion)
            if motivo:
                print(f"ERROR: {seccion} sin archivar ({motivo}). Lanza "
                      f"'python3 scripts/noticias.py archivar {seccion}' y repite.")
                return 1

    git("commit", "-m", args.mensaje)

    return subir_a_main()


def subir_a_main():
    """Empuja HEAD a main, con esperas si falla la red. Devuelve el codigo."""
    # HEAD:main y no main a secas: las rutinas a veces trabajan con HEAD
    # desacoplado, y ahi 'push origin main' empuja la rama local vieja. Si
    # ademas coincide con la remota, git responde "up to date" y el push da
    # por bueno un commit que no ha subido.
    intentos = len(ESPERAS_PUSH) + 1
    for intento in range(1, intentos + 1):
        push = git("push", "origin", "HEAD:main", comprobar=False)
        if push.returncode == 0:
            local = git("rev-parse", "HEAD").stdout.strip()
            git("fetch", "origin", "main", comprobar=False)
            remoto = git("rev-parse", "FETCH_HEAD", comprobar=False).stdout.strip()
            if local != remoto:
                print(f"ERROR: git ha aceptado el push pero origin/main sigue en "
                      f"{remoto[:7]} y el commit es {local[:7]}. No se ha "
                      f"publicado nada.")
                return 1
            print(f"Publicado en main como {local[:7]} (intento {intento}).")
            return 0

        # Traer y rebasar por separado, y no 'pull --rebase': si falla el
        # primero es la red y se espera; solo el segundo puede ser un conflicto.
        antes = git("rev-parse", "HEAD").stdout.strip()
        traido = git("fetch", "origin", "main", comprobar=False)
        fallo = push.stderr.strip()
        if traido.returncode == 0:
            rebase = git("rebase", "FETCH_HEAD", comprobar=False)
            if rebase.returncode != 0:
                if rebase_a_medias():
                    git("rebase", "--abort", comprobar=False)
                    print("ERROR: el rebase ha dado conflicto. Resuelvelo a mano.")
                else:
                    print("ERROR: no se ha podido rebasar sobre origin/main, y "
                          "no es un conflicto:")
                print(rebase.stdout + rebase.stderr)
                return 1
            if (git("rev-parse", "HEAD").stdout.strip() != antes
                    and intento < intentos):
                # Era que otra rutina habia publicado antes: ya esta debajo, no
                # hay nada que esperar.
                print(f"Push rechazado (intento {intento}): habia commits "
                      f"nuevos en main. Rebasado, se repite.")
                continue

        if intento < intentos:
            espera = ESPERAS_PUSH[intento - 1]
            print(f"Push fallido (intento {intento}), se repite en {espera} s: "
                  f"{fallo.partition(chr(10))[0]}", flush=True)
            time.sleep(espera)

    print(f"ERROR: no se ha podido hacer push despues de {intentos} intentos. "
          f"NO esta publicado: el commit esta hecho pero solo en local. Repite "
          f"este mismo comando dentro de unos minutos, que lo sube.")
    print(fallo)
    return 1


# --------------------------------------------------------------------------
# estado: que turnos deberian estar publicados y cuales faltan
# --------------------------------------------------------------------------

def traer_remoto():
    """origin/main al dia, o None si no hay red.

    Se compara contra lo publicado, no contra la copia de trabajo: las rutinas
    corren en la nube y empujan alli, asi que un clon local sin actualizar no
    tiene los turnos de hoy y los daria por perdidos estando publicados.
    """
    if git("fetch", "origin", "main", comprobar=False).returncode != 0:
        return None
    return "FETCH_HEAD"


def poner_al_dia():
    """Avanza la copia de trabajo hasta origin/main si se puede sin riesgo.

    'anteriores', 'candidatos', 'titulares' y 'validar' saben que esta repetido
    leyendo el historico de la copia local. Si esa copia no tiene los ultimos
    turnos, dan por nuevo lo ya publicado, y como 'validar' lee lo mismo nadie
    lo ve hasta que 'publicar' choca en el rebase. Paso el 08-10-2026: la
    rutina de IA arranco 29 commits por detras de main, su "turno anterior" era
    de dos dias antes y se le colo un titular ya publicado el 06-10.

    Solo avanza con un fast-forward y la copia sin cambios, que es como empieza
    cualquier rutina. Si no se puede (commits propios, cambios sin guardar), lo
    dice y no toca nada: ese rebase lo decide quien trabaja en la copia. Va en
    'anteriores' y 'candidatos', al principio del turno, y no en 'validar': a
    esas alturas otras rutinas ya han publicado lo suyo en main, y avisaria
    casi siempre de commits que no tienen nada que ver con esta seccion.

    Devuelve lo que hay que contar, o None si la copia ya estaba al dia (o no
    hay red, y entonces no hay con que compararla).
    """
    remoto = traer_remoto()
    if remoto is None:
        return None
    detras = git("rev-list", "--count", f"HEAD..{remoto}", comprobar=False)
    if detras.returncode != 0 or detras.stdout.strip() in ("", "0"):
        return None
    n = detras.stdout.strip()
    limpia = not git("status", "--porcelain", "--untracked-files=no",
                     comprobar=False).stdout.strip()
    sin_propios = git("merge-base", "--is-ancestor", "HEAD", remoto,
                      comprobar=False).returncode == 0
    if limpia and sin_propios and git("merge", "--ff-only", "-q", remoto,
                                      comprobar=False).returncode == 0:
        return (f"Copia puesta al dia: iba {n} commits por detras de "
                f"origin/main. Ya no hace falta hacer nada.")
    return (f"AVISO: esta copia va {n} commits por detras de origin/main y no "
            f"se puede poner al dia sola, porque tiene cambios o commits "
            f"propios. Con ella se pueden repetir noticias ya publicadas: haz 'git "
            f"pull --rebase origin main' y vuelve a lanzar este comando.")


def leer_publicado(ruta, remoto):
    """Contenido de un fichero del repo en origin/main, o None si no esta."""
    if remoto is None:
        local = RAIZ / ruta
        if not local.exists():
            return None
        texto = local.read_text(encoding="utf-8")
    else:
        hecho = git("show", f"{remoto}:{ruta}", comprobar=False)
        if hecho.returncode != 0:
            return None
        texto = hecho.stdout
    try:
        return json.loads(texto)
    except json.JSONDecodeError:
        return None


def turnos_de(seccion):
    """Los turnos que publica al dia, de assets/secciones.json.

    Por defecto los dos, que es lo que hacen casi todas. Geopolitica sale solo
    por la manana: sin esto 'estado' daria su turno de tarde por perdido cada
    noche, y con el un correo diario de 'vigilancia.yml' y una banda de aviso
    fija en la portada, que es la forma segura de que se dejen de mirar.
    """
    for s in leer_secciones():
        if s.get("id") == seccion:
            turnos = s.get("turnos")
            if turnos:
                return tuple(turnos)
            break
    return ("M", "T")


def secciones_con_historico(remoto):
    """Secciones que llevan historico, que son las que actualiza una rutina."""
    if remoto is None:
        if not HISTORICO.exists():
            return []
        return sorted(d.name for d in HISTORICO.iterdir() if d.is_dir())
    hecho = git("ls-tree", "--name-only", f"{remoto}:data/historico",
                comprobar=False)
    if hecho.returncode != 0:
        return []
    return sorted(n.rstrip("/") for n in hecho.stdout.split()
                  if not n.endswith(".json"))


def resumen_del_turno(seccion, entrada, remoto):
    """('04:12 (5+22)', vacio): a que hora salio el turno y cuanto trajo."""
    datos = leer_publicado(
        f"data/historico/{seccion}/{entrada.get('fichero', '')}", remoto)
    hora = str(entrada.get("actualizado", ""))[-5:] or "??:??"
    if datos is None:
        # El indice lo da por archivado pero su fichero no aparece. No es lo
        # mismo que faltar el turno, asi que se dice y no se cuenta como fallo.
        return f"{hora} (sin su fichero)", False
    destacadas = len(datos.get("destacadas", []))
    titulares = len(datos.get("titulares", []))
    # Un turno sin destacadas se publico, pero ese dia la web decia "todavia no
    # hay noticias". Se avisa y no se da por perdido: existe y esta archivado.
    return f"{hora} ({destacadas}+{titulares})", destacadas == 0


def cmd_estado(args):
    remoto = None if args.local else traer_remoto()
    if remoto is None and not args.local:
        print("# No se ha podido leer origin/main: se compara con la copia "
              "local, que puede ir por detras de lo que hayan publicado las "
              "rutinas. Un turno marcado como perdido puede estar sin traer.")

    secciones = secciones_con_historico(remoto)
    if not secciones:
        print("ERROR: no hay ninguna seccion con historico en data/historico/, "
              "asi que no hay turnos que comprobar.")
        return 1

    ahora = datetime.now(ESPANA)
    dias = [(ahora - timedelta(days=n)).strftime("%Y-%m-%d")
            for n in range(args.dias)]
    hoy = dias[0]

    donde = "la copia local" if remoto is None else "origin/main"
    print(f"Estado a {ahora.strftime(FORMATO_FECHA_HORA)} segun {donde}. "
          f"Entre parentesis, destacadas+titulares de cada turno.\n")

    perdidos, vacios = [], []
    for seccion in secciones:
        indice = leer_publicado(
            f"data/historico/{seccion}/indice.json", remoto) or {}
        turnos = {(e.get("fecha"), e.get("turno")): e
                  for e in indice.get("entradas", [])}
        # Una seccion recien abierta no tiene turnos perdidos detras: su rutina
        # no existia. Sin esto, el dia que se anadio 'ia' el comando pedia
        # explicaciones por los turnos de la semana anterior, y un aviso que
        # sale siempre y no significa nada es un aviso que se deja de leer.
        #
        # Admite dia ("2026-08-22") o dia y turno ("2026-08-21_T"), porque una
        # rutina nueva empieza a la hora que se cree, no a medianoche: 'ia'
        # arranco una tarde, y con la fecha a secas habia que elegir entre
        # reclamar su manana, que nunca existio, o no vigilar su primer turno.
        desde = indice.get("desde")
        turnos_seccion = turnos_de(seccion)
        print(seccion + ("" if len(turnos_seccion) > 1 else "  (solo turno de manana)"))
        for dia in dias:
            celdas = []
            for turno in turnos_seccion:
                entrada = turnos.get((dia, turno))
                if desde and (f"{dia}_{turno}" if "_" in desde else dia) < desde:
                    celdas.append(f"{turno} —")
                elif entrada:
                    texto, vacio = resumen_del_turno(seccion, entrada, remoto)
                    celdas.append(f"{turno} {texto}")
                    if vacio:
                        vacios.append((seccion, dia, turno))
                elif dia == hoy and ahora.hour < LIMITE_TURNO[turno]:
                    celdas.append(f"{turno} pendiente (hasta las "
                                  f"{LIMITE_TURNO[turno]}:00)")
                else:
                    celdas.append(f"{turno} FALTA")
                    perdidos.append((seccion, dia, turno))
            print(f"  {dia}  " + "".join(f"{celda:<26}" for celda in celdas).rstrip())
        print()

    # Las listas de abajo acaban en la portada, via 'vigilar', asi que el dia va
    # en DD-MM-AAAA como el resto de fechas de la web, y no en el AAAA-MM-DD de
    # los ficheros, que es el que se usa para buscarlo en el indice.
    def legible(dia):
        return datetime.strptime(dia, "%Y-%m-%d").strftime(FORMATO_FECHA)

    if vacios:
        print("AVISO: turnos publicados sin ninguna destacada. Ese dia la web "
              "decia 'todavia no hay noticias':")
        for seccion, dia, turno in vacios:
            print(f"- {seccion}, turno {turno} del {legible(dia)}.")
        print()

    if not perdidos:
        print("Todos los turnos que ya tocaban estan publicados.")
        return 0

    print(f"Falta{'n' if len(perdidos) > 1 else ''} "
          f"{len(perdidos)} turno{'s' if len(perdidos) > 1 else ''}:")
    for seccion, dia, turno in perdidos:
        cuando = "la manana" if turno == "M" else "la tarde"
        print(f"- {seccion}, turno {turno} ({cuando}) del {legible(dia)}.")
    print("\nEl log de cada ejecucion esta en https://claude.ai/code/routines. "
          "Un turno perdido no se recupera: los feeds solo dan lo reciente, "
          "asi que lo util es ver por que fallo antes del turno siguiente.")
    return 1


# --------------------------------------------------------------------------
# hecho: el paso 0 de las rutinas, para que la repesca no rehaga un turno
# --------------------------------------------------------------------------

def cmd_hecho(args):
    """Dice si el turno de ahora ya esta publicado: TERMINA o SIGUE.

    Cada rutina de noticias se dispara dos veces por turno, la segunda una hora
    despues, y las dos empiezan por aqui. Si la primera publico, la segunda se
    entera y acaba; si no llego a publicar, la segunda hace el turno.

    Ante la duda, SIGUE: un turno hecho dos veces no rompe nada ('archivar'
    sustituye la entrada repetida del indice), y uno sin hacer es justo el fallo
    que la repesca existe para tapar. Por lo mismo, el veredicto va en el texto
    y el codigo de salida es 0 siempre: quien lo lee es el modelo, y un codigo 1
    lo toma por un comando roto.
    """
    ahora = datetime.now(ESPANA)
    dia = ahora.strftime("%Y-%m-%d")
    # El mismo corte que 'partir_actualizado', que es el que decide de que
    # turno es lo que se archiva.
    turno = "M" if ahora.hour < 12 else "T"
    cual = (f"el turno {turno} ({'la manana' if turno == 'M' else 'la tarde'}) "
            f"del {ahora.strftime(FORMATO_FECHA)} de {args.seccion}")

    if turno not in turnos_de(args.seccion):
        print(f"TERMINA: {args.seccion} no publica turno {turno}, segun "
              f"assets/secciones.json. No hay nada que hacer.")
        return 0

    remoto = traer_remoto()
    indice = leer_publicado(
        f"data/historico/{args.seccion}/indice.json", remoto) or {}
    for entrada in indice.get("entradas", []):
        if entrada.get("fecha") == dia and entrada.get("turno") == turno:
            print(f"TERMINA: {cual} ya esta publicado "
                  f"({entrada.get('actualizado', '?')}). Esta ejecucion es la "
                  f"repesca y no hace falta: no toques nada.")
            return 0

    donde = "origin/main" if remoto else "la copia local"
    print(f"SIGUE: {cual} no esta en {donde}. Haz el turno entero.")
    return 0


# --------------------------------------------------------------------------
# vigilar: las tres comprobaciones juntas, y el aviso a la portada
# --------------------------------------------------------------------------

# Lo que 'vigilar' deja escrito para que lo pinte la portada. Va en data/, que
# es lo unico que publica 'publicar', y no lleva historico: es el estado de
# ahora, no una serie.
VIGILANCIA = RAIZ / "data" / "vigilancia.json"


def _con_la_salida_recogida(func, args):
    """Lanza un comando sin que imprima, y devuelve (ok, sus lineas)."""
    salida = io.StringIO()
    with contextlib.redirect_stdout(salida):
        codigo = func(args)
    return codigo == 0, salida.getvalue().splitlines()


def _resumen(lineas, tope=300):
    """Que pasa, en una frase: sin la tabla, el prefijo ni las explicaciones.

    Esto acaba en la portada de la web, asi que se queda con las lineas que
    dicen algo y quita el 'ERROR:' de delante: en el terminal separa lo grave
    de lo sospechoso, pero en una banda de aviso con su simbolo al lado solo
    grita.
    """
    utiles = []
    for linea in lineas:
        linea = linea.strip()
        if linea.startswith(("ERROR:", "AVISO:")):
            utiles.append(linea.split(":", 1)[1].strip())
        elif linea.startswith("Falta"):
            utiles.append(linea.rstrip(":"))
        elif linea.startswith("- "):
            # Los detalles de 'estado' vienen como lista; aqui van seguidos.
            utiles.append(linea[2:].rstrip("."))
    if not utiles:
        return next((l for l in reversed(lineas) if l.strip()), "")[:tope]
    texto = utiles[0] + (": " + ", ".join(utiles[1:]) if len(utiles) > 1 else "")
    return (texto[0].upper() + texto[1:])[:tope]


def cmd_vigilar(args):
    """Las tres comprobaciones, y un aviso en la portada si alguna falla.

    Existe porque el vigilante de GitHub no puede vigilarse a si mismo. El
    27-08-2026 no dispararon ni el cron de precios ni el de vigilancia.yml, o
    sea que la seccion de Ofertas se quedo un dia entera sin actualizar y lo
    unico que habia para enterarse era un job que tampoco corrio. Dos
    workflows del mismo repositorio se retrasan por el mismo motivo, asi que
    el segundo vigilante tenia que estar en otra infraestructura: una rutina
    de Claude, que corre en la nube de Anthropic.

    Dos decisiones que lo hacen barato y silencioso:

    - **Todo el trabajo esta aqui y no en el prompt de la rutina.** Es la regla
      del proyecto: una instruccion en el prompt se paga en cada ejecucion y
      ademas puede olvidarse. El prompt es una linea y el modelo no tiene que
      decidir nada, asi que la ejecucion cuesta segundos.
    - **Solo se escribe el fichero cuando cambia lo que dice.** En un dia
      normal no hay avisos, el fichero se queda como estaba y no hay commit:
      un commit diario que solo mueve una marca de tiempo es ruido en el
      historial, igual que en la serie de precios.

    Y una tercera que cambia lo que hace con los precios: **si falta la pasada
    no se avisa, se lanza**. Los cron de GitHub se retrasan siempre y a veces
    no disparan, pero 'workflow_dispatch' no pasa por ese planificador, asi que
    desde aqui si se puede pedir la pasada perdida. Como se recupera entera (la
    ficha de la tienda sigue teniendo el precio de hoy), avisar y esperar a que
    alguien lo lea seria conformarse con menos de lo que se puede hacer.

    Por eso, cuando el lanzamiento sale bien, **el aviso no llega a la portada**:
    el problema se esta corrigiendo solo y una banda que dijera lo contrario
    seguiria puesta todo el dia. Y no deja un agujero mudo, que es lo que habria
    que temer: si el run que se acaba de lanzar falla, es un job en rojo y GitHub
    manda el correo. Solo si NO se consigue lanzar se pinta la banda, que es
    cuando de verdad hace falta una persona.

    ## 'disparos': el segundo lanzador tambien cuenta

    Ese razonamiento solo conocia un lanzador, el del token, y hoy hay dos: el
    push de este mismo fichero dispara precios.yml desde el 28-08-2026. Como una
    rutina de Claude no admite secretos, el camino que corre de verdad es el
    segundo, y por el se caia siempre al 'else': se pintaba la banda aunque el
    arreglo ya estuviera en marcha.

    Se vio el 30-08-2026. GitHub no disparo ni el cron de precios ni el de
    vigilancia.yml; a las 09:38 esto publico el aviso, su push lanzo precios y a
    las 09:40 estaban al dia. La banda se quedo puesta hasta el dia siguiente
    **encima de una entrada de Ofertas que decia "hoy 09:40"**: la portada se
    contradecia a si misma, y de las dos cosas la falsa era la que gritaba.

    De ahi las dos listas. El motivo se escribe igual, pero en 'disparos', que
    la portada no pinta: el fichero cambia, o sea que hay commit y hay push, o
    sea que precios.yml arranca lo mismo (mira el nombre del fichero, no lo que
    dice). Y pasa a 'avisos' -banda- solo cuando **el disparo anterior no
    sirvio**, que es la unica version del mensaje que no puede quedarse mintiendo:
    entonces si hace falta una persona.

    Lo que se pierde, y es asumible: entre que se escribe el disparo y acaba el
    run pasan un par de minutos en los que falta la pasada y no hay banda. Si ese
    run falla es un job en rojo con su correo, y si no llega a correr, la
    vigilancia de manana lo ve y esa vez si avisa.

    Turnos y secciones no pasan nunca por 'disparos': un turno perdido no se
    recupera (los feeds solo dan lo reciente) y una seccion a medias no se
    arregla sola. Ahi la banda es el unico canal que hay.
    """
    # Aqui dentro, que los dos importan de este fichero.
    from precios import (revisar_frescura, lanzar_pasada, SALIDA,
                         VARIABLE_TOKEN)

    # Steam se importa aparte y sin dejar caer el resto. Este comando corre en
    # una rutina de Claude y es el unico vigilante que vive fuera de GitHub: si
    # un fallo suyo lo tumbara entero, dejaria sin vigilancia tambien a los
    # turnos, a las secciones y a los precios, que es justo la averia que se
    # monto para cazar. Un vigilante que se cae por una de las cosas que mira
    # es peor que uno que avisa de que no puede mirarla.
    try:
        from steam import (revisar_frescura as revisar_steam,
                           SALIDA as SALIDA_STEAM)
    except Exception as fallo:                      # noqa: BLE001
        revisar_steam = SALIDA_STEAM = None
        print(f"AVISO: no se ha podido cargar scripts/steam.py ({fallo}), asi "
              "que esta vez no se comprueba la seccion de Steam. Lo demas se "
              "vigila igual.")

    # Dos listas, y la diferencia entre ellas es de quien es el problema:
    # 'avisos' se pinta en la portada porque hace falta una persona, y
    # 'disparos' no se pinta porque este mismo push lo esta arreglando.
    avisos, disparos = [], []

    ok, lineas = _con_la_salida_recogida(
        cmd_estado, argparse.Namespace(dias=args.dias, local=args.local))
    if not ok:
        avisos.append({"que": "turnos", "texto": _resumen(lineas)})

    ok, lineas = _con_la_salida_recogida(cmd_comprobar, argparse.Namespace())
    if not ok:
        avisos.append({"que": "secciones", "texto": _resumen(lineas)})

    anterior = leer_json(VIGILANCIA) if VIGILANCIA.exists() else {}
    previos = anterior.get("avisos", [])
    previos_disparos = anterior.get("disparos", [])
    # Si la vigilancia anterior disparo por los precios y desde entonces no ha
    # entrado ninguna pasada, su push no sirvio: eso ya no se arregla solo.
    #
    # La pregunta es esa, "ha servido", y no se puede contestar mirando solo el
    # fichero de vigilancia. El 13-09 se exigio que el disparo fuera de las
    # ultimas 36 h, lo que tapaba uno de hace una semana pero no el de ayer: el
    # 14-09 se disparo, sirvio (precios a las 09:41), y el 15-09 el cron volvio
    # a no saltar. La vigilancia leyo el disparo de ayer como "no sirvio" y
    # pinto banda encima de los precios de las 09:42 que su propio push trajo.
    # Mirando si hay precios posteriores al disparo, los dos casos salen bien.
    # Sin fechas legibles no se insiste: un disparo de mas se corrige solo, una
    # banda de mas se queda todo el dia diciendo lo contrario que la pagina.
    disparado = validar_fecha(str(anterior.get("comprobado", "")),
                              FORMATO_FECHA_HORA)

    def pendiente(que, revisar, salida, lanzador=None):
        """Una seccion de precios que deberia haberse actualizado y no lo esta.

        Las dos van por el mismo camino porque las dos se recuperan enteras: la
        ficha de la tienda y la API de Steam siguen teniendo el precio de hoy,
        al reves que un turno de noticias, donde los feeds solo dan lo reciente.
        Y las dos las dispara el push de este mismo fichero, que es lo que hace
        que el aviso no tenga que llegar a la portada.

        Steam no lleva 'lanzador' con token y no es un olvido: ese camino no lo
        usa nadie hoy, porque una rutina de Claude no admite secretos. Lo que la
        lanza de verdad es el push, que ya esta en el 'paths' de steam.yml.
        """
        desde = (validar_fecha(str(leer_json(salida).get("actualizado", "")),
                               FORMATO_FECHA_HORA)
                 if salida.exists() else None)
        insistiendo = (any(d.get("que") == que for d in previos_disparos)
                       and disparado is not None and desde is not None
                       and desde <= disparado)

        ok, lineas = revisar()
        if ok:
            return None

        # A diferencia de un turno de noticias, esta se recupera. Asi que en vez
        # de avisar y esperar a que alguien lo lea, se lanza.
        lanzada, lanzamiento = (False, None)
        if lanzador is not None and not args.probar:
            lanzada, lanzamiento = lanzador()
        if lanzada:
            print(f"{que.upper()}: {_resumen(lineas)}")
        elif insistiendo:
            avisos.append({"que": que, "texto": _resumen(lineas)})
        else:
            disparos.append({"que": que, "texto": _resumen(lineas)})
        return lanzamiento

    # Sin token no se intenta, que es lo normal en la rutina (no admite
    # secretos). Intentarlo solo sacaba un "hay que lanzarla a mano" debajo del
    # "la lanza este push", y la rutina le hacia caso al segundo.
    con_token = bool(os.environ.get(VARIABLE_TOKEN, "").strip())
    lanzamiento = pendiente("precios", revisar_frescura, SALIDA,
                            lanzar_pasada if con_token else None)
    if revisar_steam is not None:
        pendiente("steam", revisar_steam, SALIDA_STEAM)

    # Lo que se imprime aqui es lo que la rutina resume, asi que cada caso dice
    # una sola cosa sobre si hace falta una persona. Lo de los disparos se dice al
    # final, porque depende de que su push haya salido. El workflow se nombra a
    # partir de la seccion porque los dos que escuchan este push se llaman como
    # ella: precios.yml y steam.yml.
    for aviso in avisos:
        print(f"{aviso['que'].upper()}: {aviso['texto']}")
        if aviso["que"] in ("precios", "steam"):
            print(f"  El disparo anterior no sirvio. Se pinta banda en la "
                  f"portada: hay que lanzar {aviso['que']}.yml a mano desde "
                  f"Actions.")
    for disparo in disparos:
        print(f"{disparo['que'].upper()}: {disparo['texto']}")
    if lanzamiento:
        print(f"PRECIOS: {lanzamiento}")
    if not avisos and not disparos and not lanzamiento:
        print("Todo en orden: turnos publicados, secciones completas y precios "
              "de hoy.")

    def textos(lista):
        return [a["texto"] for a in lista]

    if (textos(previos) == textos(avisos)
            and textos(previos_disparos) == textos(disparos)):
        print("Sin cambios desde la ultima vigilancia: no se toca data/.")
        return 1 if avisos else 0

    if args.probar:
        print("(--probar: no se escribe ni se publica nada.)")
        return 1 if avisos else 0

    escribir_json(VIGILANCIA, {
        "comprobado": datetime.now(ESPANA).strftime(FORMATO_FECHA_HORA),
        "avisos": avisos,
        "disparos": disparos,
    })
    if avisos:
        mensaje = (f"Vigilancia: {len(avisos)} aviso"
                   f"{'s' if len(avisos) != 1 else ''}")
    elif disparos:
        # El mensaje dice lo que hace el commit, que es lanzar la pasada. Poner
        # aqui "1 aviso" seria mentir en el historial igual que en la portada.
        # Se nombra cual falta porque ya son dos secciones de precios y el
        # historial tiene que decir a cual fue este push.
        cuales = " y ".join(d["que"] for d in disparos)
        mensaje = f"Vigilancia: falta la pasada de {cuales}, la lanza este push"
    else:
        mensaje = "Vigilancia: todo en orden otra vez"
    if cmd_publicar(argparse.Namespace(mensaje=mensaje)) != 0:
        print("La vigilancia NO se ha publicado, asi que la portada no se entera "
              "de lo de arriba.")
        for disparo in disparos:
            print(f"  Sin ese push no se lanza {disparo['que']}.yml: hay que "
                  f"lanzarlo a mano desde Actions.")
        return 1
    for disparo in disparos:
        print(f"{disparo['que'].upper()}: no es un aviso, se arregla solo. El "
              f"push de data/vigilancia.json ya ha lanzado {disparo['que']}.yml: "
              f"no se pinta banda y no hay que hacer nada.")
    return 1 if avisos else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    ordenes = parser.add_subparsers(dest="orden", required=True)

    p = ordenes.add_parser("candidatos", help="titulares nuevos de los feeds")
    p.add_argument("seccion")
    p.add_argument("--horas", type=int, default=0,
                   help="mirar N horas atras en vez de desde el turno anterior")
    p.add_argument("--por-medio", type=int, default=12,
                   help="maximo de candidatos por medio")
    p.set_defaults(func=cmd_candidatos)

    p = ordenes.add_parser("titulares",
                           help="rellena los titulares de los medios espanoles")
    p.add_argument("seccion")
    p.add_argument("--horas", type=int, default=0,
                   help="mirar N horas atras en vez de desde el turno anterior")
    p.add_argument("--maximo", type=int, default=None,
                   help="tope de titulares del fichero, contando los que ya hay")
    p.add_argument("--probar", action="store_true",
                   help="ensenar lo que se anadiria sin escribir el fichero")
    p.set_defaults(func=cmd_titulares)

    p = ordenes.add_parser("anteriores", help="que se publico en turnos previos")
    p.add_argument("seccion")
    p.add_argument("--turnos", type=int, default=TURNOS_ANTERIORES)
    p.set_defaults(func=cmd_anteriores)

    p = ordenes.add_parser(
        "leer", help="el texto de un articulo, cuando WebFetch no puede abrirlo")
    p.add_argument("url")
    p.add_argument("--maximo", type=int, default=MAXIMO_LEER,
                   help="caracteres de texto que se ensenan")
    p.set_defaults(func=cmd_leer)

    p = ordenes.add_parser("validar", help="revisa el JSON recien escrito")
    p.add_argument("seccion")
    p.set_defaults(func=cmd_validar)

    p = ordenes.add_parser("archivar", help="copia el turno al historico")
    p.add_argument("seccion")
    p.set_defaults(func=cmd_archivar)

    p = ordenes.add_parser("indexar",
                           help="rehace el indice de busqueda del historico")
    p.add_argument("seccion")
    p.set_defaults(func=cmd_indexar)

    p = ordenes.add_parser("comprobar",
                           help="que las secciones esten dadas de alta enteras")
    p.set_defaults(func=cmd_comprobar)

    p = ordenes.add_parser("publicar", help="commit y push de data/")
    p.add_argument("mensaje")
    p.set_defaults(func=cmd_publicar)

    p = ordenes.add_parser(
        "vigilar", help="estado + comprobar + frescura, y avisa en la portada")
    p.add_argument("--dias", type=int, default=2,
                   help="dias hacia atras que se revisan, contando hoy")
    p.add_argument("--local", action="store_true",
                   help="no traer origin/main, comparar con la copia local")
    p.add_argument("--probar", action="store_true",
                   help="ensenar lo que avisaria sin escribir ni publicar")
    p.set_defaults(func=cmd_vigilar)

    p = ordenes.add_parser("estado", help="que turnos faltan por publicar")
    p.add_argument("--dias", type=int, default=2,
                   help="dias hacia atras que se revisan, contando hoy")
    p.add_argument("--local", action="store_true",
                   help="no traer origin/main: mirar la copia de trabajo")
    p.set_defaults(func=cmd_estado)

    p = ordenes.add_parser(
        "hecho", help="si el turno de ahora ya esta publicado (paso 0)")
    p.add_argument("seccion")
    p.set_defaults(func=cmd_hecho)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
