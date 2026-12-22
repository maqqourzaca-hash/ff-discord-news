#!/usr/bin/env python3
"""
Envía a Discord un informe semanal del COT (CFTC Legacy - Futures Only)
con lectura determinista (sin contradicciones entre neto y delta) y control de duplicados.

Variables de entorno:
    DISCORD_WEBHOOK_URL_COT  -> (obligatoria) URL del webhook del canal #informe-cot
    COT_STATE_FILE           -> (opcional) ruta de estado, por defecto cot_last_date.txt
    FORCE_SEND_COT           -> (opcional) "1" para forzar envío aunque no haya fecha nueva
"""

import json
import os
import sys
from datetime import datetime, timezone

import requests

CFTC_API = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"
DEFAULT_STATE_FILE = "cot_last_date.txt"

# (etiqueta, nombre exacto en CFTC Legacy, invertir_signo_para_fx)
INSTRUMENTOS = [
    ("DXY (USD Index)", "USD INDEX - ICE FUTURES U.S.", False),
    ("EURUSD (Euro FX)", "EURO FX - CHICAGO MERCANTILE EXCHANGE", False),
    ("GBPUSD (British Pound)", "BRITISH POUND STERLING - CHICAGO MERCANTILE EXCHANGE", False),
    ("XAUUSD (Gold)", "GOLD - COMMODITY EXCHANGE INC.", False),
]


def get_config():
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL_COT", "").strip()
    if not webhook_url:
        sys.exit("ERROR: falta la variable de entorno DISCORD_WEBHOOK_URL_COT")
    state_file = os.environ.get("COT_STATE_FILE", DEFAULT_STATE_FILE).strip() or DEFAULT_STATE_FILE
    force_send = os.environ.get("FORCE_SEND_COT", "").strip() == "1"
    return webhook_url, state_file, force_send


def fetch_last_two_reports(market_name):
    params = {
        "market_and_exchange_names": market_name,
        "$order": "report_date_as_yyyy_mm_dd DESC",
        "$limit": 2,
    }
    resp = requests.get(CFTC_API, params=params, timeout=20)
    resp.raise_for_status()
    return resp.json()


def analizar_instrumento(label, market_name, invert_sign):
    rows = fetch_last_two_reports(market_name)
    if not rows:
        return {"label": label, "ok": False, "motivo": "Sin datos en el feed de la CFTC."}

    actual = rows[0]
    anterior = rows[1] if len(rows) > 1 else None

    try:
        long_act = int(actual["noncomm_positions_long_all"])
        short_act = int(actual["noncomm_positions_short_all"])
        oi_act = int(actual.get("open_interest_all", 0) or 0)
    except (KeyError, ValueError, TypeError):
        return {"label": label, "ok": False, "motivo": "Formato inesperado en CFTC."}

    factor = -1 if invert_sign else 1
    net_act = (long_act - short_act) * factor
    pct_oi = (net_act / oi_act * 100) if oi_act else None

    cambio = None
    if anterior:
        try:
            long_ant = int(anterior["noncomm_positions_long_all"])
            short_ant = int(anterior["noncomm_positions_short_all"])
            net_ant = (long_ant - short_ant) * factor
            cambio = net_act - net_ant
        except (KeyError, ValueError, TypeError):
            cambio = None

    return {
        "label": label,
        "ok": True,
        "fecha": actual.get("report_date_as_yyyy_mm_dd", "")[:10],
        "net": net_act,
        "cambio": cambio,
        "pct_oi": pct_oi,
    }


