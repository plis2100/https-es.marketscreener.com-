import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from html import escape
from pathlib import Path
from time import sleep
from urllib.parse import urljoin, urlparse
from urllib.request import urlopen
from xml.etree.ElementTree import Element, ElementTree, SubElement, fromstring
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from curl_cffi import requests
from curl_cffi.requests.exceptions import ConnectionError, Timeout


DOMINIO = "https://es.marketscreener.com"
ARCHIVO_RSS = Path("feed.xml")
ARCHIVO_ESTADO = Path("estado.json")

MAX_NOTICIAS = 2500
MAX_TRABAJADORES = 3
ESTADOS_TRANSITORIOS = {500, 502, 503, 504}

RUTAS_SECCIONES = {
    "Todas las noticias": "/noticias/",
    "Macroeconomía": "/noticias/temas/economia/",
    "Política": "/noticias/temas/politico/",
    "Geopolítica": "/noticias/temas/geopolitica/",
    "Tecnología": "/noticias/temas/tecnologia/",
    "Comercio internacional": "/noticias/temas/comercio-internacional/",
    "Conflictos militares": "/noticias/temas/conflictos/",
    "Fiscalidad": "/noticias/temas/fiscalidad/",
    "Desarrollo sostenible": "/noticias/temas/desarrollo-sostenible/",
    "Legal y regulación": "/noticias/temas/legal/",
    "Resultados financieros": "/noticias/empresa/resultados-financieros/",
    "Recomendaciones de analistas": "/noticias/empresa/recomendaciones/",
    "Transcripciones": "/noticias/empresa/call-transcripts/",
    "Comunicados de prensa": "/noticias/empresa/comunicados/",
    "Operaciones de iniciados": "/noticias/empresa/transacciones-insider/",
    "Controversias": "/noticias/empresa/controversias/",
    "Innovaciones y expansiones": "/noticias/empresa/innovaciones-expansiones/",
    "OPV e IPO": "/noticias/empresa/IPO/",
    "Rumores": "/noticias/empresa/rumores/",
    "Activismo": "/noticias/empresa/activismo/",
    "Sorpresas negativas": "/noticias/empresa/negativo/",
    "Sorpresas positivas": "/noticias/empresa/positivo/",
    "Nuevos contratos": "/noticias/empresa/nuevos-contratos/",
    "Materias primas": "/noticias/materia-prima/",
    "Tipos de interés": "/noticias/tasas/",
    "Fondos": "/noticias/fondos/",
    "Economía": "/noticias/economia/",
    "Sectores": "/noticias/sectores/",
    "Noticias más leídas": "/noticias/mas-leidas/",
    "Noticias influyentes": "/trading/noticias-influyentes",
    "Noticias de índices": "/bolsa/indices/noticias/",
    "Noticias de divisas": "/bolsa/divisas/noticias/",
    "Noticias de criptomonedas": "/bolsa/criptomonedas/noticias/",
    "Noticias de ETF": "/bolsa/etf/noticias/",
    "Todos los análisis": "/analisis/",
    "Artículos imprescindibles": "/analisis/imperdibles/",
    "Entrevistas": "/analisis/entrevistas/",
    "Análisis de acciones": "/analisis/acciones/",
    "Análisis de índices": "/analisis/indices/",
    "Análisis de divisas": "/analisis/divisas/",
    "Análisis de materias primas": "/analisis/materia-prima/",
    "Análisis de ETF": "/analisis/ETF/",
    "Análisis de criptomonedas": "/analisis/criptomonedas/",
    "Análisis de tipos": "/analisis/tasas/",
}

SECCIONES = {
    nombre: DOMINIO + ruta
    for nombre, ruta in RUTAS_SECCIONES.items()
}
URLS_SECCIONES = {url.rstrip("/") for url in SECCIONES.values()}

TITULOS_EXCLUIDOS = {
    "conéctate",
    "suscribirse",
    "crear una cuenta",
    "más noticias",
    "más información",
    "todas",
    "inicio",
    "noticias",
    "acciones",
    "índices",
    "divisas",
    "materias primas",
    "criptomonedas",
    "fondos",
    "economía",
    "sectores",
    "análisis",
    "entrevistas",
}


def limpiar_texto(texto):
    return re.sub(r"\s+", " ", texto or "").strip()


def cargar_estado():
    if not ARCHIVO_ESTADO.exists():
        return []

    try:
        datos = json.loads(ARCHIVO_ESTADO.read_text(encoding="utf-8"))
        if isinstance(datos, list):
            return datos
    except (OSError, json.JSONDecodeError):
        pass

    return []


