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
import flask


from dotenv import load_dotenv

load_dotenv()

import api

app = flask.Flask(__name__)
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
MAX_IMAGE_DIMENSION = 1400
ALLOWED_UPLOAD_EXTENSIONS = {".jpg", ".jpeg"}
CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ALLOWED_ORIGINS", "*").split(",")
    if origin.strip()
]

class ValidationError(Exception):
    pass

@app.after_request
def add_upload_cors_headers(response):
    if flask.request.endpoint == "upload":
        origin = flask.request.headers.get("Origin")
        if "*" in CORS_ALLOWED_ORIGINS:
            response.headers["Access-Control-Allow-Origin"] = "*"
        elif origin in CORS_ALLOWED_ORIGINS:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers.add("Vary", "Origin")
        response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = (
            flask.request.headers.get("Access-Control-Request-Headers")
            or "Content-Type, Authorization"
        )
        response.headers["Access-Control-Max-Age"] = "86400"
    return response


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
        if flask.session.get("user") is None:
            return flask.redirect("/?m=unauth")
        return f(*args, **kwargs)

    return decorated_function


@app.get("/")
def index():
    return flask.render_template("index.html", user=flask.session.get("user"))


@app.get("/login")
def login():
    flask.session.clear()
    flask.session["state"] = state = secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "scope": "openid profile email",
        "client_id": CLIENT_ID,
        "redirect_uri": SLACK_REDIRECT_URI,
        "state": state,
        "team": SLACK_TEAM,
    }
    return flask.redirect(f"{AUTHORIZE_URL}?{urlencode(params)}")


@app.get("/callback")
def callback():
    if flask.request.args.get("error"):
        return flask.redirect(f"/?m={flask.request.args.get('error')}")

    if flask.request.args.get("state") != flask.session.pop("state", None):
        return flask.redirect(f"/?m=login-error")

    token = requests.post(
        TOKEN_URL,
        data={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "code": flask.request.args.get("code"),
            "redirect_uri": SLACK_REDIRECT_URI,
        },
        timeout=10,
    ).json()
    if not token.get("ok"):
        return flask.redirect(f"/?m={token.get('error')}")

    info = requests.get(
        USERINFO_URL,
        headers={"Authorization": f"Bearer {token['access_token']}"},
        timeout=10,
    ).json()
    if not info.get("ok"):
        return flask.redirect(f"/?m={info.get('error')}")

    flask.session["user"] = {
        "name": info.get("name") or info.get("email") or "Slack user",
        "email": info.get("email"),
        "picture": info.get("picture"),
        "team_id": info.get("https://slack.com/team_id"),
        "user_id": info.get("https://slack.com/user_id"),
    }
    return flask.redirect(flask.url_for("listing"))


@app.get("/files/")
@login_required
def listing():
    drive = api.DRIVE_SERVICES["file-listing"]
    folder_id = flask.request.args.get("folder")

    if not folder_id:
        # Do not list the whole drive if no folder is configured.
        flask.abort(404)

    if folder_id and not api.DRIVE_ID_RE.fullmatch(folder_id):
        flask.abort(404)

    try:
        files, trail = api.list_drive_files(drive, folder_id)
    except api.DriveNotFound:
        flask.abort(404)
    except api.HttpError as e:
        if e.resp.status == 404:
            flask.abort(404)
        return flask.abort(502)

    return flask.render_template(
        "files.html", user=flask.session.get("user"), files=files, trail=trail
    )


