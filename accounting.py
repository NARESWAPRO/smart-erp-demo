from datetime import datetime
import json
import re
import pandas as pd

from database import (
    append_journal_entry,
    get_company_profile,
    insert_row,
    load_table,
    update_rows,
)


# ==============================================================================
# 1. UTILITAS FORMAT, NORMALISASI & PENCOCOKAN ID
# ==============================================================================

def clean_account_number(val) -> str:
    """Membersihkan nomor akun COA agar konsisten (misal '112.0' -> '112')."""
    if val is None or pd.isna(val):
        return ""
    val_str = str(val).strip()
    if not val_str or val_str.lower() in {"nan", "none", "-"}:
        return ""
    try:
        num_val = float(val_str)
        if num_val.is_integer():
            return str(int(num_val))
        return str(num_val).strip()
    except (ValueError, OverflowError):
        return val_str.split(".")[0].strip() if "." in val_str else val_str


def safe_float(val, default: float = 0.0) -> float:
    """Mengonversi nilai ke float secara aman tanpa melempar exception."""
    if val is None or pd.isna(val):
        return float(default)
    if isinstance(val, (int, float)):
        if pd.isna(val):
            return float(default)
        return float(val)
    s = str(val).strip()
    if not s or s in {"-"} or s.lower() in {"nan", "none", "null"}:
        return float(default)
    # Tangani format angka dengan koma desimal atau pemisah ribuan
    cleaned = re.sub(r"[^\d,.\-]", "", s)
    if not cleaned:
        return float(default)
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned and "." not in cleaned:
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2:
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    try:
        return float(cleaned)
    except (ValueError, OverflowError):
        return float(default)


def format_rupiah(nilai, with_prefix: bool = True) -> str:
    """Memformat angka ke format Rupiah Indonesia (contoh: Rp 1.250.000)."""
    amount = safe_float(nilai, 0.0)
    is_neg = amount < 0
    abs_rounded = int(round(abs(amount)))
    formatted_num = f"{abs_rounded:,}".replace(",", ".")
    sign = "-" if is_neg else ""
    prefix = "Rp " if with_prefix else ""
    return f"{sign}{prefix}{formatted_num}"


def normalize_transaction_id(value) -> str:
    """Menormalkan ID transaksi / nomor referensi untuk pencocokan yang konsisten."""
    if value is None or pd.isna(value):
        return ""
    s = str(value).strip().upper()
    if not s or s in {"-"} or s.lower() in {"nan", "none"}:
        return ""
    # Hilangkan awalan JRN- atau akhiran status seperti -PAY / -SETTLE saat membandingkan dokumen
    s = re.sub(r"\s+", "", s)
    s = s.replace("\\", "/")
    return s


def _strip_journal_suffix_and_prefix(norm_id: str) -> str:
    """Menghapus prefiks JRN- dan sufiks -PAY / -SETTLE / -DP bila ada."""
    res = norm_id
    if res.startswith("JRN-"):
        res = res[4:]
    res = re.sub(r"-(PAY|SETTLE|DP|PELUNASAN|PARTIAL)$", "", res)
    return res


def transaction_id_matches(journal_id, document_id) -> bool:
    """Mencocokkan ID transaksi pada jurnal dengan ID dokumen transaksi."""
    j_norm = normalize_transaction_id(journal_id)
    d_norm = normalize_transaction_id(document_id)
    if not j_norm or not d_norm:
        return False

    if j_norm == d_norm:
        return True

    j_base = _strip_journal_suffix_and_prefix(j_norm)
    d_base = _strip_journal_suffix_and_prefix(d_norm)
    if j_base == d_base:
        return True

    # Bandingkan juga versi dengan '/' dan '-' disamakan
    j_alt = j_base.replace("/", "-")
    d_alt = d_base.replace("/", "-")
    return j_alt == d_alt


# ==============================================================================
# 2. GENERATOR KODE REKANAN & NOMOR DOKUMEN DINAMIS
# ==============================================================================

