import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
from datetime import datetime
from urllib.parse import quote_plus, unquote, urlsplit, urlunsplit

import pandas as pd
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

DB_PATH = "erp_database.db"
BACKUP_DIR = "backups"

_PG_ENGINE_CACHE: dict[str, Engine] = {}


# ==============================================================================
# 1. DETEKSI MODE HYBRID (POSTGRESQL CLOUD VS SQLITE LOKAL) & DEMO MODE
# ==============================================================================

def _get_raw_database_url() -> str:
    """Mendeteksi DATABASE_URL dari st.secrets atau os.environ."""
    db_url = ""
    try:
        import streamlit as st  # type: ignore

        if hasattr(st, "secrets") and "DATABASE_URL" in st.secrets:
            db_url = str(st.secrets["DATABASE_URL"] or "").strip()
    except Exception:
        pass

    if not db_url:
        db_url = str(os.environ.get("DATABASE_URL") or "").strip()

    return db_url


def _parse_bool_flag(val) -> bool:
    """Mengonversi nilai secrets/env menjadi boolean secara aman."""
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


def is_demo_mode() -> bool:
    """
    Mengecek apakah DEMO_MODE aktif ('true' / True) di st.secrets atau os.environ.
    Default False agar aplikasi Live PT Nareswa tidak menampilkan panel demo.
    """
    try:
        import streamlit as st  # type: ignore

        if hasattr(st, "secrets") and "DEMO_MODE" in st.secrets:
            return _parse_bool_flag(st.secrets["DEMO_MODE"])
    except Exception:
        pass

    if "DEMO_MODE" in os.environ:
        return _parse_bool_flag(os.environ.get("DEMO_MODE"))

    return False


def _normalize_postgres_uri(raw_uri: str) -> str:
    """
    Menormalkan URI PostgreSQL agar kompatibel dengan SQLAlchemy + psycopg2
    dan meng-encode karakter spesial pada username/password (mis. '!', '@', '#', dll.).
    """
    uri = raw_uri.strip()
    if uri.startswith("postgres://"):
        uri = "postgresql+psycopg2://" + uri[len("postgres://") :]
    elif uri.startswith("postgresql://") and "+psycopg2" not in uri.split("://", 1)[0]:
        uri = "postgresql+psycopg2://" + uri[len("postgresql://") :]

    parts = urlsplit(uri)
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, hostinfo = netloc.rsplit("@", 1)
        if ":" in userinfo:
            raw_user, raw_pass = userinfo.split(":", 1)
            safe_user = quote_plus(unquote(raw_user))
            safe_pass = quote_plus(unquote(raw_pass))
            netloc = f"{safe_user}:{safe_pass}@{hostinfo}"
        else:
            safe_user = quote_plus(unquote(userinfo))
            netloc = f"{safe_user}@{hostinfo}"

    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def is_postgres_mode() -> bool:
    """Mengembalikan True jika aplikasi berjalan pada mode PostgreSQL Cloud."""
    raw = _get_raw_database_url().lower()
    return raw.startswith("postgres://") or raw.startswith("postgresql://") or raw.startswith("postgresql+")


def get_pg_engine() -> Engine:
    """Membuat atau mengambil Engine SQLAlchemy untuk PostgreSQL dengan NullPool & pool_pre_ping."""
    raw_url = _get_raw_database_url()
    if not raw_url:
        raise RuntimeError("DATABASE_URL tidak ditemukan di st.secrets maupun os.environ.")

    safe_uri = _normalize_postgres_uri(raw_url)
    if safe_uri not in _PG_ENGINE_CACHE:
        _PG_ENGINE_CACHE[safe_uri] = create_engine(
            safe_uri,
            poolclass=NullPool,
            pool_pre_ping=True,
            future=True,
        )
    return _PG_ENGINE_CACHE[safe_uri]


def get_connection(db_path: str = DB_PATH) -> sqlite3.Connection:
    """Membuka koneksi SQLite dengan mode WAL dan timeout 30 detik."""
    db_dir = os.path.dirname(os.path.abspath(db_path))
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)

    conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


