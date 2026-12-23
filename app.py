import io
import os
import re
import secrets
import sys
import tempfile
import uuid
from itertools import chain
from urllib.parse import quote, urlencode
from functools import wraps
import requests
from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)


from dotenv import load_dotenv

load_dotenv()

from api import (
    DOWNLOAD_EXPORTS,
    DRIVE_ID_RE,
    DRIVE_SERVICES,
    DriveNotFound,
    HttpError,
    MAX_FIELD_LENGTH,
    UPLOAD_DESCRIPTION_FIELDS,
    attachment_header,
    drive_chunks,
    folder_chain,
    list_drive_files,
    upload_file,
)

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY")

AUTHORIZE_URL = "https://slack.com/openid/connect/authorize"
TOKEN_URL = "https://slack.com/api/openid.connect.token"
USERINFO_URL = "https://slack.com/api/openid.connect.userInfo"

# This the information used to enforct the login.
SLACK_TEAM = "T0ABMM43WPL"
CLIENT_ID = os.getenv("SLACK_CLIENT_ID")
CLIENT_SECRET = os.getenv("SLACK_CLIENT_SECRET")
SLACK_REDIRECT_URI = os.getenv("SLACK_REDIRECT_URI")

assert app.secret_key, "FLASK_SECRET_KEY is not defined"
assert CLIENT_ID, "SLACK_CLIENT_ID is not defined"
assert CLIENT_SECRET, "SLACK_CLIENT_SECRET is not defined"
assert SLACK_REDIRECT_URI, "SLACK_REDIRECT_URI is not defined"

SIZE_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")
MAX_UPLOAD_SIZE = 2 * 1024 * 1024
ALLOWED_UPLOAD_EXTENSIONS = {".jpg", ".jpeg"}


def human_size(size, precision=1):
    """Format a byte count for display, e.g. "1536" -> "1.5 KB"."""
    try:
        value = float(size)
    except (TypeError, ValueError):
        return "—"
    if value < 0:
        return "—"

    for unit in SIZE_UNITS:
        if value < 1024 or unit == SIZE_UNITS[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.{precision}f} {unit}"
        value /= 1024


app.jinja_env.filters["human_size"] = human_size


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if session.get("user") is None:
            return redirect("/?m=unauth")
        return f(*args, **kwargs)

    return decorated_function


@app.get("/")
def index():
    return render_template("index.html", user=session.get("user"))


@app.get("/login")
def login():
    session.clear()
    session["state"] = state = secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "scope": "openid profile email",
        "client_id": CLIENT_ID,
        "redirect_uri": SLACK_REDIRECT_URI,
        "state": state,
        "team": SLACK_TEAM,
    }
    return redirect(f"{AUTHORIZE_URL}?{urlencode(params)}")


@app.get("/callback")
def callback():
    if request.args.get("error"):
        return redirect(f"/?m={request.args.get('error')}")

    if request.args.get("state") != session.pop("state", None):
        return redirect(f"/?m=login-error")

    token = requests.post(
        TOKEN_URL,
        data={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "code": request.args.get("code"),
            "redirect_uri": SLACK_REDIRECT_URI,
        },
        timeout=10,
    ).json()
    if not token.get("ok"):
        return redirect(f"/?m={token.get('error')}")

    info = requests.get(
        USERINFO_URL,
        headers={"Authorization": f"Bearer {token['access_token']}"},
        timeout=10,
    ).json()
    if not info.get("ok"):
        return redirect(f"/?m={info.get('error')}")

    session["user"] = {
        "name": info.get("name") or info.get("email") or "Slack user",
        "email": info.get("email"),
        "picture": info.get("picture"),
        "team_id": info.get("https://slack.com/team_id"),
        "user_id": info.get("https://slack.com/user_id"),
    }
    return redirect(url_for("listing"))


@app.get("/files/")
@login_required
def listing():
    drive = DRIVE_SERVICES["file-listing"]
    folder_id = request.args.get("folder")

    if not folder_id:
        # Do not list the whole drive if no folder is configured.
        abort(404)

    if folder_id and not DRIVE_ID_RE.fullmatch(folder_id):
        abort(404)

    try:
        files, trail = list_drive_files(drive, folder_id)
    except DriveNotFound:
        abort(404)
    except HttpError as e:
        if e.resp.status == 404:
            abort(404)
        return abort(502)

    return render_template(
        "files.html", user=session.get("user"), files=files, trail=trail
    )


