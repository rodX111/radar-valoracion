import os
import sys
import time
import traceback
from datetime import date
from io import StringIO

import numpy as np
import pandas as pd
import requests
import yfinance as yf
from sqlalchemy import create_engine, text

# ==========================================
# 1. CONFIGURACIÓN Y CONSTANTES
# ==========================================
TASA_LIBRE_RIESGO = 0.042        # 4.2% (Bono a 10 años USA)
PRIMA_RIESGO_MERCADO = 0.05      # 5.0%
TASA_CRECIMIENTO_TERMINAL = 0.025  # 2.5%
MARGEN_SEGURIDAD = 0.20          # 20%

# User-Agent descriptivo según políticas de Wikipedia para evitar bloqueos HTTP 403
HEADERS = {
    "User-Agent": "RadarValoracionBot/1.0 (contacto@radarvaloracion.com)"
}


# ==========================================
# 2. OBTENER UNIVERSO DE EMPRESAS (S&P 1500)
# ==========================================
def obtener_todos_los_tickers():
    urls = [
        ("S&P 500 (Gigantes)", "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"),
        ("S&P 400 (Medianas)", "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies"),
        ("S&P 600 (Pequeñas)", "https://en.wikipedia.org/wiki/List_of_S%26P_600_companies"),
    ]
    tickers = []

    try:
        for etiqueta, url in urls:
            print(f"📡 Descargando lista {etiqueta}...")
            resp = requests.get(url, headers=HEADERS, timeout=20)
            resp.raise_for_status()

            tablas = pd.read_html(StringIO(resp.text))
            if not tablas or "Symbol" not in tablas[0].columns:
                raise ValueError(f"No se encontró la columna 'Symbol' en {etiqueta}")

            tickers.extend(tablas[0]["Symbol"].astype(str).tolist())

        # Limpieza: Reemplazar puntos por guiones (BRK.B -> BRK-B) y eliminar duplicados
        tickers = list({t.strip().replace(".", "-") for t in tickers if t and str(t).strip()})
        print(f"✅ Total de empresas a analizar: {len(tickers)}")
        return tickers

    except Exception as e:
        print(f"⚠️ Error descargando listas: {repr(e)}")
        traceback.print_exc()
        return []


