"""
Calcula la probabilidad implícita de reelección de Milei a partir de la tasa
forward entre AO27C y AO28C, neteada contra la curva forward de UST.

Pensado para correr una vez por día hábil desde GitHub Actions. Necesita dos
variables de entorno: IOL_USER e IOL_PASS (las credenciales de la cuenta de
InvertirOnline, configuradas como Secrets del repo y nunca en el código).

Notas técnicas:
  - Los precios de cierre se consultan en la API de InvertirOnline
    (`/api/bCBA/Titulos/{simbolo}/Cotizacion`, campo `ultimoPrecio`).
  - La curva libre de riesgo toma los par yields CMT de 1, 2 y 3 años en
    cascada: 1) CSV oficial del U.S. Treasury, 2) XML oficial del U.S.
    Treasury, 3) respaldo en FRED (series DGS1, DGS2 y DGS3). En los dos
    primeros contempla el año en curso y el anterior (para no fallar en los
    primeros feriados de enero).
  - Los cronogramas de AO27C y AO28C están fijados según las condiciones de
    emisión verificadas en IOL el 04/09/2026 (bonos bullet con cupón mensual
    de 0,5 cada 100 VN y amortización íntegra al vencimiento).
"""

import csv
import io
import json
import os
import xml.etree.ElementTree as ET
from datetime import date, datetime
from zoneinfo import ZoneInfo

import requests

IOL_USER = os.environ["IOL_USER"]
IOL_PASS = os.environ["IOL_PASS"]

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "d": "http://schemas.microsoft.com/ado/2007/08/dataservices",
    "m": "http://schemas.microsoft.com/ado/2007/08/dataservices/metadata",
}

