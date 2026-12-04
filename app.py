import io
import re
from datetime import datetime, timedelta, date
import requests
import pandas as pd
import streamlit as st
from pypdf import PdfReader
from fpdf import FPDF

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

UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)


def extract_uuids(text: str) -> list[str]:
    return [m.group(0).lower() for m in UUID_RE.finditer(text or "")]


def parse_excluded_ids(raw_text: str) -> set[str]:
    if not raw_text:
        return set()
    return set(extract_uuids(raw_text))


@st.cache_data(ttl=86400, show_spinner=False)
def get_nbp_rate(currency: str, revenue_date: date) -> tuple[float, str, str]:
    if currency == "PLN":
        return 1.0, revenue_date.strftime("%Y-%m-%d"), "1/1/PLN"

    check_date = revenue_date - timedelta(days=1)
    for _ in range(10):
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


def classify_operation(op_text: str) -> str | None:
    low = op_text.lower()
    if "zwrot" in low:
        return "zwrot"
    if "wpłata" in low or "wplata" in low:
        return "wpłata"
    return None


def build_record(dt: date, op_type: str, currency: str, amount_val: float, desc: str) -> dict:
    if op_type == "zwrot" and amount_val > 0:
        amount_val = -amount_val
    elif op_type == "wpłata" and amount_val < 0:
        amount_val = abs(amount_val)

    deliv_match = re.search(
        r"w tym dostawa\s+([0-9\s\xa0]+[.,]\d{2})\s*(zł|PLN|Kč|CZK|Ft|HUF|€|EUR)",
        desc,
        re.IGNORECASE,
    )
    delivery_val = parse_amount_and_currency(deliv_match.group(0))[0] if deliv_match else 0.0
    uuids = extract_uuids(desc)

    return {
        "data_operacji": dt,
        "typ": op_type,
        "waluta": currency,
        "kwota_waluta": amount_val,
        "w_tym_dostawa": delivery_val,
        "id_platnosci": ", ".join(uuids),
        "opis": desc[:220],
    }