# ==========================================
# 3. MOTOR DE VALORACIÓN (Con KPIs Contables)
# ==========================================
def valorar_empresa(ticker_symbol):
    try:
        empresa = yf.Ticker(ticker_symbol)
        info = empresa.info or {}

        # Filtro de seguridad inicial
        precio_actual = info.get("currentPrice") or info.get("regularMarketPrice")
        market_cap = info.get("marketCap")
        if not precio_actual or not market_cap:
            return None

        # --- DATOS GENERALES ---
        nombre_oficial = info.get("longName", ticker_symbol)
        sector = info.get("sector", "Desconocido")
        beta_raw = info.get("beta")
        beta = float(beta_raw) if beta_raw is not None and not pd.isna(beta_raw) else 1.0

        # --- DESCARGA DE ESTADOS FINANCIEROS ---
        balance = empresa.balance_sheet
        resultados = empresa.financials

        def obtener_metrica(df, nombres_posibles):
            if df is None or df.empty:
                return 0.0
            for nombre in nombres_posibles:
                if nombre in df.index:
                    serie = df.loc[nombre].dropna()
                    if not serie.empty:
                        return float(serie.iloc[0])
            return 0.0

        # --- EXTRACCIÓN DE KPIs CONTABLES ---
        act_circ = obtener_metrica(balance, ["Current Assets", "Total Current Assets"])
        inv = obtener_metrica(balance, ["Inventory"])
        pas_circ = obtener_metrica(balance, ["Current Liabilities", "Total Current Liabilities"])
        act_tot = obtener_metrica(balance, ["Total Assets"])
        pas_tot = obtener_metrica(balance, ["Total Liabilities Net Minority Interest", "Total Liabilities"])

        util_neta = obtener_metrica(resultados, ["Net Income", "Net Income Common Stockholders"])
        ventas = obtener_metrica(resultados, ["Total Revenue", "Operating Revenue"])
        ebit = obtener_metrica(resultados, ["EBIT", "Operating Income"])
        gastos_int = abs(obtener_metrica(resultados, ["Interest Expense", "Interest Expense Non Operating"]))

        # --- DATOS FINANCIEROS (Para Valoración) ---
        deuda_total = float(info.get("totalDebt") or 0.0)
        total_cash = float(info.get("totalCash") or 0.0)
        shares_outstanding = float(info.get("sharesOutstanding") or 0.0)

        # Flujo de Caja Libre (FCF)
        fcf = info.get("freeCashflow")
        if fcf is None:
            operating_cashflow = info.get("operatingCashflow")
            capex = info.get("capitalExpenditures")
            if operating_cashflow is not None and capex is not None:
                fcf = float(operating_cashflow) + float(capex)
            else:
                return None
        else:
            fcf = float(fcf)

        # --- CÁLCULOS WACC Y DCF ---
        deuda_neta = deuda_total - total_cash
        enterprise_value = float(market_cap) + deuda_neta

        ke = TASA_LIBRE_RIESGO + (beta * PRIMA_RIESGO_MERCADO)
        kd = (gastos_int / deuda_total) if deuda_total > 0 else 0.0
        kd_neto = kd * (1 - 0.21)

        peso_e = (float(market_cap) / enterprise_value) if enterprise_value > 0 else 1.0
        peso_d = (deuda_neta / enterprise_value) if enterprise_value > 0 else 0.0
        wacc = (peso_e * ke) + (peso_d * kd_neto)

        wacc = min(max(wacc, 0.04), 0.15)

        crecimiento_raw = info.get("earningsGrowth")
        g_base = float(crecimiento_raw) if crecimiento_raw is not None and not pd.isna(crecimiento_raw) else 0.03
        g = min(g_base, 0.03)

        if (wacc - g) <= 0:
            return None

        valor_empresa_total = (fcf * (1 + g)) / (wacc - g)
        valor_equity = valor_empresa_total - deuda_neta

        if shares_outstanding <= 0:
            return None

        valor_intrinseco = valor_equity / shares_outstanding
        if valor_intrinseco <= 0:
            return None

        precio_compra_max = valor_intrinseco * (1 - MARGEN_SEGURIDAD)
        decision = "COMPRA FUERTE" if precio_actual < precio_compra_max else "MANTENER/VENTA"
        upside = (valor_intrinseco - precio_actual) / precio_actual

        return {
            "Ticker": ticker_symbol,
            "Empresa": nombre_oficial,
            "Sector": sector,
            "Precio": precio_actual,
            "Valor Justo": valor_intrinseco,
            "Precio Max Compra": precio_compra_max,
            "Upside Potencial": upside,
            "Decisión": decision,
            "WACC": wacc,
            "FCF": fcf,
            "Crecimiento (g)": g,
            "Deuda Total": deuda_total,
            "Total Cash": total_cash,
            "Deuda Neta": deuda_neta,
            "Activo Circulante": act_circ,
            "Inventario": inv,
            "Pasivo Circulante": pas_circ,
            "Activo Total": act_tot,
            "Pasivo Total": pas_tot,
            "Utilidad Neta": util_neta,
            "Ventas Totales": ventas,
            "EBIT": ebit,
            "Gastos por Intereses": gastos_int,
            "Beta": beta,
            "Ke": ke,
            "Kd Neto": kd_neto,
            "Peso Equity": peso_e,
            "Peso Deuda": peso_d,
        }

    except Exception:
        return None


