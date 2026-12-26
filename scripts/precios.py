#!/usr/bin/env python3
"""Precios de la seccion de Ofertas.

Consulta las fichas de scripts/productos.json y escribe data/ofertas.json. Aqui
no hay nada que decidir: el precio se lee del bloque Product que las tiendas
incrustan en su HTML para Google, no del criterio de nadie. Por eso este paso
lo hace un script entero y la rutina solo lo lanza.

    python3 scripts/precios.py consultar
    python3 scripts/precios.py probar <url> [--navegador]

Biblioteca estandar, salvo las tiendas marcadas con "navegador": true en
productos.json, que necesitan Playwright. Comparte utilidades con noticias.py.
"""

import argparse
import json
import os
import re
import sys
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime, time as hora_del_dia, timedelta, timezone
from pathlib import Path

from noticias import (AGENTE, ESPANA, FORMATO_FECHA, FORMATO_FECHA_HORA,
                      escribir_json, git, leer_json)

RAIZ = Path(__file__).resolve().parent.parent
CATALOGO = Path(__file__).resolve().parent / "productos.json"
SALIDA = RAIZ / "data" / "ofertas.json"

# La evolucion de cada precio, un fichero por mes. Por mes y no uno solo por lo
# mismo que el indice del buscador: asi un mes cerrado no se vuelve a tocar y
# el repo no engorda reescribiendo lo de siempre.
SERIES = RAIZ / "data" / "precios"

# Estados de un precio, tal como los pinta la web:
#   ok    -> consultado ahora mismo
#   viejo -> la consulta fallo y se conserva el de la ejecucion anterior
#   nuevo -> producto recien anadido que todavia no se ha podido consultar
OK, VIEJO, NUEVO = "ok", "viejo", "nuevo"

# Tiendas que solo responden desde una conexion domestica (MediaMarkt da 403 a
# cualquier servidor). No se consultan desde el workflow: se dejan en la web
# con su enlace y su ultimo precio conocido, fechado. Asi el usuario puede
# mirar el precio el mismo, en vez de perder la tienda de vista.
ENLACE = "enlace"

# Dias que puede llevar una ficha sin dar precio antes de que se avise. El
# numero esta medido, no elegido: sobre las 107 pasadas publicadas entre el
# 08-08 y el 22-09-2026, la racha mas larga de una tienda sana son 2 pasadas
# seguidas (MediaMarkt, 0,2 dias), y Carrefour, GAME y Xtralife no pasan de 1.
# PcComponentes, cuando se cerro de verdad, encadeno 29 pasadas: 11,9 dias.
#
# O sea que entre el bache normal y la averia hay dos ordenes de magnitud, y
# cualquier umbral entre medias vale. Se eligen 7 dias porque con eso no salta
# ni una falsa alarma en todo el historico ni aunque una tienda pase un fin de
# semana entero caida, y aun asi PcComponentes habria avisado el 17-09, cinco
# dias antes de que se viera a mano.
DIAS_SIN_PRECIO = 7

# Reintentos de descarga ante un corte de red, y espera (en segundos) antes de
# cada uno. La espera crece con el intento para no insistir sobre una tienda
# que este teniendo un mal momento.
INTENTOS = 3
ESPERA_REINTENTO = 3

# Un navegador normal y corriente. Sin esto Playwright se presenta como
# "HeadlessChrome" y las tiendas que filtran robots lo cazan igual.
AGENTE_NAVEGADOR = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/127.0.0.0 Safari/537.36")

# Tope (segundos) que se le da a una ficha para montar su bloque de producto.
# No es una espera fija: se sondea y se sale en cuanto aparece, asi que las
# tiendas rapidas no lo pagan y solo las lentas gastan el margen entero.
#
# Medido el 12-08-2026 en las cuatro tiendas con navegador: cuando la carga va
# bien, el bloque ya esta al primer segundo. Lo que agotaba el margen no eran
# fichas lentas sino paginas que nunca iban a traerlo, asi que un tope generoso
# solo servia para tardar mas en darse por vencido.
ESPERA_RENDER_MAX = 12

# Segundos minimos entre dos peticiones a la misma tienda. Xtralife empezo a
# fallar cuando el catalogo crecio: devolvia la ficha sin su bloque de producto
# aunque el bloque existiera, y solo ella, unas 3 de cada 8 veces. Pedirle tres
# fichas casi seguidas no es pasar por una visita normal, que es justo lo que
# hace que todo esto funcione. Con la cadencia diaria, estos segundos no
# cuestan nada.
PAUSA_MISMA_TIENDA = 4

# Una pagina de error del servidor, que llega con el estado 200 de la peticion
# original porque la tienda navega a ella despues. Reconocerla por el titulo
# evita quedarse los 30 segundos del sondeo esperando un bloque de producto en
# una pagina que solo dice "502 Bad Gateway".
ERROR_DE_SERVIDOR = re.compile(
    r"<title>[^<]*(50[0234]|bad gateway|service unavailable|gateway time)",
    re.I)

# IVA general espanol. Hace falta porque hay tiendas que publican el precio sin
# el, y ese numero no es el que paga nadie.
IVA = 1.21

# Red de seguridad contra un precio bien formado pero absurdo, como la cuota de
# 2,07 EUR que Orange declara donde deberia ir el precio. Un precio por debajo
# de esta parte de la mediana del dia no se publica.
#
# 0.25 esta elegido para no tocar una rebaja de verdad: un juego al 25% de lo
# que piden las demas tiendas el mismo dia no es una oferta, es otra cosa. La
# cuota de Orange era el 4%, asi que cae con muchisimo margen.
FACTOR_SOSPECHA = 0.25

# Con uno o dos precios no hay mediana que valga: el sospechoso podria ser
# justo el que marca la referencia. Se prefiere no juzgar a juzgar mal.
MINIMO_PARA_JUZGAR = 3


