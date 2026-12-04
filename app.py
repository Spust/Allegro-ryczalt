import io
import re
from datetime import datetime, timedelta, date
import requests
import pandas as pd
import streamlit as st
from pypdf import PdfReader
from fpdf import FPDF

# --- KONFIGURACJA STRONY ---
st.set_page_config(
    page_title="Allegro -> Dowód Wewnętrzny (Ryczałt 3%)",
    page_icon="🧾",
    layout="wide",
)

CURRENCY_MAP = {
    "zł": "PLN",
    "PLN": "PLN",
    "Kč": "CZK",
    "CZK": "CZK",
    "Ft": "HUF",
    "HUF": "HUF",
    "€": "EUR",
    "EUR": "EUR",
}

# --- FUNKCJE NBP API ---
@st.cache_data(ttl=86400, show_spinner=False)
def get_nbp_rate(currency: str, revenue_date: date) -> tuple[float, str, str]:
    """
    Zwraca (kurs_sredni, data_tabeli, numer_tabeli) dla ostatniego dnia roboczego
    poprzedzającego revenue_date.
    """
    if currency == "PLN":
        return 1.0, revenue_date.strftime("%Y-%m-%d"), "1/1/PLN"

    check_date = revenue_date - timedelta(days=1)
    for _ in range(10):  # cofamy się maks. 10 dni (święta/weekendy)
        d_str = check_date.strftime("%Y-%m-%d")
        url = f"https://api.nbp.pl/api/exchangerates/rates/a/{currency.lower()}/{d_str}/?format=json"
        try:
            resp = requests.get(url, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                rate_info = data["rates"][0]
                return float(rate_info["mid"]), rate_info["effectiveDate"], rate_info["no"]
        except requests.RequestException:
            pass
        check_date -= timedelta(days=1)

    raise ValueError(f"Nie udało się pobrać kursu NBP dla {currency} przed {revenue_date}")


# --- PARSERY PLIKÓW ALLEGRO ---
def parse_amount_and_currency(raw_val: str) -> tuple[float, str]:
    if raw_val is None or pd.isna(raw_val):
        return 0.0, "PLN"
    s = str(raw_val).strip()
    currency = "PLN"
    for sym, code in CURRENCY_MAP.items():
        if sym in s:
            currency = code
            s = s.replace(sym, "")
            break
    s = s.replace("\xa0", "").replace(" ", "").replace(",", ".")
    match = re.search(r"[-+]?\d*\.?\d+", s)
    val = float(match.group(0)) if match else 0.0
    return val, currency


def classify_operation(op_text: str, amount: float) -> str | None:
    low = op_text.lower()
    if "zwrot" in low:
        return "zwrot"
    if "wpłata" in low or "wplata" in low:
        return "wpłata"
    return None


def parse_pdf_allegro(file_bytes: bytes) -> pd.DataFrame:
    reader = PdfReader(io.BytesIO(file_bytes))
    full_text = "\n".join(page.extract_text() or "" for page in reader.pages)

    # Szukamy bloków zaczynających się od daty DD.MM.YYYY
    pattern = re.compile(
        r"(?P<date>\d{2}\.\d{2}\.\d{4})(?:\s+\d{2}:\d{2}(?::\d{2})?)?\s+"
        r"(?P<body">.*?)(?=\n\d{2}\.\d{2}\.\d{4}|\Z)",
        re.DOTALL,
    )

    records = []
    # Alternatywny, odporny parser liniowy dla zestawień Allegro Finance PDF
    lines = [ln.strip() for ln in full_text.splitlines() if ln.strip()]
    date_re = re.compile(r"^(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?$")
    amount_re = re.compile(r"^([+-]?\s*\d[\d\s\xa0]*[.,]\d{2})\s*(zł|PLN|Kč|CZK|Ft|HUF|€|EUR)$")

    current_date = None
    buffer = []

    def flush_buffer(dt_str, buf):
        if not dt_str or not buf:
            return
        joined = " | ".join(buf)
        op_type = classify_operation(joined, 0.0)
        if not op_type:
            return

        # Pierwsza kwota w bloku to kwota operacji (druga to zwykle saldo)
        found_amounts = []
        for item in buf:
            m = amount_re.match(item)
            if m:
                val, cur = parse_amount_and_currency(item)
                found_amounts.append((val, cur))
            else:
                # czasem kwota jest doklejona na końcu linii
                m_end = re.search(r"([+-]?\s*\d[\d\s\xa0]*[.,]\d{2})\s*(zł|PLN|Kč|CZK|Ft|HUF|€|EUR)\b", item)
                if m_end:
                    val, cur = parse_amount_and_currency(m_end.group(0))
                    found_amounts.append((val, cur))

        if not found_amounts:
            return

        amount_val, currency = found_amounts[0]
        # Dla zwrotów pilnujemy znaku ujemnego
        if op_type == "zwrot" and amount_val > 0:
            amount_val = -amount_val
        elif op_type == "wpłata" and amount_val < 0:
            amount_val = abs(amount_val)

        # Wyciągamy kwotę dostawy informacyjnie (jest już wliczona w kwotę główną Allegro)
        deliv_match = re.search(
            r"w tym dostawa\s+([0-9\s\xa0]+[.,]\d{2})\s*(zł|PLN|Kč|CZK|Ft|HUF|€|EUR)",
            joined,
            re.IGNORECASE,
        )
        delivery_val = parse_amount_and_currency(deliv_match.group(0))[0] if deliv_match else 0.0

        records.append({
            "data_operacji": datetime.strptime(dt_str, "%d.%m.%Y").date(),
            "typ": op_type,
            "waluta": currency,
            "kwota_waluta": amount_val,
            "w_tym_dostawa": delivery_val,
            "opis": joined[:180],
        })

    for line in lines:
        m_dt = date_re.match(line)
        if m_dt:
            flush_buffer(current_date, buffer)
            current_date = m_dt.group(1)
            buffer = []
        else:
            # Czasem data i treść są w jednej linii: "02.11.2026 14:22 wpłata Allegro Finance..."
            m_inline = re.match(r"^(\d{2}\.\d{2}\.\d{4})(?:\s+\d{2}:\d{2}(?::\d{2})?)?\s+(.+)$", line)
            if m_inline:
                flush_buffer(current_date, buffer)
                current_date = m_inline.group(1)
                buffer = [m_inline.group(2)]
            else:
                buffer.append(line)

    flush_buffer(current_date, buffer)
    return pd.DataFrame(records)


