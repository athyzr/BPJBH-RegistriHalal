# Registri Cek Halal

Ini adalah web frontend untuk `cek_halal.py`.

## Cara menjalankan

1. Pastikan Python sudah terpasang.
2. Buka terminal di `c:\laragon\www\BPJBH`.
3. Install dependensi:

```powershell
python -m pip install -r requirements.txt
python -m playwright install
```

4. Jalankan server Flask:

```powershell
python app.py
```

5. Buka browser ke `http://127.0.0.1:5000`

## Catatan

- File `cek_halal.py` tetap digunakan sebagai subprocess.
- Frontend mengunggah file ke `uploads/` dan hasil disimpan ke `outputs/`.
- Jika browser Playwright belum terpasang, jalankan `python -m playwright install`.