class Navegador:
    """Chromium de verdad, para las tiendas que dan 403 a un script pelado.

    Probado el 10-08-2026 desde el runner: MediaMarkt y PcComponentes devuelven
    403 a urllib y precio a esto, en la misma IP y con segundos de diferencia.
    O sea que lo que filtran no es la direccion, es parecer un script. Por eso
    el navegador va por tienda y no para todas: GAME responde a urllib en
    milisegundos y arrancarle un Chromium seria pagar 20 segundos por nada.

    Se abre uno solo por ejecucion y se reaprovecha para todas las fichas:
    arrancarlo es lo caro, cada pagina despues sale casi gratis.
    """

    def __init__(self):
        self._playwright = None
        self._navegador = None
        # Cuando se pidio la ultima ficha a cada tienda, para no encadenarlas.
        self._ultima_visita = {}
        # Tiendas a las que hay que visitarles la portada antes de la ficha.
        # Se aprende sobre la marcha, ver _contexto().
        self._calentar = set()

    def _arrancar(self):
        if self._navegador:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise RuntimeError(
                "falta Playwright, que necesitan las tiendas marcadas con "
                "\"navegador\": true en productos.json. Instalalo con: "
                "pip install playwright && playwright install chromium"
            )
        self._playwright = sync_playwright().start()
        self._navegador = self._playwright.chromium.launch()

    def _contexto(self, dominio):
        """Sesion nueva para una ficha, pasando antes por la portada si toca.

        Hay tiendas que rechazan la ficha pedida en frio, o sea con la sesion
        recien creada y sin haber cargado antes nada suyo. Xtralife contesta
        502 a eso: medido el 13-08-2026 con Luigi's Mansion 3, directo daba 502
        las dos veces y tras cualquier otra pagina suya daba 200 las dos veces.
        Sus fichas mas visitadas (Star Fox, Octopath II) respondian bien hasta
        en frio, y por eso el fallo parecia aleatorio y suyo.

        Pero la portada no se puede visitar por norma, porque a otras tiendas
        les pasa justo lo contrario: **PcComponentes y Carrefour dan 403 si la
        sesion viene de su portada, o si se les piden dos fichas seguidas con
        la misma**. Medido el mismo dia: con sesion compartida y calentada
        fallaron 12 de 14 fichas; con sesion nueva y en frio, ninguna.

        Asi que la sesion es nueva para cada ficha y lo unico que se recuerda
        es a que tiendas hay que calentarles la portada, aprendido del primer
        fallo. El que va bien en frio no paga nada; Xtralife pierde el primer
        intento de su primera ficha y a partir de ahi entra a la primera.
        """
        contexto = self._navegador.new_context(
            # Con el User-Agent por defecto pone "HeadlessChrome" y volvemos
            # a estar donde estabamos: anunciandonos como un robot.
            user_agent=AGENTE_NAVEGADOR,
            locale="es-ES",
            viewport={"width": 1366, "height": 768},
        )
        if dominio in self._calentar:
            try:
                pagina = contexto.new_page()
                pagina.goto(f"https://{dominio}/",
                            wait_until="domcontentloaded", timeout=45000)
                # La cookie de sesion no esta puesta al acabar el HTML: sin
                # esta espera la ficha siguiente volvia a salir 502.
                pagina.wait_for_timeout(2000)
                pagina.close()
            except Exception:
                # Que la portada falle no dice nada de la ficha: se sigue.
                pass
        return contexto

    def _esperar_turno(self, url):
        """Deja pasar un rato entre dos fichas de la misma tienda."""
        dominio = url.split("/")[2] if "//" in url else url
        pendiente = (self._ultima_visita.get(dominio, 0)
                     + PAUSA_MISMA_TIENDA - time.monotonic())
        if pendiente > 0:
            time.sleep(pendiente)
        return dominio

    def html(self, url):
        """HTML de una ficha ya renderizada, reintentando los 403 pasajeros."""
        self._arrancar()
        dominio = self._esperar_turno(url)
        for intento in range(INTENTOS):
            contexto = self._contexto(dominio)
            try:
                pagina = contexto.new_page()
                respuesta = pagina.goto(url, wait_until="domcontentloaded",
                                        timeout=45000)
                estado = respuesta.status if respuesta else 0
                if estado >= 400:
                    # Aqui si se reintenta un 403, al reves que en urllib: el de
                    # PcComponentes resulto ser intermitente (403 en una pasada
                    # y precio en la siguiente, 15 minutos despues).
                    raise RuntimeError(f"HTTP {estado}")
                # Se espera al bloque de producto en si, no un rato fijo ni a
                # que la red se calme. Con una espera de 4 segundos Xtralife
                # fallaba a veces con "no trae ningun bloque de producto", que
                # es lo que se ve cuando el JavaScript aun no ha montado la
                # ficha; y esperar por si acaso penaliza a las que ya estaban
                # listas. Sondeando se sale en cuanto aparece.
                #
                # Sirve para las dos formas de publicarlo, la etiqueta ld+json
                # de GAME y el estado interno de MediaMarkt, porque pregunta
                # por el dato y no por un elemento concreto del DOM.
                limite = time.monotonic() + ESPERA_RENDER_MAX
                while True:
                    try:
                        html = pagina.content()
                    except Exception:
                        # "the page is navigating and changing the content":
                        # se ha pedido el HTML justo mientras la ficha navegaba.
                        # No es un fallo de la tienda, es haber preguntado en
                        # mal momento, asi que se vuelve a mirar luego. Paso en
                        # el runner con Xtralife y nunca en local: depende de lo
                        # que tarde la red.
                        html = ""
                    if html and objetos_producto(html):
                        return html
                    if html and ERROR_DE_SERVIDOR.search(html):
                        # La tienda se ha caido para esta peticion. Esperar mas
                        # no la levanta, asi que se corta ya y se reintenta tras
                        # la pausa, que es lo unico que puede ayudar.
                        raise RuntimeError(
                            "la tienda ha devuelto una pagina de error de "
                            "servidor (5xx), no la ficha")
                    if time.monotonic() >= limite:
                        break
                    pagina.wait_for_timeout(500)
                # Puede que la ficha no publique bloque nunca, o que hoy vaya
                # lenta. Se reintenta por lo segundo; si es lo primero, el
                # ultimo intento acaba fallando igual.
                raise RuntimeError("la pagina no trae ningun bloque de "
                                   "producto")
            except Exception:
                if intento == INTENTOS - 1:
                    # Calentar tampoco la ha arreglado, asi que la proxima
                    # ficha vuelve a probar en frio en vez de arrastrar una
                    # receta que no funciona.
                    self._calentar.discard(dominio)
                    raise
                # Puede que el problema sea pedir la ficha en frio, asi que el
                # siguiente intento pasa antes por la portada de la tienda.
                self._calentar.add(dominio)
                time.sleep(ESPERA_REINTENTO * (intento + 1))
            finally:
                # Cuenta desde que se suelta la ficha, no desde que se pidio:
                # lo que se quiere espaciar son las visitas, y una pagina lenta
                # ya ha ocupado a la tienda todo ese rato.
                self._ultima_visita[dominio] = time.monotonic()
                contexto.close()

    def cerrar(self):
        if self._navegador:
            self._navegador.close()
        if self._playwright:
            self._playwright.stop()


def descargar(peticion):
    """Bytes de una ficha, reintentando los cortes de red pasajeros.

    Un timeout suelto no significa que la tienda bloquee: la misma URL que
    fallo aqui responde al segundo intento. Y como casi todo el catalogo son
    tiendas de solo enlace, un unico timeout puede dejar la ejecucion con cero
    precios, que es justo el caso en el que el workflow falla a proposito.

    Solo se reintentan los fallos de red. Un 403 es una respuesta, no un corte:
    repetirlo tres veces alarga la ejecucion para llegar al mismo sitio.
    """
    for intento in range(INTENTOS):
        try:
            with urllib.request.urlopen(peticion, timeout=30) as respuesta:
                return respuesta.read(), respuesta.headers.get_content_charset()
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if intento == INTENTOS - 1:
                raise
            time.sleep(ESPERA_REINTENTO * (intento + 1))