def parse_tabular_allegro(df_raw: pd.DataFrame) -> pd.DataFrame:
    df = df_raw.copy()
    cols_lower = {c.lower().strip(): c for c in df.columns}

    # Automatyczne wykrywanie kolumn z eksportów Allegro (CSV/XLSX)
    date_col = next((v for k, v in cols_lower.items() if "data" in k), None)
    type_col = next((v for k, v in cols_lower.items() if "operacj" in k or "typ" in k or "zdarzen" in k), None)
    amount_col = next((v for k, v in cols_lower.items() if "kwota" in k or "wartość" in k or "wartosc" in k), None)
    curr_col = next((v for k, v in cols_lower.items() if "walut" in k), None)
    desc_col = next((v for k, v in cols_lower.items() if "szczeg" in k or "opis" in k or "tytuł" in k or "tytul" in k or "ofert" in k), None)

    if not date_col or not amount_col:
        raise ValueError("Nie rozpoznano kolumn z datą lub kwotą w pliku CSV/XLSX.")

    records = []
    for _, row in df.iterrows():
        op_str = f"{row[type_col] if type_col else ''} {row[desc_col] if desc_col else ''}"
        op_type = classify_operation(op_str, 0.0)
        if not op_type:
            continue

        raw_dt = pd.to_datetime(row[date_col], dayfirst=True, errors="coerce")
        if pd.isna(raw_dt):
            continue

        val, detected_curr = parse_amount_and_currency(row[amount_col])
        if curr_col and pd.notna(row[curr_col]):
            c_raw = str(row[curr_col]).strip()
            detected_curr = CURRENCY_MAP.get(c_raw, c_raw.upper())

        if op_type == "zwrot" and val > 0:
            val = -val
        elif op_type == "wpłata" and val < 0:
            val = abs(val)

        desc_txt = str(row[desc_col]) if desc_col and pd.notna(row[desc_col]) else op_str.strip()
        deliv_match = re.search(r"w tym dostawa\s+([0-9\s\xa0]+[.,]\d{2})", desc_txt, re.IGNORECASE)
        deliv_val = parse_amount_and_currency(deliv_match.group(1))[0] if deliv_match else 0.0

        records.append({
            "data_operacji": raw_dt.date(),
            "typ": op_type,
            "waluta": detected_curr,
            "kwota_waluta": val,
            "w_tym_dostawa": deliv_val,
            "opis": desc_txt[:180],
        })

    return pd.DataFrame(records)