def _get_company_initials() -> str:
    """Mengambil inisial PT dari company_profile (default 'NPU')."""
    profile = get_company_profile() or {}
    raw_init = str(profile.get("inisial_pt") or "").strip().upper()
    cleaned = re.sub(r"[^A-Z0-9]", "", raw_init)
    return cleaned or "NPU"


def _get_pph23_rate() -> float:
    """Mengambil tarif PPh 23 dalam bentuk desimal (misal 2.0% -> 0.02) dari company_profile."""
    profile = get_company_profile() or {}
    pct = safe_float(profile.get("pph23_persen"), 2.0)
    return max(0.0, pct) / 100.0


def _get_ppn_rate() -> float:
    """Mengambil tarif PPN dalam bentuk desimal (misal 11.0% -> 0.11) dari company_profile."""
    profile = get_company_profile() or {}
    pct = safe_float(profile.get("ppn_persen"), 11.0)
    return max(0.0, pct) / 100.0


def _extract_client_initials(nama_rekanan: str) -> str:
    """Membentuk inisial singkat nama klien/rekanan (misal 'CV. Ramba Persada' -> 'RP')."""
    if not nama_rekanan:
        return "GEN"
    cleaned = re.sub(r"\b(PT|CV|UD|PD|TB|KOPERASI|PERSERO|TBK)\b", " ", str(nama_rekanan).upper())
    words = [w for w in re.findall(r"[A-Z0-9]+", cleaned) if w]
    if not words:
        return "GEN"
    if len(words) == 1:
        return words[0][:3]
    initials = "".join(w[0] for w in words[:4])
    return initials[:4] if len(initials) >= 2 else words[0][:3]


def generate_unique_code(df_rekanan: pd.DataFrame | None, tipe: str) -> str:
    """
    Menghasilkan kode rekanan unik:
    {INISIAL_PT}-CUST-YYYYMM-001 atau {INISIAL_PT}-SUPP-YYYYMM-001.
    """
    pt_code = _get_company_initials()
    tipe_str = str(tipe or "").strip().lower()
    if any(k in tipe_str for k in ("supp", "vendor", "pemasok", "supplier")):
        role_code = "SUPP"
    else:
        role_code = "CUST"

    ym_str = datetime.now().strftime("%Y%m")
    prefix = f"{pt_code}-{role_code}-{ym_str}-"

    max_seq = 0
    if df_rekanan is not None and not df_rekanan.empty and "Kode_Rekanan" in df_rekanan.columns:
        for code in df_rekanan["Kode_Rekanan"].dropna().astype(str):
            c_up = code.strip().upper()
            if c_up.startswith(prefix):
                tail = c_up[len(prefix):]
                m = re.match(r"^(\d+)", tail)
                if m:
                    max_seq = max(max_seq, int(m.group(1)))

    return f"{prefix}{max_seq + 1:03d}"


