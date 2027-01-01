# scripts/medios.json y el comando `candidatos`

*Sacado del `CLAUDE.md` el 24-09-2026, sin cambios. Cuando el texto dice "este fichero", "mas arriba" o "mas abajo", habla de la documentacion del proyecto en conjunto: el resto esta en las demas paginas de `docs/`.*

`medios.json` es la lista de medios por seccion, con su RSS. **No esta en
`data/`** a proposito: ahi lo publicaria `publicar` si una ejecucion lo tocara
por error. Solo se usan los medios con `"comprobado": true` y `feed` no nulo;
el resto se ignoran, asi que un medio roto nunca rompe una ejecucion.

`candidatos` descarga esos feeds y devuelve, en JSON, lo publicado **desde el
turno anterior** (fecha que saca del indice del historico), ya sin lo repetido
ni lo que huele a guia u oferta. De ahi salen los titulares: titulo, enlace y
fecha vienen del feed, no del criterio del modelo, que es justo donde antes se
inventaban las horas. El campo se llama `titulo_original` para que se note si
alguien lo copia sin traducir.

Cada candidato lleva ademas el **`idioma` de su medio** (desde el 08-10-2026).
Con eso los prompts dicen "los titulares de los candidatos `es` los pone el
script" sin nombrar medios. Antes los nombraban, y el de nintendo siguio casi
dos meses diciendo que Vandal y 3DJuegos no tenian feed (se recuperaron el
13-08) y mandando abrir Vandal a mano. El 08-10 el modelo cerro el turno
avisando de que "no miro Vandal ni 3DJuegos", cuando el script los habia leido:
un aviso falso, de los que ensenan a no leer los avisos.

Las lineas que empiezan por `#` son el parte de la descarga y hay que leerlas:

- `FEED CAIDO <medio>`: no ha respondido esta vez. Reintentar suele bastar.
- `SIN FEED <medio>`: no tiene RSS utilizable y hay que abrirlo a mano. Ahora
  mismo son Nintendo Wire (403 a los scripts hasta en la portada) y Meristation
  (su feed responde, pero la ultima entrada es de febrero de 2023).
- `PAGINA N CAIDA <medio>` y `SIN PAGINA N <medio>`: de los medios con
  `paginas`, mas abajo. El primero no pide nada (se sigue con lo leido); el
  segundo dice que hay que quitarle `paginas` en `medios.json`.

La lista es el **minimo**, no el techo: si un dia da poco, se busca ademas por
fuera. Y `candidatos` no cubre las destacadas, que siguen exigiendo abrir y
leer el articulo.

## Feeds que responden desde casa y no desde la nube

Tehran Times, Mehr News e IRNA (geopolitica) se dejaron fuera el 13-12-2026, con
`descartado`. Desde la nube de las rutinas cortaban la conexion (`Connection
reset`) en los turnos mirados, del 09 al 13-12, y en todo el historico no habia
ni una noticia suya. Desde Espana, el 13-12, Tehran Times y Mehr respondian en
menos de 1 s e IRNA daba error de certificado.

No era solo un aviso de mas. Cada intento tardaba unos 13 s en fallar y
`descargar` hace tres: ~45 s por feed, ~135 s en total. Con eso `candidatos`
pasaba de los 120 s que aguanta un comando en la rutina, se iba a segundo plano
y el modelo tenia que esperarlo como podia (el 12-12 lo mato y escribio su
propio envoltorio). Sin los tres, ese dia tardo menos de 40 s.

Comprobado en el primer turno sin ellos (14-12-2026, 5:30): `candidatos` tardo
unos 25 s, con 29 medios de 29 y sin pasar a segundo plano.

**`comprobado` se mide desde casa y quien descarga es la nube.** Un medio nuevo
hay que mirarlo tambien en el parte del primer turno (`FEED CAIDO`).

## Feeds que solo cubren unas horas: `paginas`

Hay feeds que solo traen las ultimas 10 entradas, y en un medio que publica
mucho eso son dos o tres horas de una ventana de 12 (24 en geopolitica). Lo de
antes no llegaba nunca a `candidatos`. Medido el 15-10-2026 a las 18:00:

| Medio | Una pagina | Dos paginas |
|---|---|---|
| Nintendo Everything | 10 entradas, 3,1 h | 20, 17,2 h |
| Nintenderos | 9, 3,2 h | 18, 10,2 h |
| Modern Diplomacy | 10, 5,4 h | 20, 10,8 h |
| Strategic Culture | 10, 18,5 h | 20, 30,1 h |
| Prensa Latina | 10, 0,1 h | 20, 0,9 h |