# --- GENERATOR PDF DOWODU WEWNĘTRZNEGO ---
def generate_dw_pdf(
    dw_number: str,
    issue_date: date,
    period_label: str,
    seller_name: str,
    seller_nip: str,
    seller_address: str,
    summary_by_curr: pd.DataFrame,
    total_revenue_pln: float,
    tax_3_pln: float,
) -> bytes:
    pdf = FPDF()
    pdf.add_page()

    # Próba załadowania czcionki Unicode (DejaVu) dla polskich znaków
    font_family = "Helvetica"
    for font_path in [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
    ]:
        try:
            pdf.add_font("CustomUnicode", "", font_path)
            pdf.add_font("CustomUnicode", "B", font_path)
            font_family = "CustomUnicode"
            break
        except Exception:
            pass

    def txt(s: str) -> str:
        if font_family == "Helvetica":
            # Fallback ASCII jeśli brak czcionki TTF w systemie
            repl = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ€", "acelnoszzACELNOSZZE")
            return s.translate(repl)
        return s

    pdf.set_font(font_family, "B", 15)
    pdf.cell(0, 10, txt(f"DOWÓD WEWNĘTRZNY NR {dw_number}"), ln=True, align="C")

    pdf.set_font(font_family, "", 10)
    pdf.cell(0, 6, txt(f"Data wystawienia: {issue_date.strftime('%d.%m.%Y')} | Okres rozliczeniowy: {period_label}"), ln=True, align="C")
    pdf.ln(6)

    # Dane podatnika
    pdf.set_font(font_family, "B", 10)
    pdf.cell(0, 6, txt("Podatnik / Wystawca:"), ln=True)
    pdf.set_font(font_family, "", 10)
    pdf.cell(0, 5, txt(seller_name), ln=True)
    if seller_nip:
        pdf.cell(0, 5, txt(f"NIP: {seller_nip}"), ln=True)
    if seller_address:
        pdf.cell(0, 5, txt(seller_address), ln=True)
    pdf.ln(6)

    # Opis operacji
    pdf.set_font(font_family, "B", 10)
    pdf.cell(0, 6, txt("Opis zdarzenia gospodarczego:"), ln=True)
    pdf.set_font(font_family, "", 10)
    pdf.multi_cell(
        0,
        5,
        txt(
            f"Przychód ze sprzedaży nieudokumentowanej fakturami (sprzedaż wysyłkowa za pośrednictwem platformy Allegro) "
            f"za okres {period_label}, z uwzględnieniem kosztów dostawy oraz po pomniejszeniu o zwroty. "
            f"Transakcje walutowe przeliczono na PLN wg średniego kursu NBP z ostatniego dnia roboczego "
            f"poprzedzającego dzień uzyskania przychodu."
        ),
    )
    pdf.ln(6)

    # Tabela podsumowująca waluty
    pdf.set_font(font_family, "B", 9)
    col_widths = [25, 38, 38, 38, 51]
    headers = ["Waluta", "Wpłaty (waluta)", "Zwroty (waluta)", "Netto (waluta)", "Przychód po przelicz. (PLN)"]
    for w, h in zip(col_widths, headers):
        pdf.cell(w, 8, txt(h), border=1, align="C")
    pdf.ln()

    pdf.set_font(font_family, "", 9)
    for _, r in summary_by_curr.iterrows():
        pdf.cell(col_widths[0], 7, txt(str(r["Waluta"])), border=1, align="C")
        pdf.cell(col_widths[1], 7, txt(f"{r['Wpłaty (waluta)']:,.2f}"), border=1, align="R")
        pdf.cell(col_widths[2], 7, txt(f"{r['Zwroty (waluta)']:,.2f}"), border=1, align="R")
        pdf.cell(col_widths[3], 7, txt(f"{r['Netto (waluta)']:,.2f}"), border=1, align="R")
        pdf.cell(col_widths[4], 7, txt(f"{r['Przychód (PLN)']:,.2f} zł"), border=1, align="R")
        pdf.ln()

    pdf.ln(6)
    pdf.set_font(font_family, "B", 11)
    pdf.cell(0, 7, txt(f"Łączny przychód do ewidencji (stawka ryczałtu 3%): {total_revenue_pln:,.2f} PLN"), ln=True)
    pdf.set_font(font_family, "", 10)
    pdf.cell(0, 6, txt(f"Wyliczony ryczałt 3% (przed odliczeniami ZUS): {tax_3_pln:,.2f} PLN"), ln=True)

    pdf.ln(14)
    pdf.set_font(font_family, "", 9)
    pdf.cell(95, 6, txt("......................................................"), align="C")
    pdf.cell(95, 6, txt("......................................................"), align="C", ln=True)
    pdf.cell(95, 5, txt("Sporządził"), align="C")
    pdf.cell(95, 5, txt("Zatwierdził"), align="C", ln=True)

    return bytes(pdf.output())


