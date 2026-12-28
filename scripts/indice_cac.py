#!/usr/bin/env python3
"""Carga automática del índice CAC (Cámara Argentina de la Construcción).

Busca el último "Indicador CAMARCO" publicado en camarco.org.ar (PDF público con
la serie del año: costo de construcción, materiales y mano de obra), toma el
"Costo de Construcción" (nivel general, base dic-14 = 100) de cada mes y agrega a
Firestore (indices/cac -> valores['YYYY-MM']) los meses que todavía no estén
cargados. Los meses ya cargados no se tocan, así un ajuste ya cobrado no cambia.

Uso: python3 scripts/indice_cac.py [--dry-run] [--pdf archivo.pdf] [--json salida.json]
Requiere pdftotext (poppler-utils).
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime, timezone

PROJECT = "voltum-movimientos"
API_KEY = "AIzaSyATlvI40KY25fbxc77_AUFRKh66SmySXCc"  # la misma clave pública de la web
DOC = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)/documents/indices/cac"
TAG_PAGES = [
    "https://www.camarco.org.ar/etiquetas_indicadores/indicador-de-arquitectura/",
    "https://www.camarco.org.ar/category/indicador-camarco/",
]
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
MESES = {"ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6, "jul": 7,
         "ago": 8, "sep": 9, "set": 9, "oct": 10, "nov": 11, "dic": 12}

RE_MES = re.compile(r"\b(Ene|Feb|Mar|Abr|May|Jun|Jul|Ago|Sep|Set|Oct|Nov|Dic)[a-zé]*\.?\s*[-/]?\s*(\d{4})\b", re.I)
RE_TRIPLE = re.compile(r"(\d{1,3}(?:\.\d{3})+,\d+|\d{3,},\d+)\s+(-?\d+,\d+)\s*%\s+(-?\d+,\d+)\s*%")
RE_PDF = re.compile(r"https?://(?:www\.)?camarco\.org\.ar/wp-content/uploads/\d{4}/\d{2}/[^\"'\s<>]+?\.pdf", re.I)
RE_PDF_MES = re.compile(r"(?<!\d)(\d{1,2})[-_](20\d{2})(?!\d)")


def log(*a):
    print(*a, flush=True)


def http(url, data=None, method=None, headers=None, timeout=60):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def num(s):
    return float(s.replace(".", "").replace(",", "."))


def ym(y, m):
    return f"{y:04d}-{m:02d}"


# ---------- búsqueda del PDF ----------

def pdf_mes(url):
    """(año, mes) del indicador según el nombre del archivo, o None."""
    name = urllib.parse.unquote(url.rsplit("/", 1)[-1])
    if "camarco" not in name.lower() and "indicador" not in name.lower():
        return None
    m = RE_PDF_MES.search(name)
    if not m:
        return None
    mes, anio = int(m.group(1)), int(m.group(2))
    return (anio, mes) if 1 <= mes <= 12 else None


def buscar_pdfs():
    urls = set()
    for page in TAG_PAGES:
        try:
            html = http(page).decode("utf-8", "replace")
            urls.update(u for u in RE_PDF.findall(html))
            log(f"página {page}: ok")
        except Exception as e:  # noqa: BLE001
            log(f"página {page}: {e}")
    # Respaldo: probar los nombres que usa la Cámara para los últimos meses.
    if not any(pdf_mes(u) for u in urls):
        hoy = datetime.now(timezone.utc)
        for atras in range(1, 4):
            y, m = hoy.year, hoy.month - atras
            while m < 1:
                m += 12
                y -= 1
            py, pm = (y, m + 1) if m < 12 else (y + 1, 1)
            for suf in ("-1", "", "-2"):
                u = (f"https://www.camarco.org.ar/wp-content/uploads/{py}/{pm:02d}/"
                     f"Indicadores-CAMARCO-{m:02d}-{y}-Base-100-dic-14{suf}.pdf")
                try:
                    req = urllib.request.Request(u, method="HEAD", headers={"User-Agent": UA})
                    urllib.request.urlopen(req, timeout=30)
                    urls.add(u)
                    log(f"encontrado por nombre: {u}")
                    break
                except Exception:  # noqa: BLE001
                    pass
    con_mes = sorted({(pdf_mes(u), u) for u in urls if pdf_mes(u)}, reverse=True)
    return con_mes


# ---------- lectura del PDF ----------

def texto_pdf(path):
    return subprocess.run(["pdftotext", path, "-"], capture_output=True, check=True).stdout.decode("utf-8", "replace")


def serie_valida(meses, trip):
    """Comprueba que la serie sea coherente: cada valor contra el anterior y el acumulado del año."""
    for i in range(1, len(meses)):
        (y0, m0), (y1, m1) = meses[i - 1], meses[i]
        if (y1 * 12 + m1) - (y0 * 12 + m0) != 1:
            return False
        v0, _, a0 = trip[i - 1]
        v1, p1, a1 = trip[i]
        if abs((v1 / v0 - 1) * 100 - p1) > 0.15:
            return False
        if m1 == 1:
            if abs(a1 - p1) > 0.05:
                return False
        elif abs(((1 + a1 / 100) / (1 + a0 / 100) - 1) * 100 - p1) > 0.15:
            return False
    return True


def parsear(texto):
    """Devuelve {'YYYY-MM': valor} con el Costo de Construcción (nivel general)."""
    meses = []
    for m in RE_MES.finditer(texto):
        k = (int(m.group(2)), MESES[m.group(1).lower()[:3]])
        if not meses or meses[-1] != k:
            meses.append(k)
    # Quedarse con la corrida de meses consecutivos más larga (por si el PDF menciona otras fechas).
    mejor, actual = [], []
    for k in meses:
        if actual and (k[0] * 12 + k[1]) - (actual[-1][0] * 12 + actual[-1][1]) == 1:
            actual.append(k)
        else:
            actual = [k]
        if len(actual) > len(mejor):
            mejor = list(actual)
    meses = mejor
    trip = [(num(a), num(b), num(c)) for a, b, c in RE_TRIPLE.findall(texto)]
    n = len(meses)
    if n == 0 or len(trip) < n:
        raise ValueError(f"no se reconoce la tabla ({n} meses, {len(trip)} valores)")
    # El general es la primera serie: intercalado (general, materiales, mano de obra por mes) o en bloques.
    opciones = []
    if len(trip) >= 3 * n:
        opciones.append(("intercalado", [trip[3 * i] for i in range(n)]))
    opciones.append(("en bloque", trip[:n]))
    for nombre, serie in opciones:
        if serie_valida(meses, serie):
            log(f"tabla reconocida ({nombre}), {n} meses")
            return {ym(y, m): serie[i][0] for i, (y, m) in enumerate(meses)}
    raise ValueError("la serie no es coherente; no se carga nada")


# ---------- Firestore ----------

def leer_doc():
    try:
        d = json.loads(http(f"{DOC}?key={API_KEY}"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}, {}
        raise
    f = d.get("fields", {})
    vals = {}
    for k, v in f.get("valores", {}).get("mapValue", {}).get("fields", {}).items():
        x = v.get("doubleValue", v.get("integerValue"))
        if x is not None:
            vals[k] = float(x)
    return vals, f


def escribir(nuevos, meta):
    fields = {
        "valores": {"mapValue": {"fields": {k: {"doubleValue": v} for k, v in nuevos.items()}}},
        "auto": {"mapValue": {"fields": {
            "ultimoMes": {"stringValue": meta["ultimoMes"]},
            "fuente": {"stringValue": meta["fuente"]},
            "fecha": {"timestampValue": meta["fecha"]},
        }}},
    }
    mask = [f"valores.`{k}`" for k in nuevos] + ["auto"]
    q = "&".join("updateMask.fieldPaths=" + urllib.parse.quote(p, safe="") for p in mask)
    body = json.dumps({"fields": fields}).encode()
    http(f"{DOC}?key={API_KEY}&{q}", data=body, method="PATCH",
         headers={"Content-Type": "application/json"})


def main():
    args = sys.argv[1:]
    dry = "--dry-run" in args
    pdf_local = args[args.index("--pdf") + 1] if "--pdf" in args else None
    salida = args[args.index("--json") + 1] if "--json" in args else None

    valores, fuente, ultimo = {}, "", ""
    if pdf_local:
        valores = parsear(texto_pdf(pdf_local))
        fuente = pdf_local
    else:
        pdfs = buscar_pdfs()
        if not pdfs:
            log("No se encontró el PDF del indicador. No se carga nada.")
            return 1
        # Los dos últimos alcanzan para cubrir el cambio de año.
        for (anio_mes, url) in pdfs[:2]:
            log(f"PDF {ym(*anio_mes)}: {url}")
            with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
                tmp.write(http(url))
                tmp.flush()
                try:
                    v = parsear(texto_pdf(tmp.name))
                except ValueError as e:
                    log(f"  {e}")
                    continue
            for k, x in v.items():
                valores.setdefault(k, x)  # el PDF más nuevo manda
            if not fuente:
                fuente = url
    if not valores:
        log("No se pudo leer ningún valor. No se carga nada.")
        return 1
    ultimo = max(valores)
    log("Índice leído: " + ", ".join(f"{k}={v:,.1f}" for k, v in sorted(valores.items())))

    if salida:
        os.makedirs(os.path.dirname(salida) or ".", exist_ok=True)
        with open(salida, "w") as fh:
            json.dump(dict(sorted(valores.items())), fh, indent=1)
    if dry:
        return 0

    actuales, _ = leer_doc()
    nuevos = {k: v for k, v in valores.items() if not actuales.get(k)}
    if not nuevos:
        log("Sin meses nuevos: ya estaba todo cargado.")
        gh_out("cambios", "no")
        return 0
    escribir(nuevos, {"ultimoMes": ultimo, "fuente": fuente,
                      "fecha": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    log("Cargado en la app: " + ", ".join(sorted(nuevos)))
    gh_out("cambios", "si")
    gh_out("meses", " ".join(sorted(nuevos)))
    return 0


def gh_out(k, v):
    p = os.environ.get("GITHUB_OUTPUT")
    if p:
        with open(p, "a") as fh:
            fh.write(f"{k}={v}\n")


if __name__ == "__main__":
    sys.exit(main())