def parse_pdf_allegro(file_bytes: bytes) -> pd.DataFrame:
    reader = PdfReader(io.BytesIO(file_bytes))
    full_text = "\n".join(page.extract_text() or "" for page in reader.pages)

    lines = [ln.strip() for ln in full_text.splitlines() if ln.strip()]
    date_re = re.compile(r"^(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?$")
    amount_re = re.compile(r"^([+-]?\s*\d[\d\s\xa0]*[.,]\d{2})\s*(zł|PLN|Kč|CZK|Ft|HUF|€|EUR)$")

    records = []
    current_date = None
    buffer = []

    def flush_buffer(dt_str, buf):
        if not dt_str or not buf:
            return
        joined = " | ".join(buf)
        op_type = classify_operation(joined)
        if not op_type:
            return

        found_amounts = []
        for item in buf:
            m = amount_re.match(item)
            if m:
                found_amounts.append(parse_amount_and_currency(item))
            else:
                m_end = re.search(r"([+-]?\s*\d[\d\s\xa0]*[.,]\d{2})\s*(zł|PLN|Kč|CZK|Ft|HUF|€|EUR)\b", item)
                if m_end:
                    found_amounts.append(parse_amount_and_currency(m_end.group(0)))

        if not found_amounts:
            return

        amount_val, currency = found_amounts[0]
        records.append(
            build_record(
                dt=datetime.strptime(dt_str, "%d.%m.%Y").date(),
                op_type=op_type,
                currency=currency,
                amount_val=amount_val,
                desc=joined,
            )
        )

    for line in lines:
        m_dt = date_re.match(line)
        if m_dt:
            flush_buffer(current_date, buffer)
            current_date = m_dt.group(1)
            buffer = []
        else:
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

    date_col = next((v for k, v in cols_lower.items() if "data" in k), None)
    type_col = next((v for k, v in cols_lower.items() if "operacj" in k or "typ" in k or "zdarzen" in k), None)
    amount_col = next((v for k, v in cols_lower.items() if "kwota" in k or "wartość" in k or "wartosc" in k), None)
    curr_col = next((v for k, v in cols_lower.items() if "walut" in k), None)
    desc_cols = [
        v for k, v in cols_lower.items()
        if any(w in k for w in ("szczeg", "opis", "tytuł", "tytul", "ofert", "identyfik", "id ", "płatno", "platno"))
    ]

    if not date_col or not amount_col:
        raise ValueError("Nie rozpoznano kolumn z datą lub kwotą w pliku CSV/XLSX.")

    records = []
    for _, row in df.iterrows():
        desc_parts = [str(row[c]) for c in desc_cols if pd.notna(row[c])]
        op_str = f"{row[type_col] if type_col and pd.notna(row[type_col]) else ''} | {' | '.join(desc_parts)}".strip(" |")
        op_type = classify_operation(op_str)
        if not op_type:
            continue

        raw_dt = pd.to_datetime(row[date_col], dayfirst=True, errors="coerce")
        if pd.isna(raw_dt):
            continue

        val, detected_curr = parse_amount_and_currency(row[amount_col])
        if curr_col and pd.notna(row[curr_col]):
            c_raw = str(row[curr_col]).strip()
            detected_curr = CURRENCY_MAP.get(c_raw, c_raw.upper())

        records.append(
            build_record(
                dt=raw_dt.date(),
                op_type=op_type,
                currency=detected_curr,
                amount_val=val,
                desc=op_str,
            )
        )

    return pd.DataFrame(records)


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
            repl = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ€", "acelnoszzACELNOSZZE")
            return s.translate(repl)
        return s

    pdf.set_font(font_family, "B", 15)
    pdf.cell(0, 10, txt(f"DOWÓD WEWNĘTRZNY NR {dw_number}"), ln=True, align="C")

    pdf.set_font(font_family, "", 10)
    pdf.cell(0, 6, txt(f"Data wystawienia: {issue_date.strftime('%d.%m.%Y')} | Okres rozliczeniowy: {period_label}"), ln=True, align="C")
    pdf.ln(6)

    pdf.set_font(font_family, "B", 10)
    pdf.cell(0, 6, txt("Podatnik / Wystawca:"), ln=True)
    pdf.set_font(font_family, "", 10)
    pdf.cell(0, 5, txt(seller_name), ln=True)
    if seller_nip:
        pdf.cell(0, 5, txt(f"NIP: {seller_nip}"), ln=True)
    if seller_address:
        pdf.cell(0, 5, txt(seller_address), ln=True)
    pdf.ln(6)

    pdf.set_font(font_family, "B", 10)
    pdf.cell(0, 6, txt("Opis zdarzenia gospodarczego:"), ln=True)
    pdf.set_font(font_family, "", 10)
    pdf.multi_cell(
        0,
        5,
        txt(
            f"Przychód ze sprzedaży nieudokumentowanej fakturami (sprzedaż wysyłkowa za pośrednictwem platformy Allegro) "
            f"za okres {period_label}, z uwzględnieniem kosztów dostawy oraz po pomniejszeniu o zwroty "
            f"(z wyłączeniem transakcji udokumentowanych odrębnymi fakturami). "
            f"Transakcje walutowe przeliczono na PLN wg średniego kursu NBP z ostatniego dnia roboczego "
            f"poprzedzającego dzień uzyskania przychodu."
        ),
    )
    pdf.ln(6)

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


st.title("🧾 Generator Dowodu Wewnętrznego — Allegro (Ryczałt 3%)")
st.caption("Wgraj zestawienie z Allegro Finance i wklej identyfikatory płatności (UUID) z wystawionymi fakturami, aby nie dublować przychodu.")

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

col_up, col_inv = st.columns([1, 1])
with col_up:
    uploaded_file = st.file_uploader(
        "1. Plik z Allegro Finance (PDF, CSV lub XLSX)",
        type=["pdf", "csv", "xlsx", "xls"],
    )
with col_inv:
    excluded_raw = st.text_area(
        "2. Identyfikatory płatności z wystawionymi fakturami (po jednym w linii)",
        placeholder="7a56fd3e-e29d-11f1-a665-93c847bed168\n...",
        height=130,
    )

excluded_ids = parse_excluded_ids(excluded_raw)
if excluded_ids:
    st.caption(f"Wczytano unikalnych identyfikatorów do wykluczenia z DW: **{len(excluded_ids)}**")

