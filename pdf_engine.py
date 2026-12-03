import base64
import html
import io
import json
import mimetypes
import os
import sys

import pandas as pd

from accounting import (
    clean_account_number,
    format_rupiah,
    get_payment_history,
    is_services_category,
    safe_float,
)
from database import get_company_profile, load_table


def _configure_windows_gtk() -> None:
    """Mengonfigurasi path GTK3-Runtime Win64 secara otomatis di Windows bila tersedia."""
    if sys.platform != "win32":
        return

    candidate_dirs = [
        r"D:\Aplikasi NPU\GTK3-Runtime Win64",
        r"C:\Program Files\GTK3-Runtime Win64\bin",
        r"C:\Program Files (x86)\GTK3-Runtime Win64\bin",
        r"C:\msys64\mingw64\bin",
        r"C:\msys64\ucrt64\bin",
    ]

    env_gtk = os.environ.get("GTK_FOLDER") or os.environ.get("GTK3_RUNTIME_DIR")
    if env_gtk:
        bin_cand = os.path.join(env_gtk, "bin") if os.path.isdir(os.path.join(env_gtk, "bin")) else env_gtk
        if bin_cand not in candidate_dirs:
            candidate_dirs.insert(0, bin_cand)

    current_path = os.environ.get("PATH", "")
    path_parts = [p for p in current_path.split(os.pathsep) if p]

    for folder in candidate_dirs:
        if folder and os.path.isdir(folder):
            if hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(folder)
                except OSError:
                    pass
            if folder not in path_parts:
                path_parts.insert(0, folder)

    os.environ["PATH"] = os.pathsep.join(path_parts)


_configure_windows_gtk()

try:
    import weasyprint  # type: ignore

    WEASYPRINT_AVAILABLE = True
    WEASYPRINT_IMPORT_ERROR = ""
except Exception as exc:  # pragma: no cover
    weasyprint = None
    WEASYPRINT_AVAILABLE = False
    WEASYPRINT_IMPORT_ERROR = str(exc)


def _esc(val) -> str:
    """Escape HTML secara aman untuk teks dinamis."""
    if val is None:
        return ""
    return html.escape(str(val), quote=True)


def _nl2br_esc(val) -> str:
    """Escape HTML dan konversi baris baru menjadi <br>."""
    if val is None:
        return ""
    return (
        html.escape(str(val), quote=True)
        .replace("\r\n", "<br>")
        .replace("\n", "<br>")
        .replace("\r", "<br>")
    )


def _resolve_logo_uri(logo_path) -> str:
    """Mengubah path logo lokal menjadi data URI base64 jika file ada dan valid."""
    if not logo_path:
        return ""
    raw_path = str(logo_path).strip().strip("\"'")
    if not raw_path:
        return ""

    candidates = [raw_path]
    if not os.path.isabs(raw_path):
        candidates.append(os.path.abspath(raw_path))
        base_dir = os.path.dirname(os.path.abspath(__file__))
        candidates.append(os.path.join(base_dir, raw_path))

    valid_file = None
    for cand in candidates:
        if cand and os.path.isfile(cand):
            valid_file = cand
            break

    if not valid_file:
        return ""

    mime_type, _ = mimetypes.guess_type(valid_file)
    if not mime_type or not mime_type.startswith("image/"):
        ext = os.path.splitext(valid_file)[1].lower()
        ext_map = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
        }
        mime_type = ext_map.get(ext, "image/png")

    try:
        with open(valid_file, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("ascii")
        return f"data:{mime_type};base64,{encoded}"
    except OSError:
        return ""


def _parse_items_list(data_transaksi: dict, items_list: list | None) -> list[dict]:
    """Menormalisasi daftar item dari argumen items_list atau Items_Json pada data_transaksi."""
    raw_items = items_list
    if raw_items is None:
        raw_json = (data_transaksi or {}).get("Items_Json") or (data_transaksi or {}).get("items_json")
        if isinstance(raw_json, list):
            raw_items = raw_json
        elif isinstance(raw_json, str) and raw_json.strip():
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, list):
                    raw_items = parsed
            except (json.JSONDecodeError, TypeError):
                raw_items = []

    if not isinstance(raw_items, list):
        return []

    normalized: list[dict] = []
    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            continue

        nama_item = (
            item.get("Nama_Item")
            or item.get("nama_item")
            or item.get("Item")
            or item.get("item")
            or item.get("Deskripsi")
            or item.get("deskripsi")
            or item.get("Nama")
            or ""
        )
        keterangan_item = (
            item.get("Keterangan")
            or item.get("keterangan")
            or item.get("Catatan")
            or item.get("catatan")
            or ""
        )
        satuan = (
            item.get("Satuan")
            or item.get("satuan")
            or item.get("Unit")
            or item.get("unit")
            or "Unit"
        )
        qty = safe_float(
            item.get("Qty")
            if item.get("Qty") is not None
            else (
                item.get("qty")
                if item.get("qty") is not None
                else (item.get("Jumlah") if item.get("Jumlah") is not None else item.get("Kuantitas"))
            ),
            default=1.0,
        )
        harga_satuan = safe_float(
            item.get("Harga_Satuan")
            if item.get("Harga_Satuan") is not None
            else (
                item.get("harga_satuan")
                if item.get("harga_satuan") is not None
                else (item.get("Harga") if item.get("Harga") is not None else item.get("Price"))
            ),
            default=0.0,
        )

        subtotal_raw = (
            item.get("Subtotal")
            if item.get("Subtotal") is not None
            else (
                item.get("subtotal")
                if item.get("subtotal") is not None
                else (item.get("Total_Item") if item.get("Total_Item") is not None else item.get("Jumlah_Harga"))
            )
        )
        if subtotal_raw is not None and str(subtotal_raw).strip() != "":
            subtotal = safe_float(subtotal_raw, qty * harga_satuan)
        else:
            subtotal = qty * harga_satuan

        if not str(nama_item).strip() and subtotal == 0.0 and harga_satuan == 0.0:
            continue

        normalized.append(
            {
                "no": idx,
                "nama_item": str(nama_item).strip(),
                "keterangan": str(keterangan_item).strip(),
                "satuan": str(satuan).strip() or "Unit",
                "qty": qty,
                "harga_satuan": harga_satuan,
                "subtotal": subtotal,
            }
        )

    return normalized