def traer(url):
    """HTML de una ficha, decodificado con la codificacion que diga la tienda."""
    peticion = urllib.request.Request(url, headers={
        "User-Agent": AGENTE,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "es-ES,es;q=0.9",
    })
    crudo, declarada = descargar(peticion)
    codificaciones = [declarada, "utf-8", "cp1252"]
    for codificacion in codificaciones:
        if not codificacion:
            continue
        try:
            return crudo.decode(codificacion)
        except UnicodeDecodeError:
            continue
    return crudo.decode("utf-8", "replace")


def aplanar(datos):
    """Un JSON-LD puede ser un objeto, una lista o traer un @graph dentro."""
    if isinstance(datos, list):
        for elemento in datos:
            yield from aplanar(elemento)
    elif isinstance(datos, dict):
        yield datos
        for elemento in datos.get("@graph", []) or []:
            yield from aplanar(elemento)


def es_producto(objeto):
    """Si el @type de un objeto JSON-LD dice que es un producto.

    Sin mirar mayusculas y aceptando lista: el estandar dice "Product", pero
    PcComponentes lo escribe en minuscula y otras tiendas ponen varios tipos a
    la vez. Exigir la forma exacta descarta fichas que traen el precio bien.
    """
    tipo = objeto.get("@type")
    tipos = tipo if isinstance(tipo, list) else [tipo]
    return any(isinstance(t, str) and t.lower() == "product" for t in tipos)


def objetos_producto(html):
    """Objetos JSON de tipo Product que haya en la pagina.

    Las dos tiendas lo publican de forma distinta y hay que cubrir las dos:
    GAME usa una etiqueta <script type="application/ld+json"> con el JSON
    indentado, y MediaMarkt lo mete comprimido dentro del estado interno de la
    pagina, sin etiqueta propia. Para eso segundo se busca la marca en todo el
    HTML y se recorta el objeto contando llaves, saltandose las que van dentro
    de una cadena de texto.
    """
    encontrados = []

    for bloque in re.findall(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html, re.S | re.I):
        try:
            datos = json.loads(bloque)
        except json.JSONDecodeError:
            continue
        encontrados.extend(d for d in aplanar(datos) if es_producto(d))

    for marca in re.finditer(r'\{\s*"@type"\s*:\s*"[Pp]roduct"', html):
        inicio = marca.start()
        nivel, i, en_cadena, escapado = 0, inicio, False, False
        while i < len(html):
            caracter = html[i]
            if escapado:
                escapado = False
            elif caracter == "\\":
                escapado = True
            elif caracter == '"':
                en_cadena = not en_cadena
            elif not en_cadena:
                if caracter == "{":
                    nivel += 1
                elif caracter == "}":
                    nivel -= 1
                    if nivel == 0:
                        break
            i += 1
        try:
            encontrados.append(json.loads(html[inicio:i + 1]))
        except json.JSONDecodeError:
            continue
    return encontrados


def referencia_de(url):
    """El numero largo de la URL, que es como la tienda identifica la ficha."""
    numeros = re.findall(r"\d{5,}", url)
    return numeros[-1] if numeros else ""


def oferta_de(producto, url=""):
    """La oferta de la que sacar el precio, que no siempre es la primera.

    Una ficha puede traer un AggregateOffer, que no es una oferta sino el
    resumen de varias: `lowPrice` es la mas barata de todas, y esa puede ser de
    otro vendedor. Paso con The Adventures of Elliot en PcComponentes, que
    resume dos ofertas con `lowPrice: 49` y `highPrice: 61.99` cuando el precio
    de la tienda son los 61,99. Con Star Fox no se noto porque solo habia una
    oferta y los dos valores coincidian.

    Asi que ante un agregado se busca la oferta concreta de la ficha pedida,
    comparando su URL. Si no se puede identificar, se prefiere `highPrice` a
    `lowPrice`: publicar de mas es un error visible que se corrige mirando la
    tienda, y publicar de menos es un reclamo falso que nadie comprueba.
    """
    oferta = producto.get("offers") or {}
    if isinstance(oferta, list):
        oferta = oferta[0] if oferta else {}
    if not isinstance(oferta, dict):
        return {}

    tipo = str(oferta.get("@type", "")).lower()
    if tipo != "aggregateoffer":
        return oferta

    dentro = oferta.get("offers") or []
    if isinstance(dentro, dict):
        dentro = [dentro]
    dentro = [o for o in dentro if isinstance(o, dict) and o.get("price") is not None]

    pedida = url.split("?")[0].rstrip("/").lower()
    for o in dentro:
        suya = str(o.get("url", "")).split("?")[0].rstrip("/").lower()
        if suya and pedida and suya.endswith(pedida.split("//")[-1]):
            return o
    if len(dentro) == 1:
        return dentro[0]
    # Sin forma de identificar cual es la de la tienda: el resumen, pero sin
    # su lowPrice, que es de quien sea.
    resumen = dict(oferta)
    resumen.pop("lowPrice", None)
    return resumen


def leer_precio(html, url):
    """(precio, datos) del producto de esta URL, o (None, motivo del fallo).

    Una ficha trae ademas productos relacionados y variantes, cada uno con su
    precio. Por eso se elige el objeto que lleva dentro la referencia de la URL
    pedida, y solo si no aparece ninguno se cae al primero que tenga precio.
    """
    productos = objetos_producto(html)
    if not productos:
        return None, "la pagina no trae ningun bloque de producto"

    referencia = referencia_de(url)
    candidatos = [p for p in productos
                  if referencia and referencia in json.dumps(p, ensure_ascii=False)]
    for producto in candidatos or productos:
        oferta = oferta_de(producto, url)
        bruto = (oferta.get("price") or oferta.get("highPrice")
                 or oferta.get("lowPrice"))
        if bruto is None:
            continue
        try:
            precio = round(float(str(bruto).replace(",", ".")), 2)
        except ValueError:
            continue
        # Un 0 es una tienda agotada que rellena el hueco, no un regalo: saldria
        # como "Mas barato" y dejaria el minimo historico a 0 para siempre. En
        # Instant Gaming ya paso.
        if not precio > 0:
            continue
        vendedor = oferta.get("seller")
        if isinstance(vendedor, dict):
            vendedor = vendedor.get("name")
        # None = la ficha no dice nada del stock, que no es lo mismo que decir
        # que no hay. GAME, por ejemplo, no lo declara: marcarlo como agotado
        # seria publicar algo falso.
        existencias = oferta.get("availability")
        return precio, {
            "nombre_ficha": str(producto.get("name", ""))[:120],
            "moneda": oferta.get("priceCurrency") or "EUR",
            "disponible": str(existencias).endswith("InStock") if existencias else None,
            "vendedor": vendedor if isinstance(vendedor, str) else None,
            "elegido_por_referencia": bool(candidatos),
        }
    return None, "hay bloques de producto pero ninguno trae precio"