if uploaded_file is not None:
    ext = uploaded_file.name.rsplit(".", 1)[-1].lower()
    try:
        with st.spinner("Wczytuję plik i analizuję operacje..."):
            if ext == "pdf":
                df_all = parse_pdf_allegro(uploaded_file.read())
            elif ext == "csv":
                raw_bytes = uploaded_file.read()
                try:
                    df_raw = pd.read_csv(io.BytesIO(raw_bytes), sep=None, engine="python")
                except Exception:
                    df_raw = pd.read_csv(io.BytesIO(raw_bytes), sep=";")
                df_all = parse_tabular_allegro(df_raw)
            else:
                df_raw = pd.read_excel(uploaded_file)
                df_all = parse_tabular_allegro(df_raw)

        if df_all.empty:
            st.warning("Nie znaleziono żadnych wpłat ani zwrotów w wgranym pliku.")
            st.stop()

        with st.spinner("Pobieram średnie kursy walut z API NBP..."):
            rates_cache = {}
            unique_pairs = df_all[["waluta", "data_operacji"]].drop_duplicates().to_records(index=False)
            for cur, dt in unique_pairs:
                rates_cache[(cur, dt)] = get_nbp_rate(cur, dt)

        df_all["kurs_nbp"] = df_all.apply(lambda r: rates_cache[(r["waluta"], r["data_operacji"])][0], axis=1)
        df_all["data_tabeli_nbp"] = df_all.apply(lambda r: rates_cache[(r["waluta"], r["data_operacji"])][1], axis=1)
        df_all["tabela_nbp"] = df_all.apply(lambda r: rates_cache[(r["waluta"], r["data_operacji"])][2], axis=1)
        df_all["kwota_pln"] = (df_all["kwota_waluta"] * df_all["kurs_nbp"]).round(2)

        def is_excluded(row) -> bool:
            if not excluded_ids:
                return False
            row_uuids = set(extract_uuids(f"{row['id_platnosci']} {row['opis']}"))
            return bool(row_uuids & excluded_ids)

        df_all["wykluczone_faktura"] = df_all.apply(is_excluded, axis=1)

        found_uuids = set()
        for _, r in df_all[df_all["wykluczone_faktura"]].iterrows():
            found_uuids |= set(extract_uuids(f"{r['id_platnosci']} {r['opis']}"))
        missing_uuids = sorted(excluded_ids - found_uuids)

        if missing_uuids:
            st.warning(
                f"Nie znaleziono w pliku {len(missing_uuids)} podanych ID (mogą być z innego okresu lub literówka): "
                f"`{', '.join(missing_uuids)}`"
            )

        df_dw = df_all[~df_all["wykluczone_faktura"]].copy()
        df_inv = df_all[df_all["wykluczone_faktura"]].copy()

        wplaty_pln = df_dw.loc[df_dw["typ"] == "wpłata", "kwota_pln"].sum()
        zwroty_pln = df_dw.loc[df_dw["typ"] == "zwrot", "kwota_pln"].sum()
        przychod_netto_pln = round(wplaty_pln + zwroty_pln, 2)
        podatek_3_pln = round(przychod_netto_pln * 0.03, 2)

        st.subheader("Podsumowanie do wpisania w wFirma (tylko sprzedaż bez faktury — 3%)")
        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("Wpłaty do DW", f"{wplaty_pln:,.2f} zł")
        c2.metric("Zwroty w DW", f"{zwroty_pln:,.2f} zł")
        c3.metric("Przychód do DW (3%)", f"{przychod_netto_pln:,.2f} zł")
        c4.metric("Ryczałt 3% (orient.)", f"{podatek_3_pln:,.2f} zł")
        c5.metric("Wyłączone (faktury)", f"{df_inv['kwota_pln'].sum() if not df_inv.empty else 0.0:,.2f} zł", delta=f"{len(df_inv)} poz.")

        summary_rows = []
        for cur, grp in df_dw.groupby("waluta", sort=False):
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

        st.subheader("Zestawienie według walut (do DW)")
        if not df_summary.empty:
            st.dataframe(df_summary, use_container_width=True, hide_index=True)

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
                df_dw.to_excel(writer, sheet_name="Transakcje_DW", index=False)
                df_inv.to_excel(writer, sheet_name="Wylaczone_Faktury", index=False)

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
                    label="📊 Pobierz arkusz rozliczeniowy (XLSX)",
                    data=excel_buf.getvalue(),
                    file_name=f"Zestawienie_Allegro_{dw_number.replace('/', '_')}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )

        with st.expander(f"Transakcje wyłączone z DW — na fakturach ({len(df_inv)})"):
            st.dataframe(df_inv, use_container_width=True, hide_index=True)

        with st.expander(f"Wszystkie transakcje ujęte w DW ({len(df_dw)})"):
            st.dataframe(df_dw, use_container_width=True, hide_index=True)

    except Exception as e:
        st.error(f"Wystąpił błąd podczas przetwarzania pliku: {e}")
