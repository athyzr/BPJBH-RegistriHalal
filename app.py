"""
Backend web untuk cek_halal.py.

PENTING: file cek_halal.py TIDAK diubah sama sekali. Skrip ini hanya
memanggilnya sebagai subprocess (persis seperti dijalankan dari terminal)
dan menyalurkan output-nya (stdout) ke browser lewat Server-Sent Events.
"""

import json
import queue
import re
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pandas as pd
from flask import (
    Flask,
    Response,
    jsonify,
    render_template,
    request,
    send_file,
    stream_with_context,
)

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"
SCRIPT_PATH = BASE_DIR / "cek_halal.py"

UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

app = Flask(__name__)

# job_id -> {"queue": Queue, "status": str, "proc": Popen, "output": Path|None}
JOBS = {}

ID_PATTERN = re.compile(r"^ID\d{15,25}$", re.IGNORECASE)


# ---- deteksi kolom untuk PREVIEW saja (tidak menyentuh logika cek_halal.py) ----
def load_preview(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path, dtype=str)
    return pd.read_excel(path, dtype=str)


def guess_id_column(df: pd.DataFrame):
    best_col, best_score = None, -1
    for col in df.columns:
        values = df[col].dropna().astype(str).str.strip()
        if len(values) == 0:
            continue
        score = values.apply(lambda v: bool(ID_PATTERN.match(v))).sum()
        if score > best_score:
            best_score, best_col = score, col
    return best_col if best_score > 0 else None


def guess_produk_column(df: pd.DataFrame, id_col):
    candidates = [c for c in df.columns if c != id_col]
    name_like = [c for c in candidates if re.search(r"nama|produk|bahan", c, re.IGNORECASE)]
    if name_like:
        return name_like[0]
    best_col, best_len = None, -1
    for c in candidates:
        avg_len = df[c].dropna().astype(str).str.len().mean()
        if pd.notna(avg_len) and avg_len > best_len:
            best_len, best_col = avg_len, c
    return best_col


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/upload", methods=["POST"])
def upload():
    f = request.files.get("file")
    if not f or f.filename == "":
        return jsonify({"error": "Tidak ada file yang dikirim."}), 400

    suffix = Path(f.filename).suffix.lower()
    if suffix not in (".csv", ".xlsx", ".xlsm", ".xls"):
        return jsonify({"error": "Format file harus .csv atau .xlsx"}), 400

    job_id = uuid.uuid4().hex[:12]
    saved_path = UPLOAD_DIR / f"{job_id}{suffix}"
    f.save(saved_path)

    try:
        df = load_preview(saved_path)
    except Exception as e:
        saved_path.unlink(missing_ok=True)
        return jsonify({"error": f"Gagal membaca file: {e}"}), 400

    if len(df) == 0:
        return jsonify({"error": "File kosong / tidak ada baris data."}), 400

    id_guess = guess_id_column(df)
    produk_guess = guess_produk_column(df, id_guess) if id_guess else None

    return jsonify(
        {
            "job_id": job_id,
            "columns": list(df.columns),
            "row_count": int(len(df)),
            "id_column_guess": id_guess,
            "produk_column_guess": produk_guess,
            "preview": df.head(5).fillna("").to_dict(orient="records"),
        }
    )


def _reader_thread(job_id: str, proc: subprocess.Popen, output_path: Path):
    q = JOBS[job_id]["queue"]
    for line in iter(proc.stdout.readline, ""):
        if line:
            q.put(line.rstrip("\n"))
    proc.stdout.close()
    returncode = proc.wait()
    JOBS[job_id]["status"] = "done" if returncode == 0 else "error"
    JOBS[job_id]["output"] = output_path if output_path.exists() else None
    q.put("__DONE__")


@app.route("/api/start", methods=["POST"])
def start():
    data = request.get_json(force=True) or {}
    job_id = data.get("job_id")
    if not job_id:
        return jsonify({"error": "job_id tidak ada."}), 400
    if job_id in JOBS and JOBS[job_id]["status"] == "running":
        return jsonify({"error": "Proses untuk file ini sudah berjalan."}), 400

    matches = list(UPLOAD_DIR.glob(f"{job_id}.*"))
    if not matches:
        return jsonify({"error": "File upload tidak ditemukan, unggah ulang."}), 400
    input_path = matches[0]

    output_path = OUTPUT_DIR / f"{job_id}_hasil.xlsx"

    # Panggil cek_halal.py PERSIS seperti dari command line -- tidak ada
    # modifikasi pada file itu sendiri.
    cmd = [sys.executable, "-u", str(SCRIPT_PATH), str(input_path), "--output", str(output_path)]

    if data.get("produk_column"):
        cmd += ["--produk-column", str(data["produk_column"])]
    if data.get("id_column"):
        cmd += ["--id-column", str(data["id_column"])]
    if data.get("delay"):
        cmd += ["--delay", str(data["delay"])]
    cmd += ["--headless", "true" if data.get("headless", True) else "false"]
    if data.get("limit"):
        cmd += ["--limit", str(int(data["limit"]))]

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            cwd=str(BASE_DIR),
        )
    except FileNotFoundError as e:
        return jsonify({"error": f"Gagal menjalankan skrip: {e}"}), 500

    JOBS[job_id] = {
        "queue": queue.Queue(),
        "status": "running",
        "proc": proc,
        "output": None,
    }

    t = threading.Thread(target=_reader_thread, args=(job_id, proc, output_path), daemon=True)
    t.start()

    return jsonify({"started": True, "job_id": job_id})


@app.route("/api/stream/<job_id>")
def stream(job_id):
    if job_id not in JOBS:
        return jsonify({"error": "Job tidak ditemukan."}), 404

    def generate():
        q = JOBS[job_id]["queue"]
        while True:
            line = q.get()
            if line == "__DONE__":
                status = JOBS[job_id]["status"]
                has_output = JOBS[job_id]["output"] is not None
                yield f"event: done\ndata: {json.dumps({'status': status, 'has_output': has_output})}\n\n"
                break
            yield f"data: {json.dumps({'line': line})}\n\n"

    return Response(stream_with_context(generate()), mimetype="text/event-stream")


@app.route("/api/download/<job_id>")
def download(job_id):
    job = JOBS.get(job_id)
    if not job or not job.get("output"):
        return jsonify({"error": "Hasil belum siap."}), 404
    return send_file(
        job["output"],
        as_attachment=True,
        download_name="hasil_cek_halal.xlsx",
    )


if __name__ == "__main__":
    app.run(debug=True, port=5000, threaded=True)