def validate_upload():
    file = flask.request.files.get("image") or flask.request.files.get("file")
    if not file or not file.filename:
        raise ValidationError("No image file provided.")

    mimetype = (file.mimetype or "").lower()
    if not mimetype.startswith("image/"):
        raise ValidationError("File must be an image.") 

    filename = os.path.basename(file.filename.replace("\\", "/"))
    extension = os.path.splitext(filename)[1].lower()
    if extension not in ALLOWED_UPLOAD_EXTENSIONS:
        raise ValidationError("Image type not allowed.")

    fields = {}
    for field in api.UPLOAD_DESCRIPTION_FIELDS:
        value = flask.request.form.get(field, "")
        if len(value) > api.MAX_FIELD_LENGTH:
            raise ValidationError(f"{field} too long.")
        fields[field] = value.strip()

    if not fields["destination"]:
        raise ValidationError("destination is required.")

    if fields["noai"] != "true":
        raise ValidationError('noai must be "true".')

    if fields["star"] and not re.fullmatch(r"[1-5]", fields["star"]):
        raise ValidationError("star must be a value from 1 to 5.")

    for field in ("width", "height"):
        value = fields[field]
        if value and (
            not re.fullmatch(r"[0-9]+", value)
            or not 1 <= int(value) <= MAX_IMAGE_DIMENSION
        ):
            raise ValidationError(f"{field} too big.")

    data = file.read(MAX_UPLOAD_SIZE + 1)
    if len(data) > MAX_UPLOAD_SIZE:
        raise ValidationError("File is too large. Maximum size is 2 MB.")

    return {"data": data, "extension": extension, "fields": fields}

@app.post("/upload")
@login_required
def upload():
    try:
        validated = validate_upload()
    except ValidationError as e:
        return flask.jsonify({"error": str(e)}), 400

    random_filename = f"{uuid.uuid4().hex}.{validated['extension']}"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, random_filename)
            with open(path, "wb") as f:
                f.write(validated['data'])
            uploaded = api.upload_file(api.DRIVE_SERVICES["file-upload"], path, fields=validated['fields'])
    except api.DriveNotFound:
        return flask.jsonify({"error": "Upload folder not found."}), 404
    except api.DestinationNotFound:
        return (
            flask.jsonify({"error": f"Unknown destination: {validated['fields']['destination']}."}),
            400,
        )
    except api.HttpError as e:
        return flask.jsonify({"error": f"Google Drive upload failed: {e}"}), 502
    except ValueError as e:
        return flask.jsonify({"error": str(e)}), 500

    return flask.jsonify(uploaded or {}), 200


@app.get("/files/<file_id>/download")
@login_required
def download(file_id):
    drive = api.DRIVE_SERVICES["file-listing"]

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
    except api.HttpError as e:
        flask.abort(404) if e.resp.status == 404 else flask.abort(502)

    parent = next(iter(meta.get("parents") or []), None)
    try:
        ancestors = api.folder_chain(drive, parent) if parent else []
    except api.HttpError as e:
        flask.abort(502)
        return f"Google Drive error: {e}", 502

    name, mime = meta["name"], meta["mimeType"]
    if mime.startswith("application/vnd.google-apps."):
        export_mime, extension = api.DOWNLOAD_EXPORTS.get(mime, (None, None))
        if not export_mime:
            flask.abort(400)
        media_request = drive.files().export_media(fileId=file_id, mimeType=export_mime)
        mime, name, size = export_mime, name + extension, None
    else:
        media_request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
        size = meta.get("size")

    chunks = api.drive_chunks(media_request)
    try:
        # Pull the first chunk now so Drive errors still produce a clean status code
        # instead of a truncated body part-way through the response.
        first = next(chunks, b"")
    except api.HttpError as e:
        flask.abort(502)

    def remainder():
        try:
            yield from chunks
        except api.HttpError as e:
            # The response has already started, so all we can do is log it and end the
            # body; Content-Length then tells the client the file is incomplete.
            app.logger.warning("Download of %s broke off: %s", file_id, e)

    headers = {"Content-Disposition": api.attachment_header(name)}
    if size:
        headers["Content-Length"] = size
    return flask.Response(chain([first], remainder()), mimetype=mime, headers=headers)


@app.get("/logout")
def logout():
    flask.session.clear()
    return flask.redirect(flask.url_for("index"))


@app.errorhandler(404)
def not_found(e):
    return flask.render_template("404.html"), 404


if __name__ == "__main__":
    app.config.update(SESSION_COOKIE_SAMESITE="None", SESSION_COOKIE_SECURE=True)
    app.url_map.strict_slashes = False
    app.run(debug=False, port=9000, host="localhost")
