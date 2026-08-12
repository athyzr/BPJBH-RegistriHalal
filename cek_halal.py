import argparse
import difflib
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pandas as pd
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

BASE_URL = "https://bpjph.halal.go.id/cari/sertifikat"
ID_PATTERN = re.compile(r"^ID\d{15,25}$", re.IGNORECASE)


def load_data(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path, dtype=str)
    if suffix in (".xlsx", ".xlsm", ".xls"):
        return pd.read_excel(path, dtype=str)
    raise ValueError(f"Format file tidak dikenali: {suffix} (pakai .csv atau .xlsx)")


def detect_id_column(df: pd.DataFrame) -> str:
    best_col, best_score = None, -1
    for col in df.columns:
        values = df[col].dropna().astype(str).str.strip()
        if len(values) == 0:
            continue
        score = values.apply(lambda v: bool(ID_PATTERN.match(v))).sum()
        if score > best_score:
            best_score, best_col = score, col
    if best_score <= 0:
        raise ValueError(
            'Tidak bisa mendeteksi kolom ID otomatis. Gunakan --id-column "Nama Kolom".'
        )
    return best_col


def detect_produk_column(df: pd.DataFrame, id_col: str) -> str:
    candidates = [c for c in df.columns if c != id_col]
    name_like = [c for c in candidates if re.search(r"nama|produk|bahan", c, re.IGNORECASE)]
    if name_like:
        return name_like[0]

    # fallback: kolom teks dengan rata-rata panjang string terpanjang
    best_col, best_len = None, -1
    for c in candidates:
        avg_len = df[c].dropna().astype(str).str.len().mean()
        if pd.notna(avg_len) and avg_len > best_len:
            best_len, best_col = avg_len, c

    if best_col is None:
        raise ValueError("Tidak bisa mendeteksi kolom nama produk. Gunakan --produk-column.")
    return best_col


def build_url(produk: str, no_regis: str) -> str:
    return f"{BASE_URL}?produk={quote(produk)}&no_regis={quote(no_regis)}"


def scrape_result(page, produk: str, no_regis: str, delay: float):
    """Buka halaman pencarian untuk 1 kombinasi produk+ID, baca tabel hasil."""
    url = build_url(produk, no_regis)
    page.goto(url, wait_until="networkidle", timeout=30000)

    try:
        page.wait_for_selector("table tbody tr", timeout=6000)
    except PWTimeout:
        # kemungkinan besar tidak ada hasil
        return []

    rows = []
    trs = page.query_selector_all("table tbody tr")
    for tr in trs:
        tds = tr.query_selector_all("td")
        if len(tds) < 5:
            continue
        rows.append(
            {
                "Produk_BPJPH": tds[1].inner_text().strip(),
                "Produsen_BPJPH": tds[2].inner_text().strip(),
                "Sertifikat_BPJPH": tds[3].inner_text().strip(),
                "Tanggal_BPJPH": tds[4].inner_text().strip(),
            }
        )
    return rows


def pick_best_match(rows, produk_asli: str):
    """Dari beberapa baris hasil, cari yang namanya paling mirip dengan data asli."""
    if not rows:
        return None, "Tidak ditemukan", 0.0

    produk_asli_norm = produk_asli.strip().lower()

    # 1) cari exact match (case-insensitive, whitespace-insensitive)
    for r in rows:
        if r["Produk_BPJPH"].strip().lower() == produk_asli_norm:
            return r, "Ditemukan (cocok persis)", 1.0

    # 2) cari yang paling mirip pakai fuzzy matching
    best_row, best_score = None, -1.0
    for r in rows:
        score = difflib.SequenceMatcher(
            None, produk_asli_norm, r["Produk_BPJPH"].strip().lower()
        ).ratio()
        if score > best_score:
            best_score, best_row = score, r

    if best_row is not None:
        return best_row, "Ditemukan (cocok mirip - cek manual)", best_score

    return None, "Tidak ditemukan", 0.0


