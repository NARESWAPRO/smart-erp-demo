import base64
import io
import json
import os
import re
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

from accounting import (
    append_partial_description,
    build_invoice_settlement_entries,
    clean_account_number,
    create_document_accrual_journal,
    format_rupiah,
    generate_transaction_number,
    generate_unique_code,
    get_outstanding_amount,
    get_payable_outstanding_amount,
    is_services_category,
    safe_float,
    transaction_id_matches,
)
from database import (
    _hash_password,
    append_journal_entry,
    delete_rows,
    export_to_excel_bytes,
    get_company_profile,
    import_from_excel,
    init_database,
    insert_row,
    is_demo_mode,
    is_duplicate_transaction,
    load_table,
    replace_table,
    run_auto_backup,
    seed_demo_data,
    update_company_profile,
    update_rows,
    verify_login,
)
from pdf_engine import generate_pdf

UPLOAD_DIR = "archives"
os.makedirs(UPLOAD_DIR, exist_ok=True)

init_database()
run_auto_backup()

_profile = get_company_profile() or {}
_nama_pt = str(_profile.get("nama_pt") or "PT. Nareswa Procura Utama").strip()
_tagline = str(_profile.get("tagline") or "The Power Solution & Premium Service").strip()
_logo_path = str(_profile.get("logo_path") or "").strip()
_ppn_persen = safe_float(_profile.get("ppn_persen"), 11.0)
_pph23_persen = safe_float(_profile.get("pph23_persen"), 2.0)
_raw_color = str(_profile.get("primary_color") or "#B91C1C").strip()
_primary_color = _raw_color if re.match(r"^#[0-9A-Fa-f]{6}$", _raw_color) else "#B91C1C"