Desde ese dia esos cinco llevan `"paginas": 2` y se lee tambien
`?paged=2`, el de WordPress. La segunda solo se pide si la primera no llega al
turno anterior: de madrugada se publica poco y suele bastar con una.

**Lo que gana de verdad es poco, y no es un descuido.** `candidatos` se queda
con las 12 mas recientes de cada medio (`--por-medio`) y `titulares` con 5 por
medio espanol, asi que un medio que daba 10 pasa a dar 12. Lo que si cambia
entero es la hora de las destacadas: `titulares` se la pone leyendola del feed,
y la que ya no estaba en la primera pagina se quedaba a las 00:00. Del 02 al
15-10 fueron dos de las cuatro de Nintendo, las dos de Nintendo Everything.

Donde **no** se pone:

- Donde la pagina 2 devuelve lo mismo o un 404: Xataka, ADSLZone, The Verge,
  TASS, SCMP, Anadolu, Daily Sabah, Al Jazeera, Middle East Eye y CNA.
- Donde la primera ya pasa del tope: teleSUR y Resumen Latinoamericano paginan,
  pero traen 25-30 entradas dentro de la ventana y la segunda no les anadia
  nada.
- Donde dos paginas siguen sin cubrir el turno: Prensa Latina.
- Donde el medio no se publica nunca: Strategic Culture.

### Revision del 22-10-2026: se queda en tres

Una semana despues (13 turnos de Nintendo y 7 de geopolitica, con sus logs)
**ningun medio dejo de paginar** (`SIN PAGINA 2`) y no se vio ningun
`PAGINA 2 CAIDA`. Medido otra vez a las 16:30:

| Medio | Una pagina | Dos paginas |
|---|---|---|
| Nintendo Everything | 10 entradas, 11,5 h | 19, 22,9 h |
| Nintenderos | 9, 4,7 h | 18, 15,2 h |
| Modern Diplomacy | 10, 18,2 h | 20, 28,6 h |
| Strategic Culture | 10, 17,0 h | 20, 39,4 h |
| Prensa Latina | 10, 0,8 h | 20, 1,9 h |

- **Las horas a 00:00 de Nintendo se acabaron**: 1 en 13 turnos, y es real
  (Nintendo Everything la publico a las 00:00:48).
- **Prensa Latina pierde las dos paginas**: publica tanto que 20 entradas no
  llegan a dos horas de una ventana de 24. Eran 2 candidatos mas por turno.
- **Strategic Culture tambien**: da unos 10 candidatos por turno y **no ha
  salido publicado ni una vez** en los 55 turnos de geopolitica. La segunda
  pagina solo alargaba lo que lee el modelo.
- Modern Diplomacy se queda: paso de 1 destacada en 15 turnos a 3 en 7, aunque
  no se puede probar que vinieran de la segunda pagina.

**Lo que las dos paginas NO arreglan: los turnos cortos de Nintendo** (8 de 13, antes 14 de
26). Los logs dan dos causas: falta de material (lo nuevo ya estaba publicado o
no era de Nintendo) y Nintenderos cortando la conexion desde la nube
(`Connection reset by peer`) en 9 de 13 turnos, en `candidatos` o en
`titulares`; desde casa responde. Ya pasaba antes de las dos paginas. **Subir
el tope de 12 por medio no ayudaria**: medido en una ventana de 12 h, pasar a
30 da 53 -> 65 candidatos, y 9 de los 12 nuevos son de GoNintendo, que no puede
dar mas de dos destacadas.

## Un feed que funciona y no sirve: Genbeta

Estuvo apartado porque su ultima entrada era del 31-12-2025. El 01-01-2027 se vio
que volvia a publicar, pero ya casi no es un medio de tecnologia: jubilacion,
Hacienda, comunidades de vecinos, famosos y oficios. Queda como `descartado`.

Medido ese dia sobre su archivo mensual (`genbeta.com/archivos/AAAA/MM`), del
13-10 al 31-12-2026: 616 titulares, pasados por `RUIDO` y el `tema` de `ia`. Lo que
"sirve" se conto leyendo los titulares.

| Seccion | Pasan el filtro | Sirven |
|---|---|---|
| tecnologia | 556 (193 desde el 10-12) | unos 4 de esos 193 |
| ia | 57 (18 en octubre, 29 en noviembre, 10 en diciembre) | unos 5 de los 10 de diciembre |

- Al ser espanol, sus titulares se publicarian tal cual, sin pasar por el modelo.
- `excluir_rutas` no lo arregla: casi la mitad cuelga de `/actualidad/`, que
  mezcla lo poco bueno con todo lo demas.