def clasificar_flujo(net, cambio):
    """Clasificación objetiva de neto + variación semanal para evitar contradicciones."""
    umbral_delta = 5000
    if net >= 0 and cambio >= umbral_delta:
        return "Expansión neta compradora", "Flujo a favor de continuación alcista; vigilar extensiones."
    if net >= 0 and cambio <= -umbral_delta:
        return "Toma de beneficios / descarga de largos", "Neto aún positivo, pero entra presión vendedora semanal."
    if net < 0 and cambio <= -umbral_delta:
        return "Expansión neta vendedora", "Presión bajista activa; rebotes tienden a ser correctivos."
    if net < 0 and cambio >= umbral_delta:
        return "Cobertura de cortos (short covering)", "Neto sigue negativo, pero el rebote semanal reduce asimetría bajista."
    return "Equilibrio / ajuste menor", "Sin cambio direccional relevante; priorizar estructura y liquidez."


def interpretar_institucional(r):
    net = r["net"]
    cambio = r["cambio"] if r["cambio"] is not None else 0
    pct_str = f" (`{r['pct_oi']:+.1f}%` OI)" if r["pct_oi"] is not None else ""
    regimen, lectura = clasificar_flujo(net, cambio)

    return (
        f"Neto fondos: `{net:+,}`{pct_str} | Δ semanal: `{cambio:+,}`\n"
        f"Régimen: **{regimen}**\n"
        f"💡 {lectura}"
    )


def build_embeds(resultados):
    fecha_corte = next((r["fecha"] for r in resultados if r.get("ok") and r.get("fecha")), None)
    run_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    titulo = f"📊 COT Semanal — Corte {fecha_corte}" if fecha_corte else "📊 COT Semanal"

    bloques = []
    for r in resultados:
        if not r.get("ok"):
            bloques.append(f"**{r['label']}**\n⚠️ {r['motivo']}")
        else:
            bloques.append(f"**{r['label']}**\n{interpretar_institucional(r)}")

    # Dividir en chunks seguros (< 3800 chars) para no truncar en Discord
    chunks = []
    actual_chunk = []
    actual_len = 0
    for b in bloques:
        if actual_len + len(b) + 2 > 3800 and actual_chunk:
            chunks.append("\n\n".join(actual_chunk))
            actual_chunk = [b]
            actual_len = len(b)
        else:
            actual_chunk.append(b)
            actual_len += len(b) + 2
    if actual_chunk:
        chunks.append("\n\n".join(actual_chunk))

    embeds = []
    for idx, desc in enumerate(chunks):
        embed = {
            "title": titulo if idx == 0 else f"{titulo} (cont.)",
            "description": desc,
            "color": 0x9B59B6,
        }
        if idx == len(chunks) - 1:
            embed["description"] += (
                "\n\n⚠️ _Filtro de contexto semanal (corte martes, publicación viernes). "
                "No sustituye estructura, sesión ni gestión del 1%._"
            )
            embed["footer"] = {"text": f"CFTC Legacy Futures Only • Ejecutado: {run_utc}"}
        embeds.append(embed)
    return embeds, fecha_corte


def load_last_date(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data.get("last_report_date")
    except Exception:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip() or None


def save_last_date(path, report_date):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"last_report_date": report_date}, f)


def send_to_discord(webhook_url, embeds):
    payload = {"username": "Skypips Intelligence", "embeds": embeds}
    resp = requests.post(webhook_url, json=payload, timeout=20)
    resp.raise_for_status()


def main():
    webhook_url, state_file, force_send = get_config()
    resultados = [analizar_instrumento(lbl, mkt, inv) for lbl, mkt, inv in INSTRUMENTOS]
    embeds, fecha_corte = build_embeds(resultados)

    last_date = load_last_date(state_file)
    if fecha_corte and last_date == fecha_corte and not force_send:
        print(f"Sin cambios: el reporte COT {fecha_corte} ya fue enviado.")
        return

    send_to_discord(webhook_url, embeds)
    if fecha_corte:
        save_last_date(state_file, fecha_corte)

    ok_count = sum(1 for r in resultados if r.get("ok"))
    print(f"Informe COT enviado ({fecha_corte}): {ok_count}/{len(resultados)} instrumentos.")


if __name__ == "__main__":
    main()