# ==========================================
# 4. EJECUCIÓN PRINCIPAL
# ==========================================
if __name__ == "__main__":
    tickers = obtener_todos_los_tickers()

    if not tickers:
        print("❌ No se pudieron obtener tickers. Abortando.")
        sys.exit(1)

    resultados = []
    total = len(tickers)

    print(f"🚀 Iniciando análisis de {total} empresas del S&P 1500...")

    for i, ticker in enumerate(tickers):
        if (i + 1) % 50 == 0 or (i + 1) == total:
            print(f"[{i + 1}/{total}] Procesando {ticker} (válidas: {len(resultados)})...")

        datos = valorar_empresa(ticker)
        if datos:
            resultados.append(datos)

        # Pausa breve anti-bloqueos
        time.sleep(0.2)

    print("\n✅ Análisis completado.")

    df_final = pd.DataFrame(resultados)

    # Filtros de Calidad y Guardado
    if df_final.empty:
        print("⚠️ No se encontraron oportunidades válidas. Abortando actualización.")
        sys.exit(1)

    df_final = df_final[df_final["WACC"] >= 0.04]
    df_final = df_final[df_final["Upside Potencial"] <= 10.0]
    df_final["Ultima Actualizacion"] = date.today().strftime("%d/%m/%Y")

    url_supabase = os.environ.get("DATABASE_URL")
    if not url_supabase:
        print("❌ Falta la variable de entorno DATABASE_URL.")
        sys.exit(1)

    print("💾 Conectando a Supabase (PostgreSQL)...")
    motor = create_engine(url_supabase)

    # Mandamos los datos a la nube
    df_final.to_sql("acciones_maestro", motor, if_exists="replace", index=False)
    print(f"✅ Base de datos en la nube actualizada: {len(df_final)} empresas guardadas.")

    # ==========================================
    # 🚨 MÓDULO DE ALERTAS MULTIUSUARIO POR TELEGRAM 🚨
    # ==========================================
    telegram_token = os.environ.get("TELEGRAM_TOKEN")
    if not telegram_token:
        print("ℹ️ TELEGRAM_TOKEN no configurado; se omite el envío de alertas.")
        sys.exit(0)

    print("\n📡 Iniciando revisión de portafolios para alertas de Telegram...")
    try:
        with motor.connect() as conn:
            query_usuarios = text(
                "SELECT id, username, telegram_chat_id FROM usuarios "
                "WHERE telegram_chat_id IS NOT NULL AND telegram_chat_id != ''"
            )
            usuarios_activos = conn.execute(query_usuarios).fetchall()

            if not usuarios_activos:
                print("ℹ️ Ningún usuario tiene configurado Telegram aún.")

            for uid, nombre, chat_id in usuarios_activos:
                query_portafolio = text("SELECT ticker FROM portafolios WHERE usuario_id = :uid")
                result = conn.execute(query_portafolio, {"uid": uid}).fetchall()
                tickers_usuario = [row[0] for row in result]

                if not tickers_usuario:
                    continue

                df_vigiladas = df_final[df_final["Ticker"].isin(tickers_usuario)]
                df_alertas = df_vigiladas[df_vigiladas["Upside Potencial"] <= 0.05]

                if not df_alertas.empty:
                    mensaje = "🚨 *ALERTAS DEL RADAR DE VALOR* 🚨\n"
                    mensaje += (
                        f"Hola {nombre}, las siguientes acciones de tu portafolio están alcanzando "
                        "su Valor Justo. ¡Es hora de auditar!\n\n"
                    )

                    for _, row in df_alertas.iterrows():
                        mensaje += f"📈 *{row['Ticker']} - {row['Empresa']}*\n"
                        mensaje += f"💵 Precio Actual: ${row['Precio']:.2f}\n"
                        mensaje += f"🎯 Valor Justo: ${row['Valor Justo']:.2f}\n"
                        mensaje += f"📊 Upside Restante: {row['Upside Potencial'] * 100:.1f}%\n"
                        mensaje += "-----------------------------------\n"

                    url_telegram = f"https://api.telegram.org/bot{telegram_token}/sendMessage"
                    payload = {
                        "chat_id": chat_id,
                        "text": mensaje,
                        "parse_mode": "Markdown",
                    }
                    respuesta = requests.post(url_telegram, data=payload, timeout=15)

                    if respuesta.status_code == 200:
                        print(f"✅ Alerta enviada con éxito a {nombre} ({chat_id})")
                    else:
                        print(f"❌ Error al enviar a {nombre}: {respuesta.text}")

        print("🏁 Proceso de alertas finalizado.")

    except Exception as e:
        print(f"❌ Error crítico en el módulo de alertas: {repr(e)}")
        traceback.print_exc()
        sys.exit(1)