# --- INTERFEJS UŻYTKOWNIKA ---
st.title("🧾 Generator Dowodu Wewnętrznego — Allegro (Ryczałt 3%)")
st.caption("Wgraj zestawienie operacji z Allegro Finance (PDF, CSV lub XLSX). Aplikacja automatycznie dociągnie kursy NBP i wyliczy przychód do wpisania w wFirma.")

with st.sidebar:
    st.header("Dane do Dowodu Wewnętrznego")
    dw_number = st.text_input("Numer DW", value="DW/11/2026")
    period_label = st.text_input("Okres rozliczeniowy", value="11/2026 (01.11.2026 – 30.11.2026)")
    issue_date = st.date_input("Data wystawienia DW", value=date(2026, 11, 30))
    st.divider()
    seller_name = st.text_input("Nazwa firmy / Imię i nazwisko", value="Twoja Firma")
    seller_nip = st.text_input("NIP", value="")
    seller_address = st.text_input("Adres", value="")
    st.divider()
    st.info("Założenia:\n- Stawka ryczałtu: **3%**\n- Dostawa: **wliczona w przychód**\n- Zwroty: **odliczane**\n- Kursy: **Tabela A NBP (D-1 roboczy)**")

uploaded_file = st.file_uploader(
    "Wybierz plik z Allegro Finance (PDF, CSV lub XLSX)",
    type=["pdf", "csv", "xlsx", "xls"],
)