def guardar_estado(noticias):
    ARCHIVO_ESTADO.write_text(
        json.dumps(noticias, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def normalizar_url(url):
    return url.split("#", 1)[0].split("?", 1)[0]


def es_url_noticia(url, titulo):
    if not url or not titulo:
        return False

    url_analizada = urlparse(url)
    if url_analizada.netloc not in {
        "es.marketscreener.com",
        "www.marketscreener.com",
    }:
        return False

    ruta = url_analizada.path.lower()
    if not (
        "/noticias/" in ruta
        or "/analisis/" in ruta
        or "/trading/noticias" in ruta
    ):
        return False

    if url.rstrip("/") in URLS_SECCIONES:
        return False

    if titulo.lower().strip() in TITULOS_EXCLUIDOS:
        return False

    if titulo.startswith("Image:"):
        return False

    return len(titulo) >= 25


def crear_identificador(url):
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def obtener_bloque(enlace):
    bloque = enlace

    for _ in range(5):
        padre = bloque.parent
        if padre is None:
            break

        texto = limpiar_texto(padre.get_text(" ", strip=True))

        if 40 <= len(texto) <= 1800:
            bloque = padre

        if padre.name in {"article", "li"}:
            bloque = padre
            break

    return bloque


def obtener_fecha(texto):
    zona = ZoneInfo("Europe/Madrid")
    ahora = datetime.now(zona)

    anio = ahora.year
    mes = ahora.month
    dia = ahora.day
    hora = ahora.hour
    minuto = ahora.minute

    coincidencia_fecha = re.search(
        r"\b([0-3]?\d)[/-]([01]?\d)(?:[/-](\d{2,4}))?\b",
        texto,
    )
    coincidencia_hora = re.search(
        r"\b([01]?\d|2[0-3]):([0-5]\d)\b",
        texto,
    )

    if coincidencia_fecha:
        posible_dia = int(coincidencia_fecha.group(1))
        posible_mes = int(coincidencia_fecha.group(2))
        texto_anio = coincidencia_fecha.group(3)

        if 1 <= posible_dia <= 31:
            dia = posible_dia
        if 1 <= posible_mes <= 12:
            mes = posible_mes
        if texto_anio:
            anio = int(texto_anio)
            if len(texto_anio) == 2:
                anio += 2000

    if coincidencia_hora:
        hora = int(coincidencia_hora.group(1))
        minuto = int(coincidencia_hora.group(2))

    try:
        fecha = datetime(anio, mes, dia, hora, minuto, tzinfo=zona)
        return fecha.astimezone(timezone.utc).isoformat()
    except ValueError:
        return datetime.now(timezone.utc).isoformat()


def descargar_seccion(nombre, url):
    print(f"INICIO: {nombre}", flush=True)

    for intento in range(1, 3):
        try:
            respuesta = requests.get(
                url,
                impersonate="chrome",
                timeout=15,
                allow_redirects=True,
                headers={
                    "Accept": (
                        "text/html,application/xhtml+xml,"
                        "application/xml;q=0.9,*/*;q=0.8"
                    ),
                    "Accept-Language": "es-ES,es;q=0.9,en;q=0.7",
                    "Referer": DOMINIO + "/",
                },
            )
        except (ConnectionError, Timeout) as error:
            if intento == 2:
                raise
            print(f"{nombre}: {error}. Reintento en 3 segundos.", flush=True)
        else:
            estado = respuesta.status_code
            print(f"HTTP {estado}: {nombre} (intento {intento})", flush=True)

            if estado == 200:
                break

            if estado not in ESTADOS_TRANSITORIOS or intento == 2:
                raise RuntimeError(f"HTTP {estado} al descargar {url}")

        sleep(3)

    noticias = extraer_noticias(respuesta.text, nombre)
    print(
        f"FIN: {nombre} — {len(noticias)} noticias; "
        f"{len(respuesta.content)} bytes; "
        f"URL final: {respuesta.url.split('?')[0]}",
        flush=True,
    )
    return noticias


def extraer_noticias(html, nombre):
    soup = BeautifulSoup(html, "html.parser")
    contenido = soup.find("main") or soup

    noticias = []
    urls_vistas = set()

    for enlace in contenido.find_all("a", href=True):
        titulo = limpiar_texto(enlace.get_text(" ", strip=True))
        href = enlace.get("href", "").strip()
        url_noticia = normalizar_url(urljoin(DOMINIO, href))

        if not es_url_noticia(url_noticia, titulo):
            continue
        if url_noticia in urls_vistas:
            continue

        bloque = obtener_bloque(enlace)
        descripcion = limpiar_texto(bloque.get_text(" ", strip=True))
        if not descripcion:
            descripcion = titulo

        fila = enlace.find_parent("tr")
        marca_fecha = fila.select_one("[data-utc-date]") if fila else None
        fecha = (
            marca_fecha["data-utc-date"]
            if marca_fecha and marca_fecha["data-utc-date"]
            else obtener_fecha(descripcion[:1800])
        )

        noticias.append({
            "id": crear_identificador(url_noticia),
            "titulo": titulo[:300],
            "descripcion": descripcion[:1800],
            "url": url_noticia,
            "fecha": fecha,
            "seccion": nombre,
        })
        urls_vistas.add(url_noticia)

    return noticias


def descargar_listado_renderizado():
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright

    nombre = "Todas las noticias"
    print(
        "El HTML del listado no dio titulares. "
        "Comprobando la página renderizada.",
        flush=True,
    )

    with sync_playwright() as playwright:
        navegador = playwright.chromium.launch()
        try:
            pagina = navegador.new_page(locale="es-ES")
            respuesta = pagina.goto(
                SECCIONES[nombre],
                wait_until="domcontentloaded",
                timeout=25000,
            )

            if respuesta is None or respuesta.status != 200:
                estado = respuesta.status if respuesta else "sin respuesta"
                raise RuntimeError(
                    f"El listado renderizado devolvió HTTP {estado}."
                )

            try:
                pagina.locator("#newsScreener a[href]").first.wait_for(
                    state="attached",
                    timeout=10000,
                )
            except PlaywrightTimeout:
                print(
                    "No apareció la tabla de titulares dentro del plazo.",
                    flush=True,
                )

            noticias = extraer_noticias(pagina.content(), nombre)
            print(f"Listado renderizado: {len(noticias)} noticias.", flush=True)
            return noticias
        finally:
            navegador.close()


def descargar_rss_respaldo():
    url_rss = (
        "https://news.google.com/rss/search?q=site%3Aes.marketscreener.com"
        "%20when%3A3d&hl=es&gl=ES&ceid=ES%3Aes"
    )

    with urlopen(url_rss, timeout=20) as respuesta:
        raiz = fromstring(respuesta.read())

    noticias = []
    for entrada in raiz.findall("./channel/item"):
        fuente = entrada.find("source")
        if fuente is None:
            continue
        if urlparse(fuente.get("url", "")).hostname != "es.marketscreener.com":
            continue

        sufijo = " - " + limpiar_texto(fuente.text)
        titulo = limpiar_texto(entrada.findtext("title")).removesuffix(sufijo)
        url = limpiar_texto(entrada.findtext("link"))
        enlace = urlparse(url)

        if not titulo or enlace.scheme != "https" or enlace.hostname != "news.google.com":
            continue

        try:
            fecha = parsedate_to_datetime(entrada.findtext("pubDate", ""))
        except (TypeError, ValueError):
            continue

        if fecha.tzinfo is None:
            continue

        noticias.append({
            "id": crear_identificador(url),
            "titulo": titulo[:300],
            "descripcion": titulo,
            "url": url,
            "fecha": fecha.astimezone(timezone.utc).isoformat(),
            "seccion": "MarketScreener España vía Google Noticias",
        })

    print(
        f"RSS de respaldo: {len(noticias)} entradas de MarketScreener España.",
        flush=True,
    )
    return noticias


def descargar_todas_las_secciones():
    noticias_totales = []
    urls_vistas = set()
    errores = []
    listado_principal_vacio = False

    print(
        f"Se descargarán {len(SECCIONES)} secciones "
        f"con {MAX_TRABAJADORES} procesos simultáneos.",
        flush=True,
    )

    with ThreadPoolExecutor(max_workers=MAX_TRABAJADORES) as ejecutor:
        tareas = {
            ejecutor.submit(descargar_seccion, nombre, url): nombre
            for nombre, url in SECCIONES.items()
        }

        for completadas, tarea in enumerate(as_completed(tareas), start=1):
            nombre = tareas[tarea]

            try:
                noticias_seccion = tarea.result()
                if nombre == "Todas las noticias":
                    listado_principal_vacio = not noticias_seccion

                for noticia in noticias_seccion:
                    url_noticia = noticia["url"]
                    if url_noticia in urls_vistas:
                        continue

                    noticias_totales.append(noticia)
                    urls_vistas.add(url_noticia)
            except Exception as error:
                errores.append(f"{nombre}: {error}")
                print(f"ERROR: {nombre}: {error}", flush=True)

            print(f"PROGRESO: {completadas}/{len(SECCIONES)}", flush=True)

    print(f"Total de noticias únicas: {len(noticias_totales)}", flush=True)
    print(f"Secciones con error: {len(errores)}", flush=True)

    for error in errores:
        print(error, flush=True)

    if not noticias_totales and listado_principal_vacio:
        try:
            noticias_totales = descargar_listado_renderizado()
        except Exception as error:
            print(f"Listado renderizado no disponible: {error}", flush=True)

    if not noticias_totales:
        noticias_totales = descargar_rss_respaldo()

    if not noticias_totales:
        raise RuntimeError(
            "No se encontró ninguna noticia en MarketScreener. "
            "Se conserva el último RSS publicado. "
            "Consulta los estados HTTP y los recuentos por sección."
        )

    noticias_totales.sort(key=lambda noticia: noticia["fecha"], reverse=True)
    return noticias_totales


def combinar_noticias(nuevas, anteriores):
    resultado = []
    urls_vistas = set()
    titulares_respaldo = set()
    candidatas = nuevas + anteriores

    titulares_directos = {
        limpiar_texto(noticia["titulo"]).casefold()
        for noticia in candidatas
        if urlparse(noticia.get("url", "")).hostname != "news.google.com"
    }

    for noticia in candidatas:
        url = noticia.get("url", "")
        if not url or url in urls_vistas:
            continue

        if urlparse(url).hostname == "news.google.com":
            titulo = limpiar_texto(noticia["titulo"]).casefold()
            if titulo in titulares_directos or titulo in titulares_respaldo:
                continue
            titulares_respaldo.add(titulo)

        resultado.append(noticia)
        urls_vistas.add(url)

    resultado.sort(
        key=lambda noticia: noticia.get("fecha", ""),
        reverse=True,
    )
    return resultado[:MAX_NOTICIAS]


def fecha_para_rss(fecha_iso):
    try:
        fecha = datetime.fromisoformat(fecha_iso.replace("Z", "+00:00"))
        if fecha.tzinfo is None:
            fecha = fecha.replace(tzinfo=timezone.utc)
        return format_datetime(fecha.astimezone(timezone.utc), usegmt=True)
    except (TypeError, ValueError):
        return format_datetime(datetime.now(timezone.utc), usegmt=True)


def crear_feed(noticias):
    rss = Element(
        "rss",
        {
            "version": "2.0",
            "xmlns:atom": "http://www.w3.org/2005/Atom",
        },
    )
    canal = SubElement(rss, "channel")

    SubElement(canal, "title").text = "MarketScreener España - Todas las noticias"
    SubElement(canal, "link").text = DOMINIO + "/noticias/"
    SubElement(canal, "description").text = (
        "Noticias de todas las secciones y "
        "subdivisiones de MarketScreener España"
    )
    SubElement(canal, "language").text = "es"
    SubElement(canal, "lastBuildDate").text = format_datetime(
        datetime.now(timezone.utc),
        usegmt=True,
    )
    SubElement(canal, "ttl").text = "60"

    for noticia in noticias:
        item = SubElement(canal, "item")
        url = noticia["url"]
        seccion = noticia.get("seccion", "MarketScreener")

        SubElement(item, "title").text = noticia["titulo"]
        SubElement(item, "link").text = url
        SubElement(item, "guid", {"isPermaLink": "true"}).text = url
        SubElement(item, "pubDate").text = fecha_para_rss(noticia["fecha"])
        SubElement(item, "category").text = seccion
        SubElement(item, "description").text = (
            f"<p><strong>Sección: {escape(seccion)}</strong></p>"
            f"<p>{escape(noticia['descripcion'])}</p>"
            f'<p><a href="{escape(url)}">Abrir noticia</a></p>'
        )

    ElementTree(rss).write(
        ARCHIVO_RSS,
        encoding="utf-8",
        xml_declaration=True,
    )


def main():
    print("Comienza la actualización.", flush=True)

    noticias_anteriores = cargar_estado()
    noticias_nuevas = descargar_todas_las_secciones()
    noticias = combinar_noticias(noticias_nuevas, noticias_anteriores)

    guardar_estado(noticias)
    crear_feed(noticias)

    print(f"Noticias encontradas ahora: {len(noticias_nuevas)}", flush=True)
    print(f"Noticias guardadas en feed.xml: {len(noticias)}", flush=True)
    print("Actualización terminada correctamente.", flush=True)


if __name__ == "__main__":
    main()
