import io
import json
import os
import re
from urllib.parse import quote
from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

load_dotenv()

CHUNK_SIZE = 4 * 1024 * 1024
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
DRIVE_UPLOAD_SCOPES = ["https://www.googleapis.com/auth/drive"]

for var in ["GOOGLE_DRIVE_MEMBER_ID", "GOOGLE_DRIVE_UPLOAD_ID"]:
    assert os.getenv(var), f"{var} is not defined"
    locals()[var] = os.getenv(var)

FOLDER_MIME = "application/vnd.google-apps.folder"
UPLOAD_DESCRIPTION_FIELDS = (
    "title",
    "noai",
    "website",
    "social",
    "contests",
    "user",
    "email",
    "star",
    "width",
    "height",
    "destination",
)
MAX_FIELD_LENGTH = 512
MAX_PROPERTY_BYTES = 124
STAR_RE = re.compile(r"[1-5]")

# Drive ids are opaque; only ever interpolate ones that look like ids.
DRIVE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,200}")
DESTINATIONS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "destinations.json"
)

DOWNLOAD_EXPORTS = {
    "application/vnd.google-apps.document": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
}


class DriveNotFound(Exception):
    pass


class DestinationNotFound(Exception):
    pass


def drive_service(file, scopes=DRIVE_SCOPES, subject=None):
    credentials = service_account.Credentials.from_service_account_file(
        file, scopes=scopes, subject=subject
    )
    return build("drive", "v3", credentials=credentials, cache_discovery=False)


DRIVE_SERVICES = {
    "file-listing": drive_service("listing-service-account.json", DRIVE_SCOPES),
    "file-upload": drive_service("upload-service-account.json", DRIVE_UPLOAD_SCOPES),
}


def folder_chain(drive, folder_id):
    """A folder and its ancestors, nearest first, each as {"id", "name"}.

    Walking stops at GOOGLE_DRIVE_MEMBER_ID when it is configured, otherwise at the top of
    the drive. Returns an empty list if folder_id is missing or is not a folder.
    """
    chain, seen, current = [], set(), folder_id
    while current and current not in seen:
        seen.add(current)
        meta = (
            drive.files()
            .get(
                fileId=current,
                fields="id, name, mimeType, parents",
                supportsAllDrives=True,
            )
            .execute()
        )
        if meta.get("mimeType") != FOLDER_MIME:
            return []
        chain.append({"id": meta["id"], "name": meta.get("name") or "Untitled folder"})
        if current == GOOGLE_DRIVE_MEMBER_ID:
            break
        current = next(iter(meta.get("parents") or []), None)
    return chain


def drive_chunks(media_request, chunksize=CHUNK_SIZE, num_retries=3):
    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, media_request, chunksize=chunksize)
    done = False
    while not done:
        _, done = downloader.next_chunk(num_retries=num_retries)
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate()


def natural_key(name):
    """Sort key that orders numbers inside names numerically, so IMG_9 precedes IMG_10."""
    return [
        int(part) if part.isdigit() else part
        for part in re.split(r"(\d+)", name.casefold())
    ]


def attachment_header(name):
    # quote() percent-encodes CR/LF, so a hostile filename can't forge headers.
    fallback = "".join(
        c for c in name if c.isascii() and c.isprintable() and c not in '"\\'
    )
    return (
        f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"
    )


def upload_description(fields):
    """Build a Google Drive description from the upload form fields."""
    if not fields:
        return ""
    lines = []
    for field in UPLOAD_DESCRIPTION_FIELDS:
        value = fields.get(field)
        if value is None:
            continue
        value = str(value)
        if len(value) > MAX_FIELD_LENGTH:
            raise ValueError(f"{field} must be {MAX_FIELD_LENGTH} characters or fewer")
        value = value.strip()
        if value:
            if field == "star" and not STAR_RE.fullmatch(value):
                raise ValueError("star must be a value from 1 to 5")
            lines.append(f"<b>{field.capitalize()}:</b> {value}<br>")
    return "\n".join(lines)