def _hex_to_rgb_tuple(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _darken_hex(hex_color: str, factor: float = 0.82) -> str:
    r, g, b = _hex_to_rgb_tuple(hex_color)
    return f"#{max(0, int(r * factor)):02x}{max(0, int(g * factor)):02x}{max(0, int(b * factor)):02x}"


def _inject_dynamic_theme_css(primary_hex: str) -> None:
    """Menyuntikkan CSS dinamis berdasarkan primary_color dari company_profile."""
    r, g, b = _hex_to_rgb_tuple(primary_hex)
    hover_hex = _darken_hex(primary_hex, 0.82)
    st.markdown(
        f"""
        <style>
            :root {{
                --erp-primary: {primary_hex};
                --erp-primary-hover: {hover_hex};
                --erp-primary-soft: rgba({r}, {g}, {b}, 0.10);
            }}

            button[kind="primary"],
            div.stButton > button[kind="primary"],
            div.stFormSubmitButton > button[kind="primary"],
            div.stDownloadButton > button[kind="primary"] {{
                background-color: {primary_hex} !important;
                border-color: {primary_hex} !important;
                color: #ffffff !important;
            }}

            button[kind="primary"]:hover,
            div.stButton > button[kind="primary"]:hover,
            div.stFormSubmitButton > button[kind="primary"]:hover,
            div.stDownloadButton > button[kind="primary"]:hover {{
                background-color: {hover_hex} !important;
                border-color: {hover_hex} !important;
                color: #ffffff !important;
            }}

            h1, h2 {{
                border-bottom: 2px solid {primary_hex};
                padding-bottom: 4px;
            }}

            hr {{
                border-top: 1px solid rgba({r}, {g}, {b}, 0.35) !important;
            }}

            [data-testid="stMetricValue"] {{
                color: {primary_hex};
            }}

            .stTabs [aria-selected="true"] {{
                color: {primary_hex} !important;
                border-bottom-color: {primary_hex} !important;
            }}
        </style>
        """,
        unsafe_allow_html=True,
    )


st.set_page_config(
    page_title=f"{_nama_pt} - ERP System",
    page_icon=_logo_path if (_logo_path and os.path.isfile(_logo_path)) else "📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

_inject_dynamic_theme_css(_primary_color)


# ==============================================================================
# FLASH MESSAGE, DEMO PANEL & SESSION HELPERS
# ==============================================================================

def set_flash(kind: str, message: str, toast: bool = True) -> None:
    """Menyimpan flash message persisten lintas rerun dan menampilkan toast bila diminta."""
    st.session_state["_flash_msg"] = {"kind": kind, "message": str(message)}
    if toast:
        try:
            st.toast(str(message))
        except Exception:
            pass


def render_flash() -> None:
    """Menampilkan flash message yang tersimpan lalu membersihkannya."""
    msg_obj = st.session_state.pop("_flash_msg", None)
    if not msg_obj:
        return
    kind = msg_obj.get("kind", "info")
    text = msg_obj.get("message", "")
    if kind == "success":
        st.success(text)
    elif kind == "warning":
        st.warning(text)
    elif kind == "error":
        st.error(text)
    else:
        st.info(text)


def _safe_load(table_name: str) -> pd.DataFrame:
    try:
        return load_table(table_name)
    except Exception as exc:
        st.error(f"Gagal memuat tabel `{table_name}`: {exc}")
        return pd.DataFrame()


def _reset_demo_database_tables() -> None:
    """Membersihkan tabel transaksi, journal, rekanan, master_item, komisi lalu mengisi seed_demo_data()."""
    for tbl in ("transaksi", "journal", "rekanan", "master_item", "komisi"):
        replace_table(tbl, pd.DataFrame())
    seed_demo_data()


def render_demo_customization_panel(scope_key: str, expanded: bool = False) -> None:
    """
    Menampilkan kotak ekspander '🎨 Siapkan Demo dengan Identitas Perusahaan Anda'
    hanya ketika is_demo_mode() bernilai True.
    """
    if not is_demo_mode():
        return

    prof_curr = get_company_profile() or {}
    curr_nama = str(prof_curr.get("nama_pt") or "PT. Nusantara Solusi Teknik")
    curr_inisial = str(prof_curr.get("inisial_pt") or "NST")
    raw_c = str(prof_curr.get("primary_color") or "#B91C1C").strip()
    curr_color = raw_c if re.match(r"^#[0-9A-Fa-f]{6}$", raw_c) else "#B91C1C"
    curr_logo = str(prof_curr.get("logo_path") or "")

    with st.expander("🎨 Siapkan Demo dengan Identitas Perusahaan Anda", expanded=expanded):
        st.caption("Mode White-Label Pitching aktif — sesuaikan identitas perusahaan, warna tema, dan data contoh secara instan.")

        c1, c2 = st.columns([2.2, 1.0])
        with c1:
            demo_nama_pt = st.text_input(
                "Nama Perusahaan",
                value=curr_nama,
                key=f"demo_nama_pt_{scope_key}",
            )
        with c2:
            demo_inisial_pt = st.text_input(
                "Inisial PT",
                value=curr_inisial,
                max_chars=10,
                key=f"demo_inisial_pt_{scope_key}",
            )

        c3, c4 = st.columns([1.0, 2.2])
        with c3:
            demo_warna = st.color_picker(
                "Color Picker Warna Dominan",
                value=curr_color,
                key=f"demo_color_{scope_key}",
            )
        with c4:
            demo_logo_up = st.file_uploader(
                "Upload Logo (PNG/JPG)",
                type=["png", "jpg", "jpeg"],
                key=f"demo_logo_{scope_key}",
            )

        b_col1, b_col2 = st.columns(2)
        with b_col1:
            if st.button(
                "🚀 Terapkan Identitas & Isi Data Contoh",
                type="primary",
                use_container_width=True,
                key=f"btn_apply_demo_{scope_key}",
            ):
                df_trx_now = _safe_load("transaksi")
                if df_trx_now is None or df_trx_now.empty:
                    seed_demo_data()

                logo_final_path = curr_logo
                if demo_logo_up is not None:
                    assets_dir = Path("assets")
                    assets_dir.mkdir(parents=True, exist_ok=True)
                    ext_l = Path(demo_logo_up.name).suffix.lower() or ".png"
                    target_logo = assets_dir / f"demo_logo_{scope_key}{ext_l}"
                    with open(target_logo, "wb") as f_out:
                        f_out.write(demo_logo_up.getbuffer())
                    logo_final_path = str(target_logo)

                nama_bersih = demo_nama_pt.strip() or curr_nama
                inisial_bersih = demo_inisial_pt.strip().upper() or curr_inisial
                atas_nama_bersih = nama_bersih.replace(".", "").strip()

                update_company_profile(
                    {
                        "nama_pt": nama_bersih,
                        "inisial_pt": inisial_bersih,
                        "bank_atas_nama": atas_nama_bersih,
                        "primary_color": demo_warna,
                        "logo_path": logo_final_path,
                    }
                )
                set_flash("success", f"Identitas demo '{nama_bersih}' ({inisial_bersih}) & data contoh diterapkan!")
                st.rerun()

        with b_col2:
            if st.button(
                "🔄 Reset Database Demo",
                use_container_width=True,
                key=f"btn_reset_demo_{scope_key}",
            ):
                _reset_demo_database_tables()
                set_flash("success", "Database demo berhasil direset dan diisi ulang dengan data contoh.")
                st.rerun()


def _parse_items_df(items_json_str) -> list[dict]:
    if not items_json_str or str(items_json_str).strip() in {"", "nan", "None"}:
        return []
    if isinstance(items_json_str, list):
        return [x for x in items_json_str if isinstance(x, dict)]
    try:
        parsed = json.loads(str(items_json_str))
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
    except Exception:
        pass
    return []


def _format_items_json(items: list[dict]) -> str:
    clean_items = []
    for it in items:
        nama = str(it.get("Nama_Item") or it.get("nama_item") or "").strip()
        ket = str(it.get("Keterangan") or it.get("keterangan") or "").strip()
        sat = str(it.get("Satuan") or it.get("satuan") or "Unit").strip() or "Unit"
        qty = safe_float(it.get("Qty") if it.get("Qty") is not None else it.get("qty"), 0.0)
        harga = safe_float(
            it.get("Harga_Satuan") if it.get("Harga_Satuan") is not None else it.get("harga_satuan"),
            0.0,
        )
        sub_raw = it.get("Subtotal") if it.get("Subtotal") is not None else it.get("subtotal")
        sub = safe_float(sub_raw, qty * harga) if sub_raw is not None else (qty * harga)
        if nama or sub > 0 or harga > 0:
            clean_items.append(
                {
                    "Nama_Item": nama,
                    "Keterangan": ket,
                    "Satuan": sat,
                    "Qty": qty,
                    "Harga_Satuan": harga,
                    "Subtotal": round(sub, 2),
                }
            )
    return json.dumps(clean_items, ensure_ascii=False)


def _sync_master_items(items: list[dict], tanggal_str: str) -> None:
    """Memperbarui atau menambahkan item ke master_item bila harga/item baru."""
    if not items:
        return
    df_master = _safe_load("master_item")
    for it in items:
        nama = str(it.get("Nama_Item") or it.get("nama_item") or "").strip()
        sat = str(it.get("Satuan") or it.get("satuan") or "Unit").strip() or "Unit"
        harga = safe_float(
            it.get("Harga_Satuan") if it.get("Harga_Satuan") is not None else it.get("harga_satuan"),
            0.0,
        )
        ket = str(it.get("Keterangan") or it.get("keterangan") or "").strip()
        if not nama or harga <= 0:
            continue

        already_exists = False
        if df_master is not None and not df_master.empty and "Nama_Item" in df_master.columns:
            matched = df_master[
                df_master["Nama_Item"].astype(str).str.strip().str.lower() == nama.lower()
            ]
            if not matched.empty:
                for _, mrow in matched.iterrows():
                    if abs(safe_float(mrow.get("Harga_Satuan"), 0.0) - harga) < 0.01:
                        already_exists = True
                        break

        if not already_exists:
            insert_row(
                "master_item",
                {
                    "Nama_Item": nama,
                    "Satuan": sat,
                    "Harga_Satuan": round(harga, 2),
                    "Tipe_Harga": "Auto-Sync",
                    "Berlaku_Per_Tanggal": tanggal_str or datetime.now().strftime("%Y-%m-%d"),
                    "Keterangan": ket or "Otomatis dari transaksi",
                },
            )


def _compute_account_balances(df_journal: pd.DataFrame, df_coa: pd.DataFrame) -> dict[str, float]:
    """Menghitung saldo per akun COA berdasarkan saldo normal."""
    normal_map: dict[str, str] = {}
    if df_coa is not None and not df_coa.empty:
        for _, r in df_coa.iterrows():
            acc = clean_account_number(r.get("No_Akun"))
            if acc:
                normal_map[acc] = str(r.get("Normal") or "Debit").strip().lower()

    debit_sum: dict[str, float] = {}
    credit_sum: dict[str, float] = {}
    if df_journal is not None and not df_journal.empty:
        for _, r in df_journal.iterrows():
            acc = clean_account_number(r.get("No_Akun"))
            if not acc:
                continue
            d_val = safe_float(r.get("DEBIT"), 0.0)
            k_val = safe_float(r.get("KREDIT"), 0.0)
            debit_sum[acc] = debit_sum.get(acc, 0.0) + d_val
            credit_sum[acc] = credit_sum.get(acc, 0.0) + k_val

    all_accs = set(normal_map.keys()) | set(debit_sum.keys()) | set(credit_sum.keys())
    balances: dict[str, float] = {}
    for acc in all_accs:
        d_tot = debit_sum.get(acc, 0.0)
        k_tot = credit_sum.get(acc, 0.0)
        norm = normal_map.get(acc, "debit")
        if norm == "kredit":
            balances[acc] = round(k_tot - d_tot, 2)
        else:
            balances[acc] = round(d_tot - k_tot, 2)
    return balances


def _delete_journal_for_doc(doc_id: str) -> int:
    """Menghapus entri jurnal yang berelasi dengan doc_id."""
    if not doc_id:
        return 0
    df_j = _safe_load("journal")
    if df_j is None or df_j.empty or "id" not in df_j.columns:
        return 0
    matched_ids = []
    for _, r in df_j.iterrows():
        if transaction_id_matches(r.get("ID_Transaksi"), doc_id):
            matched_ids.append(int(r["id"]))
    deleted = 0
    for jid in matched_ids:
        deleted += delete_rows("journal", "id", jid)
    return deleted


def _record_piutang_payment(
    trx_row: dict | pd.Series,
    nominal_bayar: float,
    tanggal_bayar: str,
    df_transaksi: pd.DataFrame,
    df_journal: pd.DataFrame,
) -> tuple[bool, str]:
    """Mencatat pembayaran piutang (parsial atau lunas), memperbarui status & histori, serta menjurnal."""
    doc_id = str(trx_row.get("id_transaksi") or "").strip()
    total_doc = safe_float(trx_row.get("Total"), 0.0)
    outstanding = get_outstanding_amount(trx_row, df_journal)
    bayar = round(safe_float(nominal_bayar, 0.0), 2)

    if bayar <= 0:
        return False, "Nominal pembayaran harus lebih besar dari Rp 0."
    if outstanding <= 0:
        return False, f"Dokumen {doc_id} sudah lunas (sisa piutang Rp 0)."
    if bayar > outstanding + 1.0:
        return False, f"Nominal pembayaran ({format_rupiah(bayar)}) melebihi sisa piutang ({format_rupiah(outstanding)})."

    is_full_settlement = abs(bayar - outstanding) <= 1.0 or bayar >= outstanding
    actual_bayar = outstanding if is_full_settlement else bayar
    sisa_baru = 0.0 if is_full_settlement else round(max(0.0, outstanding - actual_bayar), 2)
    pct_bayar = (actual_bayar / total_doc * 100.0) if total_doc > 0 else 0.0

    tgl_clean = str(tanggal_bayar or datetime.now().strftime("%Y-%m-%d")).strip()
    ref_suffix = "SETTLE" if is_full_settlement else f"PART-{datetime.now().strftime('%H%M%S')}"
    no_ref = f"JRN-{doc_id.replace('/', '-')}-{ref_suffix}"

    if is_full_settlement:
        entries, kas_diterima, pph23_amt = build_invoice_settlement_entries(trx_row, df_transaksi, actual_bayar)
    else:
        entries = [
            {"No_Akun": "112", "Nama_Akun": "Bank BCA", "DEBIT": actual_bayar, "KREDIT": 0.0},
            {"No_Akun": "120", "Nama_Akun": "Piutang Usaha", "DEBIT": 0.0, "KREDIT": actual_bayar},
        ]
        kas_diterima = actual_bayar
        pph23_amt = 0.0

    ok_jrn = append_journal_entry(
        tanggal=tgl_clean,
        no_ref=no_ref,
        entries=entries,
        id_transaksi=doc_id,
        penerima_komisi="-",
    )

    desc_baru = append_partial_description(
        old_desc=trx_row.get("Deskripsi_Status"),
        nominal_bayar=actual_bayar,
        persen_bayar=pct_bayar,
        tanggal_bayar=tgl_clean,
        sisa_tagihan=sisa_baru,
        id_transaksi=None,
    )

    update_payload = {
        "Status_Pembayaran": "Paid" if is_full_settlement else "Partial",
        "Tanggal_Payment": tgl_clean,
        "Deskripsi_Status": desc_baru,
        "Status": "Paid" if is_full_settlement else (str(trx_row.get("Status") or "Partial")),
    }
    update_rows("transaksi", "id_transaksi", doc_id, update_payload)

    extra_info = f" (PPh 23: {format_rupiah(pph23_amt)}, Kas 112: {format_rupiah(kas_diterima)})" if pph23_amt > 0 else ""
    jrn_note = "Jurnal tersimpan." if ok_jrn else "Jurnal identik sudah ada / dilewati."
    return True, f"Pembayaran {format_rupiah(actual_bayar)} untuk {doc_id} tercatat{extra_info}. Sisa: {format_rupiah(sisa_baru)}. {jrn_note}"


def _record_po_payment(
    po_row: dict | pd.Series,
    nominal_bayar: float,
    tanggal_bayar: str,
    df_journal: pd.DataFrame,
) -> tuple[bool, str]:
    """Mencatat pembayaran utang PO (termasuk PPh 23 jika kategori Jasa & lunas)."""
    doc_id = str(po_row.get("id_transaksi") or "").strip()
    total_doc = safe_float(po_row.get("Total"), 0.0)
    subtotal_doc = safe_float(po_row.get("Jumlah_Subtotal"), 0.0) or total_doc
    outstanding = get_payable_outstanding_amount(po_row, df_journal)
    bayar = round(safe_float(nominal_bayar, 0.0), 2)

    if bayar <= 0:
        return False, "Nominal pembayaran PO harus lebih besar dari Rp 0."
    if outstanding <= 0:
        return False, f"PO {doc_id} sudah lunas (sisa utang Rp 0)."
    if bayar > outstanding + 1.0:
        return False, f"Nominal pembayaran ({format_rupiah(bayar)}) melebihi sisa utang PO ({format_rupiah(outstanding)})."

    is_full = abs(bayar - outstanding) <= 1.0 or bayar >= outstanding
    actual_bayar = outstanding if is_full else bayar
    sisa_baru = 0.0 if is_full else round(max(0.0, outstanding - actual_bayar), 2)
    pct_bayar = (actual_bayar / total_doc * 100.0) if total_doc > 0 else 0.0

    tgl_clean = str(tanggal_bayar or datetime.now().strftime("%Y-%m-%d")).strip()
    no_ref = f"JRN-{doc_id.replace('/', '-')}-PAY-{datetime.now().strftime('%Y%m%d%H%M%S')}"

    is_jasa = is_services_category(po_row.get("Kategori_Transaksi"))
    pph23_amt = round(subtotal_doc * (_pph23_persen / 100.0), 2) if (is_jasa and is_full and _pph23_persen > 0) else 0.0
    kas_keluar = round(max(0.0, actual_bayar - pph23_amt), 2)

    entries = [
        {"No_Akun": "210", "Nama_Akun": "Utang Usaha", "DEBIT": actual_bayar, "KREDIT": 0.0},
    ]
    if pph23_amt > 0:
        entries.append({"No_Akun": "260", "Nama_Akun": "Utang PPh 23", "DEBIT": 0.0, "KREDIT": pph23_amt})
    if kas_keluar > 0:
        entries.append({"No_Akun": "112", "Nama_Akun": "Bank BCA", "DEBIT": 0.0, "KREDIT": kas_keluar})

    ok_jrn = append_journal_entry(
        tanggal=tgl_clean,
        no_ref=no_ref,
        entries=entries,
        id_transaksi=doc_id,
        penerima_komisi="-",
    )

    desc_baru = append_partial_description(
        old_desc=po_row.get("Deskripsi_Status"),
        nominal_bayar=actual_bayar,
        persen_bayar=pct_bayar,
        tanggal_bayar=tgl_clean,
        sisa_tagihan=sisa_baru,
        id_transaksi=None,
    )

    update_rows(
        "transaksi",
        "id_transaksi",
        doc_id,
        {
            "Status_Pembayaran": "Paid" if is_full else "Partial",
            "Tanggal_Payment": tgl_clean,
            "Deskripsi_Status": desc_baru,
            "Status": "Paid" if is_full else (str(po_row.get("Status") or "Partial")),
        },
    )

    pph_note = f" (PPh 23: {format_rupiah(pph23_amt)}, Kas 112: {format_rupiah(kas_keluar)})" if pph23_amt > 0 else ""
    jrn_note = "Jurnal tersimpan." if ok_jrn else "Jurnal identik sudah ada / dilewati."
    return True, f"Pembayaran PO {format_rupiah(actual_bayar)} untuk {doc_id} berhasil{pph_note}. Sisa: {format_rupiah(sisa_baru)}. {jrn_note}"


def _create_transaction_record(
    jenis: str,
    nama_rekanan: str,
    tanggal: str,
    items: list[dict],
    pakai_ppn: bool = True,
    kategori_transaksi: str = "Goods",
    status_dokumen: str = "Issued",
    status_pembayaran: str = "Unpaid",
    deskripsi: str = "",
    ref_quo: str = "-",
    kode_rekanan: str = "",
    attn: str = "",
    telepon: str = "",
    alamat: str = "",
    alasan_reject: str = "",
    estimasi_datang: str = "",
    custom_id: str | None = None,
    custom_subtotal: float | None = None,
    custom_total: float | None = None,
    sync_master: bool = True,
) -> tuple[bool, str, str]:
    """Membuat dokumen transaksi baru dengan proteksi anti-duplikasi & jurnal akrual otomatis."""
    df_trx = _safe_load("transaksi")
    tgl_clean = str(tanggal or datetime.now().strftime("%Y-%m-%d")).strip()
    items_json = _format_items_json(items)
    items_sum = round(
        sum(
            safe_float(i.get("Subtotal") if i.get("Subtotal") is not None else i.get("subtotal"), 0.0)
            for i in items
        ),
        2,
    )

    if custom_subtotal is not None and custom_subtotal > 0:
        subtotal = round(safe_float(custom_subtotal, 0.0), 2)
    else:
        subtotal = items_sum

    pajak = round(subtotal * (_ppn_persen / 100.0), 2) if (pakai_ppn and subtotal > 0) else 0.0
    if custom_total is not None and custom_total > 0:
        total = round(safe_float(custom_total, 0.0), 2)
        if pajak == 0.0 and pakai_ppn and total > subtotal and subtotal > 0:
            pajak = round(total - subtotal, 2)
    else:
        total = round(subtotal + pajak, 2)

    if is_duplicate_transaction(jenis, nama_rekanan, tgl_clean, total, items_json):
        return False, "Transaksi identik terdeteksi sudah ada (dicegah agar tidak duplikat).", ""

    doc_id = (custom_id or "").strip() or generate_transaction_number(df_trx, jenis, nama_rekanan)

    if not kode_rekanan or not attn or not telepon or not alamat:
        df_rek = _safe_load("rekanan")
        if df_rek is not None and not df_rek.empty and "Nama_Rekanan" in df_rek.columns:
            m_rek = df_rek[
                df_rek["Nama_Rekanan"].astype(str).str.strip().str.lower() == str(nama_rekanan).strip().lower()
            ]
            if not m_rek.empty:
                r0 = m_rek.iloc[0]
                kode_rekanan = kode_rekanan or str(r0.get("Kode_Rekanan") or "")
                attn = attn or str(r0.get("Attn") or "")
                telepon = telepon or str(r0.get("Telepon") or "")
                alamat = alamat or str(r0.get("Alamat") or "")

    row_payload = {
        "id_transaksi": doc_id,
        "tanggal": tgl_clean,
        "Jenis": jenis,
        "nama_rekanan": nama_rekanan,
        "Total": total,
        "Status": status_dokumen,
        "Deskripsi": deskripsi or f"{jenis} - {nama_rekanan}",
        "Ref_Quotation_Terkait": ref_quo or "-",
        "Status_Pembayaran": status_pembayaran,
        "Kategori_Transaksi": kategori_transaksi,
        "Kode_Rekanan": kode_rekanan,
        "Jumlah_Subtotal": subtotal,
        "Pajak": pajak,
        "Items_Json": items_json,
        "Alasan_Reject": alasan_reject,
        "Tanggal_Payment": "",
        "Deskripsi_Status": f"[{tgl_clean}] Dibuat ({status_dokumen} / {status_pembayaran})",
        "Estimasi_Datang": str(estimasi_datang or "").strip(),
        "Status_Pengiriman": "Pending",
        "Attn": attn,
        "Telepon": telepon,
        "Alamat": alamat,
    }

    insert_row("transaksi", row_payload)
    if sync_master and items:
        _sync_master_items(items, tgl_clean)

    jrn_created = create_document_accrual_journal(row_payload)
    jrn_msg = (
        " Jurnal akrual otomatis tercatat."
        if jrn_created
        else (" (Quotation: tanpa jurnal akrual)." if "quo" in jenis.lower() else "")
    )
    return True, f"Dokumen {doc_id} ({format_rupiah(total)}) berhasil disimpan.{jrn_msg}", doc_id


# ==============================================================================
# SISTEM LOGIN
# ==============================================================================

if "user" not in st.session_state:
    st.session_state["user"] = None

if st.session_state["user"] is None:
    saved_u = st.query_params.get("u", "")
    if saved_u:
        df_u_check = _safe_load("users")
        if df_u_check is not None and not df_u_check.empty and "username" in df_u_check.columns:
            m_u = df_u_check[
                (df_u_check["username"].astype(str) == str(saved_u))
                & (df_u_check["is_active"].astype(int) == 1)
            ]
            if not m_u.empty:
                st.session_state["user"] = dict(m_u.iloc[0])

if not st.session_state["user"]:
    col_l, col_m, col_r = st.columns([1, 1.35, 1])
    with col_m:
        st.markdown("### 🔐 Login Sistem ERP")
        if _logo_path and os.path.isfile(_logo_path):
            st.image(_logo_path, width=140)
        st.markdown(f"**{_nama_pt}**  \n*{_tagline}*")
        st.divider()
        render_flash()
        with st.form("login_form", clear_on_submit=False):
            u_in = st.text_input("Username", placeholder="Masukkan username")
            p_in = st.text_input("Password", type="password", placeholder="Masukkan password")
            submitted_login = st.form_submit_button("Masuk ke Sistem", type="primary", use_container_width=True)
            if submitted_login:
                user_data = verify_login(u_in, p_in)
                if user_data:
                    st.session_state["user"] = user_data
                    st.query_params["u"] = str(user_data.get("username") or "")
                    set_flash("success", f"Selamat datang, {user_data.get('full_name')} ({user_data.get('role')})!")
                    st.rerun()
                else:
                    set_flash("error", "Username atau password salah, atau akun tidak aktif.", toast=False)
                    st.rerun()

        if is_demo_mode():
            st.write("")
            if st.button(
                "⚡ Masuk Demo Cepat (Tanpa Ketik Password)",
                type="primary",
                use_container_width=True,
                key="btn_quick_demo_login",
            ):
                df_trx_check = _safe_load("transaksi")
                if df_trx_check is None or df_trx_check.empty:
                    seed_demo_data()
                df_u_demo = _safe_load("users")
                if df_u_demo is not None and not df_u_demo.empty:
                    owner_rows = df_u_demo[df_u_demo["role"].astype(str).str.lower() == "owner"]
                    picked_demo_user = dict(owner_rows.iloc[0] if not owner_rows.empty else df_u_demo.iloc[0])
                else:
                    picked_demo_user = {"id": 1, "username": "demo_owner", "full_name": "Demo Owner", "role": "Owner", "is_active": 1}
                st.session_state["user"] = picked_demo_user
                st.query_params["u"] = str(picked_demo_user.get("username") or "owner_npu")
                set_flash("success", "Berhasil masuk ke Mode Demo!")
                st.rerun()
            render_demo_customization_panel(scope_key="login", expanded=False)
    st.stop()


# ==============================================================================
# SIDEBAR & NAVIGASI BERDASARKAN ROLE
# ==============================================================================

current_user = st.session_state["user"]
user_role = str(current_user.get("role") or "Admin").strip()
is_owner = user_role.lower() == "owner"

with st.sidebar:
    if _logo_path and os.path.isfile(_logo_path):
        st.image(_logo_path, use_container_width=True)
    st.markdown(f"### {_nama_pt}")
    if _tagline:
        st.caption(_tagline)
    st.markdown(f"**User:** {current_user.get('full_name')} (`{user_role}`)")
    st.caption(f"PPN: {_ppn_persen:g}% | PPh 23: {_pph23_persen:g}%")

    menu_options = [
        "1. Dashboard",
        "2. Rekanan & Master Item",
        "3. Input Transaksi",
        "4. Jurnal & Buku Besar",
        "5. Komisi & Proyek",
        "6. Arsip Dokumen",
    ]
    if is_owner:
        menu_options.append("7. Pengaturan & Database")

    if "active_menu" not in st.session_state or st.session_state["active_menu"] not in menu_options:
        st.session_state["active_menu"] = menu_options[0]

    selected_menu = st.radio(
        "Navigasi Modul",
        menu_options,
        index=menu_options.index(st.session_state["active_menu"]),
        key="nav_radio",
    )
    st.session_state["active_menu"] = selected_menu

    st.divider()
    if st.button("🚪 Logout", use_container_width=True):
        st.session_state["user"] = None
        st.query_params.clear()
        set_flash("info", "Anda telah keluar dari sesi ERP.")
        st.rerun()

render_flash()
active_page = st.session_state["active_menu"]


# ==============================================================================
# MODUL 1: DASHBOARD
# ==============================================================================

if active_page == "1. Dashboard":
    st.title("📊 Dashboard Operasional & Keuangan")
    st.caption(f"{_nama_pt} — Ringkasan Kas, Piutang, Utang, Kinerja Berjalan, dan Tindakan Prioritas")

    df_trx = _safe_load("transaksi")
    df_jrn = _safe_load("journal")
    df_coa = _safe_load("coa")

    balances = _compute_account_balances(df_jrn, df_coa)
    kas_110 = balances.get("110", 0.0)
    bank_112 = balances.get("112", 0.0)
    piutang_120 = balances.get("120", 0.0)
    utang_210 = balances.get("210", 0.0)

    mutasi_akun_dash: dict[str, dict[str, float]] = {}
    if df_jrn is not None and not df_jrn.empty:
        for _, jr in df_jrn.iterrows():
            kd_ak = clean_account_number(jr.get("No_Akun"))
            if not kd_ak:
                continue
            if kd_ak not in mutasi_akun_dash:
                mutasi_akun_dash[kd_ak] = {"DEBIT": 0.0, "KREDIT": 0.0}
            mutasi_akun_dash[kd_ak]["DEBIT"] += safe_float(jr.get("DEBIT"), 0.0)
            mutasi_akun_dash[kd_ak]["KREDIT"] += safe_float(jr.get("KREDIT"), 0.0)

    kelompok_coa_map: dict[str, str] = {}
    if df_coa is not None and not df_coa.empty:
        for _, cr in df_coa.iterrows():
            kd_c = clean_account_number(cr.get("No_Akun"))
            if kd_c:
                kelompok_coa_map[kd_c] = str(cr.get("Kelompok") or "").strip().lower()

    all_acc_dash = sorted(set(list(kelompok_coa_map.keys()) + list(mutasi_akun_dash.keys())))
    pendapatan_berjalan = 0.0
    hpp_beban_berjalan = 0.0

    for kd_a in all_acc_dash:
        d_a = mutasi_akun_dash.get(kd_a, {}).get("DEBIT", 0.0)
        k_a = mutasi_akun_dash.get(kd_a, {}).get("KREDIT", 0.0)
        klp_a = kelompok_coa_map.get(kd_a, "")
        if kd_a.startswith("4") or "pendapatan" in klp_a:
            pendapatan_berjalan += round(k_a - d_a, 2)
        elif kd_a.startswith(("5", "6", "7", "8")) or any(w in klp_a for w in ("beban", "biaya", "hpp", "expense")):
            hpp_beban_berjalan += round(d_a - k_a, 2)

    pendapatan_berjalan = round(pendapatan_berjalan, 2)
    hpp_beban_berjalan = round(hpp_beban_berjalan, 2)
    laba_bersih_berjalan = round(pendapatan_berjalan - hpp_beban_berjalan, 2)

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Kas Petty Cash (110)", format_rupiah(kas_110))
    k2.metric("Bank BCA (112)", format_rupiah(bank_112))
    k3.metric("Piutang Usaha (120)", format_rupiah(piutang_120))
    k4.metric("Utang Usaha (210)", format_rupiah(utang_210))

    m2_1, m2_2, m2_3 = st.columns(3)
    m2_1.metric("Pendapatan Berjalan", format_rupiah(pendapatan_berjalan))
    m2_2.metric("Total HPP & Beban Berjalan", format_rupiah(hpp_beban_berjalan))
    m2_3.metric("Laba / Rugi Bersih Berjalan", format_rupiah(laba_bersih_berjalan))

    st.markdown("#### ⚡ Akses Cepat")
    q1, q2, q3, q4 = st.columns(4)
    with q1:
        if st.button("➕ Buat Dokumen Baru", type="primary", use_container_width=True):
            st.session_state["active_menu"] = "3. Input Transaksi"
            st.session_state["mod3_tab_hint"] = "Tab 1"
            st.rerun()
    with q2:
        if st.button("🔄 Alur Hulu-Hilir (3 Alur)", use_container_width=True):
            st.session_state["active_menu"] = "3. Input Transaksi"
            st.session_state["mod3_tab_hint"] = "Tab 3"
            st.rerun()
    with q3:
        if st.button("👥 Tambah Rekanan / Item", use_container_width=True):
            st.session_state["active_menu"] = "2. Rekanan & Master Item"
            st.rerun()
    with q4:
        if st.button("📘 Lihat Jurnal & Buku Besar", use_container_width=True):
            st.session_state["active_menu"] = "4. Jurnal & Buku Besar"
            st.rerun()

    st.divider()

    daftar_piutang_aktif = []
    daftar_po_aktif = []

    if df_trx is not None and not df_trx.empty:
        for _, r_d in df_trx.iterrows():
            jenis_d = str(r_d.get("Jenis") or "").strip().lower()
            st_bayar_d = str(r_d.get("Status_Pembayaran") or "").strip().lower()
            tot_d = safe_float(r_d.get("Total"), 0.0)

            if "po" in jenis_d or "purchase" in jenis_d:
                if st_bayar_d != "paid":
                    sisa_o = get_payable_outstanding_amount(r_d, df_jrn)
                    if sisa_o > 0:
                        daftar_po_aktif.append(
                            {
                                "ID PO": str(r_d.get("id_transaksi") or ""),
                                "Supplier": str(r_d.get("nama_rekanan") or "-"),
                                "Kategori": str(r_d.get("Kategori_Transaksi") or "Goods"),
                                "Total_PO_Num": tot_d,
                                "Sisa_Utang_Num": sisa_o,
                                "Total PO": format_rupiah(tot_d),
                                "Sisa Utang": format_rupiah(sisa_o),
                                "Status": str(r_d.get("Status_Pembayaran") or "Unpaid"),
                            }
                        )
            elif "quo" not in jenis_d and "penawaran" not in jenis_d and "biaya" not in jenis_d and "expense" not in jenis_d:
                if st_bayar_d != "paid":
                    sisa_p = get_outstanding_amount(r_d, df_jrn)
                    if sisa_p > 0:
                        sudah_bayar_p = round(max(0.0, tot_d - sisa_p), 2)
                        daftar_piutang_aktif.append(
                            {
                                "ID Dokumen": str(r_d.get("id_transaksi") or ""),
                                "Customer": str(r_d.get("nama_rekanan") or "-"),
                                "Total_Tagihan_Num": tot_d,
                                "Sudah_Dibayar_Num": sudah_bayar_p,
                                "Sisa_Piutang_Num": sisa_p,
                                "Total Tagihan": format_rupiah(tot_d),
                                "Sudah Dibayar": format_rupiah(sudah_bayar_p),
                                "Sisa Piutang": format_rupiah(sisa_p),
                                "Status": str(r_d.get("Status_Pembayaran") or "Unpaid"),
                            }
                        )

    total_nom_piutang_aktif = round(sum(x["Sisa_Piutang_Num"] for x in daftar_piutang_aktif), 2)
    total_nom_po_aktif = round(sum(x["Sisa_Utang_Num"] for x in daftar_po_aktif), 2)

    st.markdown("### 📈 Ringkasan Kinerja & Tagihan Aktif")
    v_col1, v_col2 = st.columns([1.4, 1.6], gap="large")

    with v_col1:
        st.markdown("##### Perbandingan Kinerja Berjalan")
        df_chart_kinerja = pd.DataFrame(
            {
                "Nominal (Rp)": [pendapatan_berjalan, hpp_beban_berjalan, laba_bersih_berjalan],
            },
            index=["Pendapatan", "HPP & Beban", "Laba Bersih"],
        )
        st.bar_chart(df_chart_kinerja, use_container_width=True)

    with v_col2:
        st.markdown("##### Ringkasan Piutang & Utang PO Aktif")
        df_ringkas_tagihan = pd.DataFrame(
            [
                {
                    "Kategori Tagihan Aktif": "Piutang Customer Berjalan",
                    "Jumlah Dokumen": f"{len(daftar_piutang_aktif)} Dokumen",
                    "Total Nominal Aktif": format_rupiah(total_nom_piutang_aktif),
                },
                {
                    "Kategori Tagihan Aktif": "Utang PO Supplier Berjalan",
                    "Jumlah Dokumen": f"{len(daftar_po_aktif)} Dokumen",
                    "Total Nominal Aktif": format_rupiah(total_nom_po_aktif),
                },
            ]
        )
        st.dataframe(df_ringkas_tagihan, use_container_width=True, hide_index=True)

    tab_ring_piu, tab_ring_po = st.tabs(["📋 Daftar Piutang Berjalan", "📋 Daftar Utang PO Berjalan"])
    with tab_ring_piu:
        if daftar_piutang_aktif:
            df_tbl_piu = pd.DataFrame(daftar_piutang_aktif)[
                ["ID Dokumen", "Customer", "Total Tagihan", "Sudah Dibayar", "Sisa Piutang", "Status"]
            ]
            st.dataframe(df_tbl_piu, use_container_width=True, hide_index=True)
        else:
            st.info("Tidak ada piutang berjalan yang belum lunas.")

    with tab_ring_po:
        if daftar_po_aktif:
            df_tbl_po = pd.DataFrame(daftar_po_aktif)[
                ["ID PO", "Supplier", "Kategori", "Total PO", "Sisa Utang", "Status"]
            ]
            st.dataframe(df_tbl_po, use_container_width=True, hide_index=True)
        else:
            st.info("Tidak ada utang PO berjalan yang belum lunas.")

    st.divider()
    st.markdown("### 🚨 Panel Perlu Ditindaklanjuti")

    with st.expander("💳 Piutang Customer (Unpaid / Partial)", expanded=True):
        piutang_rows = []
        if df_trx is not None and not df_trx.empty:
            for _, r in df_trx.iterrows():
                jenis_l = str(r.get("Jenis") or "").strip().lower()
                if "quo" in jenis_l or "po" in jenis_l or "biaya" in jenis_l or "expense" in jenis_l:
                    continue
                st_bayar = str(r.get("Status_Pembayaran") or "").strip().lower()
                if st_bayar != "paid":
                    sisa = get_outstanding_amount(r, df_jrn)
                    if sisa > 0:
                        piutang_rows.append((r, sisa))

        if not piutang_rows:
            st.info("Tidak ada piutang Unpaid/Partial yang tertunggak.")
        else:
            for idx_p, (r_piu, sisa_piu) in enumerate(piutang_rows):
                pid = str(r_piu.get("id_transaksi") or "")
                pnama = str(r_piu.get("nama_rekanan") or "-")
                ptot = safe_float(r_piu.get("Total"), 0.0)
                st.markdown(f"**{pid}** — {pnama} | Total: `{format_rupiah(ptot)}` | **Sisa Piutang:** `{format_rupiah(sisa_piu)}`")

                mode_key = f"piu_mode_{idx_p}_{pid}"
                pct_key = f"piu_pct_{idx_p}_{pid}"
                nom_key = f"piu_nom_{idx_p}_{pid}"
                tgl_key = f"piu_tgl_{idx_p}_{pid}"

                if pct_key not in st.session_state:
                    st.session_state[pct_key] = 100.0
                if nom_key not in st.session_state:
                    st.session_state[nom_key] = float(round(sisa_piu, 2))

                def _on_pct_change(p_k=pct_key, n_k=nom_key, base_sisa=sisa_piu):
                    pct_v = max(0.0, min(100.0, safe_float(st.session_state.get(p_k), 100.0)))
                    st.session_state[n_k] = float(round(base_sisa * (pct_v / 100.0), 2))

                def _on_nom_change(p_k=pct_key, n_k=nom_key, base_sisa=sisa_piu):
                    nom_v = max(0.0, min(base_sisa, safe_float(st.session_state.get(n_k), base_sisa)))
                    st.session_state[p_k] = float(round((nom_v / base_sisa * 100.0) if base_sisa > 0 else 100.0, 2))

                c_a, c_b, c_c, c_d = st.columns([1.2, 1.5, 1.3, 1.5])
                with c_a:
                    st.radio(
                        "Tipe Bayar",
                        ["Pelunasan (100%)", "Partial / Termin"],
                        key=mode_key,
                        horizontal=True,
                        label_visibility="collapsed",
                    )
                    if st.session_state[mode_key].startswith("Pelunasan"):
                        st.session_state[pct_key] = 100.0
                        st.session_state[nom_key] = float(round(sisa_piu, 2))
                with c_b:
                    st.number_input(
                        "Persentase (%)",
                        min_value=0.0,
                        max_value=100.0,
                        step=5.0,
                        key=pct_key,
                        on_change=_on_pct_change,
                    )
                with c_c:
                    st.number_input(
                        "Nominal Bayar (Rp)",
                        min_value=0.0,
                        max_value=float(round(sisa_piu, 2)),
                        step=10000.0,
                        key=nom_key,
                        on_change=_on_nom_change,
                    )
                with c_d:
                    tgl_bayar = st.date_input("Tanggal Bayar", value=datetime.now().date(), key=tgl_key)
                    if st.button("💰 Proses Bayar Piutang", key=f"btn_piu_{idx_p}_{pid}", type="primary", use_container_width=True):
                        ok, msg = _record_piutang_payment(
                            r_piu,
                            safe_float(st.session_state.get(nom_key), 0.0),
                            tgl_bayar.strftime("%Y-%m-%d"),
                            df_trx,
                            df_jrn,
                        )
                        set_flash("success" if ok else "warning", msg)
                        st.rerun()
                st.markdown("---")

    with st.expander("📦 Utang Purchase Order (Unpaid / Partial)", expanded=True):
        po_rows = []
        if df_trx is not None and not df_trx.empty:
            for _, r in df_trx.iterrows():
                jenis_l = str(r.get("Jenis") or "").strip().lower()
                if "po" in jenis_l or "purchase" in jenis_l:
                    st_bayar = str(r.get("Status_Pembayaran") or "").strip().lower()
                    if st_bayar != "paid":
                        sisa_po = get_payable_outstanding_amount(r, df_jrn)
                        if sisa_po > 0:
                            po_rows.append((r, sisa_po))

        if not po_rows:
            st.info("Tidak ada utang PO Unpaid/Partial yang belum lunas.")
        else:
            for idx_o, (r_po, sisa_po) in enumerate(po_rows):
                oid = str(r_po.get("id_transaksi") or "")
                onama = str(r_po.get("nama_rekanan") or "-")
                okat = str(r_po.get("Kategori_Transaksi") or "Goods")
                ref_q = str(r_po.get("Ref_Quotation_Terkait") or "-").strip()
                is_shared = False
                if ref_q and ref_q != "-" and df_trx is not None and not df_trx.empty:
                    same_ref = df_trx[
                        (df_trx["Ref_Quotation_Terkait"].astype(str).str.strip() == ref_q)
                        & (df_trx["Jenis"].astype(str).str.lower().str.contains("po"))
                    ]
                    if len(same_ref) > 1:
                        is_shared = True
                po_scope_badge = "🔗 Shared PO (Multi-PO pada 1 Ref)" if is_shared else "📌 PO Eksklusif"
                jasa_note = f" | Jasa (Est. PPh 23 {_pph23_persen:g}%)" if is_services_category(okat) else ""

                st.markdown(
                    f"**{oid}** — {onama} | `{po_scope_badge}` | Kategori: `{okat}`{jasa_note} | **Sisa Utang:** `{format_rupiah(sisa_po)}`"
                )
                c1, c2, c3 = st.columns([2, 1.5, 1.5])
                with c1:
                    nom_po = st.number_input(
                        "Nominal Pembayaran PO (Rp)",
                        min_value=0.0,
                        max_value=float(round(sisa_po, 2)),
                        value=float(round(sisa_po, 2)),
                        step=10000.0,
                        key=f"po_nom_{idx_o}_{oid}",
                    )
                with c2:
                    tgl_po = st.date_input("Tanggal Bayar PO", value=datetime.now().date(), key=f"po_tgl_{idx_o}_{oid}")
                with c3:
                    st.write("")
                    st.write("")
                    if st.button("🏦 Lunasi / Bayar PO", key=f"btn_po_{idx_o}_{oid}", type="primary", use_container_width=True):
                        ok, msg = _record_po_payment(r_po, nom_po, tgl_po.strftime("%Y-%m-%d"), df_jrn)
                        set_flash("success" if ok else "warning", msg)
                        st.rerun()
                st.markdown("---")

    with st.expander("📝 Follow Up Quotation (Draft / Issued)", expanded=True):
        quo_fu_rows = []
        if df_trx is not None and not df_trx.empty:
            for _, r in df_trx.iterrows():
                jenis_l = str(r.get("Jenis") or "").strip().lower()
                st_doc = str(r.get("Status") or "").strip().lower()
                if ("quo" in jenis_l or "penawaran" in jenis_l) and st_doc in {"draft", "issued", ""}:
                    quo_fu_rows.append(r)

        if not quo_fu_rows:
            st.info("Tidak ada Quotation berstatus Draft/Issued yang menunggu follow up.")
        else:
            for idx_q, r_q in enumerate(quo_fu_rows):
                qid = str(r_q.get("id_transaksi") or "")
                qnama = str(r_q.get("nama_rekanan") or "-")
                qtot = safe_float(r_q.get("Total"), 0.0)
                st.markdown(f"**{qid}** — {qnama} | Nilai: `{format_rupiah(qtot)}` | Status Saat Ini: `{r_q.get('Status') or 'Draft'}`")

                fu_choice = st.radio(
                    f"Hasil Follow Up {qid}",
                    ["Menunggu", "Won (Menang)", "Lose (Kalah)"],
                    key=f"fu_outcome_{idx_q}_{qid}",
                    horizontal=True,
                )

                if fu_choice == "Lose (Kalah)":
                    alasan_l = st.text_input("Catatan / Alasan Lose", key=f"fu_lose_reason_{idx_q}_{qid}")
                    if st.button("Simpan Status Lose", key=f"btn_lose_{idx_q}_{qid}"):
                        upd = {"Status": "Lose"}
                        if alasan_l.strip():
                            upd["Alasan_Reject"] = alasan_l.strip()
                        update_rows("transaksi", "id_transaksi", qid, upd)
                        set_flash("warning", f"Quotation {qid} ditandai sebagai Lose.")
                        st.rerun()

                elif fu_choice == "Won (Menang)":
                    col_w1, col_w2 = st.columns(2)
                    with col_w1:
                        buat_po_opt = st.radio("Buat PO ke Supplier?", ["Tidak", "Ya"], key=f"fu_make_po_{idx_q}_{qid}", horizontal=True)
                    with col_w2:
                        buat_inv_opt = st.radio("Buat Invoice ke Customer?", ["Nanti", "Ya"], key=f"fu_make_inv_{idx_q}_{qid}", horizontal=True)

                    if st.button("✅ Konfirmasi Won & Lanjutkan", key=f"btn_won_{idx_q}_{qid}", type="primary"):
                        update_rows("transaksi", "id_transaksi", qid, {"Status": "Won"})
                        if buat_po_opt == "Ya":
                            st.session_state["active_menu"] = "3. Input Transaksi"
                            st.session_state["mod3_tab_hint"] = "Tab 3"
                            st.session_state["hulu_hilir_flow"] = "Alur 1: Quotation/Dokumen ➡️ PO Supplier"
                            st.session_state["hulu_hilir_source_id"] = qid
                            set_flash("success", f"Quotation {qid} status Won! Dialihkan ke Alur 1 (Buat PO Supplier).")
                            st.rerun()
                        elif buat_inv_opt == "Ya":
                            st.session_state["active_menu"] = "3. Input Transaksi"
                            st.session_state["mod3_tab_hint"] = "Tab 3"
                            st.session_state["hulu_hilir_flow"] = "Alur 3: Quotation ➡️ Invoice Customer Langsung Tanpa PO"
                            st.session_state["hulu_hilir_source_id"] = qid
                            set_flash("success", f"Quotation {qid} status Won! Dialihkan ke Alur 3 (Buat Invoice Customer).")
                            st.rerun()
                        else:
                            set_flash("success", f"Quotation {qid} berhasil diperbarui menjadi Won.")
                            st.rerun()
                st.markdown("---")

    with st.expander("📌 Quotation Won yang Belum Ber-Invoice", expanded=True):
        won_no_inv = []
        if df_trx is not None and not df_trx.empty:
            inv_refs = set()
            for _, r in df_trx.iterrows():
                jl = str(r.get("Jenis") or "").strip().lower()
                if "quo" not in jl and "po" not in jl:
                    ref_v = str(r.get("Ref_Quotation_Terkait") or "").strip().upper()
                    if ref_v and ref_v != "-":
                        inv_refs.add(ref_v)

            for _, r in df_trx.iterrows():
                jl = str(r.get("Jenis") or "").strip().lower()
                st_d = str(r.get("Status") or "").strip().lower()
                qid = str(r.get("id_transaksi") or "").strip()
                if ("quo" in jl or "penawaran" in jl) and st_d == "won" and qid.upper() not in inv_refs:
                    won_no_inv.append(r)

        if not won_no_inv:
            st.info("Semua Quotation Won sudah memiliki Invoice terkait.")
        else:
            for idx_wn, r_wn in enumerate(won_no_inv):
                wid = str(r_wn.get("id_transaksi") or "")
                wnama = str(r_wn.get("nama_rekanan") or "-")
                wtot = safe_float(r_wn.get("Total"), 0.0)
                c_info, c_act = st.columns([3.5, 1.5])
                with c_info:
                    st.markdown(f"**{wid}** — {wnama} | Nilai: `{format_rupiah(wtot)}`")
                with c_act:
                    if st.button("🧾 Buat Invoice (Alur 3)", key=f"btn_won_inv_{idx_wn}_{wid}", use_container_width=True):
                        st.session_state["active_menu"] = "3. Input Transaksi"
                        st.session_state["mod3_tab_hint"] = "Tab 3"
                        st.session_state["hulu_hilir_flow"] = "Alur 3: Quotation ➡️ Invoice Customer Langsung Tanpa PO"
                        st.session_state["hulu_hilir_source_id"] = wid
                        st.rerun()


# ==============================================================================
# MODUL 2: DATABASE REKANAN & MASTER ITEM
# ==============================================================================

elif active_page == "2. Rekanan & Master Item":
    st.title("👥 Database Rekanan & Master Item")
    st.caption("Kelola data Customer, Supplier, dan katalog Master Item terpusat.")

    tab_rek, tab_itm = st.tabs(["🏢 Rekanan (Customer / Supplier)", "📦 Master Item"])

    with tab_rek:
        df_rek = _safe_load("rekanan")
        st.markdown("#### Tambah Rekanan Baru")
        with st.form("form_add_rekanan", clear_on_submit=True):
            r1, r2, r3 = st.columns([1.2, 2.3, 1.5])
            with r1:
                tipe_rek = st.selectbox("Tipe Rekanan", ["Customer", "Supplier"])
            with r2:
                nama_rek = st.text_input("Nama Rekanan *", placeholder="Contoh: PT Maju Jaya")
            with r3:
                attn_rek = st.text_input("Attn / PIC", placeholder="Nama kontak")

            r4, r5 = st.columns([1.5, 3.5])
            with r4:
                telp_rek = st.text_input("Telepon / WA", placeholder="0812xxxx")
            with r5:
                alamat_rek = st.text_input("Alamat Lengkap", placeholder="Alamat kantor / proyek")

            sub_rek = st.form_submit_button("💾 Simpan Rekanan", type="primary")
            if sub_rek:
                nama_clean = nama_rek.strip()
                if not nama_clean:
                    set_flash("warning", "Nama Rekanan wajib diisi.")
                    st.rerun()
                else:
                    dup_rek = False
                    if df_rek is not None and not df_rek.empty and "Nama_Rekanan" in df_rek.columns:
                        dup_rek = any(
                            df_rek["Nama_Rekanan"].astype(str).str.strip().str.lower() == nama_clean.lower()
                        )
                    if dup_rek:
                        set_flash("warning", f"Rekanan '{nama_clean}' sudah terdaftar (anti-duplikasi aktif).")
                        st.rerun()
                    else:
                        kode_baru = generate_unique_code(df_rek, tipe_rek)
                        insert_row(
                            "rekanan",
                            {
                                "Kode_Rekanan": kode_baru,
                                "Tipe": tipe_rek,
                                "Nama_Rekanan": nama_clean,
                                "Attn": attn_rek.strip(),
                                "Telepon": telp_rek.strip(),
                                "Alamat": alamat_rek.strip(),
                            },
                        )
                        set_flash("success", f"Rekanan '{nama_clean}' berhasil ditambahkan dengan kode `{kode_baru}`.")
                        st.rerun()

        st.divider()
        st.markdown("#### Daftar Rekanan")
        df_rek_now = _safe_load("rekanan")
        if df_rek_now is not None and not df_rek_now.empty:
            st.dataframe(df_rek_now, use_container_width=True, hide_index=True)
        else:
            st.info("Belum ada data rekanan.")

    with tab_itm:
        df_itm = _safe_load("master_item")
        st.markdown("#### Tambah Master Item Baru")
        with st.form("form_add_item", clear_on_submit=True):
            i1, i2, i3 = st.columns([2.5, 1.2, 1.5])
            with i1:
                nama_itm = st.text_input("Nama Item / Jasa *", placeholder="Contoh: Panel Distribusi 250A")
            with i2:
                sat_itm = st.text_input("Satuan", value="Unit")
            with i3:
                harga_itm = st.number_input("Harga Satuan (Rp)", min_value=0.0, step=10000.0)

            i4, i5, i6 = st.columns([1.4, 1.4, 2.2])
            with i4:
                tipe_hrg = st.selectbox("Tipe Harga", ["Jual", "Beli", "Jasa", "Umum"])
            with i5:
                tgl_berlaku = st.date_input("Berlaku Per Tanggal", value=datetime.now().date())
            with i6:
                ket_itm = st.text_input("Keterangan / Spesifikasi", placeholder="Opsional")

            sub_itm = st.form_submit_button("💾 Simpan Master Item", type="primary")
            if sub_itm:
                nama_i = nama_itm.strip()
                tgl_i = tgl_berlaku.strftime("%Y-%m-%d")
                if not nama_i:
                    set_flash("warning", "Nama Item wajib diisi.")
                    st.rerun()
                else:
                    dup_itm = False
                    if df_itm is not None and not df_itm.empty:
                        for _, r_i in df_itm.iterrows():
                            if (
                                str(r_i.get("Nama_Item") or "").strip().lower() == nama_i.lower()
                                and str(r_i.get("Tipe_Harga") or "").strip().lower() == tipe_hrg.lower()
                                and abs(safe_float(r_i.get("Harga_Satuan"), 0.0) - safe_float(harga_itm, 0.0)) < 0.01
                            ):
                                dup_itm = True
                                break
                    if dup_itm:
                        set_flash("warning", f"Item '{nama_i}' dengan harga & tipe yang sama sudah ada.")
                        st.rerun()
                    else:
                        insert_row(
                            "master_item",
                            {
                                "Nama_Item": nama_i,
                                "Satuan": sat_itm.strip() or "Unit",
                                "Harga_Satuan": round(safe_float(harga_itm, 0.0), 2),
                                "Tipe_Harga": tipe_hrg,
                                "Berlaku_Per_Tanggal": tgl_i,
                                "Keterangan": ket_itm.strip(),
                            },
                        )
                        set_flash("success", f"Master item '{nama_i}' berhasil ditambahkan.")
                        st.rerun()

        st.divider()
        st.markdown("#### Daftar Master Item")
        df_itm_now = _safe_load("master_item")
        if df_itm_now is not None and not df_itm_now.empty:
            st.dataframe(df_itm_now, use_container_width=True, hide_index=True)
        else:
            st.info("Belum ada data master item.")


# ==============================================================================
# MODUL 3: INPUT TRANSAKSI
# ==============================================================================

elif active_page == "3. Input Transaksi":
    st.title("🧾 Input Transaksi & Alur Hulu-Hilir")
    st.caption("Buat dokumen baru, koreksi dokumen & status pembayaran/DP, serta jalankan alur operasional 3 tahap.")

    df_trx = _safe_load("transaksi")
    df_rek = _safe_load("rekanan")
    df_itm = _safe_load("master_item")
    df_jrn = _safe_load("journal")

    tab_names = [
        "1. Buat Dokumen Baru",
        "2. Koreksi Dokumen & Status DP",
        "3. Panel Hulu-Hilir (3 Alur)",
    ]
    st.session_state.pop("mod3_tab_hint", None)

    t1, t2, t3 = st.tabs(tab_names)

    with t1:
        st.markdown("#### Buat Dokumen Baru (Quotation / Invoice / PO / Biaya)")
        c_top1, c_top2, c_top3, c_top4 = st.columns([1.4, 2.0, 1.3, 1.3])
        with c_top1:
            jenis_baru = st.selectbox("Jenis Dokumen", ["Quotation", "Invoice", "Purchase Order", "Expense / Biaya"], key="t1_jenis")
        with c_top2:
            rek_options = []
            if df_rek is not None and not df_rek.empty and "Nama_Rekanan" in df_rek.columns:
                rek_options = [str(x).strip() for x in df_rek["Nama_Rekanan"].dropna().unique() if str(x).strip()]
            rekanan_pilihan = st.selectbox("Pilih Rekanan", ["-- Input Manual --"] + rek_options, key="t1_rek_sel")
            if rekanan_pilihan == "-- Input Manual --":
                nama_rek_baru = st.text_input("Nama Rekanan Manual", key="t1_rek_manual")
            else:
                nama_rek_baru = rekanan_pilihan
        with c_top3:
            tgl_baru = st.date_input("Tanggal Dokumen", value=datetime.now().date(), key="t1_tgl")
        with c_top4:
            kat_baru = st.selectbox("Kategori Transaksi", ["Goods", "Services", "Goods & Services"], key="t1_kat")

        c_m1, c_m2, c_m3, c_m4 = st.columns([1.3, 1.3, 1.4, 2.0])
        with c_m1:
            pakai_ppn_baru = st.checkbox(f"Kenakan PPN ({_ppn_persen:g}%)", value=True, key="t1_ppn")
        with c_m2:
            status_doc_baru = st.selectbox("Status Dokumen", ["Draft", "Issued", "Won", "Approved"], index=1, key="t1_st_doc")
        with c_m3:
            status_pay_baru = st.selectbox("Status Pembayaran", ["Unpaid", "Partial", "Paid"], key="t1_st_pay")
        with c_m4:
            ref_quo_baru = st.text_input("Ref. Quotation / Dokumen Terkait", value="-", key="t1_ref")

        c_d1, c_d2 = st.columns([2.5, 1.5])
        with c_d1:
            desk_baru = st.text_input("Deskripsi / Judul Pekerjaan", placeholder="Contoh: Pengadaan & Instalasi Unit", key="t1_desk")
        with c_d2:
            no_po_cust_t1 = st.text_input("No. PO Customer (Opsional)", value="", key="t1_no_po_cust")

        spec_baru = st.text_area("Technical Specifications & Terms (opsional)", placeholder="Catatan spesifikasi teknis atau syarat pembayaran...", height=70, key="t1_spec")

        st.markdown("##### Rincian Item")
        if "t1_items" not in st.session_state:
            st.session_state["t1_items"] = [
                {"Nama_Item": "", "Keterangan": "", "Satuan": "Unit", "Qty": 1.0, "Harga_Satuan": 0.0, "Subtotal": 0.0}
            ]

        if df_itm is not None and not df_itm.empty and "Nama_Item" in df_itm.columns:
            m_col1, m_col2 = st.columns([3, 1])
            with m_col1:
                master_choices = [
                    f"{r.get('Nama_Item')} ({format_rupiah(r.get('Harga_Satuan', 0))}/{r.get('Satuan', 'Unit')})"
                    for _, r in df_itm.iterrows()
                ]
                sel_m_idx = st.selectbox(
                    "Tambah Cepat dari Master Item",
                    options=list(range(len(master_choices))),
                    format_func=lambda i: master_choices[i],
                    key="t1_master_pick",
                )
            with m_col2:
                st.write("")
                st.write("")
                if st.button("➕ Masukkan Item", key="t1_btn_add_master", use_container_width=True):
                    chosen_r = df_itm.iloc[sel_m_idx]
                    h_val = safe_float(chosen_r.get("Harga_Satuan"), 0.0)
                    st.session_state["t1_items"].append(
                        {
                            "Nama_Item": str(chosen_r.get("Nama_Item") or ""),
                            "Keterangan": str(chosen_r.get("Keterangan") or ""),
                            "Satuan": str(chosen_r.get("Satuan") or "Unit"),
                            "Qty": 1.0,
                            "Harga_Satuan": h_val,
                            "Subtotal": h_val,
                        }
                    )
                    st.rerun()

        df_editor_in = pd.DataFrame(st.session_state["t1_items"])
        edited_items_df = st.data_editor(
            df_editor_in,
            num_rows="dynamic",
            use_container_width=True,
            key="t1_items_editor",
        )

        prev_sub = 0.0
        clean_rows_preview = []
        if edited_items_df is not None and not edited_items_df.empty:
            for _, er in edited_items_df.iterrows():
                n_i = str(er.get("Nama_Item") or "").strip()
                k_i = str(er.get("Keterangan") or "").strip()
                s_i = str(er.get("Satuan") or "Unit").strip() or "Unit"
                q_i = safe_float(er.get("Qty"), 0.0)
                h_i = safe_float(er.get("Harga_Satuan"), 0.0)
                sub_i = round(q_i * h_i, 2)
                if n_i or sub_i > 0 or h_i > 0:
                    clean_rows_preview.append(
                        {
                            "Nama_Item": n_i,
                            "Keterangan": k_i,
                            "Satuan": s_i,
                            "Qty": q_i,
                            "Harga_Satuan": h_i,
                            "Subtotal": sub_i,
                        }
                    )
                    prev_sub += sub_i

        prev_ppn = round(prev_sub * (_ppn_persen / 100.0), 2) if pakai_ppn_baru else 0.0
        prev_tot = round(prev_sub + prev_ppn, 2)

        p1, p2, p3 = st.columns(3)
        p1.metric("Subtotal", format_rupiah(prev_sub))
        p2.metric(f"PPN ({_ppn_persen:g}%)", format_rupiah(prev_ppn))
        p3.metric("Total Dokumen", format_rupiah(prev_tot))

        if st.button("💾 Simpan Dokumen Transaksi", type="primary", key="t1_btn_save"):
            if not nama_rek_baru or not str(nama_rek_baru).strip():
                set_flash("warning", "Nama Rekanan wajib diisi sebelum menyimpan dokumen.")
                st.rerun()
            elif prev_tot <= 0:
                set_flash("warning", "Total dokumen harus lebih besar dari Rp 0.")
                st.rerun()
            else:
                ok_c, msg_c, _ = _create_transaction_record(
                    jenis=jenis_baru,
                    nama_rekanan=str(nama_rek_baru).strip(),
                    tanggal=tgl_baru.strftime("%Y-%m-%d"),
                    items=clean_rows_preview,
                    pakai_ppn=pakai_ppn_baru,
                    kategori_transaksi=kat_baru,
                    status_dokumen=status_doc_baru,
                    status_pembayaran=status_pay_baru,
                    deskripsi=desk_baru.strip(),
                    ref_quo=ref_quo_baru.strip() or "-",
                    alasan_reject=spec_baru.strip(),
                    estimasi_datang=no_po_cust_t1.strip(),
                    sync_master=True,
                )
                if ok_c:
                    st.session_state["t1_items"] = [
                        {"Nama_Item": "", "Keterangan": "", "Satuan": "Unit", "Qty": 1.0, "Harga_Satuan": 0.0, "Subtotal": 0.0}
                    ]
                set_flash("success" if ok_c else "warning", msg_c)
                st.rerun()

    with t2:
        st.markdown("#### Koreksi Dokumen, Catat Pembayaran Baru, Hapus & Cetak PDF")
        if df_trx is None or df_trx.empty:
            st.info("Belum ada dokumen transaksi.")
        else:
            doc_ids = [str(x).strip() for x in df_trx["id_transaksi"].dropna().unique() if str(x).strip()]
            sel_doc_id = st.selectbox("Pilih Nomor Dokumen", doc_ids, key="t2_sel_doc")
            matched_docs = df_trx[df_trx["id_transaksi"].astype(str).str.strip() == sel_doc_id]
            if not matched_docs.empty:
                doc_rec = dict(matched_docs.iloc[0])
                items_rec = _parse_items_df(doc_rec.get("Items_Json"))

                st.markdown(
                    f"**Dokumen:** `{doc_rec.get('id_transaksi')}` | **Jenis:** `{doc_rec.get('Jenis')}` | **Rekanan:** `{doc_rec.get('nama_rekanan')}` | **Total:** `{format_rupiah(doc_rec.get('Total', 0))}`"
                )
                if doc_rec.get("Deskripsi_Status"):
                    st.text_area(
                        "Histori Status / Termin",
                        value=str(doc_rec.get("Deskripsi_Status")),
                        height=80,
                        disabled=True,
                        key=f"t2_hist_{sel_doc_id}",
                    )

                with st.form(f"form_edit_meta_{sel_doc_id}"):
                    st.markdown("##### Edit Metadata Dokumen (Tanpa Jurnal Baru)")
                    e1, e2, e3 = st.columns(3)
                    with e1:
                        e_status = st.text_input("Status Dokumen", value=str(doc_rec.get("Status") or ""))
                        e_st_pay = st.selectbox(
                            "Status Pembayaran",
                            ["Unpaid", "Partial", "Paid"],
                            index=["Unpaid", "Partial", "Paid"].index(doc_rec.get("Status_Pembayaran"))
                            if doc_rec.get("Status_Pembayaran") in ["Unpaid", "Partial", "Paid"]
                            else 0,
                        )
                    with e2:
                        e_kat = st.text_input("Kategori Transaksi", value=str(doc_rec.get("Kategori_Transaksi") or "Goods"))
                        e_ref = st.text_input("Ref Quotation Terkait", value=str(doc_rec.get("Ref_Quotation_Terkait") or "-"))
                    with e3:
                        e_kirim = st.text_input("Status Pengiriman", value=str(doc_rec.get("Status_Pengiriman") or ""))
                        e_est = st.text_input("Estimasi Datang / No. PO Customer", value=str(doc_rec.get("Estimasi_Datang") or ""))

                    e_desk = st.text_input("Deskripsi", value=str(doc_rec.get("Deskripsi") or ""))
                    e_spec = st.text_area(
                        "Technical Specifications & Terms (Alasan_Reject)",
                        value=str(doc_rec.get("Alasan_Reject") or ""),
                        height=65,
                    )

                    if st.form_submit_button("💾 Simpan Perubahan Metadata", type="primary"):
                        update_rows(
                            "transaksi",
                            "id_transaksi",
                            sel_doc_id,
                            {
                                "Status": e_status.strip(),
                                "Status_Pembayaran": e_st_pay,
                                "Kategori_Transaksi": e_kat.strip(),
                                "Ref_Quotation_Terkait": e_ref.strip() or "-",
                                "Status_Pengiriman": e_kirim.strip(),
                                "Estimasi_Datang": e_est.strip(),
                                "Deskripsi": e_desk.strip(),
                                "Alasan_Reject": e_spec.strip(),
                            },
                        )
                        set_flash("success", f"Metadata dokumen {sel_doc_id} berhasil diperbarui.")
                        st.rerun()

                st.markdown("##### Catat Pembayaran Baru / Termin / DP")
                sisa_tagihan = get_outstanding_amount(doc_rec, df_jrn)
                st.caption(f"Sisa tagihan aktif saat ini: **{format_rupiah(sisa_tagihan)}**")
                centang_bayar = st.checkbox("Centang untuk mencatat pembayaran baru pada dokumen ini", key=f"t2_chk_pay_{sel_doc_id}")
                if centang_bayar:
                    pb1, pb2, pb3 = st.columns([2, 1.5, 1.5])
                    with pb1:
                        nom_baru_bayar = st.number_input(
                            "Nominal Pembayaran Baru (Rp)",
                            min_value=0.0,
                            max_value=float(max(0.0, sisa_tagihan)),
                            value=float(max(0.0, sisa_tagihan)),
                            step=10000.0,
                            key=f"t2_nom_pay_{sel_doc_id}",
                        )
                    with pb2:
                        tgl_baru_bayar = st.date_input("Tanggal Pembayaran", value=datetime.now().date(), key=f"t2_tgl_pay_{sel_doc_id}")
                    with pb3:
                        st.write("")
                        st.write("")
                        if st.button("✅ Simpan Pembayaran", key=f"t2_btn_pay_{sel_doc_id}", type="primary", use_container_width=True):
                            ok_p, msg_p = _record_piutang_payment(
                                doc_rec,
                                nom_baru_bayar,
                                tgl_baru_bayar.strftime("%Y-%m-%d"),
                                df_trx,
                                df_jrn,
                            )
                            set_flash("success" if ok_p else "warning", msg_p)
                            st.rerun()

                st.divider()
                act_c1, act_c2 = st.columns(2)
                with act_c1:
                    pdf_buf = generate_pdf(doc_rec, items_rec)
                    if pdf_buf is not None:
                        safe_fname = re.sub(r"[^A-Za-z0-9_\-]", "_", sel_doc_id) + ".pdf"
                        st.download_button(
                            label="📄 Cetak / Unduh PDF (A4)",
                            data=pdf_buf.getvalue(),
                            file_name=safe_fname,
                            mime="application/pdf",
                            type="primary",
                            use_container_width=True,
                            key=f"t2_dl_pdf_{sel_doc_id}",
                        )
                    else:
                        st.warning("PDF belum tersedia (pastikan WeasyPrint & GTK3-Runtime terpasang).")

                with act_c2:
                    confirm_del = st.checkbox("Konfirmasi hapus dokumen & jurnal terkait", key=f"t2_chk_del_{sel_doc_id}")
                    if st.button(
                        "🗑️ Hapus Dokumen & Jurnal Terkait",
                        key=f"t2_btn_del_{sel_doc_id}",
                        disabled=not confirm_del,
                        use_container_width=True,
                    ):
                        j_del = _delete_journal_for_doc(sel_doc_id)
                        delete_rows("transaksi", "id_transaksi", sel_doc_id)
                        set_flash("warning", f"Dokumen {sel_doc_id} dihapus beserta {j_del} baris jurnal terkait.")
                        st.rerun()

    with t3:
        st.markdown("#### Panel Operasional Hulu-Hilir (3 Alur)")

        flow_options = [
            "Alur 1: Quotation/Dokumen ➡️ PO Supplier",
            "Alur 2: PO ➡️ Invoice Customer",
            "Alur 3: Quotation ➡️ Invoice Customer Langsung Tanpa PO",
        ]
        default_flow = st.session_state.pop("hulu_hilir_flow", flow_options[0])
        if default_flow not in flow_options:
            default_flow = flow_options[0]

        preset_src_id = st.session_state.pop("hulu_hilir_source_id", None)

        selected_flow = st.radio(
            "Pilih Alur Operasional",
            flow_options,
            index=flow_options.index(default_flow),
            key="hh_flow_radio",
        )

        if df_trx is None or df_trx.empty:
            st.info("Belum ada dokumen sumber di tabel transaksi.")
        else:
            all_doc_ids = [str(x).strip() for x in df_trx["id_transaksi"].dropna().unique() if str(x).strip()]

            if selected_flow.startswith("Alur 1"):
                st.markdown("##### Alur 1: Quotation / Dokumen ➡️ PO Supplier")
                cand_ids = [
                    str(r["id_transaksi"]).strip()
                    for _, r in df_trx.iterrows()
                    if "quo" in str(r.get("Jenis") or "").lower() or str(r.get("Status") or "").lower() == "won"
                ] or all_doc_ids

                init_idx = cand_ids.index(preset_src_id) if (preset_src_id in cand_ids) else 0
                src_id = st.selectbox("Pilih Dokumen Sumber (Quotation / Won)", cand_ids, index=init_idx, key="hh1_src")
                src_row = dict(df_trx[df_trx["id_transaksi"].astype(str).str.strip() == src_id].iloc[0])
                src_items = _parse_items_df(src_row.get("Items_Json"))

                supp_list = []
                if df_rek is not None and not df_rek.empty and "Nama_Rekanan" in df_rek.columns:
                    supp_df = df_rek[df_rek["Tipe"].astype(str).str.lower().str.contains("supp|vendor|pemasok")]
                    supp_list = [
                        str(x).strip()
                        for x in (supp_df["Nama_Rekanan"] if not supp_df.empty else df_rek["Nama_Rekanan"]).dropna().unique()
                        if str(x).strip()
                    ]

                h1_c1, h1_c2, h1_c3 = st.columns(3)
                with h1_c1:
                    supp_choice = st.selectbox("Pilih Supplier", ["-- Input Manual --"] + supp_list, key="hh1_supp_sel")
                    supp_name = (
                        st.text_input("Nama Supplier Manual", key="hh1_supp_man")
                        if supp_choice == "-- Input Manual --"
                        else supp_choice
                    )
                with h1_c2:
                    po_tgl = st.date_input("Tanggal PO", value=datetime.now().date(), key="hh1_tgl")
                    po_kat = st.selectbox(
                        "Kategori PO",
                        ["Goods", "Services", "Goods & Services"],
                        index=1 if is_services_category(src_row.get("Kategori_Transaksi")) else 0,
                        key="hh1_kat",
                    )
                with h1_c3:
                    po_ppn = st.checkbox(f"PPN ({_ppn_persen:g}%)", value=True, key="hh1_ppn")
                    po_desk = st.text_input(
                        "Deskripsi PO",
                        value=f"PO untuk Ref {src_id} - {src_row.get('nama_rekanan') or ''}",
                        key="hh1_desk",
                    )

                base_sub = safe_float(src_row.get("Jumlah_Subtotal"), 0.0) or sum(
                    safe_float(i.get("Subtotal"), 0.0) for i in src_items
                )
                po_sub = st.number_input("Nilai DPP / Subtotal PO (Rp)", min_value=0.0, value=float(base_sub), step=10000.0, key="hh1_sub")

                if st.button("🚀 Terbitkan PO Supplier & Jurnal Akrual", type="primary", key="hh1_btn"):
                    if not supp_name or not str(supp_name).strip():
                        set_flash("warning", "Nama Supplier wajib diisi.")
                        st.rerun()
                    elif po_sub <= 0:
                        set_flash("warning", "Nilai Subtotal PO harus lebih besar dari Rp 0.")
                        st.rerun()
                    else:
                        po_items = (
                            src_items
                            if src_items
                            else [
                                {
                                    "Nama_Item": po_desk.strip(),
                                    "Keterangan": f"Ref {src_id}",
                                    "Satuan": "Ls",
                                    "Qty": 1.0,
                                    "Harga_Satuan": po_sub,
                                    "Subtotal": po_sub,
                                }
                            ]
                        )
                        ok_1, msg_1, _ = _create_transaction_record(
                            jenis="Purchase Order",
                            nama_rekanan=str(supp_name).strip(),
                            tanggal=po_tgl.strftime("%Y-%m-%d"),
                            items=po_items,
                            pakai_ppn=po_ppn,
                            kategori_transaksi=po_kat,
                            status_dokumen="Issued",
                            status_pembayaran="Unpaid",
                            deskripsi=po_desk.strip(),
                            ref_quo=src_id,
                            custom_subtotal=po_sub,
                        )
                        set_flash("success" if ok_1 else "warning", msg_1)
                        st.rerun()

            elif selected_flow.startswith("Alur 2"):
                st.markdown("##### Alur 2: PO ➡️ Invoice Customer")
                po_ids = [
                    str(r["id_transaksi"]).strip()
                    for _, r in df_trx.iterrows()
                    if "po" in str(r.get("Jenis") or "").lower() or "purchase" in str(r.get("Jenis") or "").lower()
                ] or all_doc_ids

                init_idx2 = po_ids.index(preset_src_id) if (preset_src_id in po_ids) else 0
                src_po_id = st.selectbox("Pilih Purchase Order (PO)", po_ids, index=init_idx2, key="hh2_src")
                po_rec = dict(df_trx[df_trx["id_transaksi"].astype(str).str.strip() == src_po_id].iloc[0])
                po_items_list = _parse_items_df(po_rec.get("Items_Json"))

                po_ref_quo = str(po_rec.get("Ref_Quotation_Terkait") or "").strip()
                inherited_ref_quo = po_ref_quo if (po_ref_quo and po_ref_quo != "-") else "-"

                inherited_cust_name = ""
                if inherited_ref_quo != "-":
                    m_quo_parent = df_trx[df_trx["id_transaksi"].astype(str).str.strip() == inherited_ref_quo]
                    if not m_quo_parent.empty:
                        inherited_cust_name = str(m_quo_parent.iloc[0].get("nama_rekanan") or "").strip()

                cust_list = []
                if df_rek is not None and not df_rek.empty and "Nama_Rekanan" in df_rek.columns:
                    c_df = df_rek[df_rek["Tipe"].astype(str).str.lower().str.contains("cust|klien|pelanggan")]
                    cust_list = [
                        str(x).strip()
                        for x in (c_df["Nama_Rekanan"] if not c_df.empty else df_rek["Nama_Rekanan"]).dropna().unique()
                        if str(x).strip()
                    ]

                h2_c1, h2_c2, h2_c3 = st.columns(3)
                with h2_c1:
                    if inherited_cust_name:
                        cust_opts_hh2 = [inherited_cust_name] + [c for c in cust_list if c.lower() != inherited_cust_name.lower()] + ["-- Input Manual --"]
                        cust_choice = st.selectbox("Pilih Customer", cust_opts_hh2, index=0, key=f"hh2_cust_sel_{src_po_id}")
                        cust_name = (
                            st.text_input("Nama Customer Manual", value=inherited_cust_name, key=f"hh2_cust_man_{src_po_id}")
                            if cust_choice == "-- Input Manual --"
                            else cust_choice
                        )
                    else:
                        cust_choice = st.selectbox("Pilih Customer", ["-- Input Manual --"] + cust_list, key=f"hh2_cust_sel_{src_po_id}")
                        cust_name = (
                            st.text_input("Nama Customer Manual", key=f"hh2_cust_man_{src_po_id}")
                            if cust_choice == "-- Input Manual --"
                            else cust_choice
                        )
                with h2_c2:
                    inv2_tgl = st.date_input("Tanggal Invoice", value=datetime.now().date(), key="hh2_tgl")
                    inv2_kat = st.selectbox(
                        "Kategori Invoice",
                        ["Goods", "Services", "Goods & Services"],
                        index=1 if is_services_category(po_rec.get("Kategori_Transaksi")) else 0,
                        key="hh2_kat",
                    )
                with h2_c3:
                    inv2_ppn = st.checkbox(f"PPN ({_ppn_persen:g}%)", value=True, key="hh2_ppn")
                    inv2_desk = st.text_input("Deskripsi Invoice", value=f"Invoice atas {src_po_id}", key="hh2_desk")

                h2_d1, h2_d2 = st.columns([2.5, 1.5])
                with h2_d1:
                    base_sub2 = safe_float(po_rec.get("Jumlah_Subtotal"), 0.0) or sum(
                        safe_float(i.get("Subtotal"), 0.0) for i in po_items_list
                    )
                    inv2_sub = st.number_input(
                        "Nilai DPP / Subtotal Invoice Customer (Rp)",
                        min_value=0.0,
                        value=float(base_sub2),
                        step=10000.0,
                        key="hh2_sub",
                    )
                with h2_d2:
                    no_po_cust_hh2 = st.text_input("No. PO Customer (Opsional)", value="", key="hh2_no_po_cust")

                if inherited_ref_quo != "-":
                    st.caption(f"Ref Quotation Terkait diwariskan otomatis dari PO `{src_po_id}`: **`{inherited_ref_quo}`**")

                if st.button("🚀 Terbitkan Invoice Customer & Jurnal Akrual", type="primary", key="hh2_btn"):
                    if not cust_name or not str(cust_name).strip():
                        set_flash("warning", "Nama Customer wajib diisi.")
                        st.rerun()
                    elif inv2_sub <= 0:
                        set_flash("warning", "Nilai Subtotal Invoice harus lebih besar dari Rp 0.")
                        st.rerun()
                    else:
                        inv2_items = (
                            po_items_list
                            if po_items_list
                            else [
                                {
                                    "Nama_Item": inv2_desk.strip(),
                                    "Keterangan": f"Ref PO {src_po_id}",
                                    "Satuan": "Ls",
                                    "Qty": 1.0,
                                    "Harga_Satuan": inv2_sub,
                                    "Subtotal": inv2_sub,
                                }
                            ]
                        )
                        ok_2, msg_2, _ = _create_transaction_record(
                            jenis="Invoice",
                            nama_rekanan=str(cust_name).strip(),
                            tanggal=inv2_tgl.strftime("%Y-%m-%d"),
                            items=inv2_items,
                            pakai_ppn=inv2_ppn,
                            kategori_transaksi=inv2_kat,
                            status_dokumen="Issued",
                            status_pembayaran="Unpaid",
                            deskripsi=inv2_desk.strip(),
                            ref_quo=inherited_ref_quo,
                            estimasi_datang=no_po_cust_hh2.strip(),
                            custom_subtotal=inv2_sub,
                        )
                        set_flash("success" if ok_2 else "warning", msg_2)
                        st.rerun()

            else:
                st.markdown("##### Alur 3: Quotation ➡️ Invoice Customer Langsung Tanpa PO")
                quo_ids = [
                    str(r["id_transaksi"]).strip()
                    for _, r in df_trx.iterrows()
                    if "quo" in str(r.get("Jenis") or "").lower() or "penawaran" in str(r.get("Jenis") or "").lower()
                ] or all_doc_ids

                init_idx3 = quo_ids.index(preset_src_id) if (preset_src_id in quo_ids) else 0
                src_quo_id = st.selectbox("Pilih Quotation Sumber", quo_ids, index=init_idx3, key="hh3_src")
                quo_rec = dict(df_trx[df_trx["id_transaksi"].astype(str).str.strip() == src_quo_id].iloc[0])
                quo_items_list = _parse_items_df(quo_rec.get("Items_Json"))

                h3_c1, h3_c2, h3_c3 = st.columns(3)
                with h3_c1:
                    cust3_name = st.text_input("Nama Customer", value=str(quo_rec.get("nama_rekanan") or ""), key="hh3_cust")
                    inv3_tgl = st.date_input("Tanggal Invoice", value=datetime.now().date(), key="hh3_tgl")
                with h3_c2:
                    inv3_tipe = st.selectbox("Tipe Penagihan", ["Invoice", "Invoice Partial / DP", "Invoice Pelunasan"], key="hh3_tipe")
                    inv3_kat = st.selectbox(
                        "Kategori Transaksi",
                        ["Goods", "Services", "Goods & Services"],
                        index=1 if is_services_category(quo_rec.get("Kategori_Transaksi")) else 0,
                        key="hh3_kat",
                    )
                with h3_c3:
                    inv3_ppn = st.checkbox(f"PPN ({_ppn_persen:g}%)", value=True, key="hh3_ppn")
                    inv3_desk = st.text_input("Deskripsi Invoice", value=f"{inv3_tipe} atas Quotation {src_quo_id}", key="hh3_desk")

                h3_d1, h3_d2 = st.columns([2.5, 1.5])
                with h3_d1:
                    base_sub3 = safe_float(quo_rec.get("Jumlah_Subtotal"), 0.0) or sum(
                        safe_float(i.get("Subtotal"), 0.0) for i in quo_items_list
                    )
                    inv3_sub = st.number_input(
                        "Nilai DPP / Subtotal Tagihan Ini (Rp)",
                        min_value=0.0,
                        value=float(base_sub3),
                        step=10000.0,
                        key="hh3_sub",
                    )
                with h3_d2:
                    no_po_cust_hh3 = st.text_input("No. PO Customer (Opsional)", value="", key="hh3_no_po_cust")

                if st.button("🚀 Terbitkan Invoice Customer Langsung & Jurnal Akrual", type="primary", key="hh3_btn"):
                    if not cust3_name or not str(cust3_name).strip():
                        set_flash("warning", "Nama Customer wajib diisi.")
                        st.rerun()
                    elif inv3_sub <= 0:
                        set_flash("warning", "Nilai Subtotal Invoice harus lebih besar dari Rp 0.")
                        st.rerun()
                    else:
                        inv3_items = (
                            quo_items_list
                            if quo_items_list
                            else [
                                {
                                    "Nama_Item": inv3_desk.strip(),
                                    "Keterangan": f"Ref {src_quo_id}",
                                    "Satuan": "Ls",
                                    "Qty": 1.0,
                                    "Harga_Satuan": inv3_sub,
                                    "Subtotal": inv3_sub,
                                }
                            ]
                        )
                        custom_doc_num = None
                        if "pelunasan" in inv3_tipe.lower():
                            gen_base = generate_transaction_number(df_trx, "Invoice", cust3_name.strip())
                            custom_doc_num = f"{gen_base}/PL"

                        st_pay_3 = "Partial" if ("partial" in inv3_tipe.lower() or "dp" in inv3_tipe.lower()) else "Unpaid"
                        ok_3, msg_3, _ = _create_transaction_record(
                            jenis=inv3_tipe,
                            nama_rekanan=cust3_name.strip(),
                            tanggal=inv3_tgl.strftime("%Y-%m-%d"),
                            items=inv3_items,
                            pakai_ppn=inv3_ppn,
                            kategori_transaksi=inv3_kat,
                            status_dokumen="Issued",
                            status_pembayaran=st_pay_3,
                            deskripsi=inv3_desk.strip(),
                            ref_quo=src_quo_id,
                            estimasi_datang=no_po_cust_hh3.strip(),
                            custom_id=custom_doc_num,
                            custom_subtotal=inv3_sub,
                        )
                        set_flash("success" if ok_3 else "warning", msg_3)
                        st.rerun()


# ==============================================================================
# MODUL 4: JURNAL & BUKU BESAR
# ==============================================================================
elif active_page == "4. Jurnal & Buku Besar":
    st.title("📒 Jurnal Umum, Buku Besar, Rekonsiliasi Bank & Pajak")

    df_coa = _safe_load("coa")
    df_trans = _safe_load("transaksi")
    df_journal = _safe_load("journal")
    df_komisi = _safe_load("komisi")

    if df_coa is None or df_coa.empty:
        df_coa = pd.DataFrame(columns=["No_Akun", "Nama_Akun", "Kelompok", "Normal"])
    else:
        df_coa = df_coa.copy()
        df_coa["No_Akun"] = df_coa["No_Akun"].astype(str).apply(clean_account_number)
        df_coa["Nama_Akun"] = df_coa["Nama_Akun"].astype(str)
        df_coa["Kelompok"] = df_coa["Kelompok"].astype(str)
        df_coa["Normal"] = df_coa["Normal"].astype(str)

    if df_journal is None or df_journal.empty:
        df_journal = pd.DataFrame(
            columns=[
                "id",
                "Tanggal",
                "No_Ref",
                "No_Akun",
                "Nama_Akun",
                "DEBIT",
                "KREDIT",
                "ID_Transaksi",
                "Penerima_Komisi",
            ]
        )
    else:
        df_journal = df_journal.copy()
        for num_col in ("DEBIT", "KREDIT"):
            if num_col not in df_journal.columns:
                df_journal[num_col] = 0.0
            df_journal[num_col] = df_journal[num_col].apply(lambda v: safe_float(v, 0.0))
        df_journal["No_Akun"] = df_journal["No_Akun"].astype(str).apply(clean_account_number)
        if "ID_Transaksi" not in df_journal.columns:
            df_journal["ID_Transaksi"] = ""
        if "Penerima_Komisi" not in df_journal.columns:
            df_journal["Penerima_Komisi"] = "-"

    _actor_username = str((current_user or {}).get("username") or "system")

    def _nama_akun_coa(no_akun: str, fallback: str = "") -> str:
        kode_bersih = clean_account_number(no_akun)
        cocok = df_coa[df_coa["No_Akun"] == kode_bersih]
        if not cocok.empty:
            return str(cocok.iloc[0]["Nama_Akun"])
        return fallback if fallback else f"Akun {kode_bersih}"

    def _simpan_jurnal(
        tanggal_str: str,
        no_ref_str: str,
        entries_list: list[dict],
        id_transaksi_str: str = "",
        penerima_komisi_str: str = "-",
    ) -> bool:
        global df_journal
        tersimpan = append_journal_entry(
            tanggal=tanggal_str,
            no_ref=no_ref_str,
            entries=entries_list,
            id_transaksi=id_transaksi_str,
            penerima_komisi=penerima_komisi_str,
        )
        if tersimpan:
            df_journal = _safe_load("journal")
            if df_journal is not None and not df_journal.empty:
                df_journal["No_Akun"] = df_journal["No_Akun"].astype(str).apply(clean_account_number)
                df_journal["DEBIT"] = df_journal["DEBIT"].apply(lambda v: safe_float(v, 0.0))
                df_journal["KREDIT"] = df_journal["KREDIT"].apply(lambda v: safe_float(v, 0.0))
        return tersimpan

    tab1, tab2, tab3, tab4 = st.tabs(
        [
            "✍️ Jurnal Umum & Pengeluaran / Top Up Petty Cash",
            "📈 Laba Rugi, Neraca Saldo & Profit Per Project",
            "🏦 Rekonsiliasi Bank BCA (CSV)",
            "🧾 Pusat Pelaporan Pajak (PPN & PPh 23)",
        ]
    )

    with tab1:
        col_topup, col_exp = st.columns(2, gap="large")

        with col_topup:
            st.subheader("💵 Top Up Petty Cash (Kas Kecil)")
            st.caption("Debit 110 (Kas/Bank Petty Cash) dan Kredit 112 (Bank BCA).")
            with st.form("form_topup_petty_cash", clear_on_submit=True):
                tgl_topup = st.date_input("Tanggal Top Up", value=datetime.now().date(), key="tgl_topup")
                nominal_topup = st.number_input(
                    "Nominal Top Up (Rp)", min_value=0.0, step=50000.0, format="%.2f", key="nom_topup"
                )
                ref_topup = st.text_input("No. Referensi / Bukti Transfer", placeholder="TRF-BCA-001", key="ref_topup")
                submit_topup = st.form_submit_button("💾 Simpan Top Up Petty Cash", type="primary", use_container_width=True)

                if submit_topup:
                    if nominal_topup <= 0:
                        set_flash("warning", "Nominal Top Up harus lebih besar dari Rp 0.")
                        st.rerun()
                    else:
                        tgl_str = tgl_topup.strftime("%Y-%m-%d")
                        no_ref_final = (
                            ref_topup.strip()
                            if ref_topup.strip()
                            else generate_transaction_number(df_trans, "TopUp", "PettyCash")
                        )
                        entries_topup = [
                            {
                                "No_Akun": "110",
                                "Nama_Akun": _nama_akun_coa("110", "Kas/Bank (Petty Cash)"),
                                "DEBIT": round(float(nominal_topup), 2),
                                "KREDIT": 0.0,
                            },
                            {
                                "No_Akun": "112",
                                "Nama_Akun": _nama_akun_coa("112", "Bank BCA"),
                                "DEBIT": 0.0,
                                "KREDIT": round(float(nominal_topup), 2),
                            },
                        ]
                        ok_topup = _simpan_jurnal(
                            tanggal_str=tgl_str,
                            no_ref_str=no_ref_final,
                            entries_list=entries_topup,
                            id_transaksi_str=no_ref_final,
                            penerima_komisi="-",
                        )
                        if ok_topup:
                            set_flash(
                                "success",
                                f"Top Up Petty Cash sebesar {format_rupiah(nominal_topup)} (Ref: {no_ref_final}) berhasil dicatat oleh {_actor_username}.",
                            )
                        else:
                            set_flash("warning", f"Jurnal Top Up dengan referensi {no_ref_final} terdeteksi duplikat / tidak tersimpan.")
                        st.rerun()

        with col_exp:
            st.subheader("🧾 Pencatatan Pengeluaran Biaya")
            st.caption("Pilih akun Beban dari COA, sumber kas 112/110, dan hubungkan ke ID_Transaksi proyek jika akun 500 HPP.")

            if not df_coa.empty:
                akun_beban_df = df_coa[
                    df_coa["No_Akun"].str.startswith(("5", "6", "7", "8"))
                    | df_coa["Kelompok"].str.lower().str.contains("beban|biaya|hpp|expense")
                ].copy()
                if akun_beban_df.empty:
                    akun_beban_df = df_coa.copy()
                beban_map = {
                    f"{r['No_Akun']} - {r['Nama_Akun']}": str(r["No_Akun"])
                    for _, r in akun_beban_df.iterrows()
                }
            else:
                beban_map = {
                    "500 - Harga Pokok Penjualan (HPP)": "500",
                    "510 - Beban Gaji & Honor": "510",
                    "520 - Beban Operasional & Administrasi": "520",
                }

            proyek_opsi = [""]
            if df_trans is not None and not df_trans.empty and "id_transaksi" in df_trans.columns:
                daftar_id_trx = sorted(
                    [str(x).strip() for x in df_trans["id_transaksi"].dropna().unique() if str(x).strip()]
                )
                proyek_opsi.extend(daftar_id_trx)

            with st.form("form_pengeluaran_biaya", clear_on_submit=True):
                tgl_exp = st.date_input("Tanggal Pengeluaran", value=datetime.now().date(), key="tgl_exp")
                sumber_kas_sel = st.selectbox(
                    "Sumber Kas / Bank (Kredit)",
                    options=[
                        f"112 - {_nama_akun_coa('112', 'Bank BCA')}",
                        f"110 - {_nama_akun_coa('110', 'Kas/Bank (Petty Cash)')}",
                    ],
                    key="sumber_kas_exp",
                )
                sumber_kas_kode = sumber_kas_sel.split(" - ")[0].strip()

                akun_beban_sel = st.selectbox(
                    "Akun Beban / HPP (Debit)",
                    options=list(beban_map.keys()),
                    key="akun_beban_exp",
                )
                akun_beban_kode = beban_map[akun_beban_sel]
                akun_beban_nama = _nama_akun_coa(
                    akun_beban_kode,
                    akun_beban_sel.split(" - ", 1)[1] if " - " in akun_beban_sel else akun_beban_sel,
                )

                nominal_exp = st.number_input(
                    "Nominal Pengeluaran (Rp)", min_value=0.0, step=10000.0, format="%.2f", key="nom_exp"
                )
                ref_exp = st.text_input("No. Referensi / Bukti", placeholder="EXP-001", key="ref_exp")

                hubungkan_proyek = st.checkbox(
                    "Hubungkan ke ID_Transaksi Proyek (otomatis aktif jika akun 500 HPP)",
                    value=(akun_beban_kode == "500"),
                    key="hubungkan_proyek_exp",
                )
                col_p1, col_p2 = st.columns(2)
                with col_p1:
                    pilih_id_trx = st.selectbox(
                        "Pilih ID_Transaksi Proyek",
                        options=proyek_opsi,
                        format_func=lambda v: "-- Pilih ID_Transaksi --" if v == "" else v,
                        key="pilih_id_trx_exp",
                    )
                with col_p2:
                    input_id_trx_manual = st.text_input(
                        "Atau Ketik ID_Transaksi Manual", placeholder="INV/NPU/... atau PRJ-001", key="input_id_trx_exp"
                    )

                submit_exp = st.form_submit_button("💾 Simpan Pengeluaran", type="primary", use_container_width=True)

                if submit_exp:
                    if nominal_exp <= 0:
                        set_flash("warning", "Nominal pengeluaran harus lebih besar dari Rp 0.")
                        st.rerun()
                    else:
                        id_trx_tautan = ""
                        if hubungkan_proyek or akun_beban_kode == "500":
                            id_trx_tautan = input_id_trx_manual.strip() or pilih_id_trx.strip()

                        tgl_str = tgl_exp.strftime("%Y-%m-%d")
                        no_ref_final = (
                            ref_exp.strip()
                            if ref_exp.strip()
                            else generate_transaction_number(df_trans, "Expense", id_trx_tautan or "Umum")
                        )
                        nominal_bulat = round(float(nominal_exp), 2)

                        entries_exp = [
                            {
                                "No_Akun": akun_beban_kode,
                                "Nama_Akun": akun_beban_nama,
                                "DEBIT": nominal_bulat,
                                "KREDIT": 0.0,
                            },
                            {
                                "No_Akun": sumber_kas_kode,
                                "Nama_Akun": _nama_akun_coa(sumber_kas_kode, sumber_kas_sel),
                                "DEBIT": 0.0,
                                "KREDIT": nominal_bulat,
                            },
                        ]
                        ok_exp = _simpan_jurnal(
                            tanggal_str=tgl_str,
                            no_ref_str=no_ref_final,
                            entries_list=entries_exp,
                            id_transaksi_str=id_trx_tautan,
                            penerima_komisi="-",
                        )
                        if ok_exp:
                            set_flash(
                                "success",
                                f"Pengeluaran {format_rupiah(nominal_bulat)} ({akun_beban_kode} - {akun_beban_nama}) tersimpan di jurnal.",
                            )
                        else:
                            set_flash("warning", f"Jurnal pengeluaran dengan No_Ref {no_ref_final} sudah ada atau tidak tersimpan.")
                        st.rerun()

        st.divider()
        st.subheader("📜 Histori Jurnal (`journal`)")
        if df_journal is None or df_journal.empty:
            st.info("Belum ada data jurnal tercatat.")
        else:
            f1, f2, f3 = st.columns([1.5, 1.5, 2])
            with f1:
                flt_akun = st.text_input("Filter No_Akun / Nama_Akun", placeholder="112 atau BCA", key="jrn_flt_akun")
            with f2:
                flt_id_trx = st.text_input("Filter ID_Transaksi", placeholder="INV/ atau PRJ-", key="jrn_flt_idtrx")
            with f3:
                flt_ref = st.text_input("Filter No_Ref / Penerima_Komisi", placeholder="Cari referensi...", key="jrn_flt_ref")

            df_j_view = df_journal.copy()
            if flt_akun.strip():
                qa = flt_akun.strip().lower()
                df_j_view = df_j_view[
                    df_j_view["No_Akun"].astype(str).str.lower().str.contains(qa, na=False)
                    | df_j_view["Nama_Akun"].astype(str).str.lower().str.contains(qa, na=False)
                ]
            if flt_id_trx.strip():
                qi = flt_id_trx.strip().lower()
                df_j_view = df_j_view[df_j_view["ID_Transaksi"].astype(str).str.lower().str.contains(qi, na=False)]
            if flt_ref.strip():
                qr = flt_ref.strip().lower()
                df_j_view = df_j_view[
                    df_j_view["No_Ref"].astype(str).str.lower().str.contains(qr, na=False)
                    | df_j_view["Penerima_Komisi"].astype(str).str.lower().str.contains(qr, na=False)
                ]

            df_j_show = df_j_view.copy()
            df_j_show["DEBIT_Fmt"] = df_j_show["DEBIT"].apply(format_rupiah)
            df_j_show["KREDIT_Fmt"] = df_j_show["KREDIT"].apply(format_rupiah)
            cols_j_out = [
                c
                for c in [
                    "id",
                    "Tanggal",
                    "No_Ref",
                    "ID_Transaksi",
                    "No_Akun",
                    "Nama_Akun",
                    "DEBIT_Fmt",
                    "KREDIT_Fmt",
                    "Penerima_Komisi",
                ]
                if c in df_j_show.columns
            ]
            st.dataframe(
                df_j_show[cols_j_out].rename(columns={"DEBIT_Fmt": "DEBIT", "KREDIT_Fmt": "KREDIT"}),
                use_container_width=True,
                hide_index=True,
            )

    with tab2:
        st.subheader("📉 Laporan Laba Rugi Berjalan")

        mutasi_per_akun: dict[str, dict[str, float]] = {}
        for _, jr in df_journal.iterrows():
            kd = clean_account_number(jr.get("No_Akun"))
            if not kd:
                continue
            if kd not in mutasi_per_akun:
                mutasi_per_akun[kd] = {"DEBIT": 0.0, "KREDIT": 0.0}
            mutasi_per_akun[kd]["DEBIT"] += safe_float(jr.get("DEBIT"), 0.0)
            mutasi_per_akun[kd]["KREDIT"] += safe_float(jr.get("KREDIT"), 0.0)

        total_pendapatan = 0.0
        total_hpp = 0.0
        total_beban = 0.0
        rincian_lr = []

        semua_akun = sorted(set(list(df_coa["No_Akun"].tolist()) + list(mutasi_per_akun.keys())))
        for kd in semua_akun:
            d_val = mutasi_per_akun.get(kd, {}).get("DEBIT", 0.0)
            k_val = mutasi_per_akun.get(kd, {}).get("KREDIT", 0.0)
            coa_match = df_coa[df_coa["No_Akun"] == kd]
            kelompok_str = str(coa_match.iloc[0]["Kelompok"]).lower() if not coa_match.empty else ""
            nama_ak = _nama_akun_coa(kd)

            if kd.startswith("4") or "pendapatan" in kelompok_str:
                nilai_lr = round(k_val - d_val, 2)
                if abs(nilai_lr) > 0:
                    total_pendapatan += nilai_lr
                    rincian_lr.append({"Kelompok": "Pendapatan", "No_Akun": kd, "Nama_Akun": nama_ak, "Nilai": nilai_lr})
            elif kd.startswith("50") or "hpp" in kelompok_str:
                nilai_lr = round(d_val - k_val, 2)
                if abs(nilai_lr) > 0:
                    total_hpp += nilai_lr
                    rincian_lr.append({"Kelompok": "HPP", "No_Akun": kd, "Nama_Akun": nama_ak, "Nilai": nilai_lr})
            elif kd.startswith(("5", "6", "7", "8")) or "beban" in kelompok_str or "biaya" in kelompok_str:
                nilai_lr = round(d_val - k_val, 2)
                if abs(nilai_lr) > 0:
                    total_beban += nilai_lr
                    rincian_lr.append({"Kelompok": "Beban", "No_Akun": kd, "Nama_Akun": nama_ak, "Nilai": nilai_lr})

        laba_kotor = round(total_pendapatan - total_hpp, 2)
        laba_bersih = round(laba_kotor - total_beban, 2)

        lr1, lr2, lr3, lr4 = st.columns(4)
        lr1.metric("Pendapatan", format_rupiah(total_pendapatan))
        lr2.metric("HPP", format_rupiah(total_hpp))
        lr3.metric("Beban Operasional", format_rupiah(total_beban))
        lr4.metric("Laba / Rugi Bersih", format_rupiah(laba_bersih), delta=format_rupiah(laba_kotor))

        if rincian_lr:
            df_lr_out = pd.DataFrame(rincian_lr)
            df_lr_out["Nominal"] = df_lr_out["Nilai"].apply(format_rupiah)
            st.dataframe(df_lr_out[["Kelompok", "No_Akun", "Nama_Akun", "Nominal"]], use_container_width=True, hide_index=True)

        st.divider()
        st.subheader("🏗️ Analisis Profitabilitas Per Project")
        st.caption("Menggabungkan Pendapatan, HPP / Shared PO, Pengeluaran Kas Jurnal, dan Komisi berdasarkan ID proyek / ID_Transaksi.")

        project_keys: set[str] = set()
        if df_trans is not None and not df_trans.empty and "id_transaksi" in df_trans.columns:
            for _, tr in df_trans.iterrows():
                ref_q = str(tr.get("Ref_Quotation_Terkait") or "").strip()
                tid = str(tr.get("id_transaksi") or "").strip()
                if ref_q and ref_q != "-":
                    project_keys.add(ref_q)
                elif tid:
                    project_keys.add(tid)

        if not df_journal.empty and "ID_Transaksi" in df_journal.columns:
            for val_j in df_journal["ID_Transaksi"].dropna().unique():
                s_j = str(val_j).strip()
                if s_j:
                    project_keys.add(s_j)

        if df_komisi is not None and not df_komisi.empty and "id_transaksi" in df_komisi.columns:
            for val_k in df_komisi["id_transaksi"].dropna().unique():
                s_k = str(val_k).strip()
                if s_k:
                    project_keys.add(s_k)

        if not project_keys:
            st.info("Belum ada data proyek / ID_Transaksi untuk dianalisis.")
        else:
            profit_table = []
            for pkey in sorted(project_keys):
                pendapatan_p = 0.0
                hpp_shared_po_p = 0.0
                rekanan_p = "-"

                if df_trans is not None and not df_trans.empty:
                    for _, tr in df_trans.iterrows():
                        tid = str(tr.get("id_transaksi") or "").strip()
                        ref_q = str(tr.get("Ref_Quotation_Terkait") or "").strip()
                        cocok_p = (
                            tid == pkey
                            or ref_q == pkey
                            or transaction_id_matches(tid, pkey)
                            or transaction_id_matches(ref_q, pkey)
                        )
                        if not cocok_p:
                            continue

                        jenis_l = str(tr.get("Jenis") or "").strip().lower()
                        nilai_t = safe_float(tr.get("Jumlah_Subtotal"), 0.0)
                        if nilai_t <= 0:
                            nilai_t = safe_float(tr.get("Total"), 0.0)

                        if "po" in jenis_l or "purchase" in jenis_l:
                            hpp_shared_po_p += nilai_t
                        elif "quo" not in jenis_l and "penawaran" not in jenis_l:
                            pendapatan_p += nilai_t
                            if rekanan_p == "-":
                                rekanan_p = str(tr.get("nama_rekanan") or "-")

                pengeluaran_kas_p = 0.0
                if not df_journal.empty:
                    for _, jr in df_journal.iterrows():
                        jid_trx = str(jr.get("ID_Transaksi") or "").strip()
                        if jid_trx == pkey or transaction_id_matches(jid_trx, pkey):
                            kd_ak = clean_account_number(jr.get("No_Akun"))
                            if kd_ak.startswith(("5", "6", "7", "8")) and kd_ak != "510":
                                pengeluaran_kas_p += max(
                                    0.0, safe_float(jr.get("DEBIT"), 0.0) - safe_float(jr.get("KREDIT"), 0.0)
                                )

                komisi_p = 0.0
                if df_komisi is not None and not df_komisi.empty:
                    for _, kr in df_komisi.iterrows():
                        kid_trx = str(kr.get("id_transaksi") or "").strip()
                        if kid_trx == pkey or transaction_id_matches(kid_trx, pkey):
                            komisi_p += safe_float(kr.get("nominal_komisi"), 0.0)

                total_biaya_p = round(hpp_shared_po_p + pengeluaran_kas_p + komisi_p, 2)
                profit_p = round(pendapatan_p - total_biaya_p, 2)
                margin_p = (profit_p / pendapatan_p * 100.0) if pendapatan_p > 0 else 0.0

                profit_table.append(
                    {
                        "ID Proyek / Ref": pkey,
                        "Rekanan": rekanan_p,
                        "Pendapatan": format_rupiah(pendapatan_p),
                        "HPP / Shared PO": format_rupiah(hpp_shared_po_p),
                        "Pengeluaran Kas": format_rupiah(pengeluaran_kas_p),
                        "Komisi": format_rupiah(komisi_p),
                        "Profit Bersih": format_rupiah(profit_p),
                        "Margin": f"{margin_p:.1f}%",
                    }
                )

            st.dataframe(pd.DataFrame(profit_table), use_container_width=True, hide_index=True)

        st.divider()
        st.subheader("📊 Neraca Saldo (Trial Balance)")

        total_ns_debit = 0.0
        total_ns_kredit = 0.0
        ns_rows = []

        for kd in semua_akun:
            d_v = mutasi_per_akun.get(kd, {}).get("DEBIT", 0.0)
            k_v = mutasi_per_akun.get(kd, {}).get("KREDIT", 0.0)
            selisih_ak = round(d_v - k_v, 2)
            saldo_d = selisih_ak if selisih_ak > 0 else 0.0
            saldo_k = abs(selisih_ak) if selisih_ak < 0 else 0.0

            total_ns_debit += saldo_d
            total_ns_kredit += saldo_k

            ns_rows.append(
                {
                    "No_Akun": kd,
                    "Nama_Akun": _nama_akun_coa(kd),
                    "DEBIT": format_rupiah(saldo_d),
                    "KREDIT": format_rupiah(saldo_k),
                }
            )

        selisih_ns = round(abs(total_ns_debit - total_ns_kredit), 2)
        is_balanced_ns = selisih_ns < 0.01

        ns_c1, ns_c2, ns_c3 = st.columns([1.5, 1.5, 2])
        ns_c1.metric("Total DEBIT", format_rupiah(total_ns_debit))
        ns_c2.metric("Total KREDIT", format_rupiah(total_ns_kredit))
        with ns_c3:
            if is_balanced_ns:
                st.success(f"🟢 BALANCE — Selisih: {format_rupiah(selisih_ns)}")
            else:
                st.error(f"🔴 UNBALANCE — Selisih: {format_rupiah(selisih_ns)}")

        if ns_rows:
            st.dataframe(pd.DataFrame(ns_rows), use_container_width=True, hide_index=True)
        else:
            st.info("Belum ada mutasi jurnal untuk Neraca Saldo.")

    with tab3:
        st.subheader("🏦 Rekonsiliasi Bank BCA (CSV) — Akun 112")
        st.caption("Cocokkan otomatis mutasi CSV KlikBCA Bisnis dengan akun 112 pada tabel `journal`, lalu posting 1-klik yang selisih.")

        csv_bca_file = st.file_uploader("Upload File CSV Mutasi BCA", type=["csv"], key="bca_csv_uploader")
        if csv_bca_file is not None:
            try:
                raw_csv = csv_bca_file.getvalue()
                teks_csv = None
                for enc in ("utf-8-sig", "utf-8", "latin-1", "cp1252"):
                    try:
                        teks_csv = raw_csv.decode(enc)
                        break
                    except UnicodeDecodeError:
                        continue
                if teks_csv is None:
                    teks_csv = raw_csv.decode("utf-8", errors="replace")

                baris_non_kosong = [ln for ln in teks_csv.splitlines() if ln.strip()]
                pemisah = ";" if (baris_non_kosong and baris_non_kosong[0].count(";") > baris_non_kosong[0].count(",")) else ","
                baris_data = [
                    ln
                    for ln in baris_non_kosong
                    if not any(
                        kata in ln.lower()
                        for kata in ("account no", "no. rekening", "periode", "period", "saldo awal", "beginning balance")
                    )
                ]

                df_csv = pd.read_csv(io.StringIO("\n".join(baris_data)), sep=pemisah)
                df_csv.columns = [str(c).strip() for c in df_csv.columns]

                if df_csv.empty:
                    st.warning("Tidak ada baris mutasi yang dapat dibaca dari CSV.")
                else:
                    daftar_kol = list(df_csv.columns)
                    m_c1, m_c2, m_c3, m_c4 = st.columns(4)
                    with m_c1:
                        kol_tgl_csv = st.selectbox("Kolom Tanggal", options=daftar_kol, index=0, key="bca_map_tgl")
                    with m_c2:
                        kol_ket_csv = st.selectbox(
                            "Kolom Keterangan", options=daftar_kol, index=min(1, len(daftar_kol) - 1), key="bca_map_ket"
                        )
                    with m_c3:
                        opsi_nom = ["(Deteksi Angka Otomatis)"] + daftar_kol
                        def_nom_i = 0
                        for i_c, nm_c in enumerate(daftar_kol):
                            if any(k in nm_c.lower() for k in ("amount", "mutasi", "nominal", "jumlah", "debit", "kredit")):
                                def_nom_i = i_c + 1
                                break
                        kol_nom_csv = st.selectbox("Kolom Nominal", options=opsi_nom, index=def_nom_i, key="bca_map_nom")
                    with m_c4:
                        opsi_dk = ["(Gunakan Tanda +/-)"] + daftar_kol
                        kol_dk_csv = st.selectbox("Kolom D/K (Opsional)", options=opsi_dk, index=0, key="bca_map_dk")

                    jrn_112 = (
                        df_journal[df_journal["No_Akun"].astype(str) == "112"].copy()
                        if not df_journal.empty
                        else pd.DataFrame(columns=["id", "Tanggal", "No_Ref", "DEBIT", "KREDIT"])
                    )
                    jrn_112["mutasi_112"] = jrn_112["DEBIT"] - jrn_112["KREDIT"]
                    jrn_112["terpakai"] = False

                    hasil_rek = []
                    for idx_b, r_csv in df_csv.iterrows():
                        tgl_b = str(r_csv.get(kol_tgl_csv) or "").strip()
                        ket_b = str(r_csv.get(kol_ket_csv) or "").strip()
                        if not tgl_b and not ket_b:
                            continue

                        if kol_nom_csv != "(Deteksi Angka Otomatis)":
                            nom_b = safe_float(r_csv.get(kol_nom_csv), 0.0)
                        else:
                            nom_b = 0.0
                            for cell_v in reversed(list(r_csv.values)):
                                v_chk = safe_float(cell_v, 0.0)
                                if abs(v_chk) > 0:
                                    nom_b = v_chk
                                    break

                        mutasi_signed = nom_b
                        if kol_dk_csv != "(Gunakan Tanda +/-)":
                            kode_dk = str(r_csv.get(kol_dk_csv) or "").strip().upper()
                            if kode_dk in {"CR", "K", "KREDIT", "CREDIT", "C"}:
                                mutasi_signed = abs(nom_b)
                            elif kode_dk in {"DB", "D", "DEBIT", "DEBET"}:
                                mutasi_signed = -abs(nom_b)

                        ref_cocok = ""
                        for j_i, j_r in jrn_112.iterrows():
                            if j_r["terpakai"]:
                                continue
                            if abs(safe_float(j_r["mutasi_112"], 0.0) - mutasi_signed) < 0.01:
                                j_tgl = str(j_r.get("Tanggal") or "").strip()
                                if not tgl_b or not j_tgl or (tgl_b in j_tgl) or (j_tgl in tgl_b):
                                    ref_cocok = str(j_r.get("No_Ref") or j_r.get("id") or "")
                                    jrn_112.at[j_i, "terpakai"] = True
                                    break

                        if not ref_cocok:
                            for j_i, j_r in jrn_112.iterrows():
                                if j_r["terpakai"]:
                                    continue
                                if abs(safe_float(j_r["mutasi_112"], 0.0) - mutasi_signed) < 0.01:
                                    ref_cocok = str(j_r.get("No_Ref") or j_r.get("id") or "")
                                    jrn_112.at[j_i, "terpakai"] = True
                                    break

                        hasil_rek.append(
                            {
                                "Baris": idx_b + 1,
                                "Tanggal": tgl_b,
                                "Keterangan": ket_b,
                                "Mutasi_112": round(mutasi_signed, 2),
                                "Mutasi (Rp)": format_rupiah(mutasi_signed),
                                "Status": "✅ Cocok" if ref_cocok else "⚠️ Selisih",
                                "No_Ref Cocok": ref_cocok,
                            }
                        )

                    df_hasil_rek = pd.DataFrame(hasil_rek)
                    if not df_hasil_rek.empty:
                        st.dataframe(
                            df_hasil_rek[["Baris", "Tanggal", "Keterangan", "Mutasi (Rp)", "Status", "No_Ref Cocok"]],
                            use_container_width=True,
                            hide_index=True,
                        )

                        df_selisih = df_hasil_rek[df_hasil_rek["No_Ref Cocok"] == ""].copy()
                        if not df_selisih.empty:
                            st.markdown("#### ⚡ Posting 1-Klik Mutasi Selisih ke Jurnal")
                            akun_lawan_dict = {
                                f"{r['No_Akun']} - {r['Nama_Akun']}": str(r["No_Akun"])
                                for _, r in df_coa.iterrows()
                                if str(r["No_Akun"]) != "112"
                            }
                            if not akun_lawan_dict:
                                akun_lawan_dict = {"410 - Pendapatan Usaha / Penjualan": "410", "520 - Beban Operasional & Administrasi": "520"}

                            for _, s_row in df_selisih.iterrows():
                                no_b = int(s_row["Baris"])
                                m_mut = safe_float(s_row["Mutasi_112"], 0.0)
                                tgl_s = str(s_row["Tanggal"]) or datetime.now().strftime("%Y-%m-%d")
                                ket_s = str(s_row["Keterangan"]) or f"Mutasi BCA #{no_b}"
                                ref_unik = f"BCA-{no_b}-{tgl_s}-{abs(m_mut):.2f}"

                                sudah_ada = False
                                if not df_journal.empty and "No_Ref" in df_journal.columns:
                                    sudah_ada = bool((df_journal["No_Ref"].astype(str) == ref_unik).any())

                                sc1, sc2, sc3 = st.columns([3.2, 2.0, 1.3])
                                with sc1:
                                    st.write(f"**#{no_b}** ({tgl_s}) — {ket_s} | **{format_rupiah(m_mut)}**")
                                with sc2:
                                    lawan_pick = st.selectbox(
                                        f"Akun Lawan #{no_b}",
                                        options=list(akun_lawan_dict.keys()),
                                        key=f"bca_lawan_{no_b}",
                                        label_visibility="collapsed",
                                    )
                                with sc3:
                                    if sudah_ada:
                                        st.button("✔️ Tercatat", key=f"bca_done_{no_b}", disabled=True, use_container_width=True)
                                    else:
                                        if st.button("➕ Jurnal 1-Klik", key=f"bca_post_{no_b}", type="primary", use_container_width=True):
                                            kd_lawan = akun_lawan_dict[lawan_pick]
                                            nm_lawan = _nama_akun_coa(kd_lawan, lawan_pick)
                                            nm_112 = _nama_akun_coa("112", "Bank BCA")
                                            abs_mut = round(abs(m_mut), 2)

                                            if m_mut >= 0:
                                                ent_bca = [
                                                    {"No_Akun": "112", "Nama_Akun": nm_112, "DEBIT": abs_mut, "KREDIT": 0.0},
                                                    {"No_Akun": kd_lawan, "Nama_Akun": nm_lawan, "DEBIT": 0.0, "KREDIT": abs_mut},
                                                ]
                                            else:
                                                ent_bca = [
                                                    {"No_Akun": kd_lawan, "Nama_Akun": nm_lawan, "DEBIT": abs_mut, "KREDIT": 0.0},
                                                    {"No_Akun": "112", "Nama_Akun": nm_112, "DEBIT": 0.0, "KREDIT": abs_mut},
                                                ]

                                            ok_b = _simpan_jurnal(
                                                tanggal_str=tgl_s,
                                                no_ref_str=ref_unik,
                                                entries_list=ent_bca,
                                                id_transaksi_str="",
                                                penerima_komisi="-",
                                            )
                                            set_flash(
                                                "success" if ok_b else "warning",
                                                f"Mutasi BCA #{no_b} berhasil dijurnal." if ok_b else f"Mutasi BCA #{no_b} sudah tercatat.",
                                            )
                                            st.rerun()
            except Exception as err_csv:
                st.error(f"Gagal memproses CSV BCA: {err_csv}")

    with tab4:
        st.subheader("🧾 Pusat Pelaporan Pajak (PPN & PPh 23)")
        st.caption(f"Tarif aktif: **PPN {_ppn_persen:g}%** | **PPh 23 {_pph23_persen:g}%**")

        ppn_keluaran_220 = round(
            mutasi_per_akun.get("220", {}).get("KREDIT", 0.0) - mutasi_per_akun.get("220", {}).get("DEBIT", 0.0),
            2,
        )
        ppn_masukan_140 = round(
            mutasi_per_akun.get("140", {}).get("DEBIT", 0.0) - mutasi_per_akun.get("140", {}).get("KREDIT", 0.0),
            2,
        )
        selisih_ppn = round(ppn_keluaran_220 - ppn_masukan_140, 2)

        st.markdown("#### Rekap PPN (Akun 220 vs Akun 140)")
        pk1, pk2, pk3 = st.columns(3)
        pk1.metric("PPN Keluaran (220)", format_rupiah(ppn_keluaran_220))
        pk2.metric("PPN Masukan (140)", format_rupiah(ppn_masukan_140))
        with pk3:
            if selisih_ppn >= 0:
                st.metric("PPN Kurang Bayar", format_rupiah(selisih_ppn), delta="Kurang Bayar")
            else:
                st.metric("PPN Lebih Bayar", format_rupiah(abs(selisih_ppn)), delta="Lebih Bayar")

        st.divider()

        um_pph23_141 = round(
            mutasi_per_akun.get("141", {}).get("DEBIT", 0.0) - mutasi_per_akun.get("141", {}).get("KREDIT", 0.0),
            2,
        )
        utang_pph23_260 = round(
            mutasi_per_akun.get("260", {}).get("KREDIT", 0.0) - mutasi_per_akun.get("260", {}).get("DEBIT", 0.0),
            2,
        )

        st.markdown("#### Rekap PPh 23 (Akun 141 vs Akun 260)")
        p23_1, p23_2 = st.columns(2)
        p23_1.metric("Uang Muka PPh 23 (141)", format_rupiah(um_pph23_141))
        p23_2.metric("Utang PPh 23 (260)", format_rupiah(utang_pph23_260))

        pajak_rows = []
        for kd_p in ("140", "141", "220", "260"):
            d_p = mutasi_per_akun.get(kd_p, {}).get("DEBIT", 0.0)
            k_p = mutasi_per_akun.get(kd_p, {}).get("KREDIT", 0.0)
            saldo_p = round((k_p - d_p) if kd_p in ("220", "260") else (d_p - k_p), 2)
            pajak_rows.append(
                {
                    "No_Akun": kd_p,
                    "Nama_Akun": _nama_akun_coa(kd_p),
                    "DEBIT": format_rupiah(d_p),
                    "KREDIT": format_rupiah(k_p),
                    "Saldo": format_rupiah(saldo_p),
                }
            )
        st.dataframe(pd.DataFrame(pajak_rows), use_container_width=True, hide_index=True)


# ==============================================================================
# MODUL 5: KOMISI & PROYEK
# ==============================================================================
elif active_page == "5. Komisi & Proyek":
    st.title("🤝 Komisi & Proyek")

    df_trans = _safe_load("transaksi")
    df_komisi = _safe_load("komisi")
    df_journal = _safe_load("journal")
    df_coa = _safe_load("coa")

    if df_komisi is None or df_komisi.empty:
        df_komisi = pd.DataFrame(
            columns=[
                "id_komisi",
                "id_transaksi",
                "nama_rekanan",
                "penerima_komisi",
                "nilai_proyek",
                "persen_komisi",
                "nominal_komisi",
                "tanggal_tarik",
                "status_komisi",
            ]
        )

    basis_per_trx: dict[str, dict[str, object]] = {}
    if df_trans is not None and not df_trans.empty and "id_transaksi" in df_trans.columns:
        for _, tr in df_trans.iterrows():
            tid = str(tr.get("id_transaksi") or "").strip()
            if not tid:
                continue
            jenis_l = str(tr.get("Jenis") or "").strip().lower()
            if "po" in jenis_l or "purchase" in jenis_l:
                continue

            sub_v = safe_float(tr.get("Jumlah_Subtotal"), 0.0)
            pjk_v = safe_float(tr.get("Pajak"), 0.0)
            tot_v = safe_float(tr.get("Total"), round(sub_v + pjk_v, 2))
            if sub_v <= 0 and tot_v > 0:
                sub_v = round(tot_v / (1.0 + (_ppn_persen / 100.0)), 2) if pjk_v > 0 else tot_v

            sisa_piu = get_outstanding_amount(tr, df_journal)
            terbayar_v = round(max(0.0, tot_v - sisa_piu), 2)
            pph23_est = round(sub_v * (_pph23_persen / 100.0), 2) if is_services_category(tr.get("Kategori_Transaksi")) else 0.0
            net_bank_v = round(max(0.0, (terbayar_v if terbayar_v > 0 else tot_v) - pph23_est), 2)
            dpp_net_v = round(max(0.0, sub_v - pph23_est), 2)

            basis_per_trx[tid] = {
                "nama_rekanan": str(tr.get("nama_rekanan") or "-"),
                "Total Gross": round(tot_v, 2),
                "Net Masuk Bank": net_bank_v,
                "DPP": round(sub_v, 2),
                "DPP Net": dpp_net_v,
            }

    st.subheader("🧮 Input & Pencairan Komisi Adaptif 2-Arah (Persentase ↔ Nominal)")

    opsi_id_trx = sorted(list(basis_per_trx.keys())) if basis_per_trx else ["MANUAL-TRX"]
    c_top1, c_top2, c_top3 = st.columns(3)
    with c_top1:
        pilih_trx_kom = st.selectbox("Pilih ID_Transaksi / Proyek", options=opsi_id_trx, key="kom_id_trx_sel")
    with c_top2:
        basis_kom_sel = st.selectbox(
            "Basis Perhitungan",
            options=["Total Gross", "Net Masuk Bank", "DPP", "DPP Net"],
            key="kom_basis_sel",
        )
    with c_top3:
        arah_kom = st.radio(
            "Arah Input Adaptif",
            options=["Persentase (%) → Nominal", "Nominal (Rp) → Persentase"],
            horizontal=True,
            key="kom_arah_2arah",
        )

    info_trx_kom = basis_per_trx.get(
        pilih_trx_kom,
        {"nama_rekanan": "", "Total Gross": 0.0, "Net Masuk Bank": 0.0, "DPP": 0.0, "DPP Net": 0.0},
    )
    nilai_basis_default = safe_float(info_trx_kom.get(basis_kom_sel), 0.0)

    b1, b2, b3 = st.columns(3)
    with b1:
        nilai_proyek_in = st.number_input(
            f"Nilai Proyek / Basis ({basis_kom_sel}) (Rp)",
            min_value=0.0,
            value=float(nilai_basis_default),
            step=100000.0,
            format="%.2f",
            key="kom_nilai_proyek",
        )

    if "kom_pct_val" not in st.session_state:
        st.session_state["kom_pct_val"] = 5.0
    if "kom_nom_val" not in st.session_state:
        st.session_state["kom_nom_val"] = round((nilai_proyek_in * 5.0) / 100.0, 2)

    def _sync_dari_persen():
        p_in = safe_float(st.session_state.get("kom_pct_input"), 0.0)
        b_in = safe_float(st.session_state.get("kom_nilai_proyek"), 0.0)
        st.session_state["kom_pct_val"] = p_in
        st.session_state["kom_nom_val"] = round((b_in * p_in) / 100.0, 2)

    def _sync_dari_nominal():
        n_in = safe_float(st.session_state.get("kom_nom_input"), 0.0)
        b_in = safe_float(st.session_state.get("kom_nilai_proyek"), 0.0)
        st.session_state["kom_nom_val"] = n_in
        st.session_state["kom_pct_val"] = round((n_in / b_in) * 100.0, 4) if b_in > 0 else 0.0

    if arah_kom.startswith("Persentase"):
        with b2:
            pct_final = st.number_input(
                "Persentase Komisi (%)",
                min_value=0.0,
                max_value=100.0,
                value=float(st.session_state["kom_pct_val"]),
                step=0.5,
                format="%.2f",
                key="kom_pct_input",
                on_change=_sync_dari_persen,
            )
        nom_final = round((nilai_proyek_in * pct_final) / 100.0, 2)
        st.session_state["kom_nom_val"] = nom_final
        with b3:
            st.metric("Nominal Komisi (Rp)", format_rupiah(nom_final))
    else:
        with b2:
            nom_final = st.number_input(
                "Nominal Komisi (Rp)",
                min_value=0.0,
                value=float(st.session_state["kom_nom_val"]),
                step=50000.0,
                format="%.2f",
                key="kom_nom_input",
                on_change=_sync_dari_nominal,
            )
        pct_final = round((nom_final / nilai_proyek_in) * 100.0, 4) if nilai_proyek_in > 0 else 0.0
        st.session_state["kom_pct_val"] = pct_final
        with b3:
            st.metric("Persentase Komisi (%)", f"{pct_final:.2f}%")

    with st.form("form_komisi_proyek", clear_on_submit=True):
        f1, f2, f3 = st.columns(3)
        with f1:
            rek_kom_in = st.text_input(
                "Nama Rekanan / Customer",
                value=str(info_trx_kom.get("nama_rekanan") or ""),
                key="kom_nama_rekanan",
            )
        with f2:
            penerima_in = st.text_input("Penerima Komisi *", placeholder="Nama sales / PIC / marketing", key="kom_penerima")
        with f3:
            status_kom_in = st.selectbox(
                "Status Komisi",
                options=["Belum Ditarik", "Sudah Ditarik"],
                key="kom_status",
            )

        f4, f5 = st.columns(2)
        with f4:
            tgl_tarik_in = st.date_input("Tanggal Tarik / Pencatatan", value=datetime.now().date(), key="kom_tgl_tarik")
        with f5:
            akun_kas_kom_sel = st.selectbox(
                "Kas / Bank Pencairan (jika Sudah Ditarik)",
                options=["112 - Bank BCA", "110 - Kas/Bank (Petty Cash)"],
                key="kom_akun_kas",
            )

        submit_kom = st.form_submit_button("💾 Simpan Komisi", type="primary", use_container_width=True)
        if submit_kom:
            if not penerima_in.strip():
                set_flash("warning", "Nama penerima komisi wajib diisi.")
                st.rerun()
            elif nom_final <= 0:
                set_flash("warning", "Nominal komisi harus lebih besar dari Rp 0.")
                st.rerun()
            else:
                id_kom_baru = generate_transaction_number(df_trans, "Komisi", penerima_in.strip())
                tgl_tarik_str = tgl_tarik_in.strftime("%Y-%m-%d")

                insert_row(
                    "komisi",
                    {
                        "id_komisi": id_kom_baru,
                        "id_transaksi": pilih_trx_kom,
                        "nama_rekanan": rek_kom_in.strip(),
                        "penerima_komisi": penerima_in.strip(),
                        "nilai_proyek": round(float(nilai_proyek_in), 2),
                        "persen_komisi": round(float(pct_final), 4),
                        "nominal_komisi": round(float(nom_final), 2),
                        "tanggal_tarik": tgl_tarik_str,
                        "status_komisi": status_kom_in,
                    },
                )

                if status_kom_in == "Sudah Ditarik":
                    kode_kas_k = akun_kas_kom_sel.split(" - ")[0].strip()
                    nama_kas_k = akun_kas_kom_sel.split(" - ", 1)[1] if " - " in akun_kas_kom_sel else akun_kas_kom_sel
                    if df_coa is not None and not df_coa.empty:
                        m_kas = df_coa[df_coa["No_Akun"].astype(str).apply(clean_account_number) == kode_kas_k]
                        if not m_kas.empty:
                            nama_kas_k = str(m_kas.iloc[0]["Nama_Akun"])
                        m_510 = df_coa[df_coa["No_Akun"].astype(str).apply(clean_account_number) == "510"]
                        nama_510 = str(m_510.iloc[0]["Nama_Akun"]) if not m_510.empty else "Beban Gaji & Honor"
                    else:
                        nama_510 = "Beban Gaji & Honor"

                    entries_kom = [
                        {
                            "No_Akun": "510",
                            "Nama_Akun": nama_510,
                            "DEBIT": round(float(nom_final), 2),
                            "KREDIT": 0.0,
                        },
                        {
                            "No_Akun": kode_kas_k,
                            "Nama_Akun": nama_kas_k,
                            "DEBIT": 0.0,
                            "KREDIT": round(float(nom_final), 2),
                        },
                    ]
                    append_journal_entry(
                        tanggal=tgl_tarik_str,
                        no_ref=id_kom_baru,
                        entries=entries_kom,
                        id_transaksi=pilih_trx_kom,
                        penerima_komisi=penerima_in.strip(),
                    )

                set_flash(
                    "success",
                    f"Komisi {id_kom_baru} untuk {penerima_in.strip()} ({format_rupiah(nom_final)}) tersimpan.",
                )
                st.rerun()

    st.divider()
    st.subheader("📋 Log Komisi (`komisi`)")
    df_kom_now = _safe_load("komisi")
    if df_kom_now is None or df_kom_now.empty:
        st.info("Belum ada data komisi.")
    else:
        df_k_disp = df_kom_now.copy()
        df_k_disp["Nilai_Proyek_Fmt"] = df_k_disp["nilai_proyek"].apply(lambda v: format_rupiah(safe_float(v, 0.0)))
        df_k_disp["Persen_Fmt"] = df_k_disp["persen_komisi"].apply(lambda v: f"{safe_float(v, 0.0):.2f}%")
        df_k_disp["Nominal_Komisi_Fmt"] = df_k_disp["nominal_komisi"].apply(lambda v: format_rupiah(safe_float(v, 0.0)))
        cols_k = [
            c
            for c in [
                "id_komisi",
                "id_transaksi",
                "nama_rekanan",
                "penerima_komisi",
                "Nilai_Proyek_Fmt",
                "Persen_Fmt",
                "Nominal_Komisi_Fmt",
                "tanggal_tarik",
                "status_komisi",
            ]
            if c in df_k_disp.columns
        ]
        st.dataframe(
            df_k_disp[cols_k].rename(
                columns={
                    "Nilai_Proyek_Fmt": "nilai_proyek",
                    "Persen_Fmt": "persen_komisi",
                    "Nominal_Komisi_Fmt": "nominal_komisi",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )


# ==============================================================================
# MODUL 6: ARSIP DOKUMEN
# ==============================================================================
elif active_page == "6. Arsip Dokumen":
    st.title("🗂️ Arsip Dokumen Digital")

    ARCHIVE_DIR = Path("archives")
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

    df_dok = _safe_load("master_dokumen")
    df_trans = _safe_load("transaksi")

    if df_dok is None or df_dok.empty:
        df_dok = pd.DataFrame(
            columns=["id", "Tanggal_Upload", "Kategori", "ID_Transaksi", "Nama_File", "Path_File"]
        )

    tab_up_dok, tab_cari_dok = st.tabs(["⬆️ Upload Dokumen Digital", "🔍 Cari, Filter, Preview & Download"])

    with tab_up_dok:
        st.subheader("Unggah Berkas ke Folder `archives/`")
        with st.form("form_upload_master_dokumen", clear_on_submit=True):
            u1, u2 = st.columns(2)
            with u1:
                kategori_d = st.selectbox(
                    "Kategori Dokumen",
                    options=["Kontrak / SPK", "Invoice & Kwitansi", "Bukti Pembayaran", "Pajak & Faktur", "Lainnya"],
                )
            with u2:
                id_trx_d = st.text_input("ID_Transaksi Terkait (Opsional)", placeholder="INV/NPU/... atau PRJ-001")

            berkas_d = st.file_uploader(
                "Pilih Berkas Dokumen",
                type=["pdf", "png", "jpg", "jpeg", "webp", "xlsx", "xls", "csv", "doc", "docx", "txt"],
            )
            sub_dok = st.form_submit_button("💾 Simpan ke Arsip Dokumen", type="primary", use_container_width=True)

            if sub_dok:
                if berkas_d is None:
                    set_flash("warning", "Silakan pilih berkas dokumen terlebih dahulu.")
                    st.rerun()
                else:
                    tgl_up_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    ts_file = datetime.now().strftime("%Y%m%d_%H%M%S")
                    nama_asli = Path(berkas_d.name).name
                    path_simpan = ARCHIVE_DIR / f"{ts_file}_{nama_asli}"
                    with open(path_simpan, "wb") as f_bin:
                        f_bin.write(berkas_d.getbuffer())

                    insert_row(
                        "master_dokumen",
                        {
                            "Tanggal_Upload": tgl_up_str,
                            "Kategori": kategori_d,
                            "ID_Transaksi": id_trx_d.strip(),
                            "Nama_File": nama_asli,
                            "Path_File": str(path_simpan),
                        },
                    )
                    set_flash("success", f"Berkas '{nama_asli}' berhasil disimpan ke folder `archives/` dan dicatat ke `master_dokumen`.")
                    st.rerun()

    with tab_cari_dok:
        st.subheader("Cari, Filter, Preview & Download Berkas")
        df_dok_now = _safe_load("master_dokumen")
        if df_dok_now is None or df_dok_now.empty:
            st.info("Belum ada dokumen di tabel `master_dokumen`.")
        else:
            c_f1, c_f2, c_f3 = st.columns([2, 1.5, 1.5])
            with c_f1:
                q_nama = st.text_input("Cari Nama File", placeholder="Ketik nama file...", key="dok_q_nama")
            with c_f2:
                opsi_kat_d = ["Semua"] + sorted(
                    [str(x).strip() for x in df_dok_now["Kategori"].dropna().unique() if str(x).strip()]
                )
                q_kat_d = st.selectbox("Filter Kategori", options=opsi_kat_d, key="dok_q_kat")
            with c_f3:
                q_id_trx = st.text_input("Filter ID_Transaksi", placeholder="INV/ atau PRJ-", key="dok_q_idtrx")

            df_d_view = df_dok_now.copy()
            if q_nama.strip():
                qn = q_nama.strip().lower()
                df_d_view = df_d_view[df_d_view["Nama_File"].astype(str).str.lower().str.contains(qn, na=False)]
            if q_kat_d != "Semua":
                df_d_view = df_d_view[df_d_view["Kategori"].astype(str) == q_kat_d]
            if q_id_trx.strip():
                qt = q_id_trx.strip().lower()
                df_d_view = df_d_view[df_d_view["ID_Transaksi"].astype(str).str.lower().str.contains(qt, na=False)]

            st.dataframe(df_d_view, use_container_width=True, hide_index=True)

            if not df_d_view.empty:
                st.markdown("#### 👁️ Preview & Download")
                map_dok_pilih = {
                    f"#{r.get('id')} | {r.get('Nama_File')} ({r.get('Kategori')})": idx
                    for idx, r in df_d_view.iterrows()
                }
                pilih_dok_key = st.selectbox("Pilih Dokumen", options=list(map_dok_pilih.keys()), key="dok_preview_pick")
                row_dok_sel = df_d_view.loc[map_dok_pilih[pilih_dok_key]]
                path_obj = Path(str(row_dok_sel.get("Path_File") or ""))
                if not path_obj.exists():
                    alt_p = ARCHIVE_DIR / str(row_dok_sel.get("Nama_File") or "")
                    if alt_p.exists():
                        path_obj = alt_p

                if path_obj.exists() and path_obj.is_file():
                    data_berkas = path_obj.read_bytes()
                    ekstensi = path_obj.suffix.lower()

                    st.download_button(
                        label="📥 Download Berkas",
                        data=data_berkas,
                        file_name=str(row_dok_sel.get("Nama_File") or path_obj.name),
                        use_container_width=True,
                        key="btn_download_dok",
                    )

                    if ekstensi in {".png", ".jpg", ".jpeg", ".webp"}:
                        st.image(data_berkas, caption=str(row_dok_sel.get("Nama_File") or ""), use_container_width=True)
                    elif ekstensi == ".pdf":
                        b64_data = base64.b64encode(data_berkas).decode("utf-8")
                        st.markdown(
                            f'<iframe src="data:application/pdf;base64,{b64_data}" width="100%" height="600" type="application/pdf"></iframe>',
                            unsafe_allow_html=True,
                        )
                    else:
                        st.info(f"Berkas `{ekstensi}` siap diunduh melalui tombol **Download Berkas**.")
                else:
                    st.warning("Berkas fisik tidak ditemukan di folder `archives/`.")


# ==============================================================================
# MODUL 7: PENGATURAN & DATABASE (KHUSUS IS_OWNER)
# ==============================================================================
elif active_page == "7. Pengaturan & Database":
    st.title("⚙️ Pengaturan & Database")

    if not is_owner:
        st.error("🔒 Akses ditolak. Modul ini hanya dapat diakses oleh role **Owner**.")
        st.stop()

    if is_demo_mode():
        render_demo_customization_panel(scope_key="mod7", expanded=True)
        st.divider()

    prof_now = get_company_profile() or {}

    tab_cfg1, tab_cfg2, tab_cfg3, tab_cfg4 = st.tabs(
        [
            "🏢 Profil Perusahaan & Pajak",
            "👥 Manajemen Pengguna (Users)",
            "🗄️ Editor Database Mirip Excel",
            "📦 Import COA / Excel & Backup",
        ]
    )

    with tab_cfg1:
        st.subheader("Profil Perusahaan & Tarif Pajak")
        assets_folder = Path("assets")
        assets_folder.mkdir(parents=True, exist_ok=True)

        raw_c_prof = str(prof_now.get("primary_color") or "#B91C1C").strip()
        def_c_prof = raw_c_prof if re.match(r"^#[0-9A-Fa-f]{6}$", raw_c_prof) else "#B91C1C"

        with st.form("form_company_profile_pajak"):
            cp1, cp2 = st.columns(2)
            with cp1:
                nama_pt_f = st.text_input("nama_pt", value=str(prof_now.get("nama_pt") or ""))
                tagline_f = st.text_input("tagline", value=str(prof_now.get("tagline") or ""))
                alamat_f = st.text_area("alamat", value=str(prof_now.get("alamat") or ""), height=75)
                telepon_f = st.text_input("telepon", value=str(prof_now.get("telepon") or ""))
                email_f = st.text_input("email", value=str(prof_now.get("email") or ""))
                npwp_f = st.text_input("npwp", value=str(prof_now.get("npwp") or ""))
            with cp2:
                bank_nama_f = st.text_input("bank_nama", value=str(prof_now.get("bank_nama") or ""))
                bank_norek_f = st.text_input("bank_norek", value=str(prof_now.get("bank_norek") or ""))
                bank_an_f = st.text_input("bank_atas_nama", value=str(prof_now.get("bank_atas_nama") or ""))
                nama_dir_f = st.text_input("nama_direktur", value=str(prof_now.get("nama_direktur") or ""))
                jab_dir_f = st.text_input("jabatan_direktur", value=str(prof_now.get("jabatan_direktur") or ""))
                inisial_pt_f = st.text_input("inisial_pt", value=str(prof_now.get("inisial_pt") or ""))

            tp1, tp2, tp3, tp4 = st.columns(4)
            with tp1:
                ppn_f = st.number_input(
                    "ppn_persen (%)",
                    min_value=0.0,
                    max_value=100.0,
                    value=float(safe_float(prof_now.get("ppn_persen"), 11.0)),
                    step=0.5,
                    format="%.2f",
                )
            with tp2:
                pph23_f = st.number_input(
                    "pph23_persen (%)",
                    min_value=0.0,
                    max_value=100.0,
                    value=float(safe_float(prof_now.get("pph23_persen"), 2.0)),
                    step=0.5,
                    format="%.2f",
                )
            with tp3:
                primary_color_f = st.color_picker("primary_color (Tema)", value=def_c_prof)
            with tp4:
                logo_file = st.file_uploader("Upload Logo PNG/JPG ke `assets/`", type=["png", "jpg", "jpeg"])

            logo_aktif = str(prof_now.get("logo_path") or "")
            if logo_aktif and os.path.isfile(logo_aktif):
                st.image(logo_aktif, caption="Logo Aktif", width=150)

            simpan_prof = st.form_submit_button("💾 Simpan Profil & Pajak", type="primary", use_container_width=True)
            if simpan_prof:
                path_logo_final = logo_aktif
                if logo_file is not None:
                    ext_l = Path(logo_file.name).suffix.lower() or ".png"
                    tujuan_logo = assets_folder / f"company_logo{ext_l}"
                    with open(tujuan_logo, "wb") as f_lg:
                        f_lg.write(logo_file.getbuffer())
                    path_logo_final = str(tujuan_logo)

                update_company_profile(
                    {
                        "nama_pt": nama_pt_f.strip(),
                        "tagline": tagline_f.strip(),
                        "alamat": alamat_f.strip(),
                        "telepon": telepon_f.strip(),
                        "email": email_f.strip(),
                        "npwp": npwp_f.strip(),
                        "bank_nama": bank_nama_f.strip(),
                        "bank_norek": bank_norek_f.strip(),
                        "bank_atas_nama": bank_an_f.strip(),
                        "nama_direktur": nama_dir_f.strip(),
                        "jabatan_direktur": jab_dir_f.strip(),
                        "inisial_pt": inisial_pt_f.strip(),
                        "logo_path": path_logo_final,
                        "ppn_persen": float(ppn_f),
                        "pph23_persen": float(pph23_f),
                        "primary_color": primary_color_f,
                    }
                )
                set_flash("success", "Profil perusahaan, warna tema, dan tarif pajak berhasil disimpan.")
                st.rerun()

    with tab_cfg2:
        st.subheader("Manajemen Pengguna (`users`)")
        df_users = _safe_load("users")
        if df_users is None or df_users.empty:
            df_users = pd.DataFrame(columns=["id", "username", "password_hash", "full_name", "role", "is_active"])

        tampil_u_cols = [c for c in ["id", "username", "full_name", "role", "is_active"] if c in df_users.columns]
        st.dataframe(df_users[tampil_u_cols] if tampil_u_cols else df_users, use_container_width=True, hide_index=True)

        uc1, uc2 = st.columns(2, gap="large")
        with uc1:
            st.markdown("#### ➕ Tambah User Baru")
            with st.form("form_add_user_cfg", clear_on_submit=True):
                u_name = st.text_input("username *")
                u_full = st.text_input("full_name *")
                u_role = st.selectbox("role", ["Admin", "Owner"])
                u_pass = st.text_input("password *", type="password")
                u_active = st.checkbox("is_active", value=True)
                sub_u_add = st.form_submit_button("➕ Tambah User", type="primary", use_container_width=True)

                if sub_u_add:
                    uc_clean = u_name.strip()
                    if not uc_clean or not u_full.strip() or not u_pass:
                        set_flash("warning", "username, full_name, dan password wajib diisi.")
                        st.rerun()
                    elif not df_users.empty and "username" in df_users.columns and (df_users["username"].astype(str).str.lower() == uc_clean.lower()).any():
                        set_flash("warning", f"Username '{uc_clean}' sudah terdaftar.")
                        st.rerun()
                    else:
                        insert_row(
                            "users",
                            {
                                "username": uc_clean,
                                "password_hash": _hash_password(u_pass),
                                "full_name": u_full.strip(),
                                "role": u_role,
                                "is_active": 1 if u_active else 0,
                            },
                        )
                        set_flash("success", f"User '{uc_clean}' ({u_role}) berhasil ditambahkan.")
                        st.rerun()

        with uc2:
            st.markdown("#### 🔐 Reset Password & Status Aktif")
            if df_users.empty or "username" not in df_users.columns or df_users["username"].dropna().empty:
                st.info("Belum ada user untuk diperbarui.")
            else:
                list_uname = df_users["username"].astype(str).tolist()
                with st.form("form_upd_user_cfg", clear_on_submit=True):
                    pick_u = st.selectbox("Pilih username", options=list_uname)
                    row_u = df_users[df_users["username"].astype(str) == pick_u].iloc[0]
                    role_now = str(row_u.get("role") or "Admin")
                    aktif_now = bool(int(safe_float(row_u.get("is_active"), 1)))

                    upd_role_u = st.selectbox("role", ["Admin", "Owner"], index=0 if role_now != "Owner" else 1)
                    upd_aktif_u = st.checkbox("is_active", value=aktif_now)
                    new_pwd_u = st.text_input("Password Baru (kosongkan jika tidak reset)", type="password")
                    sub_u_upd = st.form_submit_button("💾 Simpan Perubahan User", type="primary", use_container_width=True)

                    if sub_u_upd:
                        upd_u_dict = {
                            "role": upd_role_u,
                            "is_active": 1 if upd_aktif_u else 0,
                        }
                        if new_pwd_u.strip():
                            upd_u_dict["password_hash"] = _hash_password(new_pwd_u.strip())
                        update_rows("users", "username", pick_u, upd_u_dict)
                        set_flash("success", f"Pengaturan user '{pick_u}' berhasil diperbarui.")
                        st.rerun()

    with tab_cfg3:
        st.subheader("🗄️ Editor Database Mirip Excel")
        st.caption("Edit langsung pada tabel lalu klik **💾 Simpan Perubahan Tabel** untuk memanggil `replace_table(...)`.")

        tabel_pilihan = st.selectbox(
            "Pilih Tabel",
            options=["coa", "rekanan", "master_item", "transaksi", "journal", "komisi"],
            key="cfg3_table_sel",
        )
        df_tbl_src = _safe_load(tabel_pilihan)
        df_tbl_edited = st.data_editor(
            df_tbl_src,
            num_rows="dynamic",
            use_container_width=True,
            key=f"cfg3_editor_{tabel_pilihan}",
        )

        if st.button("💾 Simpan Perubahan Tabel", type="primary", key="cfg3_btn_save"):
            replace_table(tabel_pilihan, df_tbl_edited)
            set_flash("success", f"Tabel `{tabel_pilihan}` berhasil disimpan melalui `replace_table`.")
            st.rerun()

    with tab_cfg4:
        st.subheader("📦 Import COA / Excel & Full Backup Database")

        imp_col, bk_col = st.columns(2, gap="large")
        with imp_col:
            st.markdown("#### ⬆️ Import File Excel (.xlsx)")
            xlsx_up = st.file_uploader("Upload File .xlsx", type=["xlsx"], key="cfg4_xlsx_up")
            mode_imp = st.radio(
                "Pilih Mode Import",
                options=["Hanya Import COA Saja", "Import Semua Sheet"],
                key="cfg4_mode_imp",
            )

            if st.button("🚀 Proses Import Excel", type="primary", key="cfg4_btn_imp", use_container_width=True):
                if xlsx_up is None:
                    set_flash("warning", "Silakan unggah file `.xlsx` terlebih dahulu.")
                    st.rerun()
                else:
                    temp_dir = Path(UPLOAD_DIR) / "_tmp_import"
                    temp_dir.mkdir(parents=True, exist_ok=True)
                    temp_xlsx_path = temp_dir / f"import_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
                    with open(temp_xlsx_path, "wb") as f_tmp:
                        f_tmp.write(xlsx_up.getbuffer())

                    try:
                        if mode_imp == "Import Semua Sheet":
                            ringkasan_imp = import_from_excel(str(temp_xlsx_path))
                            set_flash(
                                "success",
                                f"Import Semua Sheet selesai: {ringkasan_imp}",
                            )
                            st.rerun()
                        else:
                            xls_obj = pd.ExcelFile(temp_xlsx_path)
                            sheet_coa = None
                            for sn in xls_obj.sheet_names:
                                if "coa" in sn.lower() or "akun" in sn.lower():
                                    sheet_coa = sn
                                    break
                            if sheet_coa is None and xls_obj.sheet_names:
                                sheet_coa = xls_obj.sheet_names[0]

                            if sheet_coa is None:
                                set_flash("warning", "Tidak ada sheet COA ditemukan pada file Excel.")
                                st.rerun()
                            else:
                                df_raw_coa = pd.read_excel(xls_obj, sheet_name=sheet_coa)
                                col_map_lower = {str(c).strip().lower(): c for c in df_raw_coa.columns}

                                def _pick_col(candidates: list[str]) -> pd.Series:
                                    for cand in candidates:
                                        if cand in df_raw_coa.columns:
                                            return df_raw_coa[cand]
                                        if cand.lower() in col_map_lower:
                                            return df_raw_coa[col_map_lower[cand.lower()]]
                                    return pd.Series([""] * len(df_raw_coa))

                                df_coa_mapped = pd.DataFrame(
                                    {
                                        "No_Akun": _pick_col(["No_Akun", "no_akun", "Kode_Akun", "kode_akun", "Akun", "Kode"]).astype(str).apply(clean_account_number),
                                        "Nama_Akun": _pick_col(["Nama_Akun", "nama_akun", "Nama", "Uraian"]).astype(str).str.strip(),
                                        "Kelompok": _pick_col(["Kelompok", "kelompok", "Kategori", "kategori"]).astype(str).str.strip(),
                                        "Normal": _pick_col(["Normal", "normal", "Saldo_Normal", "saldo_normal"]).astype(str).str.strip(),
                                    }
                                )
                                df_coa_mapped = df_coa_mapped[df_coa_mapped["No_Akun"] != ""].drop_duplicates(subset=["No_Akun"], keep="last")
                                replace_table("coa", df_coa_mapped)
                                set_flash(
                                    "success",
                                    f"COA berhasil diimport ({len(df_coa_mapped)} akun) dari sheet '{sheet_coa}'.",
                                )
                                st.rerun()
                    except Exception as err_imp:
                        set_flash("error", f"Gagal memproses import Excel: {err_imp}", toast=False)
                        st.rerun()

        with bk_col:
            st.markdown("#### 📥 Download Full Backup Excel (.xlsx)")
            st.caption("Unduh seluruh tabel database aktif ke dalam file `.xlsx` menggunakan `export_to_excel_bytes()`.")
            try:
                buf_backup = export_to_excel_bytes()
                fname_backup = f"Full_Backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
                st.download_button(
                    label="📥 Download Full Backup Excel (.xlsx)",
                    data=buf_backup,
                    file_name=fname_backup,
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                    key="cfg4_btn_backup",
                )
            except Exception as err_bk:
                st.error(f"Gagal membuat backup Excel: {err_bk}")