@app.post("/upload")
# @login_required
def upload():
    file = request.files.get("image") or request.files.get("file")
    if not file or not file.filename:
        return jsonify({"error": "No image file provided."}), 400

    mimetype = (file.mimetype or "").lower()
    if not mimetype.startswith("image/"):
        return jsonify({"error": "File must be an image."}), 400

    filename = os.path.basename(file.filename.replace("\\", "/"))
    extension = os.path.splitext(filename)[1].lower()
    if extension not in ALLOWED_UPLOAD_EXTENSIONS:
        return (
            jsonify(
                {"error": "Image type not allowed. Only JPG/JPEG images are accepted."}
            ),
            400,
        )

    fields = {}
    for field in UPLOAD_DESCRIPTION_FIELDS:
        value = request.form.get(field, "")
        if len(value) > MAX_FIELD_LENGTH:
            return (
                jsonify(
                    {
                        "error": f"{field} must be {MAX_FIELD_LENGTH} characters or fewer."
                    }
                ),
                400,
            )
        fields[field] = value.strip()

    if fields["star"] and not re.fullmatch(r"[1-5]", fields["star"]):
        return jsonify({"error": "star must be a value from 1 to 5."}), 400

    data = file.read(MAX_UPLOAD_SIZE + 1)
    if len(data) > MAX_UPLOAD_SIZE:
        return jsonify({"error": "File is too large. Maximum size is 2 MB."}), 413

    random_filename = f"{uuid.uuid4().hex}{extension}"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, random_filename)
            with open(path, "wb") as f:
                f.write(data)
            uploaded = upload_file(DRIVE_SERVICES["file-upload"], path, fields=fields)
    except DriveNotFound:
        return jsonify({"error": "Upload folder not found."}), 404
    except HttpError as e:
        return jsonify({"error": f"Google Drive upload failed: {e}"}), 502
    except ValueError as e:
        return jsonify({"error": str(e)}), 500

    return jsonify(uploaded or {}), 200


@app.get("/files/<file_id>/download")
@login_required
def download(file_id):
    drive = DRIVE_SERVICES["file-listing"]

    try:
        meta = (
            drive.files()
            .get(
                fileId=file_id,
                fields="id, name, mimeType, parents",
                supportsAllDrives=True,
            )
            .execute()
        )
    except HttpError as e:
        abort(404) if e.resp.status == 404 else abort(502)

    parent = next(iter(meta.get("parents") or []), None)
    try:
        ancestors = folder_chain(drive, parent) if parent else []
    except HttpError as e:
        abort(502)
        return f"Google Drive error: {e}", 502

    name, mime = meta["name"], meta["mimeType"]
    if mime.startswith("application/vnd.google-apps."):
        export_mime, extension = DOWNLOAD_EXPORTS.get(mime, (None, None))
        if not export_mime:
            abort(400)
        media_request = drive.files().export_media(fileId=file_id, mimeType=export_mime)
        mime, name, size = export_mime, name + extension, None
    else:
        media_request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
        size = meta.get("size")

    chunks = drive_chunks(media_request)
    try:
        # Pull the first chunk now so Drive errors still produce a clean status code
        # instead of a truncated body part-way through the response.
        first = next(chunks, b"")
    except HttpError as e:
        abort(502)

    def remainder():
        try:
            yield from chunks
        except HttpError as e:
            # The response has already started, so all we can do is log it and end the
            # body; Content-Length then tells the client the file is incomplete.
            app.logger.warning("Download of %s broke off: %s", file_id, e)

    headers = {"Content-Disposition": attachment_header(name)}
    if size:
        headers["Content-Length"] = size
    return Response(chain([first], remainder()), mimetype=mime, headers=headers)


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.errorhandler(404)
def not_found(e):
    return render_template("404.html"), 404


if __name__ == "__main__":
    app.config.update(SESSION_COOKIE_SAMESITE="None", SESSION_COOKIE_SECURE=True)
    app.url_map.strict_slashes = False
    app.run(debug=False, port=8000, host="localhost")