FRED_SERIES = {1: "DGS1", 2: "DGS2", 3: "DGS3"}

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/xml,text/xml,*/*;q=0.8",
}

# Escenarios de referencia para la conversión riesgo-país -> probabilidad.
# Son una hipótesis del analista, no un dato de mercado; se pueden ajustar.
# "Base" sigue la convención de GMA Capital. "Alternativo" usa los anclajes
# citados por Julián Yosovitch (vía PPI): EMBI+ Global (217 pb) y 1.600 pb.
ESCENARIOS = {
    "base": {"milei": 250, "oposicion": 2000},
    "alternativo": {"milei": 217, "oposicion": 1600},
}
MILEI_ANCHOR_BPS = ESCENARIOS["base"]["milei"]
PERONISMO_ANCHOR_BPS = ESCENARIOS["base"]["oposicion"]

AO27C = {
    "maturity": date(2027, 10, 29),
    "cashflows": [
        (date(2026, 9, 30), 0.5), (date(2026, 10, 31), 0.5), (date(2026, 11, 30), 0.5),
        (date(2026, 12, 31), 0.5), (date(2027, 1, 31), 0.5), (date(2027, 2, 28), 0.5),
        (date(2027, 3, 31), 0.5), (date(2027, 4, 30), 0.5), (date(2027, 5, 31), 0.5),
        (date(2027, 6, 30), 0.5), (date(2027, 7, 31), 0.5), (date(2027, 8, 31), 0.5),
        (date(2027, 9, 30), 0.5), (date(2027, 10, 29), 100.5),
    ],
}
AO28C = {
    "maturity": date(2028, 10, 31),
    "cashflows": [
        (date(2026, 9, 30), 0.5), (date(2026, 10, 31), 0.5), (date(2026, 11, 30), 0.5),
        (date(2026, 12, 31), 0.5), (date(2027, 1, 31), 0.5), (date(2027, 2, 28), 0.5),
        (date(2027, 3, 31), 0.5), (date(2027, 4, 30), 0.5), (date(2027, 5, 31), 0.5),
        (date(2027, 6, 30), 0.5), (date(2027, 7, 31), 0.5), (date(2027, 8, 31), 0.5),
        (date(2027, 9, 30), 0.5), (date(2027, 10, 31), 0.5), (date(2027, 11, 30), 0.5),
        (date(2027, 12, 31), 0.5), (date(2028, 1, 31), 0.5), (date(2028, 2, 29), 0.5),
        (date(2028, 3, 31), 0.5), (date(2028, 4, 30), 0.5), (date(2028, 5, 31), 0.5),
        (date(2028, 6, 30), 0.5), (date(2028, 7, 31), 0.5), (date(2028, 8, 31), 0.5),
        (date(2028, 9, 30), 0.5), (date(2028, 10, 31), 100.5),
    ],
}


def iol_token():
    r = requests.post(
        "https://api.invertironline.com/token",
        data={"username": IOL_USER, "password": IOL_PASS, "grant_type": "password"},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def iol_price(token, simbolo, mercado="bCBA"):
    url = f"https://api.invertironline.com/api/{mercado}/Titulos/{simbolo}/Cotizacion"
    r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    r.raise_for_status()
    data = r.json()
    if "ultimoPrecio" not in data:
        raise RuntimeError(f"Campo 'ultimoPrecio' no encontrado en la respuesta de {simbolo}: {data}")
    return float(data["ultimoPrecio"])


def irr_from_cashflows(price, cashflows, settlement):
    def npv(rate):
        total = -price
        for d, cf in cashflows:
            t = (d - settlement).days / 365.0
            if t <= 0:
                continue
            total += cf / (1 + rate) ** t
        return total

    lo, hi = -0.5, 2.0
    if npv(lo) * npv(hi) > 0:
        raise RuntimeError("No se encontró una TIR en el rango [-50%, 200%]; revisar precio y flujos")
    for _ in range(100):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def parse_ust_date(raw_date):
    """Acepta fechas en formato MM/DD/YYYY o ISO (YYYY-MM-DD...)."""
    s = (raw_date or "").strip()
    if "T" in s:
        s = s.split("T", 1)[0]
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_treasury_csv(csv_text):
    """Parsea el CSV diario de home.treasury.gov y devuelve (fecha, curva)
    de la fila válida más reciente, sin depender del orden de las filas."""
    cleaned = csv_text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(cleaned))
    if not reader.fieldnames:
        raise RuntimeError("El CSV del Tesoro llegó sin encabezados")

    col_map = {c.strip(): c for c in reader.fieldnames if c}
    required = ("Date", "1 Yr", "2 Yr", "3 Yr")
    missing = [c for c in required if c not in col_map]
    if missing:
        raise RuntimeError(f"Faltan columnas esperadas en el CSV del Tesoro: {missing}")

    latest_date = None
    latest_curve = None
    for row in reader:
        dt = parse_ust_date(row.get(col_map["Date"]))
        if dt is None:
            continue
        vals = {}
        ok = True
        for tenor, col_name in ((1, "1 Yr"), (2, "2 Yr"), (3, "3 Yr")):
            raw = (row.get(col_map[col_name]) or "").strip()
            if not raw:
                ok = False
                break
            try:
                vals[tenor] = float(raw) / 100.0
            except ValueError:
                ok = False
                break
        if ok and (latest_date is None or dt > latest_date):
            latest_date = dt
            latest_curve = vals

    if latest_curve is None:
        raise RuntimeError("El CSV del Tesoro no contiene filas válidas para 1, 2 y 3 años")
    return latest_date.isoformat(), latest_curve


def parse_treasury_xml(xml_bytes):
    """Parsea el feed Atom XML de home.treasury.gov y devuelve (fecha, curva)
    de la entrada válida más reciente."""
    root = ET.fromstring(xml_bytes)
    entries = root.findall("atom:entry", NS)
    if not entries:
        raise RuntimeError("El feed XML del Tesoro no devolvió entradas")

    latest_date = None
    latest_curve = None
    fallback_curve = None

    for entry in entries:
        props = entry.find("atom:content/m:properties", NS)
        if props is None:
            continue

        def get_rate(tag):
            el = props.find(f"d:{tag}", NS)
            return float(el.text) / 100.0 if el is not None and el.text else None

        y1, y2, y3 = get_rate("BC_1YEAR"), get_rate("BC_2YEAR"), get_rate("BC_3YEAR")
        if y1 is None or y2 is None or y3 is None:
            continue

        vals = {1: y1, 2: y2, 3: y3}
        fallback_curve = vals
        dt_el = props.find("d:NEW_DATE", NS)
        dt = parse_ust_date(dt_el.text) if dt_el is not None else None
        if dt is not None and (latest_date is None or dt > latest_date):
            latest_date = dt
            latest_curve = vals

    if latest_curve is not None:
        return latest_date.isoformat(), latest_curve
    if fallback_curve is not None:
        return "desconocida", fallback_curve
    raise RuntimeError("El feed XML del Tesoro no contiene tasas válidas para 1, 2 y 3 años")


def parse_fred_csv(csv_text, series_id):
    """Parsea un CSV descargado de FRED (`observation_date,<SERIES>`) y devuelve
    un diccionario `{fecha_iso: tasa_decimal}` omitiendo feriados o vacíos."""
    values = {}
    reader = csv.reader(io.StringIO(csv_text))
    next(reader, None)
    for row in reader:
        if len(row) < 2:
            continue
        obs_date = row[0].strip()
        val = row[1].strip()
        if not obs_date or not val or val == ".":
            continue
        values[obs_date] = float(val) / 100.0
    if not values:
        raise RuntimeError(f"FRED no devolvió observaciones válidas para {series_id}")
    return values


def ust_curve_treasury_csv(year):
    last_err = None
    for yr in (year, year - 1):
        url = (
            "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
            f"daily-treasury-rates.csv/{yr}/all"
            f"?type=daily_treasury_yield_curve&page=&_format=csv&field_tdr_date_value={yr}"
        )
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=30)
            r.raise_for_status()
            return parse_treasury_csv(r.text)
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Treasury CSV falló: {last_err}")


def ust_curve_treasury_xml(year):
    last_err = None
    for yr in (year, year - 1):
        url = (
            "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
            f"pages/xml?data=daily_treasury_yield_curve&field_tdr_date_value={yr}"
        )
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=30)
            r.raise_for_status()
            return parse_treasury_xml(r.content)
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Treasury XML falló: {last_err}")


def ust_curve_fred():
    series_data = {}
    for tenor, series_id in FRED_SERIES.items():
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
        r = requests.get(url, headers=HTTP_HEADERS, timeout=30)
        r.raise_for_status()
        series_data[tenor] = parse_fred_csv(r.text, series_id)

    common_dates = set.intersection(*(set(d.keys()) for d in series_data.values()))
    if not common_dates:
        raise RuntimeError("No se encontró una fecha común con datos válidos entre DGS1, DGS2 y DGS3")

    latest_date = max(common_dates)
    return latest_date, {tenor: series_data[tenor][latest_date] for tenor in FRED_SERIES}


def ust_curve(year):
    """Obtiene los par yields CMT de 1, 2 y 3 años probando fuentes oficiales en cascada."""
    sources = [
        ("U.S. Treasury CSV", lambda: ust_curve_treasury_csv(year)),
        ("U.S. Treasury XML", lambda: ust_curve_treasury_xml(year)),
        ("FRED H.15 CSV", ust_curve_fred),
    ]
    errors = []
    for name, loader in sources:
        try:
            obs_date, curve = loader()
            print(
                f"Curva UST ({name}, fecha {obs_date}): "
                f"1a={curve[1]*100:.2f}% / 2a={curve[2]*100:.2f}% / 3a={curve[3]*100:.2f}%"
            )
            return curve
        except Exception as exc:
            errors.append(f"{name}: {exc}")
            print(f"Aviso: {name} no respondió ({exc}). Probando respaldo...")

    raise RuntimeError("No se pudo obtener la curva UST de ninguna fuente: " + " | ".join(errors))


def interp(curve, t):
    pts = sorted((k, v) for k, v in curve.items() if v is not None)
    if t <= pts[0][0]:
        return pts[0][1]
    if t >= pts[-1][0]:
        return pts[-1][1]
    for (t0, y0), (t1, y1) in zip(pts, pts[1:]):
        if t0 <= t <= t1:
            return y0 + (t - t0) / (t1 - t0) * (y1 - y0)


def forward_rate(y1, t1, y2, t2):
    return ((1 + y2) ** t2 / (1 + y1) ** t1) ** (1 / (t2 - t1)) - 1


def hoy_arg():
    """Fecha de hoy en Argentina; el runner de GitHub Actions corre en UTC,
    así que usar date.today() a secas puede dar el día siguiente si el
    workflow corre después de las 21hs UTC (18hs ART)."""
    return datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).date()


def main():
    settlement = hoy_arg()
    token = iol_token()

    p27 = iol_price(token, "AO27C")
    p28 = iol_price(token, "AO28C")

    y27 = irr_from_cashflows(p27, AO27C["cashflows"], settlement)
    y28 = irr_from_cashflows(p28, AO28C["cashflows"], settlement)

    t27 = (AO27C["maturity"] - settlement).days / 365
    t28 = (AO28C["maturity"] - settlement).days / 365

    f_sob = forward_rate(y27, t27, y28, t28)

    curve = ust_curve(settlement.year)
    y27_ust = interp(curve, t27)
    y28_ust = interp(curve, t28)
    f_ust = forward_rate(y27_ust, t27, y28_ust, t28)

    rp_fwd_bps = (f_sob - f_ust) * 10000

    def prob_con(escenario):
        m, o = escenario["milei"], escenario["oposicion"]
        p = (o - rp_fwd_bps) / (o - m)
        return max(0.0, min(1.0, p))

    prob = prob_con(ESCENARIOS["base"])
    prob_alt = prob_con(ESCENARIOS["alternativo"])

    record = {
        "date": settlement.isoformat(),
        "ao27c_tir": round(y27 * 100, 3),
        "ao28c_tir": round(y28 * 100, 3),
        "forward_soberano": round(f_sob * 100, 3),
        "t27_years": round(t27, 3),
        "t28_years": round(t28, 3),
        "ust_1y": round(curve[1] * 100, 3) if curve.get(1) is not None else None,
        "ust_2y": round(curve[2] * 100, 3) if curve.get(2) is not None else None,
        "ust_3y": round(curve[3] * 100, 3) if curve.get(3) is not None else None,
        "y27_ust": round(y27_ust * 100, 3),
        "y28_ust": round(y28_ust * 100, 3),
        "forward_ust": round(f_ust * 100, 3),
        "riesgo_pais_forward_bps": round(rp_fwd_bps, 1),
        "milei_anchor_bps": ESCENARIOS["base"]["milei"],
        "peronismo_anchor_bps": ESCENARIOS["base"]["oposicion"],
        "prob_milei": round(prob * 100, 2),
        "escenario_alt_milei_bps": ESCENARIOS["alternativo"]["milei"],
        "escenario_alt_oposicion_bps": ESCENARIOS["alternativo"]["oposicion"],
        "prob_milei_alt": round(prob_alt * 100, 2),
    }

    path = os.path.join(os.path.dirname(__file__), "..", "data", "history.json")
    history = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            history = json.load(f)
    history = [h for h in history if h["date"] != record["date"]]
    history.append(record)
    history.sort(key=lambda h: h["date"])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)

    print(json.dumps(record, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