def _detect_document_mode(data_transaksi: dict) -> str:
    """
    Menentukan mode dokumen:
    - 'TERMIN' (Invoice Down Payment / Termin / Partial)
    - 'PELUNASAN' (Invoice Pelunasan / Pelunasan / /PL)
    - 'QUO' (Quotation)
    - 'PO' (Purchase Order)
    - 'INV' (Invoice / Nota standar)
    """
    jenis = str((data_transaksi or {}).get("Jenis") or "").strip().lower()
    doc_id = str((data_transaksi or {}).get("id_transaksi") or "").strip().upper()
    status_bayar = str((data_transaksi or {}).get("Status_Pembayaran") or "").strip().lower()
    kategori_trx = str((data_transaksi or {}).get("Kategori_Transaksi") or "").strip().lower()
    deskripsi_status = str((data_transaksi or {}).get("Deskripsi_Status") or "").strip().lower()

    is_pelunasan = (
        "pelunasan" in jenis
        or "settlement" in jenis
        or doc_id.endswith("/PL")
        or doc_id.endswith("-PL")
        or "/PL/" in doc_id
        or "pelunasan" in kategori_trx
        or "pelunasan" in deskripsi_status
    )
    if is_pelunasan:
        return "PELUNASAN"

    is_termin = (
        "partial" in jenis
        or "termin" in jenis
        or "down payment" in jenis
        or "dp" in jenis.split()
        or status_bayar in {"partial", "termin", "dp"}
        or "partial" in kategori_trx
        or "termin" in kategori_trx
        or "dp" in kategori_trx.split()
    )
    if is_termin:
        return "TERMIN"

    if "quo" in jenis or "penawaran" in jenis or doc_id.startswith("QUO/"):
        return "QUO"

    if "po" in jenis or "purchase" in jenis or doc_id.startswith("PO/"):
        return "PO"

    return "INV"


def _get_doc_title_and_badge(mode: str, data_transaksi: dict) -> tuple[str, str]:
    """Mengembalikan judul utama dokumen dan label badge tipe."""
    jenis_asli = str((data_transaksi or {}).get("Jenis") or "").strip()
    if mode == "QUO":
        return "QUOTATION", "PENAWARAN HARGA"
    if mode == "PO":
        return "PURCHASE ORDER", "PESANAN PEMBELIAN"
    if mode == "TERMIN":
        label = jenis_asli.upper() if jenis_asli else "INVOICE TERMIN / DOWN PAYMENT"
        return "INVOICE (TERMIN / DP)", label
    if mode == "PELUNASAN":
        return "INVOICE PELUNASAN", "FINAL SETTLEMENT INVOICE"
    return "INVOICE", jenis_asli.upper() if jenis_asli else "TAGIHAN RESMI"


def _find_related_contract_row(data_transaksi: dict, df_transaksi) -> dict:
    """Mencari dokumen kontrak/penawaran/invoice induk 100% terkait bila ada."""
    if df_transaksi is None or df_transaksi.empty:
        return {}

    ref_quo = str((data_transaksi or {}).get("Ref_Quotation_Terkait") or "").strip()
    doc_id = str((data_transaksi or {}).get("id_transaksi") or "").strip()
    nama_rekanan = str((data_transaksi or {}).get("nama_rekanan") or "").strip().lower()

    if ref_quo and ref_quo != "-":
        exact = df_transaksi[df_transaksi["id_transaksi"].astype(str).str.strip().str.upper() == ref_quo.upper()]
        if not exact.empty:
            return dict(exact.iloc[0])

    base_id = doc_id
    for suffix in ("/PL", "-PL", "/DP", "-DP"):
        if base_id.upper().endswith(suffix):
            base_id = base_id[: -len(suffix)]
            break
    if base_id and base_id != doc_id:
        matched_base = df_transaksi[df_transaksi["id_transaksi"].astype(str).str.strip().str.upper() == base_id.upper()]
        if not matched_base.empty:
            return dict(matched_base.iloc[0])

    if nama_rekanan and "nama_rekanan" in df_transaksi.columns:
        cand = df_transaksi[
            (df_transaksi["nama_rekanan"].astype(str).str.strip().str.lower() == nama_rekanan)
            & (df_transaksi["id_transaksi"].astype(str).str.strip() != doc_id)
        ]
        if not cand.empty and "Total" in cand.columns:
            cand_sorted = cand.copy()
            cand_sorted["_tot"] = cand_sorted["Total"].apply(lambda v: safe_float(v, 0.0))
            cand_sorted = cand_sorted.sort_values(by="_tot", ascending=False)
            top_row = dict(cand_sorted.iloc[0])
            curr_tot = safe_float((data_transaksi or {}).get("Total"), 0.0)
            if safe_float(top_row.get("Total"), 0.0) >= curr_tot:
                return top_row

    return {}