def generate_transaction_number(
    df_transaksi: pd.DataFrame | None,
    jenis_dokumen: str,
    nama_rekanan: str = "",
) -> str:
    """
    Menghasilkan nomor dokumen dinamis berdasarkan inisial_pt dari get_company_profile():
    - Quotation -> QUO/{INISIAL_PT}/{INISIAL_CLIENT}/YYMMDD/001
    - Invoice / Nota / DP -> INV/{INISIAL_PT}/{INISIAL_CLIENT}/YYMMDD/001
    - Purchase Order (PO) -> PO/{INISIAL_PT}/{INISIAL_CLIENT}/YYMMDD/001
    - Expense / Biaya -> EXP/{INISIAL_PT}/YYMMDD/001
    """
    pt_code = _get_company_initials()
    client_code = _extract_client_initials(nama_rekanan)
    ymd_str = datetime.now().strftime("%y%m%d")

    j_lower = str(jenis_dokumen or "").strip().lower()
    if "quo" in j_lower or "penawaran" in j_lower:
        doc_prefix = "QUO"
        full_prefix = f"{doc_prefix}/{pt_code}/{client_code}/{ymd_str}/"
    elif "po" in j_lower or "purchase" in j_lower or "pesanan" in j_lower:
        doc_prefix = "PO"
        full_prefix = f"{doc_prefix}/{pt_code}/{client_code}/{ymd_str}/"
    elif "exp" in j_lower or "biaya" in j_lower or "expense" in j_lower:
        doc_prefix = "EXP"
        full_prefix = f"{doc_prefix}/{pt_code}/{ymd_str}/"
    else:
        doc_prefix = "INV"
        full_prefix = f"{doc_prefix}/{pt_code}/{client_code}/{ymd_str}/"

    max_seq = 0
    if df_transaksi is not None and not df_transaksi.empty and "id_transaksi" in df_transaksi.columns:
        # Cek nomor urut pada prefix spesifik hari ini maupun urutan global tipe dokumen pada tanggal sama
        global_date_pattern = re.compile(rf"^{re.escape(doc_prefix)}/[A-Z0-9]+/[A-Z0-9]+/{re.escape(ymd_str)}/(\d+)")
        exp_date_pattern = re.compile(rf"^EXP/[A-Z0-9]+/{re.escape(ymd_str)}/(\d+)")

        for doc_id in df_transaksi["id_transaksi"].dropna().astype(str):
            d_up = doc_id.strip().upper()
            if d_up.startswith(full_prefix):
                tail = d_up[len(full_prefix):]
                m = re.match(r"^(\d+)", tail)
                if m:
                    max_seq = max(max_seq, int(m.group(1)))
            elif doc_prefix == "EXP":
                m = exp_date_pattern.match(d_up)
                if m:
                    max_seq = max(max_seq, int(m.group(1)))
            else:
                m = global_date_pattern.match(d_up)
                if m:
                    max_seq = max(max_seq, int(m.group(1)))

    return f"{full_prefix}{max_seq + 1:03d}"


# ==============================================================================
# 3. KATEGORI JASA, PIUTANG, UTANG & JURNAL PELUNASAN
# ==============================================================================

def is_services_category(category) -> bool:
    """Mengecek apakah kategori mengandung kata 'services', 'service', atau 'jasa'."""
    if category is None or pd.isna(category):
        return False
    cat_str = str(category).strip().lower()
    if not cat_str:
        return False
    return bool(re.search(r"\b(services?|jasa)\b", cat_str)) or ("service" in cat_str) or ("jasa" in cat_str)


def get_payment_history(df_journal: pd.DataFrame | None, doc_id: str) -> pd.DataFrame:
    """Mengambil riwayat pembayaran pada jurnal yang berelasi dengan doc_id."""
    cols = ["Tanggal", "No_Ref", "No_Akun", "Nama_Akun", "DEBIT", "KREDIT", "ID_Transaksi", "Penerima_Komisi"]
    if df_journal is None or df_journal.empty or not doc_id:
        return pd.DataFrame(columns=cols)

    id_col = "ID_Transaksi" if "ID_Transaksi" in df_journal.columns else ("id_transaksi" if "id_transaksi" in df_journal.columns else None)
    if id_col is None:
        return pd.DataFrame(columns=cols)

    mask = df_journal[id_col].apply(lambda x: transaction_id_matches(x, doc_id))
    matched = df_journal[mask].copy()
    if matched.empty:
        return pd.DataFrame(columns=cols)

    if "Tanggal" in matched.columns:
        matched["_dt"] = pd.to_datetime(matched["Tanggal"], errors="coerce")
        matched = matched.sort_values(by=["_dt"], ascending=[True], na_position="last").drop(columns=["_dt"])

    return matched.reset_index(drop=True)