def main():
    parser = argparse.ArgumentParser(description="Cek massal produk halal BPJPH (Playwright)")
    parser.add_argument("input_file", help="Path ke file data kamu (csv/xlsx)")
    parser.add_argument("--produk-column", default=None, help="Nama kolom nama produk")
    parser.add_argument("--id-column", default=None, help="Nama kolom ID sertifikat")
    parser.add_argument("--output", default="hasil_cek_halal.xlsx", help="Path file Excel output")
    parser.add_argument("--delay", type=float, default=1.5, help="Jeda antar-request (detik)")
    parser.add_argument("--headless", default="true", help="true/false - tampilkan browser atau tidak")
    parser.add_argument("--limit", type=int, default=None, help="Hanya proses N baris pertama (untuk tes)")
    args = parser.parse_args()

    input_path = Path(args.input_file)
    if not input_path.exists():
        print(f"[error] File tidak ditemukan: {input_path}")
        sys.exit(1)

    df = load_data(input_path)
    id_col = args.id_column or detect_id_column(df)
    produk_col = args.produk_column or detect_produk_column(df, id_col)

    print(f"[info] Kolom ID       : '{id_col}'")
    print(f"[info] Kolom Produk   : '{produk_col}'")

    if args.limit:
        df = df.head(args.limit).copy()
        print(f"[info] MODE TES: hanya memproses {len(df)} baris pertama")

    df[id_col] = df[id_col].astype(str).str.strip()
    df[produk_col] = df[produk_col].astype(str).str.strip()

    headless = args.headless.lower() != "false"
    results = []
    total = len(df)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        page = browser.new_page()

        for i, (_, row) in enumerate(df.iterrows(), start=1):
            produk = row[produk_col]
            no_regis = row[id_col]
            print(f"[{i}/{total}] Mencari: {produk!r} / {no_regis} ...", end=" ")

            try:
                rows = scrape_result(page, produk, no_regis, args.delay)
            except Exception as e:
                print(f"GAGAL ({e})")
                results.append(
                    {
                        "Produk_BPJPH": None,
                        "Produsen_BPJPH": None,
                        "Tanggal_BPJPH": None,
                        "Status": "Error saat mengambil data",
                        "Catatan": str(e),
                    }
                )
                time.sleep(args.delay)
                continue

            best_row, status, score = pick_best_match(rows, produk)

            if best_row:
                print(f"{status} ({len(rows)} hasil, skor {score:.2f})")
                results.append(
                    {
                        "Produk_BPJPH": best_row["Produk_BPJPH"],
                        "Produsen_BPJPH": best_row["Produsen_BPJPH"],
                        "Tanggal_BPJPH": best_row["Tanggal_BPJPH"],
                        "Status": status,
                        "Catatan": f"{len(rows)} hasil ditemukan, skor kemiripan {score:.2f}"
                        if len(rows) > 1
                        else "",
                    }
                )
            else:
                print("Tidak ditemukan")
                results.append(
                    {
                        "Produk_BPJPH": None,
                        "Produsen_BPJPH": None,
                        "Tanggal_BPJPH": None,
                        "Status": "Tidak ditemukan",
                        "Catatan": "",
                    }
                )

            # simpan progres sementara tiap 20 baris, jaga-jaga kalau proses terhenti
            if i % 20 == 0 or i == total:
                partial_df = pd.concat(
                    [df.iloc[:i].reset_index(drop=True), pd.DataFrame(results)], axis=1
                )
                partial_df.to_excel(args.output, sheet_name="Hasil_Cek", index=False)
                print(f"    [checkpoint] progres disimpan ke {args.output}")

            time.sleep(args.delay)

        browser.close()

    final_df = pd.concat([df.reset_index(drop=True), pd.DataFrame(results)], axis=1)
    final_df.to_excel(args.output, sheet_name="Hasil_Cek", index=False)

    n_persis = (final_df["Status"] == "Ditemukan (cocok persis)").sum()
    n_mirip = (final_df["Status"] == "Ditemukan (cocok mirip - cek manual)").sum()
    n_tidak = (final_df["Status"] == "Tidak ditemukan").sum()

    print("\n[done] Selesai.")
    print(f"       Total baris             : {total}")
    print(f"       Cocok persis            : {n_persis}")
    print(f"       Cocok mirip (cek manual): {n_mirip}")
    print(f"       Tidak ditemukan         : {n_tidak}")
    print(f"       Disimpan ke             : {args.output}")


if __name__ == "__main__":
    main()