- Ojo al repetir la medicion: cada pagina del archivo acaba con un bloque fijo de
  21 enlaces a lo ultimo. Sin quitarlo parece que refechan articulos viejos.

## Un medio "que bloquea a los scripts" casi nunca bloquea

Vandal estuvo meses fuera con la nota de que su servidor cortaba la conexion a
los scripts aunque el feed funcionase en un navegador. Era falso. Lo que manda
es el feed **con gzip sin que se lo pidan**, y como `descargar` no lo
descomprimia, lo que llegaba eran bytes binarios que el parser rechazaba como
XML invalido. Por eso `descargar` mira ahora el numero magico `1f 8b` ademas de
la cabecera `Content-Encoding`, que no todos la mandan bien.

3DJuegos estaba fuera con un "no publica RSS" sacado de probar `/rss/`,
`/rss.xml`, `/feed/` y `/noticias/rss/`. Si lo publica: en
**`/feedburner.xml`**, igual que Xataka, y **lo declara su propia portada**.
Adivinar rutas no lo iba a encontrar nunca; leer el HTML del medio, si.

Las dos lecciones valen para el proximo medio que parezca cerrado:

- **Antes de dar un medio por bloqueado, mirar que llega de verdad.** Un fallo
  de parseo no es un bloqueo, y los dos se cuentan igual en el parte. Volcar el
  tamano y los primeros bytes lo resuelve en un minuto.
- **La ruta del feed se lee, no se adivina.** Esta en el `<link>` de la portada
  o en el HTML; probar rutas a ciegas solo descarta las que se te ocurren.

Un 403 de verdad, ese si existe: Nintendo Wire lo da en las cuatro rutas **y en
la portada**, asi que ahi no es el feed ni la compresion.

## Y un "no" que no es tecnico: mirar el robots.txt

Al valorar ocho medios el 14-08-2026, tres venian con la nota de que bloqueaban
a los scripts (El Chapuzas "402", TechPowerUp "deteccion de bots", Nintendo
World Report "su robots.txt prohibe el acceso automatico"). **Los tres
descargaron a la primera**, o sea que las tres notas eran falsas. El robots.txt
de Nintendo World Report son 34 bytes con un `Crawl-delay` para msnbot: no
prohibe nada.

Pero **TechPowerUp si prohibe**, y ese es el motivo por el que se quedo fuera.
Ahora bien, hay que leer **cual** de los dos "no" es, porque son distintos y
confundirlos deja una regla que este proyecto se salta en 8 sitios.

**El "no" por nombre no nos aplica.** Casi todos los medios grandes llevan
bloques del tipo `User-agent: ClaudeBot` -> `Disallow: /`. Eso le habla a un
rastreador concreto, el que Anthropic pasea por la web por su cuenta. Nuestro
script no es ese: se lanza cuando lo lanza la rutina y **pide el RSS**, que es
un fichero que el medio publica justamente para que lo lean programas y lo citen
con enlace. Prueba de que no va con nosotros: ninguno de ellos cierra el feed.
Quien no quiere que le lean cierra de verdad, como Nintendo Wire, que da 403
hasta en la portada.

Si ese bloque contase como veto, habria que echar a **TechCrunch, The Verge,
Areajugones, Nintendo Everything, The Register, 404 Media y Nintenduo**: son
8 de los 26 medios activos, medido el 15-08-2026. O sea, media seccion de
tecnologia por una regla que nadie estaba aplicando.

**El "no" general si nos aplica.** El de TechPowerUp no nombra rastreadores:
dice que esta prohibido *"any device, tool, or process designed to data mine or
scrape the content using automated means... without prior written permission"*.
Eso no habla de IA, habla de **cualquiera que automatice**, y `candidatos` es
exactamente eso. Su punto (1), el "text and data mining" del Art. 4 de la
Directiva europea, es la clausula que permite a un medio reservarse ese derecho,
y ese robots.txt es la reserva. **El Chapuzas** esta en la misma zona por
`ai-train=no`.

Ojo con citar el punto (2) de TechPowerUp ("the development of any software,
machine learning, AI and/or LLMs") como motivo: habla de **desarrollar o
entrenar** modelos, que es justo lo que aqui no se hace. El (4), "commercial
purposes", tampoco, porque la web no monetiza.

Asi que el criterio, en una linea: **veta la prohibicion general de automatizar,
no el bloqueo por nombre de rastreador.** Y el feed respondiendo no es permiso,
igual que en Amazon: ahi el limite tampoco era tecnico.