def get_outstanding_amount(row: dict | pd.Series, df_journal: pd.DataFrame | None) -> float:
    """
    Menghitung sisa piutang aktual dari transaksi setelah dikurangi
    pembayaran masuk pada debit akun 112 (Bank BCA).
    """
    if row is None:
        return 0.0

    status_bayar = str(row.get("Status_Pembayaran") or "").strip().lower()
    if status_bayar == "paid":
        return 0.0

    total = safe_float(row.get("Total"), 0.0)
    if total <= 0:
        return 0.0

    doc_id = str(row.get("id_transaksi") or "").strip()
    if not doc_id or df_journal is None or df_journal.empty:
        return round(total, 2)

    hist = get_payment_history(df_journal, doc_id)
    if hist.empty or "No_Akun" not in hist.columns or "DEBIT" not in hist.columns:
        return round(total, 2)

    akun_clean = hist["No_Akun"].apply(clean_account_number)
    paid_112 = hist.loc[akun_clean == "112", "DEBIT"].apply(lambda v: safe_float(v, 0.0)).sum()
    outstanding = max(0.0, total - float(paid_112))
    return round(outstanding, 2)


def get_payable_outstanding_amount(row: dict | pd.Series, df_journal: pd.DataFrame | None) -> float:
    """
    Menghitung sisa utang PO setelah dikurangi estimasi PPh 23 (menggunakan pph23_persen
    dari get_company_profile()) jika kategori Jasa, lalu dikurangi kas keluar kredit akun 112.
    """
    if row is None:
        return 0.0

    status_bayar = str(row.get("Status_Pembayaran") or "").strip().lower()
    if status_bayar == "paid":
        return 0.0

    total = safe_float(row.get("Total"), 0.0)
    if total <= 0:
        return 0.0

    subtotal = safe_float(row.get("Jumlah_Subtotal"), 0.0)
    if subtotal <= 0:
        subtotal = total

    pph23_rate = _get_pph23_rate()
    is_jasa = is_services_category(row.get("Kategori_Transaksi"))
    estimasi_pph23 = (subtotal * pph23_rate) if is_jasa else 0.0

    net_payable = max(0.0, total - estimasi_pph23)

    doc_id = str(row.get("id_transaksi") or "").strip()
    paid_112 = 0.0
    if doc_id and df_journal is not None and not df_journal.empty:
        hist = get_payment_history(df_journal, doc_id)
        if not hist.empty and "No_Akun" in hist.columns and "KREDIT" in hist.columns:
            akun_clean = hist["No_Akun"].apply(clean_account_number)
            paid_112 = float(hist.loc[akun_clean == "112", "KREDIT"].apply(lambda v: safe_float(v, 0.0)).sum())

    outstanding = max(0.0, net_payable - paid_112)
    return round(outstanding, 2)


def _extract_dpp_from_row(row: dict | pd.Series, df_transaksi: pd.DataFrame | None = None) -> float:
    """Mengambil nilai DPP (Jumlah_Subtotal) dari baris transaksi atau dokumen induk/terkait."""
    subtotal = safe_float(row.get("Jumlah_Subtotal"), 0.0)
    if subtotal > 0:
        return subtotal

    total = safe_float(row.get("Total"), 0.0)
    pajak = safe_float(row.get("Pajak"), 0.0)
    if total > 0 and pajak > 0 and total > pajak:
        return max(0.0, total - pajak)

    # Jika tidak ada subtotal eksplisit, coba cek dokumen referensi terkait
    ref_quo = str(row.get("Ref_Quotation_Terkait") or "").strip()
    if ref_quo and ref_quo != "-" and df_transaksi is not None and not df_transaksi.empty and "id_transaksi" in df_transaksi.columns:
        matched = df_transaksi[df_transaksi["id_transaksi"].apply(lambda x: transaction_id_matches(x, ref_quo))]
        if not matched.empty:
            ref_sub = safe_float(matched.iloc[0].get("Jumlah_Subtotal"), 0.0)
            if ref_sub > 0:
                return ref_sub

    # Jika masih kosong dan ada PPN, estimasi DPP dari Total / (1 + tarif PPN)
    ppn_rate = _get_ppn_rate()
    if total > 0 and ppn_rate > 0:
        return total / (1.0 + ppn_rate)

    return total


