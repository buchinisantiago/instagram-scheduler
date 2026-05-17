"""Instagram Scheduler — Flask app with APScheduler."""
import os
import json
import time
import secrets
import sqlite3
import mimetypes
import logging
from pathlib import Path
from datetime import datetime, timezone

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, jsonify, send_from_directory, abort
)
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv

import instagram as ig

load_dotenv()

APP_ID = os.getenv("INSTAGRAM_APP_ID", "")
APP_SECRET = os.getenv("INSTAGRAM_APP_SECRET", "")
REDIRECT_URI = os.getenv("REDIRECT_URI", "http://localhost:5000/auth/callback")
SECRET_KEY = os.getenv("SECRET_KEY", secrets.token_hex(32))

BASE_DIR = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "static" / "uploads"
DB_PATH = BASE_DIR / "scheduler.db"
TOKEN_FILE = BASE_DIR / "token.json"

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.secret_key = SECRET_KEY

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                caption TEXT NOT NULL,
                media_path TEXT NOT NULL,
                media_type TEXT NOT NULL DEFAULT 'image',
                scheduled_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                ig_media_id TEXT,
                error TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        db.commit()


# ---------------------------------------------------------------------------
# Token helpers
# ---------------------------------------------------------------------------

def load_token() -> dict | None:
    if TOKEN_FILE.exists():
        return json.loads(TOKEN_FILE.read_text())
    return None


def save_token(data: dict):
    TOKEN_FILE.write_text(json.dumps(data, indent=2))


def get_valid_token() -> str | None:
    token_data = load_token()
    if not token_data:
        return None
    expires_at = token_data.get("expires_at", 0)
    # Auto-refresh if less than 10 days remain
    days_left = (expires_at - time.time()) / 86400
    if days_left < 0:
        return None
    if days_left < 10:
        try:
            refreshed = ig.refresh_long_lived_token(token_data["access_token"])
            refreshed["ig_user_id"] = token_data.get("ig_user_id")
            refreshed["username"] = token_data.get("username")
            save_token(refreshed)
            return refreshed["access_token"]
        except Exception:
            pass
    return token_data["access_token"]


def get_ig_user_id() -> str | None:
    token_data = load_token()
    return token_data.get("ig_user_id") if token_data else None


# ---------------------------------------------------------------------------
# Scheduler job
# ---------------------------------------------------------------------------

def publish_due_posts():
    token = get_valid_token()
    ig_user_id = get_ig_user_id()
    logging.info(f"[scheduler] tick — token={'ok' if token else 'MISSING'} ig_user_id={ig_user_id}")
    if not token or not ig_user_id:
        return

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    logging.info(f"[scheduler] now={now}")
    with get_db() as db:
        due = db.execute(
            "SELECT * FROM posts WHERE status='pending' AND scheduled_at <= ?",
            (now,)
        ).fetchall()
    logging.info(f"[scheduler] due posts: {len(due)}")

    for post in due:
        try:
            base_url = REDIRECT_URI.rsplit("/auth", 1)[0]
            public_url = f"{base_url}/media/{post['media_path']}"
            logging.info(f"[scheduler] publishing post {post['id']} — url={public_url}")

            if post["media_type"] == "image":
                media_id = ig.publish_image(ig_user_id, token, public_url, post["caption"])
            else:
                container_id = ig.create_video_container(
                    ig_user_id, token, public_url, post["caption"]
                )
                # Poll for video processing (can take a while)
                for _ in range(30):
                    status = ig.check_container_status(container_id, token)
                    if status == "FINISHED":
                        break
                    if status == "ERROR":
                        raise RuntimeError("Video container processing failed")
                    time.sleep(10)
                media_id = ig.publish_container(ig_user_id, token, container_id)

            with get_db() as db:
                db.execute(
                    "UPDATE posts SET status='published', ig_media_id=? WHERE id=?",
                    (media_id, post["id"])
                )
                db.commit()

        except Exception as exc:
            logging.error(f"[scheduler] error publishing post {post['id']}: {exc}")
            with get_db() as db:
                db.execute(
                    "UPDATE posts SET status='error', error=? WHERE id=?",
                    (str(exc), post["id"])
                )
                db.commit()


# ---------------------------------------------------------------------------
# Routes — Auth
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    token_data = load_token()
    posts = []
    with get_db() as db:
        posts = db.execute(
            "SELECT * FROM posts ORDER BY scheduled_at DESC"
        ).fetchall()
    expires_at = None
    days_left = None
    if token_data:
        expires_at = token_data.get("expires_at")
        if expires_at:
            days_left = max(0, int((expires_at - time.time()) / 86400))
    return render_template(
        "index.html",
        token_data=token_data,
        posts=posts,
        days_left=days_left,
    )


@app.route("/auth/login")
def auth_login():
    if not APP_ID:
        flash("Configurá INSTAGRAM_APP_ID en el archivo .env primero.", "error")
        return redirect(url_for("index"))
    state = secrets.token_urlsafe(16)
    session["oauth_state"] = state
    auth_url = ig.get_auth_url(APP_ID, REDIRECT_URI, state)
    return redirect(auth_url)