def de_cuota_a_contado(cuota, meses):
    """Precio de contado a partir de una cuota mensual publicada sin IVA.

    Orange no publica el precio del producto: su bloque Product trae la cuota
    de una financiacion, y ademas sin IVA. Con la ficha de Star Fox se vio la
    cadena entera: 59,99 / 1,21 / 24 = 2,07, que es exactamente lo que declara,
    y 2,07 x 1,21 = 2,50, que es lo que pinta en pantalla.

    Ojo con lo que sale de aqui: 2,07 x 1,21 x 24 da 60,11 y el PVP es 59,99.
    Los 12 centimos son el redondeo de la cuota, que viene con dos decimales.
    O sea que esto es una reconstruccion con un error de unos centimos, no un
    precio leido, y por eso el registro se marca con "estimado": true y la web
    lo avisa. El plazo tampoco esta en la ficha: lo pone el catalogo.
    """
    return round(cuota * IVA * meses, 2)


def descartar_absurdos(precios, anteriores, id_producto):
    """Quita los precios que no pueden ser de este producto.

    Un precio puede estar perfectamente formado y aun asi no ser un precio: la
    cuota de Orange lo demuestra. Como se detecto leyendo una ficha a mano, y a
    mano no se van a leer todos los dias, aqui se automatiza el olfato: se
    compara cada precio con la mediana de los del mismo dia, que es la mejor
    referencia disponible de lo que vale el producto.

    Se usa la mediana y no la media justo porque el valor sospechoso arrastraria
    la media hacia abajo y podria acabar tapandose a si mismo.

    Devuelve la lista de avisos; los precios se degradan en el sitio.
    """
    frescos = [p for p in precios
               if p.get("estado") == OK and p.get("precio") is not None]
    if len(frescos) < MINIMO_PARA_JUZGAR:
        return []

    umbral = statistics.median(p["precio"] for p in frescos) * FACTOR_SOSPECHA
    avisos = []
    for p in frescos:
        if p["precio"] >= umbral:
            continue
        avisos.append(
            f"{p['tienda']}: {p['precio']:.2f} EUR es menos del "
            f"{FACTOR_SOSPECHA:.0%} de lo que piden las demas hoy (umbral "
            f"{umbral:.2f}). No se publica: casi seguro que la ficha no da el "
            f"precio del producto, sino una cuota, un accesorio o una variante. "
            f"Si el precio es real, mirar la ficha y anadir 'cuota' o corregir "
            f"la URL en productos.json."
        )
        # Se degrada como cualquier otro fallo: con el ultimo precio bueno si
        # lo hay. Publicar el absurdo seria peor que no publicar nada.
        anterior = anteriores.get((id_producto, p["tienda"]), {})
        conservado = dict(anterior) if anterior else {}
        conservado.update({
            "tienda": p["tienda"],
            "enlace": p["enlace"],
            "estado": VIEJO if anterior else NUEVO,
        })
        conservado.setdefault("precio", None)
        precios[precios.index(p)] = conservado
    return avisos


def primer_mes_serie(ahora):
    """El mes mas antiguo del que hay serie guardada.

    Va al JSON de la seccion para que la web no pida ficheros que no existen.
    El grafico necesita el mes en curso y el anterior -30 dias cruzan el cambio
    de mes-, y los pedia siempre los dos: en una seccion recien abierta eso es
    un 404 en la consola de cada visita. Le paso a Ofertas en agosto de 2026 y
    a Steam desde que nacio, el 18-09-2026.

    No se puede tapar desde el JavaScript, que es lo que se penso primero: el
    navegador pinta el error de red antes de que el fetch conteste, asi que la
    unica forma de no verlo es no pedir el fichero. Los meses que hay que pedir
    se leen, no se adivinan, que es lo que ya hace el buscador del historico
    con su indice.

    Es el PRIMER mes y no la lista entera a proposito: asi el campo no crece
    con los anos, y a la web le basta para descartar lo que no existe.
    """
    meses = sorted(ruta.stem for ruta in SERIES.glob("*.json"))
    return meses[0] if meses else ahora.strftime("%Y-%m")


def ruta_serie(mes):
    return SERIES / f"{mes}.json"


def leer_serie(mes):
    ruta = ruta_serie(mes)
    if not ruta.exists():
        return {"mes": mes, "productos": {}}
    return leer_json(ruta)


def anotar_serie(serie, cuando, productos):
    """Anade a la serie los precios que hayan cambiado. Devuelve cuantos.

    Solo los cambios, y esto se midio: de las 889 lecturas guardadas en los 39
    commits que habia el 23-08-2026, unicamente 62 traian un precio distinto
    del anterior, el 7%. Una entrada por pasada guardaria catorce veces el
    mismo numero. Con los cambios la serie es escalonada -un precio vale hasta
    el punto siguiente- y no se pierde ni un dato.

    Cada mes arranca con el primer precio que vea de cada tienda, aunque no sea
    un cambio: asi el fichero del mes se puede dibujar solo, sin tener que
    abrir el anterior para saber de donde venia la linea.
    """
    dentro = serie.setdefault("productos", {})
    nuevos = 0
    for producto in productos:
        por_tienda = dentro.setdefault(producto["id"], {})
        for precio in producto.get("precios", []):
            if precio.get("estado") != OK or precio.get("precio") is None:
                continue
            puntos = por_tienda.setdefault(precio["tienda"], [])
            if puntos and puntos[-1]["precio"] == precio["precio"]:
                continue
            puntos.append({"cuando": cuando, "precio": precio["precio"]})
            nuevos += 1
    return nuevos


