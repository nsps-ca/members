import os
import sys
import tempfile

from dotenv import load_dotenv

load_dotenv()

import api

GOOGLE_DRIVE_UPLOAD_TEST_ID = os.getenv("GOOGLE_DRIVE_UPLOAD_TEST_ID")


def test():
    for test in [test_listing, test_upload]:
        res = test()
        if res != 0:
            return res


def test_upload():
    print("Testing upload to Google Drive folder 👇", file=sys.stderr)
    folder_id = GOOGLE_DRIVE_UPLOAD_TEST_ID
    if folder_id and not api.DRIVE_ID_RE.fullmatch(folder_id):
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

        drive = api.DRIVE_SERVICES["file-upload"]
        try:
            uploaded = api.upload_file(drive, file, parent_id=folder_id)
            if uploaded and uploaded.get("id"):
                drive.files().update(
                    fileId=uploaded["id"],
                    body={"trashed": True},
                    supportsAllDrives=True,
                ).execute()
                print(f"Trashed {uploaded.get('name', 'test.txt')} in Google Drive")
        except api.DriveNotFound:
            print(f"Folder not found: {folder_id}", file=sys.stderr)
            return 1
        except api.HttpError as e:
            print(f"Google Drive error: {e}", file=sys.stderr)
            return 1

    print(f"👍 Uploaded and trashed test.txt in folder {folder_id}")
    return 0


def test_listing():
    print("Testing listing of Google Drive folder 👇", file=sys.stderr)
    folder_id = api.GOOGLE_DRIVE_MEMBER_ID
    if folder_id and not api.DRIVE_ID_RE.fullmatch(folder_id):
        print("GOOGLE_DRIVE_MEMBER_ID is not a valid Drive folder id", file=sys.stderr)
        return 1

    if not folder_id:
        print("GOOGLE_DRIVE_MEMBER_ID is not set")
        return 1

    try:
        files, _ = api.list_drive_files(api.DRIVE_SERVICES["file-listing"], folder_id)
    except api.DriveNotFound:
        print(f"Folder not found: {folder_id}", file=sys.stderr)
        return 1
    except api.HttpError as e:
        print(f"Google Drive error: {e}", file=sys.stderr)
        return 1

    print(f"👍 Found {len(files)} files in folder {folder_id}")
    return 0


if __name__ == "__main__":
    sys.exit(test())