if uploaded_file is not None:
    ext = uploaded_file.name.rsplit(".", 1)[-1].lower()
    try:
        with st.spinner("Wczytuję plik i analizuję operacje..."):
            if ext == "pdf":
                df_ops = parse_pdf_allegro(uploaded_file.read())
            elif ext == "csv":
                # Próba wczytania z automatycznym wykryciem separatora
                raw_bytes = uploaded_file.read()
                try:
                    df_raw = pd.read_csv(io.BytesIO(raw_bytes), sep=None, engine="python")
                except Exception:
                    df_raw = pd.read_csv(io.BytesIO(raw_bytes), sep=";")
                df_ops = parse_tabular_allegro(df_raw)
            else:
                df_raw = pd.read_excel(uploaded_file)
                df_ops = parse_tabular_allegro(df_raw)

        if df_ops.empty:
            st.warning("Nie znaleziono żadnych wpłat ani zwrotów w wgranym pliku. Sprawdź filtry eksportu z Allegro.")
            st.stop()

        # Pobieranie kursów NBP dla wszystkich unikalnych par (waluta, data_operacji)
        with st.spinner("Pobieram średnie kursy walut z API NBP..."):
            rates_cache = {}
            unique_pairs = df_ops[["waluta", "data_operacji"]].drop_duplicates().to_records(index=False)
            for cur, dt in unique_pairs:
                rates_cache[(cur, dt)] = get_nbp_rate(cur, dt)

        df_ops["kurs_nbp"] = df_ops.apply(lambda r: rates_cache[(r["waluta"], r["data_operacji"])][0], axis=1)
        df_ops["data_tabeli_nbp"] = df_ops.apply(lambda r: rates_cache[(r["waluta"], r["data_operacji"])][1], axis=1)
        df_ops["tabela_nbp"] = df_ops.apply(lambda r: rates_cache[(r["waluta"], r["data_operacji"])][2], axis=1)
        df_ops["kwota_pln"] = (df_ops["kwota_waluta"] * df_ops["kurs_nbp"]).round(2)

        # Podsumowania
        wplaty_pln = df_ops.loc[df_ops["typ"] == "wpłata", "kwota_pln"].sum()
        zwroty_pln = df_ops.loc[df_ops["typ"] == "zwrot", "kwota_pln"].sum()  # wartość ujemna
        przychod_netto_pln = round(wplaty_pln + zwroty_pln, 2)
        podatek_3_pln = round(przychod_netto_pln * 0.03, 2)

        # Metryki główne (gotowe do wpisania w wFirma)
        st.subheader("Podsumowanie do wpisania w wFirma (Ewidencja przychodów — 3%)")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Wpłaty brutto (z dostawą)", f"{wplaty_pln:,.2f} zł")
        c2.metric("Zwroty (korekty)", f"{zwroty_pln:,.2f} zł")
        c3.metric("Przychód do opodatkowania (3%)", f"{przychod_netto_pln:,.2f} zł")
        c4.metric("Ryczałt 3% (orientacyjnie)", f"{podatek_3_pln:,.2f} zł")

        # Tabela wg walut
        summary_rows = []
        for cur, grp in df_ops.groupby("waluta", sort=False):
            w_val = grp.loc[grp["typ"] == "wpłata", "kwota_waluta"].sum()
            z_val = grp.loc[grp["typ"] == "zwrot", "kwota_waluta"].sum()
            net_val = w_val + z_val
            pln_val = grp["kwota_pln"].sum()
            summary_rows.append({
                "Waluta": cur,
                "Liczba operacji": len(grp),
                "Wpłaty (waluta)": round(w_val, 2),
                "Zwroty (waluta)": round(z_val, 2),
                "Netto (waluta)": round(net_val, 2),
                "Przychód (PLN)": round(pln_val, 2),
            })
        df_summary = pd.DataFrame(summary_rows)

        st.subheader("Zestawienie według walut")
        st.dataframe(df_summary, use_container_width=True, hide_index=True)

        # Generowanie plików do pobrania
        pdf_bytes = generate_dw_pdf(
            dw_number=dw_number,
            issue_date=issue_date,
            period_label=period_label,
            seller_name=seller_name,
            seller_nip=seller_nip,
            seller_address=seller_address,
            summary_by_curr=df_summary,
            total_revenue_pln=przychod_netto_pln,
            tax_3_pln=podatek_3_pln,
        )

        excel_buf = io.BytesIO()
        with pd.ExcelWriter(excel_buf, engine="openpyxl") as writer:
            df_summary.to_excel(writer, sheet_name="Podsumowanie_DW", index=False)
            df_ops.to_excel(writer, sheet_name="Szczegoly_Transakcji", index=False)

        col_dl1, col_dl2 = st.columns(2)
        with col_dl1:
            st.download_button(
                label="📄 Pobierz Dowód Wewnętrzny (PDF)",
                data=pdf_bytes,
                file_name=f"{dw_number.replace('/', '_')}.pdf",
                mime="application/pdf",
                use_container_width=True,
            )
        with col_dl2:
            st.download_button(
                label="📊 Pobierz załącznik z przeliczeniami (XLSX)",
                data=excel_buf.getvalue(),
                file_name=f"Zestawienie_Allegro_{dw_number.replace('/', '_')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )

        with st.expander("Podgląd wszystkich przeliczonych transakcji i kursów NBP"):
            st.dataframe(df_ops, use_container_width=True, hide_index=True)

    except Exception as e:
        st.error(f"Wystąpił błąd podczas przetwarzania pliku: {e}")