def cmd_sembrar(args):
    """Reconstruye las series leyendo el historial de git de ofertas.json.

    La serie de las primeras semanas no hay que inventarla: esta entera en los
    commits de la seccion, uno por pasada. Sirve para que el grafico nazca con
    datos en vez de vacio, y para reparar si un fichero se pierde.
    """
    commits = git("log", "--format=%H", "--reverse",
                  "--", "data/ofertas.json").stdout.split()
    if not commits:
        print("ERROR: no hay ningun commit de data/ofertas.json del que sacar "
              "la serie. Comprueba que estas en el repositorio.")
        return 1

    series, leidos = {}, 0
    for commit in commits:
        crudo = git("show", f"{commit}:data/ofertas.json", comprobar=False)
        if crudo.returncode:
            continue
        try:
            datos = json.loads(crudo.stdout)
        except ValueError:
            continue
        cuando = datos.get("actualizado")
        if not cuando:
            continue
        # El mes sale del 'actualizado' del propio fichero y no de la fecha del
        # commit: el commit puede llegar minutos despues, y en un cambio de mes
        # eso mandaria la pasada al fichero equivocado.
        try:
            mes = datetime.strptime(cuando, FORMATO_FECHA_HORA).strftime("%Y-%m")
        except ValueError:
            continue
        serie = series.setdefault(mes, {"mes": mes, "productos": {}})
        anotar_serie(serie, cuando, datos.get("productos", []))
        leidos += 1

    escritos = []
    for mes, serie in sorted(series.items()):
        ruta = ruta_serie(mes)
        if ruta.exists() and not args.rehacer:
            print(f"  {mes}: ya existe, no se toca (--rehacer para "
                  "reconstruirlo desde git)")
            continue
        escribir_json(ruta, serie)
        puntos = sum(len(p) for t in serie["productos"].values()
                     for p in t.values())
        escritos.append(mes)
        print(f"  {mes}: {puntos} puntos")

    cuantos = len(escritos)
    print(f"{leidos} pasadas leidas del historial, {cuantos} "
          f"{'fichero escrito' if cuantos == 1 else 'ficheros escritos'}.")
    return 0


def previos():
    """Lo publicado en la ejecucion anterior, indexado por producto y tienda."""
    if not SALIDA.exists():
        return {}
    guardado = {}
    for producto in leer_json(SALIDA).get("productos", []):
        for precio in producto.get("precios", []):
            guardado[(producto.get("id"), precio.get("tienda"))] = precio
    return guardado


def cmd_consultar(args):
    catalogo = leer_json(CATALOGO).get("productos", [])
    if not catalogo:
        print("ERROR: scripts/productos.json no tiene ningun producto.")
        return 1

    ahora = datetime.now(ESPANA)
    anteriores = previos()
    salida, fallos, consultados = [], [], 0
    # Se crea siempre pero no arranca nada hasta la primera ficha que lo pida:
    # si el catalogo no tiene ninguna tienda con navegador, no se paga.
    navegador = Navegador()

    for producto in catalogo:
        precios = []
        for tienda in producto.get("tiendas", []):
            clave = (producto["id"], tienda["tienda"])
            anterior = anteriores.get(clave, {})
            etiqueta = f"{producto['nombre']} en {tienda['tienda']}"

            if tienda.get("solo_enlace"):
                # Ni se intenta: se sabe que va a fallar y un fallo esperado
                # ensucia el parte y hace dudar de los que si importan.
                conservado = dict(anterior)
                conservado.update({
                    "tienda": tienda["tienda"],
                    "enlace": tienda["url"],
                    "estado": ENLACE,
                })
                conservado.setdefault("precio", None)
                precios.append(conservado)
                visto = anterior.get("consultado", "nunca")
                print(f"{etiqueta}: solo enlace (ultimo precio visto: {visto})")
                continue

            try:
                if tienda.get("navegador"):
                    html = navegador.html(tienda["url"])
                else:
                    html = traer(tienda["url"])
                precio, extra = leer_precio(html, tienda["url"])
            except Exception as e:  # red, timeout, 403, 404...
                precio, extra = None, str(e)

            if precio is None:
                fallos.append(f"{etiqueta}: {extra}")
                if anterior:
                    # Se conserva el ultimo precio conocido marcado como viejo:
                    # borrarlo dejaria la web con un hueco, e inventarlo seria
                    # peor todavia.
                    conservado = dict(anterior)
                    conservado["estado"] = VIEJO
                    # El enlace es siempre el del catalogo: si se ha cambiado la
                    # URL, el registro de antes lleva todavia la vieja.
                    conservado["enlace"] = tienda["url"]
                    precios.append(conservado)
                else:
                    precios.append({
                        "tienda": tienda["tienda"],
                        "enlace": tienda["url"],
                        "estado": NUEVO,
                        "precio": None,
                    })
                continue

            # Tiendas que publican una cuota en vez del precio: se reconstruye
            # el contado antes de comparar nada, porque una cuota compitiendo
            # con precios enteros ganaria siempre "Mas barato".
            cuota = tienda.get("cuota")
            estimado = None
            if cuota:
                mensual = precio
                precio = de_cuota_a_contado(mensual, cuota["meses"])
                estimado = {
                    "cuota": mensual,
                    "meses": cuota["meses"],
                    "iva": round((IVA - 1) * 100),
                }

            consultados += 1
            minimo = anterior.get("minimo")
            minimo_fecha = anterior.get("minimo_fecha")
            if minimo is None or precio < minimo:
                minimo, minimo_fecha = precio, ahora.strftime(FORMATO_FECHA)

            # Que ha bajado respecto a la ultima lectura que teniamos, que es
            # lo que se viene a mirar. Se compara contra el precio anterior
            # aunque estuviera marcado como viejo: si la tienda no respondio
            # ayer, la referencia sigue siendo el ultimo precio conocido.
            antes = anterior.get("precio")
            bajada = None
            if antes is not None and precio < antes:
                bajada = {"desde": antes, "cuando": anterior.get("consultado")}

            registro = {
                "tienda": tienda["tienda"],
                "precio": precio,
                "moneda": extra["moneda"],
                "disponible": extra["disponible"],
                "vendedor": extra["vendedor"],
                "enlace": tienda["url"],
                "consultado": ahora.strftime(FORMATO_FECHA_HORA),
                "minimo": minimo,
                "minimo_fecha": minimo_fecha,
                "estado": OK,
            }
            if estimado:
                registro["estimado"] = estimado
            if bajada:
                registro["bajada"] = bajada
            precios.append(registro)

            aviso = "" if extra["elegido_por_referencia"] else "  (ojo: ficha elegida por descarte)"
            stock = " [sin stock]" if extra["disponible"] is False else ""
            calculo = (f"  (calculado: {estimado['cuota']:.2f} x {estimado['meses']} "
                       f"cuotas + IVA)") if estimado else ""
            print(f"{etiqueta}: {precio:.2f} {extra['moneda']}{stock}{calculo}{aviso}")

        # Ya con todos los precios del producto delante, que es cuando se puede
        # saber si alguno se sale de lo que piden los demas.
        for aviso in descartar_absurdos(precios, anteriores, producto["id"]):
            fallos.append(f"{producto['nombre']} en {aviso}")
            consultados -= 1

        bloque = {
            "id": producto["id"],
            "nombre": producto["nombre"],
            "plataforma": producto.get("plataforma", ""),
            "precios": precios,
        }
        # El precio al que interesa comprarlo. Es opcional en el catalogo, asi
        # que solo se publica cuando lo hay: un objetivo a null obligaria a la
        # web a distinguir "sin objetivo" de "objetivo cero".
        if producto.get("objetivo") is not None:
            bloque["objetivo"] = producto["objetivo"]
        salida.append(bloque)

    navegador.cerrar()

    # La serie del mes, con los precios que hayan cambiado. Si no ha cambiado
    # ninguno no se escribe el fichero: un commit diario que solo mueve la
    # marca de tiempo es ruido en el historial.
    mes = ahora.strftime("%Y-%m")
    serie = leer_serie(mes)
    nuevos = anotar_serie(serie, ahora.strftime(FORMATO_FECHA_HORA), salida)
    if nuevos:
        escribir_json(ruta_serie(mes), serie)

    escribir_json(SALIDA, {
        "seccion": "ofertas",
        "actualizado": ahora.strftime(FORMATO_FECHA_HORA),
        "serie_desde": primer_mes_serie(ahora),
        "productos": salida,
    })

    for fallo in fallos:
        print(f"FALLO {fallo}")
    print(f"\nEscrito data/ofertas.json: {len(salida)} productos, "
          f"{consultados} precios consultados, {len(fallos)} fallos.")
    print(f"Serie de {mes}: {nuevos} "
          f"{'precio ha cambiado' if nuevos == 1 else 'precios han cambiado'}"
          f"{'' if nuevos else ' (fichero sin tocar)'}.")
    # Los fallos no tumban la ejecucion: la web se queda con el precio anterior
    # marcado como viejo, que es mejor que no publicar nada.
    return 0