@app.route("/auth/callback")
def auth_callback():
    error = request.args.get("error")
    if error:
        flash(f"Error de autenticación: {request.args.get('error_description', error)}", "error")
        return redirect(url_for("index"))

    code = request.args.get("code")
    state = request.args.get("state")

    if state != session.pop("oauth_state", None):
        flash("Estado OAuth inválido. Intentá de nuevo.", "error")
        return redirect(url_for("index"))

    if not code:
        flash("No se recibió código de autorización.", "error")
        return redirect(url_for("index"))

    try:
        token_data = ig.exchange_code_for_token(APP_ID, APP_SECRET, REDIRECT_URI, code)
        # Get user info to store username and IG user ID
        user_info = ig.get_user_info(token_data["access_token"])
        token_data["ig_user_id"] = user_info["id"]
        token_data["username"] = user_info.get("username", "")
        save_token(token_data)
        flash(f"Conectado exitosamente como @{user_info.get('username', '')}!", "success")
    except Exception as exc:
        flash(f"Error al obtener token: {exc}", "error")

    return redirect(url_for("index"))


@app.route("/auth/logout")
def auth_logout():
    if TOKEN_FILE.exists():
        TOKEN_FILE.unlink()
    flash("Sesión cerrada.", "success")
    return redirect(url_for("index"))


@app.route("/auth/refresh")
def auth_refresh():
    token_data = load_token()
    if not token_data:
        flash("No hay token guardado.", "error")
        return redirect(url_for("index"))
    try:
        refreshed = ig.refresh_long_lived_token(token_data["access_token"])
        refreshed["ig_user_id"] = token_data.get("ig_user_id")
        refreshed["username"] = token_data.get("username")
        save_token(refreshed)
        flash("Token renovado exitosamente.", "success")
    except Exception as exc:
        flash(f"Error al renovar token: {exc}", "error")
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Routes — Posts
# ---------------------------------------------------------------------------

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".mp4", ".mov"}


@app.route("/posts/new", methods=["GET", "POST"])
def new_post():
    if not load_token():
        flash("Primero conectá tu cuenta de Instagram.", "error")
        return redirect(url_for("index"))

    if request.method == "POST":
        caption = request.form.get("caption", "").strip()
        scheduled_at = request.form.get("scheduled_at", "").strip()
        media_file = request.files.get("media")

        if not caption or not scheduled_at or not media_file:
            flash("Todos los campos son obligatorios.", "error")
            return render_template("new_post.html")

        ext = Path(media_file.filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            flash(f"Formato no soportado: {ext}. Usá JPG, PNG, GIF, MP4 o MOV.", "error")
            return render_template("new_post.html")

        filename = f"{int(time.time())}_{secrets.token_hex(6)}{ext}"
        save_path = UPLOAD_DIR / filename
        media_file.save(save_path)

        media_type = "video" if ext in {".mp4", ".mov"} else "image"
        media_path = f"static/uploads/{filename}"

        # Input is Denmark time (CEST, UTC+2) → convert to UTC for storage
        try:
            from datetime import timedelta
            dt_local = datetime.strptime(scheduled_at, "%Y-%m-%dT%H:%M")
            dt_utc = dt_local - timedelta(hours=2)
            scheduled_utc = dt_utc.strftime("%Y-%m-%dT%H:%M")
        except ValueError:
            flash("Formato de fecha inválido.", "error")
            return render_template("new_post.html")

        with get_db() as db:
            db.execute(
                "INSERT INTO posts (caption, media_path, media_type, scheduled_at) VALUES (?,?,?,?)",
                (caption, media_path, media_type, scheduled_utc)
            )
            db.commit()

        flash("Post programado exitosamente.", "success")
        return redirect(url_for("index"))

    return render_template("new_post.html")


@app.route("/posts/<int:post_id>/delete", methods=["POST"])
def delete_post(post_id):
    with get_db() as db:
        post = db.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        if post and post["status"] == "pending":
            media_path = BASE_DIR / post["media_path"]
            if media_path.exists():
                media_path.unlink()
        if post:
            db.execute("DELETE FROM posts WHERE id=?", (post_id,))
            db.commit()
    flash("Post eliminado.", "success")
    return redirect(url_for("index"))


@app.route("/posts/<int:post_id>/retry", methods=["POST"])
def retry_post(post_id):
    with get_db() as db:
        db.execute(
            "UPDATE posts SET status='pending', error=NULL WHERE id=? AND status='error'",
            (post_id,)
        )
        db.commit()
    flash("Post marcado para reintento.", "success")
    return redirect(url_for("index"))


@app.route("/media/<path:filepath>")
def serve_media(filepath):
    """Serve uploaded media files (used by Instagram to fetch the image/video URL)."""
    full = BASE_DIR / filepath
    if not full.exists():
        abort(404)
    return send_from_directory(BASE_DIR, filepath)


@app.route("/api/status")
def api_status():
    token_data = load_token()
    with get_db() as db:
        counts = {
            row["status"]: row["count"]
            for row in db.execute(
                "SELECT status, COUNT(*) as count FROM posts GROUP BY status"
            ).fetchall()
        }
    return jsonify({
        "authenticated": token_data is not None,
        "username": token_data.get("username") if token_data else None,
        "posts": counts,
    })


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    init_db()
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(publish_due_posts, "interval", minutes=1, id="publish_job")
    scheduler.start()
    port = int(os.getenv("PORT", 5000))
    print("Scheduler iniciado. Revisando posts cada minuto.")
    print(f"Abrí http://localhost:{port} en tu navegador.")
    app.run(debug=False, host="0.0.0.0", port=port)