def upload_properties(fields):
    """Build Drive appProperties metadata from the upload form fields."""
    if not fields:
        return {}
    properties = {}
    for field in UPLOAD_DESCRIPTION_FIELDS:
        value = fields.get(field)
        if value is None:
            continue
        value = str(value).strip()
        if not value:
            continue
        budget = MAX_PROPERTY_BYTES - len(field.encode("utf-8"))
        encoded = value.encode("utf-8")
        if len(encoded) > budget:
            value = encoded[:budget].decode("utf-8", "ignore")
        properties[field] = value
    return properties


def destination_folder(destination):
    """Return the Drive folder id for a destination name in destinations.json."""

    try:
        with open(DESTINATIONS_FILE, encoding="utf-8") as f:
            destinations = json.load(f)
    except (OSError, ValueError) as e:
        raise ValueError(f"Could not load destinations.json: {e}") from e

    key = (destination or "").strip().casefold()
    if not key:
        raise DestinationNotFound("Destination is required.")
    for name, entry in destinations.items():
        if name.strip().casefold() != key:
            continue
        folder_id = entry.get("destination") if isinstance(entry, dict) else entry
        if not isinstance(folder_id, str) or not DRIVE_ID_RE.fullmatch(folder_id):
            raise ValueError(f"Invalid destination folder id for: {destination}")
        return folder_id

    raise DestinationNotFound(f"Unknown destination: {destination}")


def upload_file(drive, file, parent_id=None, fields=None):
    """Upload a local file into parent_id, or the configured destination folder."""
    if parent_id is None:
        if fields is not None:
            parent_id = destination_folder(fields.get("destination"))
    if parent_id and not DRIVE_ID_RE.fullmatch(parent_id):
        raise ValueError(f"Not a valid Drive folder id: {parent_id}")

    media = MediaFileUpload(file, resumable=True)
    body = {"name": os.path.basename(file)}
    description = upload_description(fields)
    # Create a description from the fields.
    if description:
        body["description"] = description
    # Add in as metadata on the files.
    properties = upload_properties(fields)
    if properties:
        body["appProperties"] = properties
    if parent_id:
        body["parents"] = [parent_id]
    return (
        drive.files()
        .create(
            body=body,
            media_body=media,
            fields="id, name, mimeType, size, parents",
            supportsAllDrives=True,
        )
        .execute()
    )


def list_drive_files(drive, folder_id):
    """Return (files, trail) for folder_id, or default to GOOGLE_DRIVE_MEMBER_ID if None."""
    trail = []
    folder_id = folder_id if folder_id else GOOGLE_DRIVE_MEMBER_ID
    if folder_id:
        chain = folder_chain(drive, folder_id)
        if not chain:
            raise DriveNotFound
        # The configured root is what the Home crumb already links to.
        if GOOGLE_DRIVE_MEMBER_ID and chain[-1]["id"] == GOOGLE_DRIVE_MEMBER_ID:
            chain.pop()
        trail = chain[::-1]

    query = "trashed = false"
    if folder_id:
        query = f"'{folder_id}' in parents and {query}"

    files, page_token = [], None
    while True:
        page = (
            drive.files()
            .list(
                q=query,
                pageSize=100,
                pageToken=page_token,
                orderBy="name_natural",
                fields="nextPageToken, files(id, name, mimeType, modifiedTime, size)",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        files += page.get("files", [])
        page_token = page.get("nextPageToken")
        if not page_token:
            break

    for file in files:
        file["is_folder"] = file.get("mimeType") == FOLDER_MIME

    # Drive has no "folders first" sort key, so group folders before files here, mirroring
    # the Drive web UI's ordering of each group by name.
    files.sort(key=lambda file: (not file["is_folder"], natural_key(file["name"])))
    return files, trail