def cmd_probar(args):
    """Para comprobar una ficha antes de meterla en el catalogo."""
    navegador = Navegador() if args.navegador else None
    try:
        html = navegador.html(args.url) if navegador else traer(args.url)
        precio, extra = leer_precio(html, args.url)
    except Exception as e:
        print(f"ERROR: no se ha podido abrir la ficha: {e}")
        if not args.navegador:
            # El 403 de un script no significa que la tienda este cerrada:
            # MediaMarkt, PcComponentes y Xtralife lo dan aqui y sueltan el
            # precio con --navegador.
            print("Prueba otra vez con --navegador antes de descartarla.")
        return 1
    finally:
        if navegador:
            navegador.cerrar()
    if precio is None:
        print(f"ERROR: {extra}. Esta tienda no sirve para el catalogo.")
        if not args.navegador:
            print("Prueba otra vez con --navegador: puede que la ficha monte "
                  "el precio con JavaScript, como hace Xtralife.")
        return 1
    print(f"Ficha    : {extra['nombre_ficha']}")
    if args.cuotas:
        contado = de_cuota_a_contado(precio, args.cuotas)
        print(f"Cuota    : {precio:.2f} {extra['moneda']}/mes sin IVA")
        print(f"Contado  : {contado:.2f} {extra['moneda']}  (calculado: "
              f"cuota x {args.cuotas} x IVA, con unos centimos de error)")
        precio = contado
    else:
        print(f"Precio   : {precio:.2f} {extra['moneda']}")
    print(f"Stock    : {'si' if extra['disponible'] else 'no'}")
    if extra["vendedor"]:
        print(f"Vendedor : {extra['vendedor']}")
    if not extra["elegido_por_referencia"]:
        print("AVISO: la URL no lleva referencia reconocible y se ha cogido el "
              "primer producto con precio de la pagina. Comprueba que el nombre "
              "de arriba es el juego que quieres.")
    return 0


# Horas a las que sale cada pasada. Van en UTC porque es lo que ponen los cron
# de precios.yml, no en las 6:10 y 14:10 espanolas que se leen en su comentario.
#
# La diferencia solo se nota medio ano, y ahi lo rompe: en invierno el cron cae
# a las 5:10 espanolas, asi que exigir una pasada posterior a las 6:10 daria
# AVISO todas las mananas con los precios recien traidos. Salio simulando enero,
# despues de haber escrito aqui que llegar antes "nunca da falsa alarma" -- que
# es justo al reves. Convirtiendo desde UTC las dos estaciones cuadran solas.
HORAS_PASADA_UTC = [(4, 10), (12, 10)]

# Lo que se le perdona a GitHub de retraso antes de dar la pasada por perdida.
#
# Medido sobre los 31 runs programados del 10 al 27-08-2026: el cron NUNCA ha
# disparado a su hora. La mediana de retraso son 36 min por la manana y 56 por
# la tarde, y el maximo en regimen normal fueron 62. Con 2 horas ni el peor dia
# normal da aviso, y aun asi se caza el fallo el mismo dia en que ocurre.
#
# Esto es lo que usa 'noticias.py vigilar', y NO hay que subirlo: con 2 horas,
# a las 9:38 ve pendiente la pasada de las 6:10 y la lanza con su push, que es
# quien hace la pasada de la manana desde septiembre. Con mas margen a esa hora
# exigiria la de la tarde anterior y dejaria de lanzarla. Al que le sobraba
# aviso era a vigilancia.yml, que manda correo, y el margen mas ancho va alli
# con '--margen' (ver docs/vigilancia.md).
MARGEN_PASADA = 2


def pasada_exigible(ahora, margen=None):
    """Ultima pasada que ya deberia haber ocurrido, margen incluido.

    Aqui esta el arreglo del 28-08-2026, y conviene entender que fallaba. Antes
    esto media la ANTIGUEDAD de la ultima pasada y avisaba a partir de 12 horas.
    Suena equivalente y no lo es: la antiguedad se mide contra la pasada
    anterior, no contra la hora a la que tenia que haber salido. Ese dia GitHub
    se salto el cron de las 6:10; pero la pasada anterior habia llegado con diez
    horas de retraso, a las 00:12, asi que a las 9:15 el vigilante solo veia 9
    horas y daba verde. Cuanto mas se retrasa GitHub, mas reciente parece la
    pasada perdida: el mismo fallo que hay que cazar desactivaba al que lo caza.

    Contra un horario fijo eso no puede pasar. A las 9:15 se exige una pasada
    posterior a las 6:10 y da igual cuando llego la de ayer.
    """
    hoy_utc = ahora.astimezone(timezone.utc).date()
    candidatas = []
    for dias in (0, -1):
        dia = hoy_utc + timedelta(days=dias)
        for hora, minuto in HORAS_PASADA_UTC:
            candidatas.append(
                datetime.combine(dia, hora_del_dia(hora, minuto),
                                 tzinfo=timezone.utc).astimezone(ahora.tzinfo))
    if margen is None:
        margen = MARGEN_PASADA
    vencidas = [c for c in candidatas if ahora - c >= timedelta(hours=margen)]
    return max(vencidas)


# El PAT con permiso de lanzar workflows, y donde se busca. No se guarda en el
# repositorio (es publico) ni en data/: lo pone el entorno de quien lanza esto.
VARIABLE_TOKEN = "GITHUB_TOKEN_PRECIOS"
REPO = "spaizor/mi-criadero"