def build_invoice_settlement_entries(
    row: dict | pd.Series,
    df_transaksi: pd.DataFrame | None,
    outstanding: float,
) -> tuple[list[dict], float, float]:
    """
    Membangun entri jurnal pelunasan akhir piutang:
    - Jika kategori Jasa:
        Debit 112 (Bank BCA) = outstanding - pph23
        Debit 141 (Uang Muka PPh 23) = pph23_persen% dari DPP
        Kredit 120 (Piutang Usaha) = outstanding
    - Jika bukan Jasa:
        Debit 112 (Bank BCA) = outstanding
        Kredit 120 (Piutang Usaha) = outstanding
    Mengembalikan (entries, kas_diterima, pph23_amount).
    """
    clean_out = max(0.0, round(safe_float(outstanding, 0.0), 2))
    if clean_out <= 0:
        return [], 0.0, 0.0

    is_jasa = is_services_category(row.get("Kategori_Transaksi"))
    pph23_rate = _get_pph23_rate()

    pph23_amount = 0.0
    if is_jasa and pph23_rate > 0:
        dpp = _extract_dpp_from_row(row, df_transaksi)
        pph23_amount = round(min(clean_out, dpp * pph23_rate), 2)

    kas_diterima = round(max(0.0, clean_out - pph23_amount), 2)

    entries: list[dict] = [
        {
            "No_Akun": "112",
            "Nama_Akun": "Bank BCA",
            "DEBIT": kas_diterima,
            "KREDIT": 0.0,
        }
    ]

    if pph23_amount > 0:
        entries.append(
            {
                "No_Akun": "141",
                "Nama_Akun": "Uang Muka PPh 23",
                "DEBIT": pph23_amount,
                "KREDIT": 0.0,
            }
        )

    entries.append(
        {
            "No_Akun": "120",
            "Nama_Akun": "Piutang Usaha",
            "DEBIT": 0.0,
            "KREDIT": clean_out,
        }
    )

    return entries, kas_diterima, pph23_amount


# ==============================================================================
# 4. JURNAL AKRUAL OTOMATIS SAAT DOKUMEN TERBIT
# ==============================================================================