def run_auto_backup(db_path: str = DB_PATH, backup_dir: str = BACKUP_DIR) -> str | None:
    """
    Menyalin database SQLite ke folder backups/ sekali per hari.
    Jika menggunakan PostgreSQL Cloud, langsung mengembalikan None tanpa error.
    """
    if is_postgres_mode():
        return None

    if not os.path.exists(db_path):
        return None

    os.makedirs(backup_dir, exist_ok=True)
    today_str = datetime.now().strftime("%Y%m%d")
    backup_filename = f"erp_backup_{today_str}.db"
    backup_path = os.path.join(backup_dir, backup_filename)

    if os.path.exists(backup_path):
        return backup_path

    src_conn = get_connection(db_path)
    try:
        try:
            src_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            src_conn.commit()
        except sqlite3.Error:
            pass

        dst_conn = sqlite3.connect(backup_path, timeout=30.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
    except sqlite3.Error:
        shutil.copy2(db_path, backup_path)
    finally:
        src_conn.close()

    return backup_path


def _hash_password(password: str) -> str:
    """Menghasilkan hash SHA-256 hex string untuk password."""
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _normalize_date_str(val) -> str:
    """Menormalkan nilai tanggal ke format YYYY-MM-DD jika valid."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    s = str(val).strip()
    if not s or s.lower() in {"nan", "nat", "none", "-"}:
        return ""
    parsed = pd.to_datetime(s, errors="coerce")
    if pd.isna(parsed):
        return s
    return parsed.strftime("%Y-%m-%d")


def _safe_float(val, default: float = 0.0) -> float:
    """Konversi aman ke float."""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "")
    if not s or s.lower() in {"nan", "none", "-"}:
        return default
    s = re.sub(r"[^\d.\-]", "", s)
    try:
        return float(s)
    except ValueError:
        return default


def _q_ident(col_name: str) -> str:
    """Mengutip identifier kolom secara aman untuk PostgreSQL agar case-sensitivity terjaga."""
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", col_name):
        raise ValueError(f"Nama kolom tidak valid: {col_name}")
    return f'"{col_name}"'


# ==============================================================================
# 2. STRUKTUR TABEL LENGKAP (init_database)
# ==============================================================================

DEFAULT_COA_ROWS = [
    ("110", "Kas/Bank (Petty Cash)", "Aset", "Debit"),
    ("112", "Bank BCA", "Aset", "Debit"),
    ("113", "Bank Mandiri", "Aset", "Debit"),
    ("120", "Piutang Usaha", "Aset", "Debit"),
    ("121", "Piutang Lain-lain", "Aset", "Debit"),
    ("130", "Persediaan Barang Dagang", "Aset", "Debit"),
    ("140", "PPN Masukan", "Aset", "Debit"),
    ("141", "Uang Muka PPh 23", "Aset", "Debit"),
    ("150", "Uang Muka Pembelian / DP Supplier", "Aset", "Debit"),
    ("160", "Peralatan & Inventaris Kantor", "Aset", "Debit"),
    ("161", "Akumulasi Penyusutan Peralatan", "Aset", "Kredit"),
    ("210", "Utang Usaha", "Kewajiban", "Kredit"),
    ("211", "Uang Muka Penjualan / DP Customer", "Kewajiban", "Kredit"),
    ("220", "PPN Keluaran", "Kewajiban", "Kredit"),
    ("230", "Utang PPh 21", "Kewajiban", "Kredit"),
    ("260", "Utang PPh 23", "Kewajiban", "Kredit"),
    ("270", "Utang Komisi Proyek", "Kewajiban", "Kredit"),
    ("310", "Modal Saham / Disetor", "Ekuitas", "Kredit"),
    ("320", "Laba Ditahan", "Ekuitas", "Kredit"),
    ("330", "Prive / Dividen", "Ekuitas", "Debit"),
    ("410", "Pendapatan Usaha / Penjualan", "Pendapatan", "Kredit"),
    ("420", "Pendapatan Jasa & Pengadaan", "Pendapatan", "Kredit"),
    ("490", "Pendapatan Lain-lain", "Pendapatan", "Kredit"),
    ("500", "Harga Pokok Penjualan (HPP)", "Beban", "Debit"),
    ("510", "Beban Gaji & Honor", "Beban", "Debit"),
    ("520", "Beban Operasional & Administrasi", "Beban", "Debit"),
    ("530", "Beban Pengiriman & Logistik", "Beban", "Debit"),
    ("590", "Beban Bank & Lain-lain", "Beban", "Debit"),
]

TABLE_PRIMARY_KEYS: dict[str, str] = {
    "company_profile": "id",
    "users": "id",
    "coa": "No_Akun",
    "transaksi": "id_transaksi",
    "rekanan": "Kode_Rekanan",
    "master_item": "id",
    "komisi": "id_komisi",
    "journal": "id",
    "master_dokumen": "id",
}

TABLE_COLUMNS_SCHEMA: dict[str, list[str]] = {
    "company_profile": [
        "id",
        "nama_pt",
        "tagline",
        "alamat",
        "telepon",
        "email",
        "npwp",
        "bank_nama",
        "bank_norek",
        "bank_atas_nama",
        "nama_direktur",
        "jabatan_direktur",
        "inisial_pt",
        "logo_path",
        "ppn_persen",
        "pph23_persen",
        "primary_color",
    ],
    "users": [
        "id",
        "username",
        "password_hash",
        "full_name",
        "role",
        "is_active",
    ],
    "coa": [
        "No_Akun",
        "Nama_Akun",
        "Kelompok",
        "Normal",
    ],
    "transaksi": [
        "id_transaksi",
        "tanggal",
        "Jenis",
        "nama_rekanan",
        "Total",
        "Status",
        "Deskripsi",
        "Ref_Quotation_Terkait",
        "Status_Pembayaran",
        "Kategori_Transaksi",
        "Kode_Rekanan",
        "Jumlah_Subtotal",
        "Pajak",
        "Items_Json",
        "Alasan_Reject",
        "Tanggal_Payment",
        "Deskripsi_Status",
        "Estimasi_Datang",
        "Status_Pengiriman",
        "Attn",
        "Telepon",
        "Alamat",
    ],
    "rekanan": [
        "Kode_Rekanan",
        "Tipe",
        "Nama_Rekanan",
        "Attn",
        "Telepon",
        "Alamat",
    ],
    "master_item": [
        "id",
        "Nama_Item",
        "Satuan",
        "Harga_Satuan",
        "Tipe_Harga",
        "Berlaku_Per_Tanggal",
        "Keterangan",
    ],
    "komisi": [
        "id_komisi",
        "id_transaksi",
        "nama_rekanan",
        "penerima_komisi",
        "nilai_proyek",
        "persen_komisi",
        "nominal_komisi",
        "tanggal_tarik",
        "status_komisi",
    ],
    "journal": [
        "id",
        "Tanggal",
        "No_Ref",
        "No_Akun",
        "Nama_Akun",
        "DEBIT",
        "KREDIT",
        "ID_Transaksi",
        "Penerima_Komisi",
    ],
    "master_dokumen": [
        "id",
        "Tanggal_Upload",
        "Kategori",
        "ID_Transaksi",
        "Nama_File",
        "Path_File",
    ],
}


def _init_postgres_database() -> None:
    """Menginisialisasi tabel & data awal default pada PostgreSQL Cloud."""
    engine = get_pg_engine()
    ddl_statements = [
        """
        CREATE TABLE IF NOT EXISTS company_profile (
            "id" INTEGER PRIMARY KEY,
            "nama_pt" TEXT NOT NULL,
            "tagline" TEXT,
            "alamat" TEXT,
            "telepon" TEXT,
            "email" TEXT,
            "npwp" TEXT,
            "bank_nama" TEXT,
            "bank_norek" TEXT,
            "bank_atas_nama" TEXT,
            "nama_direktur" TEXT,
            "jabatan_direktur" TEXT,
            "inisial_pt" TEXT,
            "logo_path" TEXT,
            "ppn_persen" DOUBLE PRECISION DEFAULT 11.0,
            "pph23_persen" DOUBLE PRECISION DEFAULT 2.0,
            "primary_color" TEXT DEFAULT '#B91C1C'
        );
        """,
        """
        ALTER TABLE company_profile
        ADD COLUMN IF NOT EXISTS "primary_color" TEXT DEFAULT '#B91C1C';
        """,
        """
        CREATE TABLE IF NOT EXISTS users (
            "id" SERIAL PRIMARY KEY,
            "username" TEXT NOT NULL UNIQUE,
            "password_hash" TEXT NOT NULL,
            "full_name" TEXT NOT NULL,
            "role" TEXT NOT NULL,
            "is_active" INTEGER NOT NULL DEFAULT 1
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS coa (
            "No_Akun" TEXT PRIMARY KEY,
            "Nama_Akun" TEXT NOT NULL,
            "Kelompok" TEXT NOT NULL,
            "Normal" TEXT NOT NULL
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS transaksi (
            "id_transaksi" TEXT PRIMARY KEY,
            "tanggal" TEXT,
            "Jenis" TEXT,
            "nama_rekanan" TEXT,
            "Total" DOUBLE PRECISION DEFAULT 0.0,
            "Status" TEXT,
            "Deskripsi" TEXT,
            "Ref_Quotation_Terkait" TEXT,
            "Status_Pembayaran" TEXT,
            "Kategori_Transaksi" TEXT,
            "Kode_Rekanan" TEXT,
            "Jumlah_Subtotal" DOUBLE PRECISION DEFAULT 0.0,
            "Pajak" DOUBLE PRECISION DEFAULT 0.0,
            "Items_Json" TEXT,
            "Alasan_Reject" TEXT,
            "Tanggal_Payment" TEXT,
            "Deskripsi_Status" TEXT,
            "Estimasi_Datang" TEXT,
            "Status_Pengiriman" TEXT,
            "Attn" TEXT,
            "Telepon" TEXT,
            "Alamat" TEXT
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS rekanan (
            "Kode_Rekanan" TEXT PRIMARY KEY,
            "Tipe" TEXT,
            "Nama_Rekanan" TEXT,
            "Attn" TEXT,
            "Telepon" TEXT,
            "Alamat" TEXT
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS master_item (
            "id" SERIAL PRIMARY KEY,
            "Nama_Item" TEXT,
            "Satuan" TEXT,
            "Harga_Satuan" DOUBLE PRECISION DEFAULT 0.0,
            "Tipe_Harga" TEXT,
            "Berlaku_Per_Tanggal" TEXT,
            "Keterangan" TEXT
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS komisi (
            "id_komisi" TEXT PRIMARY KEY,
            "id_transaksi" TEXT,
            "nama_rekanan" TEXT,
            "penerima_komisi" TEXT,
            "nilai_proyek" DOUBLE PRECISION DEFAULT 0.0,
            "persen_komisi" DOUBLE PRECISION DEFAULT 0.0,
            "nominal_komisi" DOUBLE PRECISION DEFAULT 0.0,
            "tanggal_tarik" TEXT,
            "status_komisi" TEXT
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS journal (
            "id" SERIAL PRIMARY KEY,
            "Tanggal" TEXT,
            "No_Ref" TEXT,
            "No_Akun" TEXT,
            "Nama_Akun" TEXT,
            "DEBIT" DOUBLE PRECISION DEFAULT 0.0,
            "KREDIT" DOUBLE PRECISION DEFAULT 0.0,
            "ID_Transaksi" TEXT,
            "Penerima_Komisi" TEXT
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS master_dokumen (
            "id" SERIAL PRIMARY KEY,
            "Tanggal_Upload" TEXT,
            "Kategori" TEXT,
            "ID_Transaksi" TEXT,
            "Nama_File" TEXT,
            "Path_File" TEXT
        );
        """,
    ]

    with engine.begin() as conn:
        for ddl in ddl_statements:
            conn.execute(text(ddl))

        cp_count = conn.execute(text("SELECT COUNT(*) FROM company_profile;")).scalar() or 0
        if cp_count == 0:
            conn.execute(
                text("""
                    INSERT INTO company_profile (
                        "id", "nama_pt", "tagline", "alamat", "telepon", "email", "npwp",
                        "bank_nama", "bank_norek", "bank_atas_nama",
                        "nama_direktur", "jabatan_direktur", "inisial_pt", "logo_path",
                        "ppn_persen", "pph23_persen", "primary_color"
                    ) VALUES (
                        :id, :nama_pt, :tagline, :alamat, :telepon, :email, :npwp,
                        :bank_nama, :bank_norek, :bank_atas_nama,
                        :nama_direktur, :jabatan_direktur, :inisial_pt, :logo_path,
                        :ppn_persen, :pph23_persen, :primary_color
                    ) ON CONFLICT ("id") DO NOTHING;
                """),
                {
                    "id": 1,
                    "nama_pt": "PT. Nareswa Procura Utama",
                    "tagline": "The Power Solution & Premium Service",
                    "alamat": "",
                    "telepon": "",
                    "email": "",
                    "npwp": "",
                    "bank_nama": "Bank BCA",
                    "bank_norek": "3432675880",
                    "bank_atas_nama": "PT Nareswa Procura Utama",
                    "nama_direktur": "Siti Nurhidayati",
                    "jabatan_direktur": "Managing Director",
                    "inisial_pt": "NPU",
                    "logo_path": "",
                    "ppn_persen": 11.0,
                    "pph23_persen": 2.0,
                    "primary_color": "#B91C1C",
                },
            )

        usr_count = conn.execute(text("SELECT COUNT(*) FROM users;")).scalar() or 0
        if usr_count == 0:
            conn.execute(
                text("""
                    INSERT INTO users ("username", "password_hash", "full_name", "role", "is_active")
                    VALUES (:u, :p, :f, :r, :a)
                    ON CONFLICT ("username") DO NOTHING;
                """),
                [
                    {"u": "owner_npu", "p": _hash_password("Nareswa2026!"), "f": "Owner Nareswa", "r": "Owner", "a": 1},
                    {"u": "admin_npu", "p": _hash_password("AdminNpu2026"), "f": "Admin Nareswa", "r": "Admin", "a": 1},
                ],
            )

        coa_count = conn.execute(text("SELECT COUNT(*) FROM coa;")).scalar() or 0
        if coa_count == 0:
            conn.execute(
                text("""
                    INSERT INTO coa ("No_Akun", "Nama_Akun", "Kelompok", "Normal")
                    VALUES (:no_akun, :nama_akun, :kelompok, :normal)
                    ON CONFLICT ("No_Akun") DO NOTHING;
                """),
                [
                    {"no_akun": r[0], "nama_akun": r[1], "kelompok": r[2], "normal": r[3]}
                    for r in DEFAULT_COA_ROWS
                ],
            )


def init_database(db_path: str = DB_PATH) -> None:
    """Menginisialisasi seluruh tabel, migrasi kolom opsional, dan mengisi data awal default."""
    if is_postgres_mode():
        _init_postgres_database()
        return

    conn = get_connection(db_path)
    try:
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS company_profile (
                id INTEGER PRIMARY KEY,
                nama_pt TEXT NOT NULL,
                tagline TEXT,
                alamat TEXT,
                telepon TEXT,
                email TEXT,
                npwp TEXT,
                bank_nama TEXT,
                bank_norek TEXT,
                bank_atas_nama TEXT,
                nama_direktur TEXT,
                jabatan_direktur TEXT,
                inisial_pt TEXT,
                logo_path TEXT,
                ppn_persen REAL DEFAULT 11.0,
                pph23_persen REAL DEFAULT 2.0,
                primary_color TEXT DEFAULT '#B91C1C'
            );
        """)

        # Migrasi otomatis kolom primary_color pada database SQLite lama bila belum ada
        cur.execute("PRAGMA table_info(company_profile);")
        existing_cp_cols = {str(info[1]).lower() for info in cur.fetchall()}
        if "primary_color" not in existing_cp_cols:
            cur.execute("ALTER TABLE company_profile ADD COLUMN primary_color TEXT DEFAULT '#B91C1C';")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                full_name TEXT NOT NULL,
                role TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS coa (
                No_Akun TEXT PRIMARY KEY,
                Nama_Akun TEXT NOT NULL,
                Kelompok TEXT NOT NULL,
                Normal TEXT NOT NULL
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS transaksi (
                id_transaksi TEXT PRIMARY KEY,
                tanggal TEXT,
                Jenis TEXT,
                nama_rekanan TEXT,
                Total REAL DEFAULT 0.0,
                Status TEXT,
                Deskripsi TEXT,
                Ref_Quotation_Terkait TEXT,
                Status_Pembayaran TEXT,
                Kategori_Transaksi TEXT,
                Kode_Rekanan TEXT,
                Jumlah_Subtotal REAL DEFAULT 0.0,
                Pajak REAL DEFAULT 0.0,
                Items_Json TEXT,
                Alasan_Reject TEXT,
                Tanggal_Payment TEXT,
                Deskripsi_Status TEXT,
                Estimasi_Datang TEXT,
                Status_Pengiriman TEXT,
                Attn TEXT,
                Telepon TEXT,
                Alamat TEXT
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS rekanan (
                Kode_Rekanan TEXT PRIMARY KEY,
                Tipe TEXT,
                Nama_Rekanan TEXT,
                Attn TEXT,
                Telepon TEXT,
                Alamat TEXT
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS master_item (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                Nama_Item TEXT,
                Satuan TEXT,
                Harga_Satuan REAL DEFAULT 0.0,
                Tipe_Harga TEXT,
                Berlaku_Per_Tanggal TEXT,
                Keterangan TEXT
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS komisi (
                id_komisi TEXT PRIMARY KEY,
                id_transaksi TEXT,
                nama_rekanan TEXT,
                penerima_komisi TEXT,
                nilai_proyek REAL DEFAULT 0.0,
                persen_komisi REAL DEFAULT 0.0,
                nominal_komisi REAL DEFAULT 0.0,
                tanggal_tarik TEXT,
                status_komisi TEXT
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                Tanggal TEXT,
                No_Ref TEXT,
                No_Akun TEXT,
                Nama_Akun TEXT,
                DEBIT REAL DEFAULT 0.0,
                KREDIT REAL DEFAULT 0.0,
                ID_Transaksi TEXT,
                Penerima_Komisi TEXT
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS master_dokumen (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                Tanggal_Upload TEXT,
                Kategori TEXT,
                ID_Transaksi TEXT,
                Nama_File TEXT,
                Path_File TEXT
            );
        """)

        cur.execute("SELECT COUNT(*) FROM company_profile;")
        if cur.fetchone()[0] == 0:
            cur.execute(
                """
                INSERT INTO company_profile (
                    id, nama_pt, tagline, alamat, telepon, email, npwp,
                    bank_nama, bank_norek, bank_atas_nama,
                    nama_direktur, jabatan_direktur, inisial_pt, logo_path,
                    ppn_persen, pph23_persen, primary_color
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    1,
                    "PT. Nareswa Procura Utama",
                    "The Power Solution & Premium Service",
                    "",
                    "",
                    "",
                    "",
                    "Bank BCA",
                    "3432675880",
                    "PT Nareswa Procura Utama",
                    "Siti Nurhidayati",
                    "Managing Director",
                    "NPU",
                    "",
                    11.0,
                    2.0,
                    "#B91C1C",
                ),
            )
        else:
            cur.execute(
                """
                UPDATE company_profile
                SET primary_color = '#B91C1C'
                WHERE primary_color IS NULL OR TRIM(primary_color) = '';
                """
            )

        cur.execute("SELECT COUNT(*) FROM users;")
        if cur.fetchone()[0] == 0:
            default_users = [
                ("owner_npu", _hash_password("Nareswa2026!"), "Owner Nareswa", "Owner", 1),
                ("admin_npu", _hash_password("AdminNpu2026"), "Admin Nareswa", "Admin", 1),
            ]
            cur.executemany(
                """
                INSERT INTO users (username, password_hash, full_name, role, is_active)
                VALUES (?, ?, ?, ?, ?);
                """,
                default_users,
            )

        cur.execute("SELECT COUNT(*) FROM coa;")
        if cur.fetchone()[0] == 0:
            cur.executemany(
                """
                INSERT INTO coa (No_Akun, Nama_Akun, Kelompok, Normal)
                VALUES (?, ?, ?, ?);
                """,
                DEFAULT_COA_ROWS,
            )

        conn.commit()
    finally:
        conn.close()


# ==============================================================================
# 3. FUNGSI OPERASIONAL & ANTI-DUPLIKASI
# ==============================================================================

def verify_login(username: str, password: str, db_path: str = DB_PATH) -> dict | None:
    """Memverifikasi kredensial user dan mengembalikan dict user jika cocok & aktif."""
    if not username or not password:
        return None

    clean_user = str(username).strip()
    pwd_hash = _hash_password(str(password))

    if is_postgres_mode():
        engine = get_pg_engine()
        with engine.connect() as conn:
            res = conn.execute(
                text("""
                    SELECT "id", "username", "full_name", "role", "is_active"
                    FROM users
                    WHERE "username" = :u AND "password_hash" = :p AND "is_active" = 1
                    LIMIT 1;
                """),
                {"u": clean_user, "p": pwd_hash},
            ).mappings().first()
            return dict(res) if res is not None else None

    conn = get_connection(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, username, full_name, role, is_active
            FROM users
            WHERE username = ? AND password_hash = ? AND is_active = 1
            LIMIT 1;
            """,
            (clean_user, pwd_hash),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return dict(row)
    finally:
        conn.close()


def get_company_profile(db_path: str = DB_PATH) -> dict:
    """Mengambil profil perusahaan (baris id=1 atau baris pertama)."""
    if is_postgres_mode():
        engine = get_pg_engine()
        with engine.connect() as conn:
            row = conn.execute(
                text('SELECT * FROM company_profile WHERE "id" = 1 LIMIT 1;')
            ).mappings().first()
            if row is None:
                row = conn.execute(text("SELECT * FROM company_profile LIMIT 1;")).mappings().first()
            prof = dict(row) if row is not None else {}
            if not str(prof.get("primary_color") or "").strip():
                prof["primary_color"] = "#B91C1C"
            return prof

    conn = get_connection(db_path)
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM company_profile WHERE id = 1 LIMIT 1;")
        row = cur.fetchone()
        if row is None:
            cur.execute("SELECT * FROM company_profile LIMIT 1;")
            row = cur.fetchone()
        prof = dict(row) if row is not None else {}
        if prof and not str(prof.get("primary_color") or "").strip():
            prof["primary_color"] = "#B91C1C"
        return prof
    finally:
        conn.close()


def update_company_profile(data_dict: dict, db_path: str = DB_PATH) -> bool:
    """Memperbarui kolom profil perusahaan, warna tema, dan pengaturan pajak."""
    if not data_dict:
        return False

    allowed_cols = {
        "nama_pt",
        "tagline",
        "alamat",
        "telepon",
        "email",
        "npwp",
        "bank_nama",
        "bank_norek",
        "bank_atas_nama",
        "nama_direktur",
        "jabatan_direktur",
        "inisial_pt",
        "logo_path",
        "ppn_persen",
        "pph23_persen",
        "primary_color",
    }

    payload = {k: v for k, v in data_dict.items() if k in allowed_cols}
    if not payload:
        return False

    if "ppn_persen" in payload:
        payload["ppn_persen"] = _safe_float(payload["ppn_persen"], 11.0)
    if "pph23_persen" in payload:
        payload["pph23_persen"] = _safe_float(payload["pph23_persen"], 2.0)
    if "primary_color" in payload:
        c_val = str(payload["primary_color"] or "").strip()
        payload["primary_color"] = c_val if re.match(r"^#[0-9A-Fa-f]{6}$", c_val) else "#B91C1C"

    if is_postgres_mode():
        engine = get_pg_engine()
        with engine.begin() as conn:
            conn.execute(text('ALTER TABLE company_profile ADD COLUMN IF NOT EXISTS "primary_color" TEXT DEFAULT \'#B91C1C\';'))
            exists = (conn.execute(text('SELECT COUNT(*) FROM company_profile WHERE "id" = 1;')).scalar() or 0) > 0
            if exists:
                set_clause = ", ".join([f"{_q_ident(col)} = :{col}" for col in payload.keys()])
                params = {**payload, "target_id": 1}
                conn.execute(text(f'UPDATE company_profile SET {set_clause} WHERE "id" = :target_id;'), params)
            else:
                payload_with_id = {"id": 1, "primary_color": "#B91C1C", **payload}
                cols_sql = ", ".join(_q_ident(c) for c in payload_with_id.keys())
                placeholders = ", ".join(f":{c}" for c in payload_with_id.keys())
                conn.execute(
                    text(f"INSERT INTO company_profile ({cols_sql}) VALUES ({placeholders});"),
                    payload_with_id,
                )
        return True

    conn = get_connection(db_path)
    try:
        cur = conn.cursor()
        cur.execute("PRAGMA table_info(company_profile);")
        existing_cols = {str(info[1]).lower() for info in cur.fetchall()}
        if "primary_color" not in existing_cols:
            cur.execute("ALTER TABLE company_profile ADD COLUMN primary_color TEXT DEFAULT '#B91C1C';")

        cur.execute("SELECT COUNT(*) FROM company_profile WHERE id = 1;")
        exists = cur.fetchone()[0] > 0

        if exists:
            set_clause = ", ".join([f"{col} = ?" for col in payload.keys()])
            values = list(payload.values()) + [1]
            cur.execute(f"UPDATE company_profile SET {set_clause} WHERE id = ?;", values)
        else:
            payload_with_id = {"id": 1, "primary_color": "#B91C1C", **payload}
            cols_sql = ", ".join(payload_with_id.keys())
            placeholders = ", ".join(["?"] * len(payload_with_id))
            cur.execute(
                f"INSERT INTO company_profile ({cols_sql}) VALUES ({placeholders});",
                list(payload_with_id.values()),
            )

        conn.commit()
        return True
    finally:
        conn.close()


def _validate_table_name(table_name: str) -> str:
    """Memastikan nama tabel valid agar aman dari SQL injection."""
    valid_tables = {
        "company_profile",
        "users",
        "coa",
        "transaksi",
        "rekanan",
        "master_item",
        "komisi",
        "journal",
        "master_dokumen",
    }
    if table_name not in valid_tables:
        raise ValueError(f"Nama tabel tidak valid atau tidak diizinkan: {table_name}")
    return table_name


def _get_table_columns(conn: sqlite3.Connection, table_name: str) -> list[str]:
    """Mengambil daftar nama kolom aktual dari tabel SQLite."""
    cur = conn.cursor()
    cur.execute(f"PRAGMA table_info({table_name});")
    return [info[1] for info in cur.fetchall()]


def _get_pg_table_columns(engine: Engine, table_name: str) -> list[str]:
    """Mengambil daftar nama kolom aktual dari tabel PostgreSQL."""
    try:
        insp = inspect(engine)
        cols = [c["name"] for c in insp.get_columns(table_name)]
        if cols:
            return cols
    except Exception:
        pass
    return list(TABLE_COLUMNS_SCHEMA.get(table_name, []))


def _sort_loaded_dataframe(df: pd.DataFrame, valid_table: str) -> pd.DataFrame:
    """Mengurutkan baris terbaru di atas untuk tabel yang relevan."""
    if df.empty:
        return df

    if valid_table == "transaksi" and "tanggal" in df.columns:
        df["_sort_dt"] = pd.to_datetime(df["tanggal"], errors="coerce")
        df = df.sort_values(by=["_sort_dt", "id_transaksi"], ascending=[False, False], na_position="last")
        df = df.drop(columns=["_sort_dt"]).reset_index(drop=True)
    elif valid_table == "journal" and "Tanggal" in df.columns:
        df["_sort_dt"] = pd.to_datetime(df["Tanggal"], errors="coerce")
        df = df.sort_values(by=["_sort_dt", "id"], ascending=[False, False], na_position="last")
        df = df.drop(columns=["_sort_dt"]).reset_index(drop=True)
    elif valid_table == "master_item" and "Berlaku_Per_Tanggal" in df.columns:
        df["_sort_dt"] = pd.to_datetime(df["Berlaku_Per_Tanggal"], errors="coerce")
        df = df.sort_values(by=["_sort_dt", "id"], ascending=[False, False], na_position="last")
        df = df.drop(columns=["_sort_dt"]).reset_index(drop=True)

    return df


def load_table(table_name: str, db_path: str = DB_PATH) -> pd.DataFrame:
    """Membaca tabel ke pd.DataFrame dan mengurutkan tanggal terbaru di atas untuk tabel relevan."""
    valid_table = _validate_table_name(table_name)

    if is_postgres_mode():
        engine = get_pg_engine()
        with engine.connect() as conn:
            res = conn.execute(text(f"SELECT * FROM {valid_table};"))
            rows = res.mappings().all()
            cols = list(res.keys())
        df = pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)
        return _sort_loaded_dataframe(df, valid_table)

    conn = get_connection(db_path)
    try:
        df = pd.read_sql_query(f"SELECT * FROM {valid_table};", conn)
    finally:
        conn.close()

    return _sort_loaded_dataframe(df, valid_table)


def replace_table(table_name: str, df: pd.DataFrame, db_path: str = DB_PATH) -> bool:
    """Mengganti seluruh isi tabel secara atomik (mendukung edit tabel via st.data_editor)."""
    valid_table = _validate_table_name(table_name)
    autoincrement_tables = {"users", "master_item", "journal", "master_dokumen"}

    if is_postgres_mode():
        engine = get_pg_engine()
        table_cols = _get_pg_table_columns(engine, valid_table)

        if df is None or df.empty:
            with engine.begin() as conn:
                conn.execute(text(f"DELETE FROM {valid_table};"))
            return True

        work_df = df.copy()
        for date_col in ("tanggal", "Tanggal", "Tanggal_Payment", "Estimasi_Datang", "tanggal_tarik", "Berlaku_Per_Tanggal", "Tanggal_Upload"):
            if date_col in work_df.columns:
                work_df[date_col] = work_df[date_col].apply(_normalize_date_str)

        insert_cols = [c for c in table_cols if c in work_df.columns]
        if valid_table in autoincrement_tables and "id" in insert_cols:
            if work_df["id"].isna().all() or (work_df["id"].astype(str).str.strip() == "").all():
                insert_cols.remove("id")

        if not insert_cols:
            return False

        clean_df = work_df[insert_cols].where(pd.notna(work_df[insert_cols]), None)
        records = clean_df.to_dict(orient="records")

        cols_sql = ", ".join(_q_ident(c) for c in insert_cols)
        placeholders = ", ".join(f":{c}" for c in insert_cols)

        with engine.begin() as conn:
            conn.execute(text(f"DELETE FROM {valid_table};"))
            if records:
                conn.execute(text(f"INSERT INTO {valid_table} ({cols_sql}) VALUES ({placeholders});"), records)
            if valid_table in autoincrement_tables:
                conn.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence('{valid_table}', 'id'), "
                        f"COALESCE((SELECT MAX(\"id\") FROM {valid_table}), 0) + 1, false);"
                    )
                )
        return True

    conn = get_connection(db_path)
    try:
        table_cols = _get_table_columns(conn, valid_table)

        if df is None or df.empty:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute(f"DELETE FROM {valid_table};")
            conn.commit()
            return True

        work_df = df.copy()

        for date_col in ("tanggal", "Tanggal", "Tanggal_Payment", "Estimasi_Datang", "tanggal_tarik", "Berlaku_Per_Tanggal", "Tanggal_Upload"):
            if date_col in work_df.columns:
                work_df[date_col] = work_df[date_col].apply(_normalize_date_str)

        insert_cols = [c for c in table_cols if c in work_df.columns]
        if valid_table in autoincrement_tables and "id" in insert_cols:
            if work_df["id"].isna().all() or (work_df["id"].astype(str).str.strip() == "").all():
                insert_cols.remove("id")

        if not insert_cols:
            return False

        clean_df = work_df[insert_cols].where(pd.notna(work_df[insert_cols]), None)
        rows = [tuple(x) for x in clean_df.itertuples(index=False, name=None)]

        placeholders = ", ".join(["?"] * len(insert_cols))
        cols_sql = ", ".join(insert_cols)

        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE;")
        cur.execute(f"DELETE FROM {valid_table};")
        if rows:
            cur.executemany(f"INSERT INTO {valid_table} ({cols_sql}) VALUES ({placeholders});", rows)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def insert_row(table_name: str, row_dict: dict, db_path: str = DB_PATH) -> int | str | None:
    """Menyisipkan satu baris ke tabel dan mengembalikan lastrowid atau primary key."""
    valid_table = _validate_table_name(table_name)
    if not row_dict:
        return None

    if is_postgres_mode():
        engine = get_pg_engine()
        table_cols = _get_pg_table_columns(engine, valid_table)
        filtered = {k: v for k, v in row_dict.items() if k in table_cols}
        if not filtered:
            return None

        for date_col in ("tanggal", "Tanggal", "Tanggal_Payment", "Estimasi_Datang", "tanggal_tarik", "Berlaku_Per_Tanggal", "Tanggal_Upload"):
            if date_col in filtered:
                filtered[date_col] = _normalize_date_str(filtered[date_col])

        pk_col = TABLE_PRIMARY_KEYS.get(valid_table, "id")
        cols_sql = ", ".join(_q_ident(c) for c in filtered.keys())
        placeholders = ", ".join(f":{c}" for c in filtered.keys())

        with engine.begin() as conn:
            if pk_col in table_cols:
                res = conn.execute(
                    text(f"INSERT INTO {valid_table} ({cols_sql}) VALUES ({placeholders}) RETURNING {_q_ident(pk_col)};"),
                    filtered,
                ).scalar()
                return res
            conn.execute(
                text(f"INSERT INTO {valid_table} ({cols_sql}) VALUES ({placeholders});"),
                filtered,
            )
            return None

    conn = get_connection(db_path)
    try:
        table_cols = _get_table_columns(conn, valid_table)
        filtered = {k: v for k, v in row_dict.items() if k in table_cols}
        if not filtered:
            return None

        for date_col in ("tanggal", "Tanggal", "Tanggal_Payment", "Estimasi_Datang", "tanggal_tarik", "Berlaku_Per_Tanggal", "Tanggal_Upload"):
            if date_col in filtered:
                filtered[date_col] = _normalize_date_str(filtered[date_col])

        cols_sql = ", ".join(filtered.keys())
        placeholders = ", ".join(["?"] * len(filtered))
        values = list(filtered.values())

        cur = conn.cursor()
        cur.execute(f"INSERT INTO {valid_table} ({cols_sql}) VALUES ({placeholders});", values)
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def update_rows(
    table_name: str,
    where_col: str,
    where_val,
    update_dict: dict,
    db_path: str = DB_PATH,
) -> int:
    """Memperbarui baris pada tabel berdasarkan kondisi where_col = where_val."""
    valid_table = _validate_table_name(table_name)
    if not update_dict:
        return 0

    if is_postgres_mode():
        engine = get_pg_engine()
        table_cols = _get_pg_table_columns(engine, valid_table)
        if where_col not in table_cols:
            raise ValueError(f"Kolom kondisi '{where_col}' tidak ada pada tabel '{valid_table}'.")

        filtered = {k: v for k, v in update_dict.items() if k in table_cols}
        if not filtered:
            return 0

        for date_col in ("tanggal", "Tanggal", "Tanggal_Payment", "Estimasi_Datang", "tanggal_tarik", "Berlaku_Per_Tanggal", "Tanggal_Upload"):
            if date_col in filtered:
                filtered[date_col] = _normalize_date_str(filtered[date_col])

        set_clause = ", ".join([f"{_q_ident(col)} = :u_{col}" for col in filtered.keys()])
        params = {f"u_{col}": val for col, val in filtered.items()}
        params["w_val"] = where_val

        with engine.begin() as conn:
            res = conn.execute(
                text(f"UPDATE {valid_table} SET {set_clause} WHERE {_q_ident(where_col)} = :w_val;"),
                params,
            )
            return res.rowcount or 0

    conn = get_connection(db_path)
    try:
        table_cols = _get_table_columns(conn, valid_table)
        if where_col not in table_cols:
            raise ValueError(f"Kolom kondisi '{where_col}' tidak ada pada tabel '{valid_table}'.")

        filtered = {k: v for k, v in update_dict.items() if k in table_cols}
        if not filtered:
            return 0

        for date_col in ("tanggal", "Tanggal", "Tanggal_Payment", "Estimasi_Datang", "tanggal_tarik", "Berlaku_Per_Tanggal", "Tanggal_Upload"):
            if date_col in filtered:
                filtered[date_col] = _normalize_date_str(filtered[date_col])

        set_clause = ", ".join([f"{col} = ?" for col in filtered.keys()])
        values = list(filtered.values()) + [where_val]

        cur = conn.cursor()
        cur.execute(f"UPDATE {valid_table} SET {set_clause} WHERE {where_col} = ?;", values)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def delete_rows(
    table_name: str,
    where_col: str,
    where_val,
    db_path: str = DB_PATH,
) -> int:
    """Menghapus baris pada tabel berdasarkan kondisi where_col = where_val."""
    valid_table = _validate_table_name(table_name)

    if is_postgres_mode():
        engine = get_pg_engine()
        table_cols = _get_pg_table_columns(engine, valid_table)
        if where_col not in table_cols:
            raise ValueError(f"Kolom kondisi '{where_col}' tidak ada pada tabel '{valid_table}'.")

        with engine.begin() as conn:
            res = conn.execute(
                text(f"DELETE FROM {valid_table} WHERE {_q_ident(where_col)} = :w_val;"),
                {"w_val": where_val},
            )
            return res.rowcount or 0

    conn = get_connection(db_path)
    try:
        table_cols = _get_table_columns(conn, valid_table)
        if where_col not in table_cols:
            raise ValueError(f"Kolom kondisi '{where_col}' tidak ada pada tabel '{valid_table}'.")

        cur = conn.cursor()
        cur.execute(f"DELETE FROM {valid_table} WHERE {where_col} = ?;", (where_val,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def append_journal_entry(
    tanggal: str,
    no_ref: str,
    entries: list[dict],
    id_transaksi: str = "",
    penerima_komisi: str = "-",
    db_path: str = DB_PATH,
) -> bool:
    """
    Menambahkan entri jurnal double-entry ke tabel `journal` dengan proteksi anti-duplikasi.
    Mengecek jika kombinasi No_Ref, Tanggal, dan total nominal identik sudah ada.
    """
    if not entries:
        return False

    clean_tanggal = _normalize_date_str(tanggal)
    clean_ref = str(no_ref or "").strip()
    clean_id_trx = str(id_transaksi or "").strip()
    clean_penerima = str(penerima_komisi if penerima_komisi is not None else "-").strip() or "-"

    normalized_lines = []
    total_debit = 0.0
    total_kredit = 0.0

    for item in entries:
        no_akun = str(item.get("No_Akun") or item.get("no_akun") or "").strip()
        nama_akun = str(item.get("Nama_Akun") or item.get("nama_akun") or "").strip()
        debit = _safe_float(item.get("DEBIT") if "DEBIT" in item else item.get("debit"), 0.0)
        kredit = _safe_float(item.get("KREDIT") if "KREDIT" in item else item.get("kredit"), 0.0)

        if not no_akun and not nama_akun:
            continue

        normalized_lines.append(
            {
                "No_Akun": no_akun,
                "Nama_Akun": nama_akun,
                "DEBIT": debit,
                "KREDIT": kredit,
            }
        )
        total_debit += debit
        total_kredit += kredit

    if not normalized_lines:
        return False

    if is_postgres_mode():
        engine = get_pg_engine()
        with engine.begin() as conn:
            for line in normalized_lines:
                if not line["Nama_Akun"] and line["No_Akun"]:
                    coa_name = conn.execute(
                        text('SELECT "Nama_Akun" FROM coa WHERE "No_Akun" = :no_akun LIMIT 1;'),
                        {"no_akun": line["No_Akun"]},
                    ).scalar()
                    if coa_name:
                        line["Nama_Akun"] = coa_name

            if clean_ref:
                dup_row = conn.execute(
                    text("""
                        SELECT COALESCE(SUM("DEBIT"), 0.0) AS sum_d, COALESCE(SUM("KREDIT"), 0.0) AS sum_k
                        FROM journal
                        WHERE "No_Ref" = :no_ref AND "Tanggal" = :tanggal;
                    """),
                    {"no_ref": clean_ref, "tanggal": clean_tanggal},
                ).mappings().first()
                existing_sum_debit = float(dup_row["sum_d"] or 0.0) if dup_row else 0.0
                existing_sum_kredit = float(dup_row["sum_k"] or 0.0) if dup_row else 0.0
                existing_total = round(existing_sum_debit + existing_sum_kredit, 2)
                new_total = round(float(total_debit) + float(total_kredit), 2)

                if existing_total > 0 and abs(existing_total - new_total) < 0.01:
                    return False

            rows_to_insert = [
                {
                    "Tanggal": clean_tanggal,
                    "No_Ref": clean_ref,
                    "No_Akun": line["No_Akun"],
                    "Nama_Akun": line["Nama_Akun"],
                    "DEBIT": line["DEBIT"],
                    "KREDIT": line["KREDIT"],
                    "ID_Transaksi": clean_id_trx,
                    "Penerima_Komisi": clean_penerima,
                }
                for line in normalized_lines
            ]
            conn.execute(
                text("""
                    INSERT INTO journal (
                        "Tanggal", "No_Ref", "No_Akun", "Nama_Akun", "DEBIT", "KREDIT", "ID_Transaksi", "Penerima_Komisi"
                    ) VALUES (
                        :Tanggal, :No_Ref, :No_Akun, :Nama_Akun, :DEBIT, :KREDIT, :ID_Transaksi, :Penerima_Komisi
                    );
                """),
                rows_to_insert,
            )
        return True

    conn = get_connection(db_path)
    try:
        cur = conn.cursor()

        for line in normalized_lines:
            if not line["Nama_Akun"] and line["No_Akun"]:
                cur.execute("SELECT Nama_Akun FROM coa WHERE No_Akun = ? LIMIT 1;", (line["No_Akun"],))
                coa_row = cur.fetchone()
                if coa_row:
                    line["Nama_Akun"] = coa_row[0]

        if clean_ref:
            cur.execute(
                """
                SELECT COALESCE(SUM(DEBIT), 0.0), COALESCE(SUM(KREDIT), 0.0)
                FROM journal
                WHERE No_Ref = ? AND Tanggal = ?;
                """,
                (clean_ref, clean_tanggal),
            )
            existing_sum_debit, existing_sum_kredit = cur.fetchone()
            existing_total = round(float(existing_sum_debit or 0.0) + float(existing_sum_kredit or 0.0), 2)
            new_total = round(float(total_debit) + float(total_kredit), 2)

            if existing_total > 0 and abs(existing_total - new_total) < 0.01:
                return False

        rows_to_insert = [
            (
                clean_tanggal,
                clean_ref,
                line["No_Akun"],
                line["Nama_Akun"],
                line["DEBIT"],
                line["KREDIT"],
                clean_id_trx,
                clean_penerima,
            )
            for line in normalized_lines
        ]

        cur.executemany(
            """
            INSERT INTO journal (
                Tanggal, No_Ref, No_Akun, Nama_Akun, DEBIT, KREDIT, ID_Transaksi, Penerima_Komisi
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """,
            rows_to_insert,
        )
        conn.commit()
        return True
    finally:
        conn.close()


def _canonical_items_json(items_json) -> str:
    """Menormalisasi representasi JSON item agar perbandingan anti-duplikasi konsisten."""
    if items_json is None:
        return ""
    if isinstance(items_json, (list, dict)):
        return json.dumps(items_json, sort_keys=True, ensure_ascii=False)
    s = str(items_json).strip()
    if not s or s.lower() in {"nan", "none"}:
        return ""
    try:
        parsed = json.loads(s)
        return json.dumps(parsed, sort_keys=True, ensure_ascii=False)
    except (json.JSONDecodeError, TypeError):
        return re.sub(r"\s+", " ", s)


def is_duplicate_transaction(
    jenis: str,
    nama_rekanan: str,
    tanggal: str,
    total,
    items_json="",
    db_path: str = DB_PATH,
) -> bool:
    """Mengecek apakah transaksi dengan jenis, rekanan, tanggal, total, dan items identik sudah ada."""
    clean_jenis = str(jenis or "").strip().lower()
    clean_rekanan = str(nama_rekanan or "").strip().lower()
    clean_tanggal = _normalize_date_str(tanggal)
    clean_total = round(_safe_float(total, 0.0), 2)
    clean_items = _canonical_items_json(items_json)

    if is_postgres_mode():
        engine = get_pg_engine()
        with engine.connect() as conn:
            candidates = conn.execute(
                text("""
                    SELECT "tanggal", "Jenis", "nama_rekanan", "Total", "Items_Json"
                    FROM transaksi
                    WHERE LOWER(TRIM(COALESCE("Jenis", ''))) = :jenis
                      AND LOWER(TRIM(COALESCE("nama_rekanan", ''))) = :rekanan
                      AND ROUND(CAST(COALESCE("Total", 0.0) AS NUMERIC), 2) = :total;
                """),
                {"jenis": clean_jenis, "rekanan": clean_rekanan, "total": clean_total},
            ).mappings().all()

            for row in candidates:
                row_date = _normalize_date_str(row["tanggal"])
                row_items = _canonical_items_json(row["Items_Json"])
                if row_date == clean_tanggal and row_items == clean_items:
                    return True
            return False

    conn = get_connection(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT tanggal, Jenis, nama_rekanan, Total, Items_Json
            FROM transaksi
            WHERE LOWER(TRIM(COALESCE(Jenis, ''))) = ?
              AND LOWER(TRIM(COALESCE(nama_rekanan, ''))) = ?
              AND ROUND(COALESCE(Total, 0.0), 2) = ?;
            """,
            (clean_jenis, clean_rekanan, clean_total),
        )
        candidates = cur.fetchall()
        for row in candidates:
            row_date = _normalize_date_str(row["tanggal"])
            row_items = _canonical_items_json(row["Items_Json"])
            if row_date == clean_tanggal and row_items == clean_items:
                return True
        return False
    finally:
        conn.close()


# ==============================================================================
# 4. MIGRASI & EXPORT EXCEL
# ==============================================================================

def import_from_excel(excel_path: str, db_path: str = DB_PATH) -> dict[str, int]:
    """
    Membaca sheet Transaksi, Rekanan, Master_Item, Komisi, COA, Journal, Master_Dokumen
    dari file .xlsx lama dan memasukkannya ke database (SQLite / PostgreSQL) dengan aman.
    Mengembalikan ringkasan jumlah baris yang berhasil diimpor per tabel.
    """
    init_database(db_path)
    if not os.path.exists(excel_path):
        raise FileNotFoundError(f"File Excel tidak ditemukan: {excel_path}")

    sheet_to_table = {
        "Rekanan": "rekanan",
        "Transaksi": "transaksi",
        "Master_Item": "master_item",
        "Komisi": "komisi",
        "COA": "coa",
        "Journal": "journal",
        "Master_Dokumen": "master_dokumen",
    }

    xls = pd.ExcelFile(excel_path)
    available_sheets = {s.lower(): s for s in xls.sheet_names}
    imported_counts: dict[str, int] = {tbl: 0 for tbl in sheet_to_table.values()}

    if is_postgres_mode():
        engine = get_pg_engine()
        with engine.begin() as conn:
            for expected_sheet, target_table in sheet_to_table.items():
                matched_sheet = available_sheets.get(expected_sheet.lower())
                if not matched_sheet:
                    continue

                df_sheet = pd.read_excel(xls, sheet_name=matched_sheet)
                if df_sheet is None or df_sheet.empty:
                    continue

                table_cols = _get_pg_table_columns(engine, target_table)
                col_lookup = {c.lower(): c for c in df_sheet.columns}
                mapped_df = pd.DataFrame()
                for tcol in table_cols:
                    if tcol in df_sheet.columns:
                        mapped_df[tcol] = df_sheet[tcol]
                    elif tcol.lower() in col_lookup:
                        mapped_df[tcol] = df_sheet[col_lookup[tcol.lower()]]

                if mapped_df.empty:
                    continue

                for date_col in ("tanggal", "Tanggal", "Tanggal_Payment", "Estimasi_Datang", "tanggal_tarik", "Berlaku_Per_Tanggal", "Tanggal_Upload"):
                    if date_col in mapped_df.columns:
                        mapped_df[date_col] = mapped_df[date_col].apply(_normalize_date_str)

                for num_col in ("Total", "Jumlah_Subtotal", "Pajak", "Harga_Satuan", "nilai_proyek", "persen_komisi", "nominal_komisi", "DEBIT", "KREDIT"):
                    if num_col in mapped_df.columns:
                        mapped_df[num_col] = mapped_df[num_col].apply(lambda v: _safe_float(v, 0.0))

                insert_cols = [c for c in mapped_df.columns if c in table_cols]
                if target_table in {"master_item", "journal", "master_dokumen"} and "id" in insert_cols:
                    insert_cols.remove("id")

                clean_df = mapped_df[insert_cols].where(pd.notna(mapped_df[insert_cols]), None)
                cols_sql = ", ".join(_q_ident(c) for c in insert_cols)
                placeholders = ", ".join(f":{c}" for c in insert_cols)
                pk_col = TABLE_PRIMARY_KEYS.get(target_table)

                for row_dict in clean_df.to_dict(orient="records"):
                    if target_table == "journal":
                        dup = conn.execute(
                            text("""
                                SELECT COUNT(*) FROM journal
                                WHERE COALESCE("Tanggal", '') = :Tanggal
                                  AND COALESCE("No_Ref", '') = :No_Ref
                                  AND COALESCE("No_Akun", '') = :No_Akun
                                  AND ROUND(CAST(COALESCE("DEBIT", 0.0) AS NUMERIC), 2) = ROUND(CAST(:DEBIT AS NUMERIC), 2)
                                  AND ROUND(CAST(COALESCE("KREDIT", 0.0) AS NUMERIC), 2) = ROUND(CAST(:KREDIT AS NUMERIC), 2)
                                  AND COALESCE("ID_Transaksi", '') = :ID_Transaksi;
                            """),
                            {
                                "Tanggal": str(row_dict.get("Tanggal") or ""),
                                "No_Ref": str(row_dict.get("No_Ref") or ""),
                                "No_Akun": str(row_dict.get("No_Akun") or ""),
                                "DEBIT": _safe_float(row_dict.get("DEBIT"), 0.0),
                                "KREDIT": _safe_float(row_dict.get("KREDIT"), 0.0),
                                "ID_Transaksi": str(row_dict.get("ID_Transaksi") or ""),
                            },
                        ).scalar() or 0
                        if dup > 0:
                            continue
                    elif target_table == "master_item":
                        dup = conn.execute(
                            text("""
                                SELECT COUNT(*) FROM master_item
                                WHERE COALESCE("Nama_Item", '') = :Nama_Item
                                  AND COALESCE("Tipe_Harga", '') = :Tipe_Harga
                                  AND ROUND(CAST(COALESCE("Harga_Satuan", 0.0) AS NUMERIC), 2) = ROUND(CAST(:Harga_Satuan AS NUMERIC), 2);
                            """),
                            {
                                "Nama_Item": str(row_dict.get("Nama_Item") or ""),
                                "Tipe_Harga": str(row_dict.get("Tipe_Harga") or ""),
                                "Harga_Satuan": _safe_float(row_dict.get("Harga_Satuan"), 0.0),
                            },
                        ).scalar() or 0
                        if dup > 0:
                            continue
                    elif target_table == "master_dokumen":
                        dup = conn.execute(
                            text("""
                                SELECT COUNT(*) FROM master_dokumen
                                WHERE COALESCE("ID_Transaksi", '') = :ID_Transaksi
                                  AND COALESCE("Nama_File", '') = :Nama_File
                                  AND COALESCE("Path_File", '') = :Path_File;
                            """),
                            {
                                "ID_Transaksi": str(row_dict.get("ID_Transaksi") or ""),
                                "Nama_File": str(row_dict.get("Nama_File") or ""),
                                "Path_File": str(row_dict.get("Path_File") or ""),
                            },
                        ).scalar() or 0
                        if dup > 0:
                            continue

                    conflict_clause = (
                        f' ON CONFLICT ({_q_ident(pk_col)}) DO NOTHING'
                        if (target_table in {"transaksi", "rekanan", "komisi", "coa"} and pk_col in insert_cols)
                        else ""
                    )
                    res = conn.execute(
                        text(f"INSERT INTO {target_table} ({cols_sql}) VALUES ({placeholders}){conflict_clause};"),
                        row_dict,
                    )
                    if (res.rowcount or 0) > 0:
                        imported_counts[target_table] += 1

        return imported_counts

    conn = get_connection(db_path)
    try:
        cur = conn.cursor()

        for expected_sheet, target_table in sheet_to_table.items():
            matched_sheet = available_sheets.get(expected_sheet.lower())
            if not matched_sheet:
                continue

            df_sheet = pd.read_excel(xls, sheet_name=matched_sheet)
            if df_sheet is None or df_sheet.empty:
                continue

            table_cols = _get_table_columns(conn, target_table)
            col_lookup = {c.lower(): c for c in df_sheet.columns}
            mapped_df = pd.DataFrame()
            for tcol in table_cols:
                if tcol in df_sheet.columns:
                    mapped_df[tcol] = df_sheet[tcol]
                elif tcol.lower() in col_lookup:
                    mapped_df[tcol] = df_sheet[col_lookup[tcol.lower()]]

            if mapped_df.empty:
                continue

            for date_col in ("tanggal", "Tanggal", "Tanggal_Payment", "Estimasi_Datang", "tanggal_tarik", "Berlaku_Per_Tanggal", "Tanggal_Upload"):
                if date_col in mapped_df.columns:
                    mapped_df[date_col] = mapped_df[date_col].apply(_normalize_date_str)

            for num_col in ("Total", "Jumlah_Subtotal", "Pajak", "Harga_Satuan", "nilai_proyek", "persen_komisi", "nominal_komisi", "DEBIT", "KREDIT"):
                if num_col in mapped_df.columns:
                    mapped_df[num_col] = mapped_df[num_col].apply(lambda v: _safe_float(v, 0.0))

            insert_cols = [c for c in mapped_df.columns if c in table_cols]
            if target_table in {"master_item", "journal", "master_dokumen"} and "id" in insert_cols:
                insert_cols.remove("id")

            clean_df = mapped_df[insert_cols].where(pd.notna(mapped_df[insert_cols]), None)
            cols_sql = ", ".join(insert_cols)
            placeholders = ", ".join(["?"] * len(insert_cols))

            for row_tuple in clean_df.itertuples(index=False, name=None):
                row_dict = dict(zip(insert_cols, row_tuple))

                if target_table == "journal":
                    cur.execute(
                        """
                        SELECT COUNT(*) FROM journal
                        WHERE COALESCE(Tanggal, '') = ?
                          AND COALESCE(No_Ref, '') = ?
                          AND COALESCE(No_Akun, '') = ?
                          AND ROUND(COALESCE(DEBIT, 0.0), 2) = ROUND(?, 2)
                          AND ROUND(COALESCE(KREDIT, 0.0), 2) = ROUND(?, 2)
                          AND COALESCE(ID_Transaksi, '') = ?;
                        """,
                        (
                            str(row_dict.get("Tanggal") or ""),
                            str(row_dict.get("No_Ref") or ""),
                            str(row_dict.get("No_Akun") or ""),
                            _safe_float(row_dict.get("DEBIT"), 0.0),
                            _safe_float(row_dict.get("KREDIT"), 0.0),
                            str(row_dict.get("ID_Transaksi") or ""),
                        ),
                    )
                    if cur.fetchone()[0] > 0:
                        continue
                elif target_table == "master_item":
                    cur.execute(
                        """
                        SELECT COUNT(*) FROM master_item
                        WHERE COALESCE(Nama_Item, '') = ?
                          AND COALESCE(Tipe_Harga, '') = ?
                          AND ROUND(COALESCE(Harga_Satuan, 0.0), 2) = ROUND(?, 2);
                        """,
                        (
                            str(row_dict.get("Nama_Item") or ""),
                            str(row_dict.get("Tipe_Harga") or ""),
                            _safe_float(row_dict.get("Harga_Satuan"), 0.0),
                        ),
                    )
                    if cur.fetchone()[0] > 0:
                        continue
                elif target_table == "master_dokumen":
                    cur.execute(
                        """
                        SELECT COUNT(*) FROM master_dokumen
                        WHERE COALESCE(ID_Transaksi, '') = ?
                          AND COALESCE(Nama_File, '') = ?
                          AND COALESCE(Path_File, '') = ?;
                        """,
                        (
                            str(row_dict.get("ID_Transaksi") or ""),
                            str(row_dict.get("Nama_File") or ""),
                            str(row_dict.get("Path_File") or ""),
                        ),
                    )
                    if cur.fetchone()[0] > 0:
                        continue

                sql_prefix = "INSERT OR IGNORE" if target_table in {"transaksi", "rekanan", "komisi", "coa"} else "INSERT"
                cur.execute(
                    f"{sql_prefix} INTO {target_table} ({cols_sql}) VALUES ({placeholders});",
                    list(row_tuple),
                )
                if cur.rowcount > 0:
                    imported_counts[target_table] += 1

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return imported_counts


def export_to_excel_bytes(db_path: str = DB_PATH) -> io.BytesIO:
    """Mengekspor seluruh tabel (SQLite / PostgreSQL) menjadi file .xlsx di memori (io.BytesIO)."""
    tables_to_export = [
        ("Company_Profile", "company_profile"),
        ("Users", "users"),
        ("COA", "coa"),
        ("Transaksi", "transaksi"),
        ("Rekanan", "rekanan"),
        ("Master_Item", "master_item"),
        ("Komisi", "komisi"),
        ("Journal", "journal"),
        ("Master_Dokumen", "master_dokumen"),
    ]

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for sheet_name, table_name in tables_to_export:
            df = load_table(table_name, db_path=db_path)
            if table_name == "users" and "password_hash" in df.columns:
                df = df.drop(columns=["password_hash"])
            df.to_excel(writer, sheet_name=sheet_name[:31], index=False)

    output.seek(0)
    return output


# ==============================================================================
# 5. SEED DATA DEMO PRESENTASI KLIEN (PT. Nusantara Solusi Teknik)
# ==============================================================================

def seed_demo_data(db_path: str = DB_PATH) -> dict[str, int]:
    """
    Mengisi database demo dengan profil perusahaan fiktif ('PT. Nusantara Solusi Teknik')
    beserta contoh data COA, Rekanan, Master Item, Quotation, PO, Invoice, dan Jurnal
    agar siap untuk presentasi ke calon klien.
    """
    init_database(db_path)

    update_company_profile(
        {
            "nama_pt": "PT. Nusantara Solusi Teknik",
            "tagline": "Industrial Engineering, Automation & Procurement Partner",
            "alamat": "Kawasan Industri Jababeka Tahap II, Jl. Industri Selatan Blok PP No. 18, Cikarang, Bekasi 17530",
            "telepon": "(021) 8984-5510",
            "email": "sales@nusantarasolusiteknik.co.id",
            "npwp": "03.418.922.4-413.000",
            "bank_nama": "Bank Mandiri",
            "bank_norek": "1560018924510",
            "bank_atas_nama": "PT Nusantara Solusi Teknik",
            "nama_direktur": "Ir. Hendra Wijaya Kusuma, M.T.",
            "jabatan_direktur": "Direktur Utama",
            "inisial_pt": "NST",
            "ppn_persen": 11.0,
            "pph23_persen": 2.0,
            "primary_color": "#B91C1C",
        },
        db_path=db_path,
    )

    df_coa_existing = load_table("coa", db_path=db_path)
    existing_coa_codes = set(df_coa_existing["No_Akun"].astype(str).str.strip()) if not df_coa_existing.empty else set()
    coa_added = 0
    for no_akun, nama_akun, kelompok, normal in DEFAULT_COA_ROWS:
        if no_akun not in existing_coa_codes:
            insert_row(
                "coa",
                {
                    "No_Akun": no_akun,
                    "Nama_Akun": nama_akun,
                    "Kelompok": kelompok,
                    "Normal": normal,
                },
                db_path=db_path,
            )
            coa_added += 1

    demo_rekanan = [
        {
            "Kode_Rekanan": "CUST-NST-001",
            "Tipe": "Customer",
            "Nama_Rekanan": "PT. Astra Komponen Indonesia",
            "Attn": "Bpk. Dimas Pratama (Procurement Mgr)",
            "Telepon": "021-8910-4421",
            "Alamat": "Jl. Surya Madya Kav. I-24, Kawasan Industri Suryacipta, Karawang",
        },
        {
            "Kode_Rekanan": "CUST-NST-002",
            "Tipe": "Customer",
            "Nama_Rekanan": "PT. IndoFood Kemasan Nusantara",
            "Attn": "Ibu Ratna Sari (Engineering Dept)",
            "Telepon": "021-8832-7790",
            "Alamat": "Jl. Raya Bekasi Km. 28, Medan Satria, Kota Bekasi",
        },
        {
            "Kode_Rekanan": "SUPP-NST-001",
            "Tipe": "Supplier",
            "Nama_Rekanan": "PT. Schneider Elektrik Distribusi",
            "Attn": "Bpk. Arif Budiman (Account Executive)",
            "Telepon": "021-5098-3300",
            "Alamat": "Cibis Park Tower 9 Lt. 12, Jl. TB Simatupang No. 2, Jakarta Selatan",
        },
        {
            "Kode_Rekanan": "SUPP-NST-002",
            "Tipe": "Supplier",
            "Nama_Rekanan": "CV. Mitra Baja & Panelindo",
            "Attn": "Bpk. Rudi Hartono",
            "Telepon": "021-8990-1188",
            "Alamat": "Jl. Jababeka IVB Blok C No. 11, Cikarang Utara, Bekasi",
        },
    ]

    df_rek_existing = load_table("rekanan", db_path=db_path)
    existing_rek_codes = set(df_rek_existing["Kode_Rekanan"].astype(str).str.strip()) if not df_rek_existing.empty else set()
    rek_added = 0
    for r in demo_rekanan:
        if r["Kode_Rekanan"] not in existing_rek_codes:
            insert_row("rekanan", r, db_path=db_path)
            rek_added += 1

    demo_items = [
        {
            "Nama_Item": "Panel Kontrol PLC Siemens S7-1200 Complete",
            "Satuan": "Unit",
            "Harga_Satuan": 28500000.0,
            "Tipe_Harga": "Jual",
            "Berlaku_Per_Tanggal": "2026-11-01",
            "Keterangan": "Include Box Panel IP65, HMI 7 Inch, MCB & Wiring",
        },
        {
            "Nama_Item": "Variable Speed Drive (Inverter) 15 kW 3-Phase",
            "Satuan": "Unit",
            "Harga_Satuan": 14200000.0,
            "Tipe_Harga": "Jual",
            "Berlaku_Per_Tanggal": "2026-11-01",
            "Keterangan": "Heavy Duty Industrial Inverter 380V",
        },
        {
            "Nama_Item": "Jasa Instalasi, Terminasi & Commissioning Line Produksi",
            "Satuan": "Lot",
            "Harga_Satuan": 18000000.0,
            "Tipe_Harga": "Jual",
            "Berlaku_Per_Tanggal": "2026-11-01",
            "Keterangan": "Termasuk uji beban, FAT/SAT & training operator",
        },
        {
            "Nama_Item": "Industrial Ultrasonic Flow Meter DN100",
            "Satuan": "Unit",
            "Harga_Satuan": 16500000.0,
            "Tipe_Harga": "Jual",
            "Berlaku_Per_Tanggal": "2026-11-01",
            "Keterangan": "Output 4-20mA / Modbus RS485",
        },
    ]

    df_itm_existing = load_table("master_item", db_path=db_path)
    existing_item_names = set(df_itm_existing["Nama_Item"].astype(str).str.strip()) if not df_itm_existing.empty else set()
    itm_added = 0
    for itm in demo_items:
        if itm["Nama_Item"] not in existing_item_names:
            insert_row("master_item", itm, db_path=db_path)
            itm_added += 1

    quo1_items = [
        {
            "Nama_Item": "Panel Kontrol PLC Siemens S7-1200 Complete",
            "Keterangan": "Include Box Panel IP65 & HMI 7 Inch",
            "Satuan": "Unit",
            "Qty": 2.0,
            "Harga_Satuan": 28500000.0,
            "Subtotal": 57000000.0,
        },
        {
            "Nama_Item": "Variable Speed Drive (Inverter) 15 kW 3-Phase",
            "Keterangan": "Heavy Duty Industrial Inverter 380V",
            "Satuan": "Unit",
            "Qty": 2.0,
            "Harga_Satuan": 14200000.0,
            "Subtotal": 28400000.0,
        },
    ]
    po1_items = [
        {
            "Nama_Item": "Komponen PLC S7-1200 & Inverter 15 kW",
            "Keterangan": "Pengadaan untuk proyek PT. Astra Komponen Indonesia",
            "Satuan": "Lot",
            "Qty": 1.0,
            "Harga_Satuan": 56000000.0,
            "Subtotal": 56000000.0,
        }
    ]
    quo2_items = [
        {
            "Nama_Item": "Jasa Instalasi, Terminasi & Commissioning Line Produksi",
            "Keterangan": "Upgrade Sistem Otomasi Packaging Line 3",
            "Satuan": "Lot",
            "Qty": 1.0,
            "Harga_Satuan": 40000000.0,
            "Subtotal": 40000000.0,
        }
    ]
    quo3_items = [
        {
            "Nama_Item": "Industrial Ultrasonic Flow Meter DN100",
            "Keterangan": "Monitoring Utility Water Treatment",
            "Satuan": "Unit",
            "Qty": 3.0,
            "Harga_Satuan": 16500000.0,
            "Subtotal": 49500000.0,
        }
    ]

    demo_transaksi = [
        {
            "id_transaksi": "QUO/NST/2026/11/001",
            "tanggal": "2026-11-03",
            "Jenis": "Quotation",
            "nama_rekanan": "PT. Astra Komponen Indonesia",
            "Total": 94794000.0,
            "Status": "Won",
            "Deskripsi": "Penawaran Pengadaan Panel Kontrol PLC & Inverter Line Assembly",
            "Ref_Quotation_Terkait": "-",
            "Status_Pembayaran": "Unpaid",
            "Kategori_Transaksi": "Goods",
            "Kode_Rekanan": "CUST-NST-001",
            "Jumlah_Subtotal": 85400000.0,
            "Pajak": 9394000.0,
            "Items_Json": json.dumps(quo1_items, ensure_ascii=False),
            "Alasan_Reject": "Garansi unit 12 bulan sejak serah terima. Delivery 14 hari kerja setelah PO.",
            "Tanggal_Payment": "",
            "Deskripsi_Status": "[2026-11-03] Quotation diterbitkan | [2026-11-05] Won (PO Customer diterima)",
            "Estimasi_Datang": "PO-AKI-2026-8841",
            "Status_Pengiriman": "Delivered",
            "Attn": "Bpk. Dimas Pratama (Procurement Mgr)",
            "Telepon": "021-8910-4421",
            "Alamat": "Jl. Surya Madya Kav. I-24, Kawasan Industri Suryacipta, Karawang",
        },
        {
            "id_transaksi": "PO/NST/2026/11/001",
            "tanggal": "2026-11-06",
            "Jenis": "Purchase Order",
            "nama_rekanan": "PT. Schneider Elektrik Distribusi",
            "Total": 62160000.0,
            "Status": "Issued",
            "Deskripsi": "PO Pengadaan PLC & Inverter untuk Ref QUO/NST/2026/11/001",
            "Ref_Quotation_Terkait": "QUO/NST/2026/11/001",
            "Status_Pembayaran": "Paid",
            "Kategori_Transaksi": "Goods",
            "Kode_Rekanan": "SUPP-NST-001",
            "Jumlah_Subtotal": 56000000.0,
            "Pajak": 6160000.0,
            "Items_Json": json.dumps(po1_items, ensure_ascii=False),
            "Alasan_Reject": "Sertakan Certificate of Origin (COO) & Manual Book.",
            "Tanggal_Payment": "2026-11-15",
            "Deskripsi_Status": "[2026-11-06] PO diterbitkan | [2026-11-15] Lunas dibayar via Bank Mandiri",
            "Estimasi_Datang": "2026-11-14",
            "Status_Pengiriman": "Delivered",
            "Attn": "Bpk. Arif Budiman (Account Executive)",
            "Telepon": "021-5098-3300",
            "Alamat": "Cibis Park Tower 9 Lt. 12, Jl. TB Simatupang No. 2, Jakarta Selatan",
        },
        {
            "id_transaksi": "INV/NST/2026/11/001",
            "tanggal": "2026-11-18",
            "Jenis": "Invoice",
            "nama_rekanan": "PT. Astra Komponen Indonesia",
            "Total": 94794000.0,
            "Status": "Issued",
            "Deskripsi": "Tagihan Pengadaan Panel Kontrol PLC & Inverter Line Assembly",
            "Ref_Quotation_Terkait": "QUO/NST/2026/11/001",
            "Status_Pembayaran": "Paid",
            "Kategori_Transaksi": "Goods",
            "Kode_Rekanan": "CUST-NST-001",
            "Jumlah_Subtotal": 85400000.0,
            "Pajak": 9394000.0,
            "Items_Json": json.dumps(quo1_items, ensure_ascii=False),
            "Alasan_Reject": "",
            "Tanggal_Payment": "2026-11-25",
            "Deskripsi_Status": "[2026-11-18] Invoice diterbitkan | [2026-11-25] Pelunasan diterima penuh",
            "Estimasi_Datang": "PO-AKI-2026-8841",
            "Status_Pengiriman": "Delivered",
            "Attn": "Bpk. Dimas Pratama (Procurement Mgr)",
            "Telepon": "021-8910-4421",
            "Alamat": "Jl. Surya Madya Kav. I-24, Kawasan Industri Suryacipta, Karawang",
        },
        {
            "id_transaksi": "QUO/NST/2026/11/002",
            "tanggal": "2026-11-20",
            "Jenis": "Quotation",
            "nama_rekanan": "PT. IndoFood Kemasan Nusantara",
            "Total": 44400000.0,
            "Status": "Won",
            "Deskripsi": "Penawaran Jasa Instalasi & Commissioning Otomasi Packaging Line 3",
            "Ref_Quotation_Terkait": "-",
            "Status_Pembayaran": "Unpaid",
            "Kategori_Transaksi": "Services",
            "Kode_Rekanan": "CUST-NST-002",
            "Jumlah_Subtotal": 40000000.0,
            "Pajak": 4400000.0,
            "Items_Json": json.dumps(quo2_items, ensure_ascii=False),
            "Alasan_Reject": "Termin pembayaran: DP 50% saat SPK/PO, Pelunasan 50% setelah BAST.",
            "Tanggal_Payment": "",
            "Deskripsi_Status": "[2026-11-20] Quotation diterbitkan | [2026-11-22] Disetujui klien",
            "Estimasi_Datang": "SPK-IKN-2026-112",
            "Status_Pengiriman": "On Progress",
            "Attn": "Ibu Ratna Sari (Engineering Dept)",
            "Telepon": "021-8832-7790",
            "Alamat": "Jl. Raya Bekasi Km. 28, Medan Satria, Kota Bekasi",
        },
        {
            "id_transaksi": "INV/NST/2026/11/002",
            "tanggal": "2026-11-24",
            "Jenis": "Invoice Partial / DP",
            "nama_rekanan": "PT. IndoFood Kemasan Nusantara",
            "Total": 22200000.0,
            "Status": "Issued",
            "Deskripsi": "Tagihan Termin DP 50% Jasa Instalasi & Commissioning Line 3",
            "Ref_Quotation_Terkait": "QUO/NST/2026/11/002",
            "Status_Pembayaran": "Partial",
            "Kategori_Transaksi": "Services",
            "Kode_Rekanan": "CUST-NST-002",
            "Jumlah_Subtotal": 20000000.0,
            "Pajak": 2200000.0,
            "Items_Json": json.dumps(quo2_items, ensure_ascii=False),
            "Alasan_Reject": "DP 50% sesuai SPK-IKN-2026-112",
            "Tanggal_Payment": "2026-11-27",
            "Deskripsi_Status": "[2026-11-24] Invoice DP diterbitkan | [2026-11-27] Pembayaran DP diterima (potong PPh 23 2%)",
            "Estimasi_Datang": "SPK-IKN-2026-112",
            "Status_Pengiriman": "On Progress",
            "Attn": "Ibu Ratna Sari (Engineering Dept)",
            "Telepon": "021-8832-7790",
            "Alamat": "Jl. Raya Bekasi Km. 28, Medan Satria, Kota Bekasi",
        },
        {
            "id_transaksi": "QUO/NST/2026/12/003",
            "tanggal": "2026-12-01",
            "Jenis": "Quotation",
            "nama_rekanan": "PT. Astra Komponen Indonesia",
            "Total": 54945000.0,
            "Status": "Issued",
            "Deskripsi": "Penawaran Pengadaan Ultrasonic Flow Meter DN100 Utility Plant",
            "Ref_Quotation_Terkait": "-",
            "Status_Pembayaran": "Unpaid",
            "Kategori_Transaksi": "Goods",
            "Kode_Rekanan": "CUST-NST-001",
            "Jumlah_Subtotal": 49500000.0,
            "Pajak": 5445000.0,
            "Items_Json": json.dumps(quo3_items, ensure_ascii=False),
            "Alasan_Reject": "Include sertifikat kalibrasi KAN.",
            "Tanggal_Payment": "",
            "Deskripsi_Status": "[2026-12-01] Quotation dikirim ke Procurement",
            "Estimasi_Datang": "",
            "Status_Pengiriman": "Pending",
            "Attn": "Bpk. Dimas Pratama (Procurement Mgr)",
            "Telepon": "021-8910-4421",
            "Alamat": "Jl. Surya Madya Kav. I-24, Kawasan Industri Suryacipta, Karawang",
        },
    ]

    df_trx_existing = load_table("transaksi", db_path=db_path)
    existing_trx_ids = set(df_trx_existing["id_transaksi"].astype(str).str.strip()) if not df_trx_existing.empty else set()
    trx_added = 0
    for trx in demo_transaksi:
        if trx["id_transaksi"] not in existing_trx_ids:
            insert_row("transaksi", trx, db_path=db_path)
            trx_added += 1

    jrn_added = 0

    if append_journal_entry(
        tanggal="2026-11-01",
        no_ref="JRN-MODAL-001",
        entries=[
            {"No_Akun": "113", "Nama_Akun": "Bank Mandiri", "DEBIT": 250000000.0, "KREDIT": 0.0},
            {"No_Akun": "310", "Nama_Akun": "Modal Saham / Disetor", "DEBIT": 0.0, "KREDIT": 250000000.0},
        ],
        id_transaksi="MODAL-2026-01",
        db_path=db_path,
    ):
        jrn_added += 1

    if append_journal_entry(
        tanggal="2026-11-06",
        no_ref="ACC-PO/NST/2026/11/001",
        entries=[
            {"No_Akun": "500", "Nama_Akun": "Harga Pokok Penjualan (HPP)", "DEBIT": 56000000.0, "KREDIT": 0.0},
            {"No_Akun": "140", "Nama_Akun": "PPN Masukan", "DEBIT": 6160000.0, "KREDIT": 0.0},
            {"No_Akun": "210", "Nama_Akun": "Utang Usaha", "DEBIT": 0.0, "KREDIT": 62160000.0},
        ],
        id_transaksi="PO/NST/2026/11/001",
        db_path=db_path,
    ):
        jrn_added += 1

    if append_journal_entry(
        tanggal="2026-11-15",
        no_ref="PAY-PO/NST/2026/11/001",
        entries=[
            {"No_Akun": "210", "Nama_Akun": "Utang Usaha", "DEBIT": 62160000.0, "KREDIT": 0.0},
            {"No_Akun": "113", "Nama_Akun": "Bank Mandiri", "DEBIT": 0.0, "KREDIT": 62160000.0},
        ],
        id_transaksi="PO/NST/2026/11/001",
        db_path=db_path,
    ):
        jrn_added += 1

    if append_journal_entry(
        tanggal="2026-11-18",
        no_ref="ACC-INV/NST/2026/11/001",
        entries=[
            {"No_Akun": "120", "Nama_Akun": "Piutang Usaha", "DEBIT": 94794000.0, "KREDIT": 0.0},
            {"No_Akun": "410", "Nama_Akun": "Pendapatan Usaha / Penjualan", "DEBIT": 0.0, "KREDIT": 85400000.0},
            {"No_Akun": "220", "Nama_Akun": "PPN Keluaran", "DEBIT": 0.0, "KREDIT": 9394000.0},
        ],
        id_transaksi="INV/NST/2026/11/001",
        db_path=db_path,
    ):
        jrn_added += 1

    if append_journal_entry(
        tanggal="2026-11-25",
        no_ref="RCV-INV/NST/2026/11/001",
        entries=[
            {"No_Akun": "113", "Nama_Akun": "Bank Mandiri", "DEBIT": 94794000.0, "KREDIT": 0.0},
            {"No_Akun": "120", "Nama_Akun": "Piutang Usaha", "DEBIT": 0.0, "KREDIT": 94794000.0},
        ],
        id_transaksi="INV/NST/2026/11/001",
        db_path=db_path,
    ):
        jrn_added += 1

    if append_journal_entry(
        tanggal="2026-11-24",
        no_ref="ACC-INV/NST/2026/11/002",
        entries=[
            {"No_Akun": "120", "Nama_Akun": "Piutang Usaha", "DEBIT": 22200000.0, "KREDIT": 0.0},
            {"No_Akun": "420", "Nama_Akun": "Pendapatan Jasa & Pengadaan", "DEBIT": 0.0, "KREDIT": 20000000.0},
            {"No_Akun": "220", "Nama_Akun": "PPN Keluaran", "DEBIT": 0.0, "KREDIT": 2200000.0},
        ],
        id_transaksi="INV/NST/2026/11/002",
        db_path=db_path,
    ):
        jrn_added += 1

    if append_journal_entry(
        tanggal="2026-11-27",
        no_ref="RCV-INV/NST/2026/11/002",
        entries=[
            {"No_Akun": "113", "Nama_Akun": "Bank Mandiri", "DEBIT": 21800000.0, "KREDIT": 0.0},
            {"No_Akun": "141", "Nama_Akun": "Uang Muka PPh 23", "DEBIT": 400000.0, "KREDIT": 0.0},
            {"No_Akun": "120", "Nama_Akun": "Piutang Usaha", "DEBIT": 0.0, "KREDIT": 22200000.0},
        ],
        id_transaksi="INV/NST/2026/11/002",
        db_path=db_path,
    ):
        jrn_added += 1

    if append_journal_entry(
        tanggal="2026-11-28",
        no_ref="EXP-OPS-2026-11",
        entries=[
            {"No_Akun": "520", "Nama_Akun": "Beban Operasional & Administrasi", "DEBIT": 4500000.0, "KREDIT": 0.0},
            {"No_Akun": "113", "Nama_Akun": "Bank Mandiri", "DEBIT": 0.0, "KREDIT": 4500000.0},
        ],
        id_transaksi="EXP-2026-11-01",
        db_path=db_path,
    ):
        jrn_added += 1

    return {
        "coa": coa_added,
        "rekanan": rek_added,
        "master_item": itm_added,
        "transaksi": trx_added,
        "journal_entries": jrn_added,
    }