def lanzar_pasada(escribir=print):
    """Pide a GitHub que lance precios.yml ahora. (lanzada, motivo).

    Aqui esta la unica pieza que se salta el planificador de cron de GitHub,
    que es lo que se rompe de verdad: 'workflow_dispatch' no se encola con los
    cron, es una llamada a la API que se atiende al momento. Por eso el consejo
    de lanzarlo a mano desde Actions funciona justo los dias en que el cron no
    dispara, y por eso automatizarlo tapa el agujero que dejan las repescas.

    Lo que se dispara es el workflow, NO la consulta de las tiendas desde aqui.
    Es a proposito: 'consultar' necesita Chromium para cuatro de las seis
    tiendas, o sea instalar un navegador en cada ejecucion de una rutina que
    solo tiene que mirar si algo va mal. El trabajo pesado se queda en el runner
    de GitHub, que ya lo tiene montado y es gratis; desde fuera solo viaja el
    pistoletazo.

    Nunca lanza una excepcion: sin token o sin red se devuelve el motivo y
    quien llama sigue avisando como antes. Un vigilante que se cae por no poder
    arreglar el problema es peor que uno que solo avisa.
    """
    token = os.environ.get(VARIABLE_TOKEN, "").strip()
    if not token:
        return False, (f"no hay token en {VARIABLE_TOKEN}, asi que solo se "
                       f"avisa; la pasada hay que lanzarla a mano desde Actions")

    peticion = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}/actions/workflows/precios.yml/"
        f"dispatches",
        data=json.dumps({"ref": "main"}).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "User-Agent": AGENTE},
        method="POST")
    try:
        with urllib.request.urlopen(peticion, timeout=30) as respuesta:
            codigo = respuesta.status
    except urllib.error.HTTPError as error:
        detalle = ""
        try:
            detalle = json.loads(error.read().decode("utf-8")).get("message", "")
        except Exception:
            pass
        pista = ""
        if error.code in (401, 403):
            pista = (f" Revisa que el token de {VARIABLE_TOKEN} no haya caducado"
                     f" y tenga permiso de escritura en Actions.")
        elif error.code == 404:
            pista = (" Un 404 aqui suele ser falta de permiso, no que falte el"
                     " workflow: la API lo esconde cuando el token no llega.")
        return False, f"GitHub respondio {error.code} {detalle}.{pista}"
    except Exception as error:
        return False, f"no se pudo llamar a GitHub ({error})"

    if codigo != 204:
        return False, f"GitHub respondio {codigo} en vez de 204"
    return True, (f"lanzada Precios en {REPO} saltandose el cron; el run sale en"
                  f" https://github.com/{REPO}/actions/workflows/precios.yml")


def revisar_frescura():
    """(ok, lineas) sin imprimir nada, para que 'noticias.py vigilar' lo use."""
    lineas = []
    codigo = cmd_frescura(argparse.Namespace(margen=MARGEN_PASADA),
                          lineas.append)
    return codigo == 0, lineas


def cmd_frescura(args, escribir=print):
    """Avisa si la pasada de precios que tocaba no ha llegado a ocurrir.

    El workflow de precios ya falla cuando ninguna tienda responde, pero eso
    solo cubre las veces en que llega a ejecutarse. El 27 y el 28-08-2026
    GitHub no lanzo su cron, y un cron que no dispara no falla: no hay job en
    rojo, no sale correo, y la seccion se queda con los precios de ayer sin que
    se entere nadie. Es el mismo agujero que tapan 'estado' con las rutinas de
    noticias y el 'timeout-minutes' con el cuelgue de Playwright: convertir un
    fallo mudo en uno ruidoso.

    Sirve para dos cosas con el mismo calculo, que es lo que hace que no puedan
    desincronizarse:

      - Con el margen por defecto, es el vigilante: avisa de la pasada perdida.
      - Con '--margen 0' es el guardia de precios.yml, que asi solo consulta las
        tiendas si la pasada de este tramo no esta hecha. De ahi que los cron
        repetidos del workflow no publiquen tres veces al dia.

    Lo que NO cubre: que se salte el cron de este mismo vigilante, que es lo
    que paso los dos dias. Dos workflows del mismo repositorio se retrasan por
    el mismo motivo, asi que esto caza la averia frecuente (precios falla, la
    vigilancia corre) y no la simultanea. Taparla del todo pide vigilar desde
    fuera de GitHub, que es lo que hace 'noticias.py vigilar'.
    """
    datos = leer_json(SALIDA)
    cuando = datos.get("actualizado", "")
    momento = None
    try:
        momento = datetime.strptime(cuando, FORMATO_FECHA_HORA)
    except ValueError:
        pass
    if momento is None:
        escribir("ERROR: data/ofertas.json no trae una fecha legible en "
                 f"'actualizado' (dice {cuando!r}). Sin ella no hay forma de "
                 "saber de cuando son los precios que esta publicando la web.")
        return 1

    ahora = datetime.now(ESPANA)
    momento = momento.replace(tzinfo=ESPANA)
    exigible = pasada_exigible(ahora, args.margen)

    horas = (ahora - momento).total_seconds() / 3600
    precios = [p for prod in datos.get("productos", []) for p in prod.get("precios", [])]
    frescos = sum(1 for p in precios if p.get("estado") == "ok")
    resumen = (f"{cuando}, hace {horas:.1f} h; {frescos} de {len(precios)} "
               f"precios entraron en esa pasada")

    if momento >= exigible:
        escribir(f"Precios al dia ({resumen}).")
        escribir(f"La pasada exigible ahora mismo es la de las "
                 f"{exigible:%H:%M} del {exigible:%d-%m-%Y}, y esta hecha.")
        return 0

    escribir(f"ERROR: falta la pasada de precios de las {exigible:%H:%M} del "
             f"{exigible:%d-%m-%Y}. Lo ultimo publicado es de {resumen}.")
    escribir(f"Se le perdonan {args.margen:g} horas de retraso al cron, y ya "
             f"han pasado {(ahora - exigible).total_seconds() / 3600:.1f}.")
    escribir("Que mirar, en este orden:")
    escribir("  1. https://github.com/spaizor/mi-criadero/actions/workflows/"
             "precios.yml - si no hay run a la hora que tocaba, GitHub se "
             "salto el cron y no es un fallo del script.")
    escribir("  2. Si el run esta pero en rojo, el log dice si fue que "
             "ninguna tienda respondio (bloqueo al runner) o un cuelgue.")
    escribir("  3. La pasada perdida se recupera lanzando 'Precios' a mano "
             "desde Actions, que para eso tiene workflow_dispatch. Al reves "
             "que un turno de noticias, aqui no se pierde nada: la ficha de "
             "la tienda sigue teniendo el precio de hoy.")
    return 1


