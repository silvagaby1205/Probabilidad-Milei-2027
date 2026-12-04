"""
Calcula la probabilidad implícita de reelección de Milei a partir de la tasa
forward entre AO27C y AO28C, neteada contra la curva forward de UST.

Pensado para correr una vez por día hábil desde GitHub Actions. Necesita dos
variables de entorno: IOL_USER e IOL_PASS (las credenciales de la cuenta de
InvertirOnline, configuradas como Secrets del repo y nunca en el código).

Notas técnicas:
  - Los precios de cierre se consultan en la API de InvertirOnline
    (`/api/bCBA/Titulos/{simbolo}/Cotizacion`, campo `ultimoPrecio`).
  - La curva libre de riesgo toma las series oficiales Constant Maturity
    Treasury (CMT) de 1, 2 y 3 años (`DGS1`, `DGS2`, `DGS3`) publicadas por
    la Reserva Federal (FRED / reporte H.15, fuente U.S. Treasury), alineadas
    en la fecha común más reciente con datos válidos.
  - Los cronogramas de AO27C y AO28C están fijados según las condiciones de
    emisión verificadas en IOL el 04/09/2026 (bonos bullet con cupón mensual
    de 0,5 cada 100 VN y amortización íntegra al vencimiento).
"""

import csv
import io
import json
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

import requests

IOL_USER = os.environ["IOL_USER"]
IOL_PASS = os.environ["IOL_PASS"]

FRED_SERIES = {1: "DGS1", 2: "DGS2", 3: "DGS3"}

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


def parse_fred_csv(csv_text, series_id):
    """Parsea un CSV descargado de FRED (`observation_date,<SERIES>`) y devuelve
    un diccionario `{fecha_iso: tasa_decimal}` omitiendo feriados o vacíos."""
    values = {}
    reader = csv.reader(io.StringIO(csv_text))
    next(reader, None)  # saltar encabezado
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


def ust_curve():
    """Obtiene los par yields CMT de 1, 2 y 3 años desde FRED (reporte H.15,
    fuente U.S. Treasury), tomando la fecha común más reciente disponible."""
    series_data = {}
    for tenor, series_id in FRED_SERIES.items():
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
        r = requests.get(url, timeout=30)
        r.raise_for_status()
        series_data[tenor] = parse_fred_csv(r.text, series_id)

    common_dates = set.intersection(*(set(d.keys()) for d in series_data.values()))
    if not common_dates:
        raise RuntimeError("No se encontró una fecha común con datos válidos entre DGS1, DGS2 y DGS3")

    latest_date = max(common_dates)
    curve = {tenor: series_data[tenor][latest_date] for tenor in FRED_SERIES}
    print(
        f"Curva UST (FRED H.15, fecha {latest_date}): "
        f"1a={curve[1]*100:.2f}% / 2a={curve[2]*100:.2f}% / 3a={curve[3]*100:.2f}%"
    )
    return curve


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

    curve = ust_curve()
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