def create_document_accrual_journal(doc_row: dict | pd.Series) -> bool:
    """
    Membuat jurnal akrual otomatis saat dokumen terbit:
    - Quotation: diabaikan (return False).
    - Invoice / DP / Pelunasan: Debit 120 (Piutang Usaha), Kredit 410 (Pendapatan) & Kredit 220 (PPN Keluaran).
    - Purchase Order (PO): Debit 500 (HPP) & Debit 140 (PPN Masukan), Kredit 210 (Utang Usaha).
    """
    if doc_row is None:
        return False

    jenis = str(doc_row.get("Jenis") or "").strip()
    jenis_lower = jenis.lower()

    # Abaikan Quotation
    if "quo" in jenis_lower or "penawaran" in jenis_lower:
        return False

    doc_id = str(doc_row.get("id_transaksi") or "").strip()
    tanggal = str(doc_row.get("tanggal") or datetime.now().strftime("%Y-%m-%d")).strip()
    total = safe_float(doc_row.get("Total"), 0.0)
    subtotal = safe_float(doc_row.get("Jumlah_Subtotal"), 0.0)
    pajak = safe_float(doc_row.get("Pajak"), 0.0)

    if subtotal <= 0 and total > 0:
        if pajak > 0 and total > pajak:
            subtotal = round(total - pajak, 2)
        else:
            subtotal = round(total, 2)

    if total <= 0 and subtotal > 0:
        total = round(subtotal + pajak, 2)

    if total <= 0:
        return False

    entries: list[dict] = []
    no_ref = ""

    is_po = ("po" in jenis_lower or "purchase order" in jenis_lower or "pesanan pembelian" in jenis_lower)
    is_sales_doc = any(k in jenis_lower for k in ("invoice", "inv", "nota", "dp", "down payment", "pelunasan", "tagihan"))

    if is_po:
        no_ref = f"JRN-{doc_id.replace('/', '-')}-ACCR-PO" if doc_id else f"JRN-PO-{tanggal}"
        ppn_masukan = round(pajak, 2) if pajak > 0 else round(max(0.0, total - subtotal), 2)
        hpp_amount = round(max(0.0, total - ppn_masukan), 2)

        if hpp_amount > 0:
            entries.append(
                {
                    "No_Akun": "500",
                    "Nama_Akun": "Harga Pokok Penjualan (HPP)",
                    "DEBIT": hpp_amount,
                    "KREDIT": 0.0,
                }
            )
        if ppn_masukan > 0:
            entries.append(
                {
                    "No_Akun": "140",
                    "Nama_Akun": "PPN Masukan",
                    "DEBIT": ppn_masukan,
                    "KREDIT": 0.0,
                }
            )
        entries.append(
            {
                "No_Akun": "210",
                "Nama_Akun": "Utang Usaha",
                "DEBIT": 0.0,
                "KREDIT": round(total, 2),
            }
        )
    elif is_sales_doc:
        no_ref = f"JRN-{doc_id.replace('/', '-')}-ACCR-INV" if doc_id else f"JRN-INV-{tanggal}"
        ppn_keluaran = round(pajak, 2) if pajak > 0 else round(max(0.0, total - subtotal), 2)
        pendapatan = round(max(0.0, total - ppn_keluaran), 2)

        entries.append(
            {
                "No_Akun": "120",
                "Nama_Akun": "Piutang Usaha",
                "DEBIT": round(total, 2),
                "KREDIT": 0.0,
            }
        )
        if pendapatan > 0:
            entries.append(
                {
                    "No_Akun": "410",
                    "Nama_Akun": "Pendapatan Usaha / Penjualan",
                    "DEBIT": 0.0,
                    "KREDIT": pendapatan,
                }
            )
        if ppn_keluaran > 0:
            entries.append(
                {
                    "No_Akun": "220",
                    "Nama_Akun": "PPN Keluaran",
                    "DEBIT": 0.0,
                    "KREDIT": ppn_keluaran,
                }
            )
    else:
        return False

    return append_journal_entry(
        tanggal=tanggal,
        no_ref=no_ref,
        entries=entries,
        id_transaksi=doc_id,
        penerima_komisi="-",
    )


# ==============================================================================
# 5. LOG HISTORI TERMIN / PEMBAYARAN PARSIAL
# ==============================================================================

def append_partial_description(
    old_desc,
    nominal_bayar,
    persen_bayar=None,
    tanggal_bayar: str | None = None,
    sisa_tagihan=None,
    id_transaksi: str | None = None,
) -> str:
    """
    Mencatat log histori termin/pembayaran parsial pada Deskripsi_Status
    (dan secara opsional menyimpannya ke tabel transaksi jika id_transaksi diberikan).
    """
    existing = "" if old_desc is None or pd.isna(old_desc) else str(old_desc).strip()
    if existing in {"", "-", "nan", "None"}:
        existing = ""

    tgl_str = (tanggal_bayar or datetime.now().strftime("%Y-%m-%d")).strip()
    nom_val = safe_float(nominal_bayar, 0.0)
    nom_fmt = format_rupiah(nom_val)

    pct_part = ""
    if persen_bayar is not None and str(persen_bayar).strip() != "":
        pct_val = safe_float(persen_bayar, 0.0)
        if pct_val > 0:
            pct_part = f" ({pct_val:g}%)"

    sisa_part = ""
    if sisa_tagihan is not None and str(sisa_tagihan).strip() != "":
        sisa_val = max(0.0, safe_float(sisa_tagihan, 0.0))
        sisa_part = f" | Sisa: {format_rupiah(sisa_val)}"

    entry_line = f"[{tgl_str}] Termin/Bayar {nom_fmt}{pct_part}{sisa_part}"

    if entry_line in existing:
        updated_text = existing or entry_line
    else:
        updated_text = f"{existing}\n{entry_line}".strip() if existing else entry_line

    if id_transaksi:
        try:
            update_rows("transaksi", "id_transaksi", str(id_transaksi).strip(), {"Deskripsi_Status": updated_text})
        except Exception:
            pass

    return updated_text