def revisar_tiendas():
    """(ok, lineas) sin imprimir nada, por si algun dia lo usa otro vigilante."""
    lineas = []
    codigo = cmd_tiendas(argparse.Namespace(dias=DIAS_SIN_PRECIO), lineas.append)
    return codigo == 0, lineas


def cmd_tiendas(args, escribir=print):
    """Avisa de la ficha que lleva dias sin dar precio.

    Es el tercer fallo mudo de esta seccion, y el que quedaba. El workflow solo
    falla cuando no responde NINGUNA tienda, asi que una que se cierre ella sola
    no pone ningun job en rojo: sus precios se quedan marcados como viejos, la
    web los pinta con su fecha al lado y no se entera nadie. PcComponentes
    estuvo asi doce dias, del 10 al 22-09-2026, y lo que lo descubrio fue que
    alguien se puso a mirar, que es justo lo que un vigilante existe para no
    tener que hacer.

    Va por FICHA y no por tienda entera, aunque el mensaje se agrupe por tienda:
    asi caza tambien la ficha suelta que se queda atras porque el producto se
    retiro o la tienda le cambio la URL, que es el mismo agujero en pequeno.

    Lo que NO mira son los 'nuevo', o sea las fichas que no han dado precio
    jamas: no traen fecha desde la que contar, y ademas se ven solas en el parte
    del dia en que se anaden, que es cuando se esta mirando.
    """
    datos = leer_json(SALIDA)
    ahora = datetime.now(ESPANA)
    caidas = {}
    for producto in datos.get("productos", []):
        for precio in producto.get("precios", []):
            if precio.get("estado") != VIEJO:
                continue
            try:
                visto = datetime.strptime(
                    precio.get("consultado", ""),
                    FORMATO_FECHA_HORA).replace(tzinfo=ESPANA)
            except ValueError:
                continue
            dias = (ahora - visto).total_seconds() / 86400
            if dias >= args.dias:
                caidas.setdefault(precio["tienda"], []).append(
                    (producto["nombre"], dias, precio.get("consultado")))

    if not caidas:
        escribir(f"Ninguna ficha lleva {args.dias:g} dias o mas sin precio.")
        return 0

    for tienda, fichas in sorted(caidas.items()):
        peor = max(f[1] for f in fichas)
        escribir(f"ERROR: {tienda} lleva {peor:.0f} dias sin dar precio "
                 f"({len(fichas)} fichas).")
        for nombre, dias, visto in sorted(fichas, key=lambda f: -f[1]):
            escribir(f"    {nombre}: ultimo precio el {visto} ({dias:.0f} dias).")
    escribir("")
    escribir("Que mirar, en este orden:")
    escribir("  1. El log de la ultima pasada, que dice con que fallo cada "
             "ficha. Un 403 mide COMO se pide, no si te dejan: antes de dar "
             "la tienda por cerrada hay que repetir con otra receta.")
    escribir("  2. La misma ficha desde un PC de casa, con "
             "'precios.py probar <url> --navegador'. Si desde casa entra y "
             "aqui no, lo que filtran es la IP del runner y por esta via no "
             "hay arreglo: eso le paso a PcComponentes el 22-09-2026.")
    escribir("  3. Si da 404 o lleva a otro sitio, es que la tienda retiro el "
             "producto: toca cambiarle la URL en scripts/productos.json, no "
             "descartar la tienda entera.")
    escribir("  4. Cuando no haya arreglo, bajarla a '\"solo_enlace\": true' en "
             "el catalogo y limpiar sus registros en data/ofertas.json, que es "
             "de donde los lee previos(). Un precio que ya no se va a refrescar "
             "envejece hacia la mentira por mucho que lleve la fecha al lado.")
    escribir("")
    escribir("Este aviso vuelve a salir cada dia hasta que se haga una de las "
             "dos cosas, arreglarla o bajarla, y eso es a proposito: mientras "
             "no se haga ninguna, sigue siendo verdad.")
    return 1


def cmd_lanzar(args, escribir=print):
    """Dispara la pasada a mano. Sirve sobre todo para probar el token."""
    if not args.siempre:
        hecha, _ = revisar_frescura_guardia()
        if hecha:
            escribir("La pasada de este tramo ya esta hecha. Con --siempre se "
                     "lanza igualmente.")
            return 0
    lanzada, motivo = lanzar_pasada(escribir)
    escribir(motivo)
    return 0 if lanzada else 1


def revisar_frescura_guardia():
    """(hecha, lineas) con margen 0: la pregunta del guardia de precios.yml."""
    lineas = []
    codigo = cmd_frescura(argparse.Namespace(margen=0), lineas.append)
    return codigo == 0, lineas


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    ordenes = parser.add_subparsers(dest="orden", required=True)

    p = ordenes.add_parser("consultar", help="escribe data/ofertas.json")
    p.set_defaults(func=cmd_consultar)

    p = ordenes.add_parser("sembrar",
                           help="reconstruye la serie desde el historial de git")
    p.add_argument("--rehacer", action="store_true",
                   help="reescribir tambien los meses que ya tengan fichero")
    p.set_defaults(func=cmd_sembrar)

    p = ordenes.add_parser(
        "frescura", help="avisa si la ultima pasada no ha llegado a ocurrir")
    p.add_argument("--margen", type=float, default=MARGEN_PASADA,
                   metavar="N", help=f"horas de retraso que se le perdonan al "
                                     f"cron (por defecto {MARGEN_PASADA:g}); "
                                     f"con 0 sirve de guardia en precios.yml")
    p.set_defaults(func=cmd_frescura)

    p = ordenes.add_parser(
        "tiendas", help="avisa de la ficha que lleva dias sin dar precio")
    p.add_argument("--dias", type=float, default=DIAS_SIN_PRECIO, metavar="N",
                   help=f"dias sin precio a partir de los cuales se avisa "
                        f"(por defecto {DIAS_SIN_PRECIO:g})")
    p.set_defaults(func=cmd_tiendas)

    p = ordenes.add_parser(
        "lanzar", help="pide a GitHub que ejecute precios.yml ahora")
    p.add_argument("--siempre", action="store_true",
                   help="lanzar aunque la pasada de este tramo ya este hecha")
    p.set_defaults(func=cmd_lanzar)

    p = ordenes.add_parser("probar", help="comprueba una ficha suelta")
    p.add_argument("url")
    p.add_argument("--navegador", action="store_true",
                   help="abrir la ficha con Chromium, como las tiendas que "
                        "dan 403 a un script o montan el precio con JavaScript")
    p.add_argument("--cuotas", type=int, metavar="MESES",
                   help="la ficha publica una cuota mensual sin IVA en vez del "
                        "precio (Orange): reconstruir el contado con este plazo")
    p.set_defaults(func=cmd_probar)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