def _build_contract_full_items(
    contract_row: dict,
    current_items: list[dict],
    current_subtotal: float,
    current_total: float,
    ppn_rate: float,
) -> tuple[list[dict], float, float]:
    """Menyusun daftar item kontrak 100%, nilai subtotal kontrak 100%, dan nilai total kontrak 100%."""
    contract_items = _parse_items_list(contract_row, None) if contract_row else []
    c_sub = safe_float(contract_row.get("Jumlah_Subtotal"), 0.0) if contract_row else 0.0
    c_tot = safe_float(contract_row.get("Total"), 0.0) if contract_row else 0.0

    if contract_items:
        if c_sub <= 0:
            c_sub = sum(safe_float(i.get("subtotal"), 0.0) for i in contract_items)
        if c_tot <= 0:
            c_pajak = safe_float(contract_row.get("Pajak"), 0.0) if contract_row else 0.0
            c_tot = c_sub + c_pajak if c_pajak > 0 else c_sub * (1.0 + ppn_rate)
        return contract_items, c_sub, c_tot

    if c_tot > 0:
        if c_sub <= 0:
            c_pajak = safe_float(contract_row.get("Pajak"), 0.0)
            c_sub = (
                (c_tot - c_pajak)
                if (c_pajak > 0 and c_tot > c_pajak)
                else (c_tot / (1.0 + ppn_rate) if ppn_rate > 0 else c_tot)
            )
        items_fallback = current_items or [
            {
                "no": 1,
                "nama_item": str((contract_row or {}).get("Deskripsi") or "Nilai Kontrak Keseluruhan (100%)").strip(),
                "keterangan": "Rincian kontrak 100%",
                "satuan": "Ls",
                "qty": 1.0,
                "harga_satuan": c_sub,
                "subtotal": c_sub,
            }
        ]
        return items_fallback, c_sub, c_tot

    sub_val = current_subtotal if current_subtotal > 0 else sum(safe_float(i.get("subtotal"), 0.0) for i in current_items)
    tot_val = current_total if current_total > 0 else (sub_val * (1.0 + ppn_rate))
    return current_items, sub_val, tot_val


def _compute_received_and_pph23_from_journal(
    doc_id: str,
    contract_row: dict,
    df_journal,
    pph23_rate: float,
) -> tuple[float, float]:
    """
    Menghitung akumulasi uang masuk (Kas/Bank akun 112) dan akumulasi potongan PPh 23
    (akun 141) dari jurnal.
    """
    if df_journal is None or df_journal.empty:
        return 0.0, 0.0

    ids_to_check = []
    if doc_id:
        ids_to_check.append(doc_id)
    ref_id = str((contract_row or {}).get("id_transaksi") or "").strip()
    if ref_id and ref_id not in ids_to_check:
        ids_to_check.append(ref_id)

    base_candidate = doc_id
    for suffix in ("/PL", "-PL", "/DP", "-DP"):
        if base_candidate.upper().endswith(suffix):
            base_candidate = base_candidate[: -len(suffix)]
            break
    if base_candidate and base_candidate not in ids_to_check:
        ids_to_check.append(base_candidate)

    matched_rows = []
    seen_indices = set()
    for check_id in ids_to_check:
        hist = get_payment_history(df_journal, check_id)
        if hist is not None and not hist.empty:
            for idx, r in hist.iterrows():
                key = (
                    str(r.get("Tanggal") or ""),
                    str(r.get("No_Ref") or ""),
                    clean_account_number(r.get("No_Akun")),
                    round(safe_float(r.get("DEBIT"), 0.0), 2),
                    round(safe_float(r.get("KREDIT"), 0.0), 2),
                    idx,
                )
                if key not in seen_indices:
                    seen_indices.add(key)
                    matched_rows.append(r)

    if not matched_rows:
        return 0.0, 0.0

    hist_df = pd.DataFrame(matched_rows)
    akun_clean = (
        hist_df["No_Akun"].apply(clean_account_number)
        if "No_Akun" in hist_df.columns
        else pd.Series([], dtype=str)
    )

    kas_masuk = 0.0
    if "DEBIT" in hist_df.columns:
        kas_masuk = float(hist_df.loc[akun_clean == "112", "DEBIT"].apply(lambda v: safe_float(v, 0.0)).sum())

    pph23_jurnal = 0.0
    if "DEBIT" in hist_df.columns:
        pph23_jurnal = float(hist_df.loc[akun_clean == "141", "DEBIT"].apply(lambda v: safe_float(v, 0.0)).sum())

    return round(kas_masuk, 2), round(pph23_jurnal, 2)


