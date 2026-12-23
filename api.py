import io
import os
import re
import sys
import tempfile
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
GOOGLE_DRIVE_MEMBER_ID = os.getenv("GOOGLE_DRIVE_MEMBER_ID")
GOOGLE_DRIVE_UPLOAD_ID = os.getenv("GOOGLE_DRIVE_UPLOAD_ID")
GOOGLE_DRIVE_UPLOAD_SUBJECT = os.getenv("GOOGLE_DRIVE_UPLOAD_SUBJECT")

FOLDER_MIME = "application/vnd.google-apps.folder"

# Drive ids are opaque; only ever interpolate ones that look like ids.
DRIVE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,200}")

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


def drive_service(file, scopes=DRIVE_SCOPES, subject=None):
    credentials = service_account.Credentials.from_service_account_file(
        file, scopes=scopes, subject=subject
    )
    return build("drive", "v3", credentials=credentials, cache_discovery=False)


DRIVE_SERVICES = {
    "file-listing": drive_service("listing-service-account.json", DRIVE_SCOPES),
    "file-upload": drive_service(
        "upload-service-account.json",
        DRIVE_UPLOAD_SCOPES,
        subject=GOOGLE_DRIVE_UPLOAD_SUBJECT,
    ),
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


def upload_file(drive, file, parent_id):
    """Upload a local file into the Google Drive folder parent_id."""
    media = MediaFileUpload(file, resumable=True)
    body = {"name": os.path.basename(file)}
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
    """Return (files, trail) for folder_id, or the whole drive when it is None."""
    trail = []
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


def test():
    for test in [test_listing, test_upload]:
        res = test()
        if res != 0:
            return res


def test_upload():
    print("Testing upload to Google Drive folder 👇", file=sys.stderr)
    folder_id = GOOGLE_DRIVE_UPLOAD_TEST_ID
    if folder_id and not DRIVE_ID_RE.fullmatch(folder_id):
        print(
            "GOOGLE_DRIVE_UPLOAD_TEST_ID is not a valid Drive folder id",
            file=sys.stderr,
        )
        return 1

    if not folder_id:
        print("GOOGLE_DRIVE_UPLOAD_TEST_ID is not set")
        return 1

    with tempfile.TemporaryDirectory() as tmp:
        file = os.path.join(tmp, "test.txt")
        with open(file, "w") as f:
            f.write("Test upload from the NSPS members app.\n")

        drive = DRIVE_SERVICES["file-upload"]
        try:
            uploaded = upload_file(drive, file, parent_id=folder_id)
            if uploaded and uploaded.get("id"):
                drive.files().delete(
                    fileId=uploaded["id"], supportsAllDrives=True
                ).execute()
                print(f"Deleted {uploaded.get('name', 'test.txt')} from Google Drive")
        except DriveNotFound:
            print(f"Folder not found: {folder_id}", file=sys.stderr)
            return 1
        except HttpError as e:
            print(f"Google Drive error: {e}", file=sys.stderr)
            return 1

    print(f"👍 Uploaded and deleted test.txt in folder {folder_id}")
    return 0


def test_listing():
    print("Testing listing of Google Drive folder 👇", file=sys.stderr)
    folder_id = GOOGLE_DRIVE_MEMBER_ID
    if folder_id and not DRIVE_ID_RE.fullmatch(folder_id):
        print("GOOGLE_DRIVE_MEMBER_ID is not a valid Drive folder id", file=sys.stderr)
        return 1

    if not folder_id:
        print("GOOGLE_DRIVE_MEMBER_ID is not set")
        return 1

    try:
        files, _ = list_drive_files(DRIVE_SERVICES["file-listing"], folder_id)
    except DriveNotFound:
        print(f"Folder not found: {folder_id}", file=sys.stderr)
        return 1
    except HttpError as e:
        print(f"Google Drive error: {e}", file=sys.stderr)
        return 1

    print(f"👍 Found {len(files)} files in folder {folder_id}")
    return 0


if __name__ == "__main__":
    GOOGLE_DRIVE_MEMBER_ID = os.getenv("GOOGLE_DRIVE_MEMBER_ID")
    GOOGLE_DRIVE_UPLOAD_TEST_ID = os.getenv("GOOGLE_DRIVE_UPLOAD_TEST_ID")
    sys.exit(test())