def _render_items_table_html(items: list[dict], header_label: str = "Rincian Item / Pekerjaan") -> str:
    """Merender tabel HTML rincian item."""
    if not items:
        return f"""
        <div class="section-label">{_esc(header_label)}</div>
        <table class="items-table">
            <thead>
                <tr>
                    <th style="width: 5%; text-align: center;">No</th>
                    <th style="width: 47%;">Uraian Item / Spesifikasi</th>
                    <th style="width: 10%; text-align: center;">Qty</th>
                    <th style="width: 10%; text-align: center;">Satuan</th>
                    <th style="width: 14%; text-align: right;">Harga Satuan</th>
                    <th style="width: 14%; text-align: right;">Jumlah</th>
                </tr>
            </thead>
            <tbody>
                <tr>
                    <td colspan="6" style="text-align: center; color: #64748b; padding: 14px;">Tidak ada rincian item tercatat.</td>
                </tr>
            </tbody>
        </table>
        """

    rows_html = []
    for it in items:
        qty_val = safe_float(it.get("qty"), 0.0)
        qty_fmt = (
            f"{int(qty_val):,}".replace(",", ".")
            if qty_val.is_integer()
            else f"{qty_val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        )
        ket_html = f'<div class="item-sub">{_nl2br_esc(it.get("keterangan"))}</div>' if it.get("keterangan") else ""
        rows_html.append(
            f"""
            <tr>
                <td style="text-align: center;">{_esc(it.get("no", ""))}</td>
                <td>
                    <div class="item-name">{_nl2br_esc(it.get("nama_item", ""))}</div>
                    {ket_html}
                </td>
                <td style="text-align: center;">{_esc(qty_fmt)}</td>
                <td style="text-align: center;">{_esc(it.get("satuan", "Unit"))}</td>
                <td style="text-align: right; white-space: nowrap;">{_esc(format_rupiah(it.get("harga_satuan", 0.0)))}</td>
                <td style="text-align: right; white-space: nowrap; font-weight: 600;">{_esc(format_rupiah(it.get("subtotal", 0.0)))}</td>
            </tr>
            """
        )

    return f"""
    <div class="section-label">{_esc(header_label)}</div>
    <table class="items-table">
        <thead>
            <tr>
                <th style="width: 5%; text-align: center;">No</th>
                <th style="width: 47%;">Uraian Item / Spesifikasi</th>
                <th style="width: 10%; text-align: center;">Qty</th>
                <th style="width: 10%; text-align: center;">Satuan</th>
                <th style="width: 14%; text-align: right;">Harga Satuan</th>
                <th style="width: 14%; text-align: right;">Jumlah</th>
            </tr>
        </thead>
        <tbody>
            {"".join(rows_html)}
        </tbody>
    </table>
    """


def _build_html_document(data_transaksi: dict, items_list: list | None) -> str:
    """Merakit dokumen HTML lengkap siap render oleh WeasyPrint."""
    profile = get_company_profile() or {}

    nama_pt = str(profile.get("nama_pt") or "PT. Nareswa Procura Utama").strip()
    tagline = str(profile.get("tagline") or "").strip()
    alamat_pt = str(profile.get("alamat") or "").strip()
    telepon_pt = str(profile.get("telepon") or "").strip()
    email_pt = str(profile.get("email") or "").strip()
    npwp_pt = str(profile.get("npwp") or "").strip()

    bank_nama = str(profile.get("bank_nama") or "").strip()
    bank_norek = str(profile.get("bank_norek") or "").strip()
    bank_atas_nama = str(profile.get("bank_atas_nama") or nama_pt).strip()

    nama_direktur = str(profile.get("nama_direktur") or "").strip()
    jabatan_direktur = str(profile.get("jabatan_direktur") or "Director").strip()
    logo_path = profile.get("logo_path")

    ppn_persen = safe_float(profile.get("ppn_persen"), 11.0)
    pph23_persen = safe_float(profile.get("pph23_persen"), 2.0)
    ppn_rate = max(0.0, ppn_persen) / 100.0
    pph23_rate = max(0.0, pph23_persen) / 100.0

    logo_uri = _resolve_logo_uri(logo_path)

    trx = data_transaksi or {}
    doc_id = str(trx.get("id_transaksi") or "-").strip()
    tanggal = str(trx.get("tanggal") or "-").strip()
    nama_rekanan = str(trx.get("nama_rekanan") or "-").strip()
    attn = str(trx.get("Attn") or trx.get("attn") or "-").strip()
    telepon_rekanan = str(trx.get("Telepon") or trx.get("telepon") or "-").strip()
    alamat_rekanan = str(trx.get("Alamat") or trx.get("alamat") or "-").strip()
    deskripsi_trx = str(trx.get("Deskripsi") or "").strip()
    ref_quo = str(trx.get("Ref_Quotation_Terkait") or "").strip()
    kategori_trx = str(trx.get("Kategori_Transaksi") or "").strip()
    status_trx = str(trx.get("Status") or "").strip()
    alasan_reject = str(trx.get("Alasan_Reject") or "").strip()
    estimasi_datang = str(trx.get("Estimasi_Datang") or "").strip()

    parsed_items = _parse_items_list(trx, items_list)
    mode = _detect_document_mode(trx)
    doc_title, doc_badge = _get_doc_title_and_badge(mode, trx)

    raw_subtotal = safe_float(trx.get("Jumlah_Subtotal"), 0.0)
    raw_pajak = safe_float(trx.get("Pajak"), 0.0)
    raw_total = safe_float(trx.get("Total"), 0.0)

    items_sum = sum(safe_float(i.get("subtotal"), 0.0) for i in parsed_items)

    try:
        df_transaksi = load_table("transaksi")
    except Exception:
        df_transaksi = None

    try:
        df_journal = load_table("journal")
    except Exception:
        df_journal = None

    contract_row = _find_related_contract_row(trx, df_transaksi) if mode in {"TERMIN", "PELUNASAN"} else {}

    if mode == "TERMIN":
        contract_items, contract_sub, contract_tot = _build_contract_full_items(
            contract_row=contract_row,
            current_items=parsed_items,
            current_subtotal=raw_subtotal if raw_subtotal > 0 else items_sum,
            current_total=raw_total,
            ppn_rate=ppn_rate,
        )

        if raw_subtotal > 0:
            termin_dpp = raw_subtotal
        elif raw_total > 0 and raw_pajak > 0 and raw_total > raw_pajak:
            termin_dpp = raw_total - raw_pajak
        elif raw_total > 0 and ppn_rate > 0:
            termin_dpp = raw_total / (1.0 + ppn_rate)
        elif raw_total > 0:
            termin_dpp = raw_total
        else:
            termin_dpp = items_sum

        if raw_pajak > 0:
            termin_ppn = raw_pajak
        elif raw_total > 0 and raw_total > termin_dpp:
            termin_ppn = raw_total - termin_dpp
        else:
            termin_ppn = termin_dpp * ppn_rate

        net_billing_termin = raw_total if raw_total > 0 else (termin_dpp + termin_ppn)

        items_section_html = _render_items_table_html(
            contract_items if contract_items else parsed_items,
            header_label="Rincian Kontrak / Pekerjaan (100%)",
        )

        summary_rows_html = f"""
            <tr>
                <td class="sum-label">Total Nilai Kontrak Asli (100%)</td>
                <td class="sum-val">{_esc(format_rupiah(contract_tot))}</td>
            </tr>
            <tr>
                <td class="sum-label">Nilai Dasar Termin Saat Ini (DPP)</td>
                <td class="sum-val">{_esc(format_rupiah(termin_dpp))}</td>
            </tr>
            <tr>
                <td class="sum-label">PPN ({ppn_persen:g}%)</td>
                <td class="sum-val">{_esc(format_rupiah(termin_ppn))}</td>
            </tr>
            <tr class="sum-grand">
                <td class="sum-label-grand">NET BILLING CURRENT TERMIN</td>
                <td class="sum-val-grand">{_esc(format_rupiah(net_billing_termin))}</td>
            </tr>
        """

    elif mode == "PELUNASAN":
        _, contract_sub, contract_tot = _build_contract_full_items(
            contract_row=contract_row,
            current_items=parsed_items,
            current_subtotal=raw_subtotal if raw_subtotal > 0 else items_sum,
            current_total=raw_total,
            ppn_rate=ppn_rate,
        )

        if contract_tot <= 0:
            base_dpp = raw_subtotal if raw_subtotal > 0 else (items_sum if items_sum > 0 else raw_total)
            base_ppn = raw_pajak if raw_pajak > 0 else (base_dpp * ppn_rate)
            contract_sub = base_dpp
            contract_tot = raw_total if raw_total > 0 else (base_dpp + base_ppn)
        else:
            if contract_sub <= 0:
                contract_sub = contract_tot / (1.0 + ppn_rate) if ppn_rate > 0 else contract_tot

        contract_ppn = max(0.0, contract_tot - contract_sub)

        kas_masuk_jurnal, pph23_jurnal = _compute_received_and_pph23_from_journal(
            doc_id=doc_id,
            contract_row=contract_row,
            df_journal=df_journal,
            pph23_rate=pph23_rate,
        )

        implied_prev_paid = 0.0
        if raw_total > 0 and contract_tot > raw_total:
            implied_prev_paid = max(0.0, contract_tot - raw_total - pph23_jurnal)

        uang_masuk_sebelumnya = max(kas_masuk_jurnal, implied_prev_paid)

        is_jasa = is_services_category(kategori_trx) or is_services_category(
            (contract_row or {}).get("Kategori_Transaksi")
        )
        if is_jasa and pph23_rate > 0:
            pph23_potongan = pph23_jurnal if pph23_jurnal > 0 else (contract_sub * pph23_rate)
        else:
            pph23_potongan = 0.0

        if raw_total > 0:
            net_payment_due = raw_total
        else:
            net_payment_due = max(0.0, contract_tot - uang_masuk_sebelumnya - pph23_potongan)

        items_section_html = _render_items_table_html(
            parsed_items,
            header_label="Rincian Item / Pekerjaan",
        )

        pph23_row_html = ""
        if is_jasa or pph23_potongan > 0:
            pph23_row_html = f"""
            <tr class="sum-deduction">
                <td class="sum-label">Dikurangi: Akumulasi Potongan PPh 23 ({pph23_persen:g}% Jasa)</td>
                <td class="sum-val">- {_esc(format_rupiah(pph23_potongan))}</td>
            </tr>
            """

        summary_rows_html = f"""
            <tr>
                <td class="sum-label">Total Nilai Proyek (100%)</td>
                <td class="sum-val">{_esc(format_rupiah(contract_tot))}</td>
            </tr>
            <tr>
                <td class="sum-label">PPN ({ppn_persen:g}%)</td>
                <td class="sum-val">{_esc(format_rupiah(contract_ppn))}</td>
            </tr>
            <tr class="sum-deduction">
                <td class="sum-label">Dikurangi: Uang Masuk / Termin Sebelumnya</td>
                <td class="sum-val">- {_esc(format_rupiah(uang_masuk_sebelumnya))}</td>
            </tr>
            {pph23_row_html}
            <tr class="sum-grand">
                <td class="sum-label-grand">NET PAYMENT DUE (SISA PELUNASAN)</td>
                <td class="sum-val-grand">{_esc(format_rupiah(net_payment_due))}</td>
            </tr>
        """

    else:
        if raw_subtotal > 0:
            subtotal_val = raw_subtotal
        elif items_sum > 0:
            subtotal_val = items_sum
        elif raw_total > 0 and raw_pajak > 0 and raw_total > raw_pajak:
            subtotal_val = raw_total - raw_pajak
        else:
            subtotal_val = raw_total

        if raw_pajak > 0:
            ppn_val = raw_pajak
        elif raw_total > 0 and raw_total > subtotal_val:
            ppn_val = raw_total - subtotal_val
        else:
            ppn_val = subtotal_val * ppn_rate

        grand_total_val = raw_total if raw_total > 0 else (subtotal_val + ppn_val)

        items_section_html = _render_items_table_html(
            parsed_items,
            header_label="Rincian Item / Barang & Jasa",
        )

        summary_rows_html = f"""
            <tr>
                <td class="sum-label">Subtotal</td>
                <td class="sum-val">{_esc(format_rupiah(subtotal_val))}</td>
            </tr>
            <tr>
                <td class="sum-label">PPN ({ppn_persen:g}%)</td>
                <td class="sum-val">{_esc(format_rupiah(ppn_val))}</td>
            </tr>
            <tr class="sum-grand">
                <td class="sum-label-grand">GRAND TOTAL</td>
                <td class="sum-val-grand">{_esc(format_rupiah(grand_total_val))}</td>
            </tr>
        """

    has_custom_spec = bool(
        alasan_reject and alasan_reject.strip() not in {"-", "none", "None", "null", "NULL"}
    )

    # Logo perusahaan
    if logo_uri:
        logo_html = f'<img src="{logo_uri}" alt="{_esc(nama_pt)}" class="company-logo" />'
    else:
        logo_html = f'<div class="company-logo-placeholder">{_esc(nama_pt[:3].upper())}</div>'

    # Meta informasi perusahaan
    company_contact_lines = []
    if alamat_pt:
        company_contact_lines.append(_nl2br_esc(alamat_pt))
    phone_email = [x for x in (telepon_pt, email_pt) if x]
    if phone_email:
        company_contact_lines.append(_esc(" | ".join(phone_email)))
    if npwp_pt:
        company_contact_lines.append(f"NPWP: {_esc(npwp_pt)}")
    company_contact_html = "<br>".join(company_contact_lines)

    # Meta informasi dokumen
    extra_meta_rows = []
    if ref_quo and ref_quo != "-":
        extra_meta_rows.append(f'<tr><td class="meta-k">Ref. Quotation</td><td class="meta-v">{_esc(ref_quo)}</td></tr>')
    if estimasi_datang and estimasi_datang != "-" and mode not in {"QUO", "PO"}:
        extra_meta_rows.append(f'<tr><td class="meta-k">No. PO Customer</td><td class="meta-v">{_esc(estimasi_datang)}</td></tr>')
    if kategori_trx and kategori_trx != "-":
        extra_meta_rows.append(f'<tr><td class="meta-k">Kategori</td><td class="meta-v">{_esc(kategori_trx)}</td></tr>')
    if status_trx and status_trx != "-":
        extra_meta_rows.append(f'<tr><td class="meta-k">Status</td><td class="meta-v">{_esc(status_trx)}</td></tr>')
    extra_meta_html = "".join(extra_meta_rows)

    # Detail rekanan
    rekanan_lines = [f'<div class="partner-name">{_esc(nama_rekanan)}</div>']
    if attn and attn != "-":
        rekanan_lines.append(f'<div class="partner-line"><strong>Attn:</strong> {_esc(attn)}</div>')
    if telepon_rekanan and telepon_rekanan != "-":
        rekanan_lines.append(f'<div class="partner-line"><strong>Telp:</strong> {_esc(telepon_rekanan)}</div>')
    if alamat_rekanan and alamat_rekanan != "-":
        rekanan_lines.append(f'<div class="partner-line">{_nl2br_esc(alamat_rekanan)}</div>')
    rekanan_html = "".join(rekanan_lines)

    # Deskripsi / Catatan utama
    desc_html = ""
    if deskripsi_trx and deskripsi_trx != "-":
        desc_html = f"""
        <div class="desc-box">
            <span class="desc-label">Uraian / Deskripsi:</span>
            <span class="desc-text">{_nl2br_esc(deskripsi_trx)}</span>
        </div>
        """

    # Susunan kotak bawah kiri, tanda tangan, dan catatan kaki per mode
    sig_name_html = _esc(nama_direktur) if nama_direktur else "________________________"
    sig_role_html = _esc(jabatan_direktur) if jabatan_direktur else "Authorized Signatory"

    if mode == "QUO":
        extra_spec_li = (
            f"<li><strong>Catatan Teknis Tambahan:</strong> {_nl2br_esc(alasan_reject)}</li>"
            if has_custom_spec
            else ""
        )
        left_notes_html = f"""
        <div class="terms-box">
            <div class="terms-title">Syarat &amp; Ketentuan Penawaran</div>
            <ul class="terms-list">
                <li>Masa berlaku penawaran (<em>Validity</em>): <strong>14 hari kalender</strong> sejak tanggal dokumen.</li>
                <li>Jadwal pengiriman/pelaksanaan pekerjaan dimulai setelah Purchase Order (PO) resmi diterima.</li>
                {extra_spec_li}
            </ul>
        </div>
        """
        signature_section_html = f"""
        <div class="signature-section">
            <div class="sig-box quo-signoff">
                <div class="sig-greeting">Hormat kami,</div>
                <div class="sig-company-quo">{_esc(nama_pt)}</div>
            </div>
        </div>
        """
        footer_note_html = ""

    elif mode == "PO":
        dest_addr_html = _nl2br_esc(alamat_pt) if alamat_pt else "Alamat resmi perusahaan pemesan"
        est_line_html = (
            f"<div><strong>Estimasi Kedatangan / Pengiriman:</strong> {_esc(estimasi_datang)}</div>"
            if (estimasi_datang and estimasi_datang != "-")
            else ""
        )
        extra_spec_box = (
            f"""
            <div class="tech-box">
                <div class="tech-title">Technical Specifications &amp; Terms</div>
                <div class="tech-body">{_nl2br_esc(alasan_reject)}</div>
            </div>
            """
            if has_custom_spec
            else ""
        )
        left_notes_html = f"""
        <div class="payment-box">
            <div class="payment-title">Instruksi Pengiriman &amp; Penagihan Vendor</div>
            <div><strong>Tujuan Pengiriman:</strong> {_esc(nama_pt)} &mdash; {dest_addr_html}</div>
            {est_line_html}
            <div>Vendor wajib mencantumkan <strong>Nomor PO ({_esc(doc_id)})</strong> pada Surat Jalan &amp; Invoice penagihan.</div>
        </div>
        {extra_spec_box}
        """
        signature_section_html = f"""
        <div class="signature-section">
            <div class="sig-box">
                <div class="sig-role-top">Pemesan / Authorized By</div>
                <div class="sig-company">{_esc(nama_pt)}</div>
                <div class="sig-name">{sig_name_html}</div>
                <div class="sig-role">{sig_role_html}</div>
            </div>
        </div>
        """
        footer_note_html = ""

    else:
        # Mode INV, TERMIN, PELUNASAN
        bank_lines = []
        if bank_nama:
            bank_lines.append(f"<div><strong>Bank:</strong> {_esc(bank_nama)}</div>")
        if bank_norek:
            bank_lines.append(f"<div><strong>No. Rekening:</strong> <span class='mono'>{_esc(bank_norek)}</span></div>")
        if bank_atas_nama:
            bank_lines.append(f"<div><strong>Atas Nama:</strong> {_esc(bank_atas_nama)}</div>")
        bank_body_html = (
            "".join(bank_lines)
            if bank_lines
            else "<div>Silakan hubungi bagian keuangan untuk instruksi pembayaran.</div>"
        )

        extra_spec_box = (
            f"""
            <div class="tech-box">
                <div class="tech-title">Technical Specifications &amp; Terms</div>
                <div class="tech-body">{_nl2br_esc(alasan_reject)}</div>
            </div>
            """
            if has_custom_spec
            else ""
        )
        left_notes_html = f"""
        <div class="payment-box">
            <div class="payment-title">Instruksi Pembayaran / Transfer Bank</div>
            {bank_body_html}
        </div>
        {extra_spec_box}
        """
        signature_section_html = f"""
        <div class="signature-section">
            <div class="sig-box">
                <div class="sig-company">{_esc(nama_pt)}</div>
                <div class="sig-name">{sig_name_html}</div>
                <div class="sig-role">{sig_role_html}</div>
            </div>
        </div>
        """
        footer_note_html = f"""
        <div class="doc-footer-note">
            Pembayaran dianggap sah setelah dana efektif masuk ke rekening perusahaan dan mohon mencantumkan <strong>Nomor Invoice ({_esc(doc_id)})</strong> pada berita transfer.
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="UTF-8" />
<title>{_esc(doc_title)} - {_esc(doc_id)}</title>
<style>
    @page {{
        size: A4 portrait;
        margin: 14mm 14mm 16mm 14mm;
    }}

    * {{
        box-sizing: border-box;
    }}

    body {{
        font-family: "DejaVu Sans", "Liberation Sans", Arial, sans-serif;
        font-size: 9.2pt;
        line-height: 1.42;
        color: #1e293b;
        margin: 0;
        padding: 0;
    }}

    .header-wrapper {{
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        border-bottom: 2.5px solid #0f172a;
        padding-bottom: 10px;
        margin-bottom: 14px;
    }}

    .brand-block {{
        display: flex;
        align-items: flex-start;
        max-width: 62%;
    }}

    .company-logo {{
        max-height: 54px;
        max-width: 120px;
        object-fit: contain;
        margin-right: 12px;
    }}

    .company-logo-placeholder {{
        width: 52px;
        height: 52px;
        border-radius: 6px;
        background: #0f172a;
        color: #ffffff;
        font-weight: 700;
        font-size: 12pt;
        display: flex;
        align-items: center;
        justify-content: center;
        margin-right: 12px;
        flex-shrink: 0;
    }}

    .company-name {{
        font-size: 13pt;
        font-weight: 700;
        color: #0f172a;
        letter-spacing: 0.2px;
    }}

    .company-tagline {{
        font-size: 8.2pt;
        font-style: italic;
        color: #475569;
        margin-top: 1px;
        margin-bottom: 4px;
    }}

    .company-meta {{
        font-size: 7.8pt;
        color: #475569;
        line-height: 1.35;
    }}

    .doc-title-block {{
        text-align: right;
        max-width: 36%;
    }}

    .doc-badge {{
        display: inline-block;
        background: #e2e8f0;
        color: #0f172a;
        font-size: 7.2pt;
        font-weight: 700;
        letter-spacing: 0.6px;
        padding: 2px 7px;
        border-radius: 3px;
        margin-bottom: 4px;
    }}

    .doc-title {{
        font-size: 16pt;
        font-weight: 800;
        color: #0f172a;
        letter-spacing: 0.5px;
        margin: 0 0 6px 0;
    }}

    .meta-table {{
        margin-left: auto;
        border-collapse: collapse;
        font-size: 8.2pt;
    }}

    .meta-table td {{
        padding: 1.5px 0 1.5px 8px;
        vertical-align: top;
    }}

    .meta-k {{
        color: #64748b;
        text-align: right;
        white-space: nowrap;
    }}

    .meta-v {{
        color: #0f172a;
        font-weight: 600;
        text-align: right;
    }}

    .info-grid {{
        display: flex;
        justify-content: space-between;
        gap: 14px;
        margin-bottom: 12px;
    }}

    .partner-card {{
        flex: 1;
        background: #f8fafc;
        border: 1px solid #cbd5e1;
        border-left: 3.5px solid #0f172a;
        border-radius: 4px;
        padding: 9px 12px;
    }}

    .card-eyebrow {{
        font-size: 7.3pt;
        font-weight: 700;
        text-transform: uppercase;
        letter-spacing: 0.5px;
        color: #64748b;
        margin-bottom: 4px;
    }}

    .partner-name {{
        font-size: 10pt;
        font-weight: 700;
        color: #0f172a;
        margin-bottom: 3px;
    }}

    .partner-line {{
        font-size: 8.3pt;
        color: #334155;
        margin-top: 1.5px;
    }}

    .desc-box {{
        background: #f8fafc;
        border: 1px solid #e2e8f0;
        border-radius: 4px;
        padding: 7px 11px;
        margin-bottom: 12px;
        font-size: 8.6pt;
    }}

    .desc-label {{
        font-weight: 700;
        color: #0f172a;
        margin-right: 4px;
    }}

    .desc-text {{
        color: #334155;
    }}

    .section-label {{
        font-size: 8.5pt;
        font-weight: 700;
        text-transform: uppercase;
        letter-spacing: 0.4px;
        color: #0f172a;
        margin-bottom: 5px;
    }}

    .items-table {{
        width: 100%;
        border-collapse: collapse;
        margin-bottom: 14px;
        font-size: 8.5pt;
    }}

    .items-table thead th {{
        background: #0f172a;
        color: #ffffff;
        font-weight: 600;
        padding: 7px 8px;
        border: 1px solid #0f172a;
        font-size: 8.1pt;
    }}

    .items-table tbody td {{
        padding: 6.5px 8px;
        border-bottom: 1px solid #cbd5e1;
        border-left: 1px solid #e2e8f0;
        border-right: 1px solid #e2e8f0;
        vertical-align: top;
    }}

    .items-table tbody tr:nth-child(even) {{
        background: #f8fafc;
    }}

    .item-name {{
        font-weight: 600;
        color: #0f172a;
    }}

    .item-sub {{
        font-size: 7.7pt;
        color: #64748b;
        margin-top: 2px;
    }}

    .bottom-grid {{
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        gap: 16px;
        margin-top: 6px;
        page-break-inside: avoid;
    }}

    .left-notes {{
        width: 52%;
    }}

    .payment-box,
    .terms-box {{
        background: #f8fafc;
        border: 1px solid #cbd5e1;
        border-radius: 4px;
        padding: 9px 12px;
        font-size: 8.3pt;
        margin-bottom: 10px;
    }}

    .payment-title,
    .terms-title {{
        font-size: 8pt;
        font-weight: 700;
        text-transform: uppercase;
        color: #0f172a;
        letter-spacing: 0.4px;
        margin-bottom: 5px;
        border-bottom: 1px solid #e2e8f0;
        padding-bottom: 3px;
    }}

    .payment-box div {{
        margin-top: 2.5px;
        color: #1e293b;
        line-height: 1.38;
    }}

    .terms-list {{
        margin: 4px 0 0 0;
        padding-left: 16px;
        color: #1e293b;
        line-height: 1.42;
    }}

    .terms-list li {{
        margin-bottom: 3px;
    }}

    .mono {{
        font-family: "DejaVu Sans Mono", monospace;
        font-weight: 700;
        color: #0f172a;
    }}

    .tech-box {{
        background: #fffbeb;
        border: 1px solid #fcd34d;
        border-left: 3.5px solid #d97706;
        border-radius: 4px;
        padding: 8px 11px;
        margin-top: 8px;
    }}

    .tech-title {{
        font-size: 8pt;
        font-weight: 700;
        text-transform: uppercase;
        color: #92400e;
        margin-bottom: 4px;
    }}

    .tech-body {{
        font-size: 8pt;
        color: #451a03;
        line-height: 1.38;
    }}

    .summary-box {{
        width: 45%;
        border: 1px solid #cbd5e1;
        border-radius: 4px;
        overflow: hidden;
        background: #ffffff;
    }}

    .summary-table {{
        width: 100%;
        border-collapse: collapse;
        font-size: 8.5pt;
    }}

    .summary-table td {{
        padding: 6px 10px;
        border-bottom: 1px solid #e2e8f0;
    }}

    .sum-label {{
        color: #334155;
        text-align: left;
    }}

    .sum-val {{
        color: #0f172a;
        font-weight: 600;
        text-align: right;
        white-space: nowrap;
    }}

    .sum-deduction .sum-label,
    .sum-deduction .sum-val {{
        color: #991b1b;
    }}

    .sum-grand td {{
        background: #0f172a;
        border-bottom: none;
        padding: 8px 10px;
    }}

    .sum-label-grand {{
        color: #ffffff;
        font-weight: 700;
        font-size: 8.5pt;
        text-align: left;
    }}

    .sum-val-grand {{
        color: #ffffff;
        font-weight: 800;
        font-size: 9.5pt;
        text-align: right;
        white-space: nowrap;
    }}

    .signature-section {{
        margin-top: 22px;
        display: flex;
        justify-content: flex-end;
        page-break-inside: avoid;
    }}

    .sig-box {{
        width: 245px;
        text-align: center;
    }}

    .sig-role-top {{
        font-size: 7.8pt;
        font-weight: 700;
        text-transform: uppercase;
        letter-spacing: 0.4px;
        color: #64748b;
        margin-bottom: 2px;
    }}

    .sig-company {{
        font-size: 8.4pt;
        font-weight: 600;
        color: #334155;
        margin-bottom: 52px;
    }}

    .quo-signoff {{
        text-align: right;
    }}

    .sig-greeting {{
        font-size: 8.8pt;
        color: #334155;
        margin-bottom: 4px;
    }}

    .sig-company-quo {{
        font-size: 9.4pt;
        font-weight: 700;
        color: #0f172a;
        margin-bottom: 28px;
    }}

    .sig-name {{
        font-size: 9.2pt;
        font-weight: 700;
        color: #0f172a;
        text-decoration: underline;
    }}

    .sig-role {{
        font-size: 8pt;
        color: #475569;
        margin-top: 2px;
    }}

    .doc-footer-note {{
        margin-top: 18px;
        padding-top: 8px;
        border-top: 1px dashed #cbd5e1;
        font-size: 7.8pt;
        color: #475569;
        line-height: 1.4;
        page-break-inside: avoid;
    }}
</style>
</head>
<body>
    <div class="header-wrapper">
        <div class="brand-block">
            {logo_html}
            <div>
                <div class="company-name">{_esc(nama_pt)}</div>
                {f'<div class="company-tagline">{_esc(tagline)}</div>' if tagline else ""}
                <div class="company-meta">{company_contact_html}</div>
            </div>
        </div>
        <div class="doc-title-block">
            <div class="doc-badge">{_esc(doc_badge)}</div>
            <h1 class="doc-title">{_esc(doc_title)}</h1>
            <table class="meta-table">
                <tr><td class="meta-k">No. Dokumen</td><td class="meta-v">{_esc(doc_id)}</td></tr>
                <tr><td class="meta-k">Tanggal</td><td class="meta-v">{_esc(tanggal)}</td></tr>
                {extra_meta_html}
            </table>
        </div>
    </div>

    <div class="info-grid">
        <div class="partner-card">
            <div class="card-eyebrow">Kepada / Rekanan</div>
            {rekanan_html}
        </div>
    </div>

    {desc_html}

    {items_section_html}

    <div class="bottom-grid">
        <div class="left-notes">
            {left_notes_html}
        </div>

        <div class="summary-box">
            <table class="summary-table">
                {summary_rows_html}
            </table>
        </div>
    </div>

    {signature_section_html}

    {footer_note_html}
</body>
</html>
"""


def generate_pdf(data_transaksi: dict, items_list: list | None = None) -> io.BytesIO | None:
    """
    Menghasilkan file PDF ukuran A4 di memori (io.BytesIO) menggunakan WeasyPrint.
    Mengembalikan io.BytesIO yang siap diunduh/ditampilkan atau None jika gagal.
    """
    if not WEASYPRINT_AVAILABLE or weasyprint is None:
        return None

    try:
        html_content = _build_html_document(data_transaksi or {}, items_list)
        pdf_bytes = weasyprint.HTML(string=html_content, base_url=os.path.abspath(".")).write_pdf()
        if not pdf_bytes:
            return None
        buf = io.BytesIO(pdf_bytes)
        buf.seek(0)
        return buf
    except Exception:
        return None
