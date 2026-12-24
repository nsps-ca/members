import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

TEST_ENV = {
    "GOOGLE_DRIVE_MEMBER_ID": "member-folder",
    "GOOGLE_DRIVE_UPLOAD_ID": "upload-folder",
    "GOOGLE_DRIVE_UPLOAD_TEST_ID": "test-folder",
}

with mock.patch.dict(os.environ, TEST_ENV), mock.patch(
    "dotenv.load_dotenv"
), mock.patch(
    "google.oauth2.service_account.Credentials.from_service_account_file"
), mock.patch(
    "googleapiclient.discovery.build"
):
    import api
    import test_integration


class FakeRequest:
    def __init__(self, result=None):
        self.result = result

    def execute(self):
        return self.result


class FakeFilesResource:
    def __init__(
        self,
        get_results=None,
        list_results=None,
        create_result=None,
        delete_result=None,
    ):
        self.get_results = get_results or {}
        self.list_results = list_results or {}
        self.create_result = create_result
        self.delete_result = delete_result
        self.get_calls = []
        self.list_calls = []
        self.create_calls = []
        self.delete_calls = []
        self.update_calls = []

    def get(self, **kwargs):
        self.get_calls.append(kwargs)
        return FakeRequest(self.get_results[kwargs["fileId"]])

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        return FakeRequest(self.list_results[kwargs.get("pageToken")])

    def create(self, **kwargs):
        self.create_calls.append(kwargs)
        return FakeRequest(self.create_result)

    def delete(self, **kwargs):
        self.delete_calls.append(kwargs)
        return FakeRequest(self.delete_result)

    def update(self, **kwargs):
        self.update_calls.append(kwargs)
        return FakeRequest(self.delete_result)


class FakeDrive:
    def __init__(self, files):
        self._files = files

    def files(self):
        return self._files


def http_error(status=500, reason="Server Error"):
    return api.HttpError(mock.Mock(status=status, reason=reason), b"error")


class DriveServiceTests(unittest.TestCase):
    @mock.patch("api.build")
    @mock.patch("api.service_account.Credentials.from_service_account_file")
    def test_builds_drive_with_credentials_scopes_and_subject(self, from_file, build):
        credentials = object()
        from_file.return_value = credentials
        service = object()
        build.return_value = service

        result = api.drive_service(
            "upload-service-account.json",
            scopes=["scope"],
            subject="uploader@example.com",
        )

        from_file.assert_called_once_with(
            "upload-service-account.json",
            scopes=["scope"],
            subject="uploader@example.com",
        )
        build.assert_called_once_with(
            "drive", "v3", credentials=credentials, cache_discovery=False
        )
        self.assertIs(result, service)

    @mock.patch("api.build")
    @mock.patch("api.service_account.Credentials.from_service_account_file")
    def test_defaults_to_read_only_scopes_without_subject(self, from_file, build):
        api.drive_service("listing-service-account.json")

        from_file.assert_called_once_with(
            "listing-service-account.json", scopes=api.DRIVE_SCOPES, subject=None
        )


class FolderChainTests(unittest.TestCase):
    @staticmethod
    def folder_meta(folder_id, name="Folder", parents=None, mime_type=api.FOLDER_MIME):
        return {
            "id": folder_id,
            "name": name,
            "mimeType": mime_type,
            "parents": parents or [],
        }

    @mock.patch.object(api, "GOOGLE_DRIVE_MEMBER_ID", None)
    def test_returns_chain_from_folder_to_top(self):
        files = FakeFilesResource(
            get_results={
                "a": self.folder_meta("a", "Leaf", ["b"]),
                "b": self.folder_meta("b", "Middle", ["c"]),
                "c": self.folder_meta("c", "", []),
            }
        )

        result = api.folder_chain(FakeDrive(files), "a")

        self.assertEqual(
            result,
            [
                {"id": "a", "name": "Leaf"},
                {"id": "b", "name": "Middle"},
                {"id": "c", "name": "Untitled folder"},
            ],
        )
        self.assertEqual([call["fileId"] for call in files.get_calls], ["a", "b", "c"])
        for call in files.get_calls:
            self.assertTrue(call["supportsAllDrives"])
            self.assertEqual(call["fields"], "id, name, mimeType, parents")

    @mock.patch.object(api, "GOOGLE_DRIVE_MEMBER_ID", "b")
    def test_stops_at_configured_member_folder(self):
        files = FakeFilesResource(
            get_results={
                "a": self.folder_meta("a", "Leaf", ["b"]),
                "b": self.folder_meta("b", "Root", ["c"]),
                "c": self.folder_meta("c", "Above", []),
            }
        )

        result = api.folder_chain(FakeDrive(files), "a")

        self.assertEqual(
            result, [{"id": "a", "name": "Leaf"}, {"id": "b", "name": "Root"}]
        )
        self.assertEqual([call["fileId"] for call in files.get_calls], ["a", "b"])

    def test_returns_empty_when_id_is_not_a_folder(self):
        files = FakeFilesResource(
            get_results={"a": self.folder_meta("a", "File", mime_type="text/plain")}
        )

        self.assertEqual(api.folder_chain(FakeDrive(files), "a"), [])

    def test_returns_empty_without_id(self):
        files = FakeFilesResource()

        self.assertEqual(api.folder_chain(FakeDrive(files), None), [])
        self.assertEqual(files.get_calls, [])

    @mock.patch.object(api, "GOOGLE_DRIVE_MEMBER_ID", None)
    def test_stops_on_parent_cycle(self):
        files = FakeFilesResource(
            get_results={
                "a": self.folder_meta("a", "A", ["b"]),
                "b": self.folder_meta("b", "B", ["a"]),
            }
        )

        result = api.folder_chain(FakeDrive(files), "a")

        self.assertEqual([item["id"] for item in result], ["a", "b"])
        self.assertEqual([call["fileId"] for call in files.get_calls], ["a", "b"])


class DriveChunksTests(unittest.TestCase):
    @staticmethod
    def make_downloader(data, instances):
        class FakeDownloader:
            def __init__(self, buffer, media_request, chunksize):
                self.buffer = buffer
                self.media_request = media_request
                self.chunksize = chunksize
                self.index = 0
                self.retries = []
                instances.append(self)

            def next_chunk(self, num_retries=0):
                self.retries.append(num_retries)
                if self.index < len(data):
                    self.buffer.write(data[self.index])
                    self.index += 1
                return None, self.index >= len(data)

        return FakeDownloader

    def test_yields_each_chunk_until_done(self):
        instances = []
        downloader_cls = self.make_downloader([b"one", b"two", b"three"], instances)

        with mock.patch.object(api, "MediaIoBaseDownload", downloader_cls):
            chunks = list(api.drive_chunks(mock.sentinel.request))

        self.assertEqual(chunks, [b"one", b"two", b"three"])
        downloader = instances[0]
        self.assertIs(downloader.media_request, mock.sentinel.request)
        self.assertEqual(downloader.chunksize, api.CHUNK_SIZE)
        self.assertEqual(downloader.retries, [3, 3, 3])

    def test_passes_custom_chunksize_and_retries(self):
        instances = []
        downloader_cls = self.make_downloader([b"abc"], instances)

        with mock.patch.object(api, "MediaIoBaseDownload", downloader_cls):
            chunks = list(
                api.drive_chunks(mock.sentinel.request, chunksize=2, num_retries=1)
            )

        self.assertEqual(chunks, [b"abc"])
        self.assertEqual(instances[0].chunksize, 2)
        self.assertEqual(instances[0].retries, [1])


class NaturalKeyTests(unittest.TestCase):
    def test_sorts_numbers_numerically_and_ignores_case(self):
        names = ["IMG_10.jpg", "IMG_2.jpg", "img_1.jpg", "cover.jpg"]

        self.assertEqual(
            sorted(names, key=api.natural_key),
            ["cover.jpg", "img_1.jpg", "IMG_2.jpg", "IMG_10.jpg"],
        )

    def test_orders_multiple_number_groups(self):
        names = ["file2part10", "file2part2", "file10part1"]

        self.assertEqual(
            sorted(names, key=api.natural_key),
            ["file2part2", "file2part10", "file10part1"],
        )


class AttachmentHeaderTests(unittest.TestCase):
    def test_formats_ascii_filename(self):
        self.assertEqual(
            api.attachment_header("report.pdf"),
            "attachment; filename=\"report.pdf\"; filename*=UTF-8''report.pdf",
        )

    def test_strips_header_breaking_characters_from_fallback(self):
        header = api.attachment_header('bad"name\r\n.txt')

        self.assertNotIn("\r", header)
        self.assertNotIn("\n", header)
        self.assertEqual(
            header,
            "attachment; filename=\"badname.txt\"; filename*=UTF-8''bad%22name%0D%0A.txt",
        )

    def test_uses_utf8_filename_star_for_non_ascii_names(self):
        self.assertEqual(
            api.attachment_header("résumé.pdf"),
            "attachment; filename=\"rsum.pdf\"; filename*=UTF-8''r%C3%A9sum%C3%A9.pdf",
        )


class UploadDescriptionTests(unittest.TestCase):
    def test_formats_fields_in_declared_order(self):
        description = api.upload_description(
            {
                "user": "alice",
                "social": " @photographer ",
                "title": " Sunset ",
                "website": "",
            }
        )

        self.assertEqual(
            description,
            "<b>Title:</b> Sunset<br>\n"
            "<b>Social:</b> @photographer<br>\n"
            "<b>User:</b> alice<br>",
        )

    def test_formats_star_level(self):
        for value in ("1", "5"):
            with self.subTest(value=value):
                self.assertEqual(
                    api.upload_description({"star": value}),
                    f"<b>Star:</b> {value}<br>",
                )

    def test_rejects_invalid_star_level(self):
        for value in ("0", "6", "abc"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    api.upload_description({"star": value})

    def test_rejects_field_longer_than_512_characters(self):
        with self.assertRaises(ValueError):
            api.upload_description({"title": "a" * 513})

    def test_returns_empty_string_for_no_fields(self):
        self.assertEqual(api.upload_description(None), "")
        self.assertEqual(api.upload_description({}), "")


class UploadFileTests(unittest.TestCase):
    @mock.patch.object(api, "MediaFileUpload")
    def test_uploads_file_into_parent_folder(self, media_cls):
        media = object()
        media_cls.return_value = media
        created = {"id": "file1", "name": "test.txt"}
        files = FakeFilesResource(create_result=created)

        result = api.upload_file(
            FakeDrive(files), "/tmp/dir/test.txt", parent_id="folder1"
        )

        media_cls.assert_called_once_with("/tmp/dir/test.txt", resumable=True)
        self.assertEqual(
            files.create_calls,
            [
                {
                    "body": {"name": "test.txt", "parents": ["folder1"]},
                    "media_body": media,
                    "fields": "id, name, mimeType, size, parents",
                    "supportsAllDrives": True,
                }
            ],
        )
        self.assertIs(result, created)

    @mock.patch.object(api, "MediaFileUpload")
    def test_includes_fields_in_drive_description(self, media_cls):
        files = FakeFilesResource(create_result={"id": "file1"})
        fields = {
            "title": "Sunset",
            "noai": "true",
            "website": "https://example.com",
            "social": "@photographer",
            "contests": "Spring 2026",
            "user": "alice",
            "email": "alice@example.com",
            "star": "5",
            "width": "1400",
            "height": "1060",
            "destination": "Test destination",
        }

        api.upload_file(
            FakeDrive(files),
            "/tmp/dir/test.txt",
            parent_id="folder1",
            fields=fields,
        )

        body = files.create_calls[0]["body"]
        self.assertEqual(
            body["description"],
            "<b>Title:</b> Sunset<br>\n"
            "<b>Noai:</b> true<br>\n"
            "<b>Website:</b> https://example.com<br>\n"
            "<b>Social:</b> @photographer<br>\n"
            "<b>Contests:</b> Spring 2026<br>\n"
            "<b>User:</b> alice<br>\n"
            "<b>Email:</b> alice@example.com<br>\n"
            "<b>Star:</b> 5<br>\n"
            "<b>Width:</b> 1400<br>\n"
            "<b>Height:</b> 1060<br>\n"
            "<b>Destination:</b> Test destination<br>",
        )
        self.assertEqual(
            body["appProperties"],
            {
                "title": "Sunset",
                "noai": "true",
                "website": "https://example.com",
                "social": "@photographer",
                "contests": "Spring 2026",
                "user": "alice",
                "email": "alice@example.com",
                "star": "5",
                "width": "1400",
                "height": "1060",
                "destination": "Test destination",
            },
        )

    def test_properties_skip_empty_fields_and_respect_124_byte_limit(self):
        properties = api.upload_properties(
            {
                "title": "x" * 300,
                "website": "",
                "user": "alice",
                "é": "ignored",
            }
        )

        self.assertEqual(set(properties), {"title", "user"})
        self.assertLessEqual(
            len("title".encode()) + len(properties["title"].encode()), 124
        )
        self.assertEqual(properties["title"], "x" * (124 - len("title")))
        self.assertEqual(properties["user"], "alice")

    @mock.patch.object(api, "MediaFileUpload")
    def test_omits_parents_when_no_parent_id(self, media_cls):
        files = FakeFilesResource(create_result={"id": "file1"})

        with mock.patch.object(api, "GOOGLE_DRIVE_UPLOAD_ID", None):
            api.upload_file(FakeDrive(files), "/tmp/dir/test.txt", parent_id=None)

        self.assertEqual(files.create_calls[0]["body"], {"name": "test.txt"})

    @mock.patch.object(api, "MediaFileUpload")
    def test_uses_destination_folder_when_fields_given(self, media_cls):
        files = FakeFilesResource(create_result={"id": "file1"})

        with mock.patch.object(
            api, "destination_folder", return_value="upload-folder"
        ) as destination_folder:
            api.upload_file(
                FakeDrive(files),
                "/tmp/dir/test.txt",
                fields={"destination": "projection"},
            )

        destination_folder.assert_called_once_with("projection")
        body = files.create_calls[0]["body"]
        self.assertEqual(body["parents"], ["upload-folder"])
        self.assertEqual(body["appProperties"], {"destination": "projection"})

    @mock.patch.object(api, "MediaFileUpload")
    def test_rejects_invalid_upload_folder_id(self, media_cls):
        files = FakeFilesResource()

        with self.assertRaises(ValueError):
            api.upload_file(
                FakeDrive(files), "/tmp/dir/test.txt", parent_id="bad id!"
            )

        self.assertEqual(files.create_calls, [])


class DestinationFolderTests(unittest.TestCase):
    def write_destinations(self, data):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(data, f)
            path = f.name
        self.addCleanup(os.unlink, path)
        return path

    def test_looks_up_destination_folder(self):
        path = self.write_destinations(
            {
                "projection": {"destination": "folder123"},
                "scavanger": {"destination": "folder456"},
            }
        )

        with mock.patch.object(api, "DESTINATIONS_FILE", path):
            self.assertEqual(api.destination_folder("projection"), "folder123")
            self.assertEqual(api.destination_folder("Projection"), "folder123")
            self.assertEqual(api.destination_folder(" scavanger "), "folder456")

    def test_unknown_destination_raises(self):
        path = self.write_destinations({"projection": {"destination": "folder123"}})

        with mock.patch.object(api, "DESTINATIONS_FILE", path):
            with self.assertRaises(api.DestinationNotFound):
                api.destination_folder("missing")
            with self.assertRaises(api.DestinationNotFound):
                api.destination_folder("")
            with self.assertRaises(api.DestinationNotFound):
                api.destination_folder(None)

    @mock.patch.object(api, "MediaFileUpload")
    def test_upload_file_raises_when_fields_have_no_known_destination(self, media_cls):
        path = self.write_destinations({"projection": {"destination": "folder123"}})
        files = FakeFilesResource()

        with mock.patch.object(api, "DESTINATIONS_FILE", path):
            with self.assertRaises(api.DestinationNotFound):
                api.upload_file(
                    FakeDrive(files),
                    "/tmp/dir/test.txt",
                    fields={"destination": "missing"},
                )
            with self.assertRaises(api.DestinationNotFound):
                api.upload_file(
                    FakeDrive(files), "/tmp/dir/test.txt", fields={"title": "Sunset"}
                )

        self.assertEqual(files.create_calls, [])

    def test_invalid_destination_folder_id_raises(self):
        path = self.write_destinations({"projection": {"destination": "bad id!"}})

        with mock.patch.object(api, "DESTINATIONS_FILE", path):
            with self.assertRaises(ValueError):
                api.destination_folder("projection")

    @mock.patch.object(api, "MediaFileUpload")
    def test_upload_file_uses_destination_folder(self, media_cls):
        path = self.write_destinations({"projection": {"destination": "folder123"}})
        files = FakeFilesResource(create_result={"id": "file1"})

        with mock.patch.object(api, "DESTINATIONS_FILE", path):
            api.upload_file(
                FakeDrive(files),
                "/tmp/dir/test.txt",
                fields={"destination": "projection"},
            )

        self.assertEqual(files.create_calls[0]["body"]["parents"], ["folder123"])
        self.assertEqual(
            files.create_calls[0]["body"]["appProperties"],
            {"destination": "projection"},
        )


class ListDriveFilesTests(unittest.TestCase):
    def test_lists_whole_drive_sorted_with_folders_first(self):
        page = {
            "files": [
                {"id": "f1", "name": "Zeta", "mimeType": api.FOLDER_MIME},
                {"id": "f2", "name": "alpha 2", "mimeType": api.FOLDER_MIME},
                {"id": "f3", "name": "alpha 10", "mimeType": api.FOLDER_MIME},
                {"id": "f4", "name": "beta 10", "mimeType": "text/plain"},
                {"id": "f5", "name": "beta 2", "mimeType": "text/plain"},
                {"id": "f6", "name": "Alpha", "mimeType": "text/plain"},
            ]
        }
        files = FakeFilesResource(list_results={None: page})

        with mock.patch.object(
            api, "GOOGLE_DRIVE_MEMBER_ID", None
        ), mock.patch.object(api, "folder_chain") as folder_chain:
            result, trail = api.list_drive_files(FakeDrive(files), None)

        folder_chain.assert_not_called()
        self.assertEqual(trail, [])
        self.assertEqual(
            [file["name"] for file in result],
            ["alpha 2", "alpha 10", "Zeta", "Alpha", "beta 2", "beta 10"],
        )
        self.assertEqual(
            [file["is_folder"] for file in result],
            [True, True, True, False, False, False],
        )
        self.assertEqual(
            files.list_calls,
            [
                {
                    "q": "trashed = false",
                    "pageSize": 100,
                    "pageToken": None,
                    "orderBy": "name_natural",
                    "fields": "nextPageToken, files(id, name, mimeType, modifiedTime, size)",
                    "supportsAllDrives": True,
                    "includeItemsFromAllDrives": True,
                }
            ],
        )

    def test_lists_folder_with_trail_excluding_member_root(self):
        page = {"files": [{"id": "f1", "name": "file", "mimeType": "text/plain"}]}
        files = FakeFilesResource(list_results={None: page})
        drive = FakeDrive(files)
        chain = [
            {"id": "leaf", "name": "Leaf"},
            {"id": "mid", "name": "Middle"},
            {"id": "member", "name": "Member"},
        ]

        with mock.patch.object(
            api, "folder_chain", return_value=chain
        ) as folder_chain, mock.patch.object(api, "GOOGLE_DRIVE_MEMBER_ID", "member"):
            result, trail = api.list_drive_files(drive, "leaf")

        folder_chain.assert_called_once_with(drive, "leaf")
        self.assertEqual(
            trail,
            [{"id": "mid", "name": "Middle"}, {"id": "leaf", "name": "Leaf"}],
        )
        self.assertEqual(
            files.list_calls[0]["q"], "'leaf' in parents and trashed = false"
        )
        self.assertEqual(result[0]["name"], "file")

    def test_follows_pagination_tokens(self):
        files = FakeFilesResource(
            list_results={
                None: {
                    "files": [{"id": "1", "name": "b.txt", "mimeType": "text/plain"}],
                    "nextPageToken": "next",
                },
                "next": {
                    "files": [{"id": "2", "name": "a.txt", "mimeType": "text/plain"}]
                },
            }
        )

        with mock.patch.object(
            api, "GOOGLE_DRIVE_MEMBER_ID", None
        ), mock.patch.object(api, "folder_chain") as folder_chain:
            result, trail = api.list_drive_files(FakeDrive(files), None)

        folder_chain.assert_not_called()
        self.assertEqual([file["name"] for file in result], ["a.txt", "b.txt"])
        self.assertEqual(
            [call["pageToken"] for call in files.list_calls], [None, "next"]
        )
        self.assertEqual(trail, [])

    def test_raises_drive_not_found_when_folder_chain_is_empty(self):
        files = FakeFilesResource()

        with mock.patch.object(api, "folder_chain", return_value=[]):
            with self.assertRaises(api.DriveNotFound):
                api.list_drive_files(FakeDrive(files), "bad")

        self.assertEqual(files.list_calls, [])


class TestUploadTests(unittest.TestCase):
    def test_returns_error_when_folder_id_missing(self):
        stdout, stderr = io.StringIO(), io.StringIO()

        with mock.patch.object(
            test_integration, "GOOGLE_DRIVE_UPLOAD_TEST_ID", "", create=True
        ), redirect_stdout(stdout), redirect_stderr(stderr):
            result = test_integration.test_upload()

        self.assertEqual(result, 1)
        self.assertIn("GOOGLE_DRIVE_UPLOAD_TEST_ID is not set", stdout.getvalue())

    def test_returns_error_when_folder_id_invalid(self):
        stderr = io.StringIO()

        with mock.patch.object(
            test_integration, "GOOGLE_DRIVE_UPLOAD_TEST_ID", "bad id!", create=True
        ), redirect_stderr(stderr):
            result = test_integration.test_upload()

        self.assertEqual(result, 1)
        self.assertIn("not a valid Drive folder id", stderr.getvalue())

    def test_uploads_temp_file_and_deletes_created_file(self):
        files = FakeFilesResource()
        drive = FakeDrive(files)
        observed = {}

        def fake_upload(drive_arg, file_path, parent_id):
            observed["path"] = file_path
            observed["parent_id"] = parent_id
            observed["exists"] = os.path.exists(file_path)
            with open(file_path) as f:
                observed["content"] = f.read()
            return {"id": "drive-file-id", "name": "test.txt"}

        stdout = io.StringIO()
        with mock.patch.object(
            test_integration, "GOOGLE_DRIVE_UPLOAD_TEST_ID", "folder123", create=True
        ), mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(
            api, "upload_file", side_effect=fake_upload
        ) as upload_mock, redirect_stdout(
            stdout
        ), redirect_stderr(
            io.StringIO()
        ):
            result = test_integration.test_upload()

        self.assertEqual(result, 0)
        self.assertTrue(observed["exists"])
        self.assertEqual(
            observed["content"], "Test upload from the NSPS members app.\n"
        )
        self.assertEqual(observed["parent_id"], "folder123")
        self.assertFalse(os.path.exists(observed["path"]))
        upload_mock.assert_called_once_with(
            drive, observed["path"], parent_id="folder123"
        )
        self.assertEqual(
            files.update_calls,
            [
                {
                    "fileId": "drive-file-id",
                    "body": {"trashed": True},
                    "supportsAllDrives": True,
                }
            ],
        )
        self.assertEqual(files.delete_calls, [])
        self.assertIn("Uploaded and trashed test.txt", stdout.getvalue())

    def test_does_not_delete_when_upload_returns_no_id(self):
        files = FakeFilesResource()
        drive = FakeDrive(files)

        with mock.patch.object(
            test_integration, "GOOGLE_DRIVE_UPLOAD_TEST_ID", "folder123", create=True
        ), mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(
            api, "upload_file", return_value={}
        ), redirect_stdout(
            io.StringIO()
        ), redirect_stderr(
            io.StringIO()
        ):
            result = test_integration.test_upload()

        self.assertEqual(result, 0)
        self.assertEqual(files.delete_calls, [])
        self.assertEqual(files.update_calls, [])

    def test_returns_error_when_folder_not_found(self):
        drive = FakeDrive(FakeFilesResource())
        stderr = io.StringIO()

        with mock.patch.object(
            test_integration, "GOOGLE_DRIVE_UPLOAD_TEST_ID", "folder123", create=True
        ), mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(
            api, "upload_file", side_effect=api.DriveNotFound()
        ), redirect_stdout(
            io.StringIO()
        ), redirect_stderr(
            stderr
        ):
            result = test_integration.test_upload()

        self.assertEqual(result, 1)
        self.assertIn("Folder not found: folder123", stderr.getvalue())

    def test_returns_error_on_http_error(self):
        drive = FakeDrive(FakeFilesResource())
        stderr = io.StringIO()

        with mock.patch.object(
            test_integration, "GOOGLE_DRIVE_UPLOAD_TEST_ID", "folder123", create=True
        ), mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(
            api, "upload_file", side_effect=http_error()
        ), redirect_stdout(
            io.StringIO()
        ), redirect_stderr(
            stderr
        ):
            result = test_integration.test_upload()

        self.assertEqual(result, 1)
        self.assertIn("Google Drive error", stderr.getvalue())


class TestListingTests(unittest.TestCase):
    def test_returns_error_when_folder_id_missing(self):
        stdout, stderr = io.StringIO(), io.StringIO()

        with mock.patch.object(api, "GOOGLE_DRIVE_MEMBER_ID", ""), redirect_stdout(
            stdout
        ), redirect_stderr(stderr):
            result = test_integration.test_listing()

        self.assertEqual(result, 1)
        self.assertIn("GOOGLE_DRIVE_MEMBER_ID is not set", stdout.getvalue())

    def test_returns_error_when_folder_id_invalid(self):
        stderr = io.StringIO()

        with mock.patch.object(
            api, "GOOGLE_DRIVE_MEMBER_ID", "bad id!"
        ), redirect_stderr(stderr):
            result = test_integration.test_listing()

        self.assertEqual(result, 1)
        self.assertIn("not a valid Drive folder id", stderr.getvalue())

    def test_lists_files(self):
        drive = FakeDrive(FakeFilesResource())
        stdout = io.StringIO()

        with mock.patch.object(
            api, "GOOGLE_DRIVE_MEMBER_ID", "folder123"
        ), mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(
            api, "list_drive_files", return_value=([{"name": "a"}, {"name": "b"}], [])
        ) as list_mock, redirect_stdout(
            stdout
        ), redirect_stderr(
            io.StringIO()
        ):
            result = test_integration.test_listing()

        self.assertEqual(result, 0)
        list_mock.assert_called_once_with(drive, "folder123")
        self.assertIn("Found 2 files in folder folder123", stdout.getvalue())

    def test_returns_error_when_folder_not_found(self):
        drive = FakeDrive(FakeFilesResource())
        stderr = io.StringIO()

        with mock.patch.object(
            api, "GOOGLE_DRIVE_MEMBER_ID", "folder123"
        ), mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(
            api, "list_drive_files", side_effect=api.DriveNotFound()
        ), redirect_stdout(
            io.StringIO()
        ), redirect_stderr(
            stderr
        ):
            result = test_integration.test_listing()

        self.assertEqual(result, 1)
        self.assertIn("Folder not found: folder123", stderr.getvalue())

    def test_returns_error_on_http_error(self):
        drive = FakeDrive(FakeFilesResource())
        stderr = io.StringIO()

        with mock.patch.object(
            api, "GOOGLE_DRIVE_MEMBER_ID", "folder123"
        ), mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(
            api, "list_drive_files", side_effect=http_error()
        ), redirect_stdout(
            io.StringIO()
        ), redirect_stderr(
            stderr
        ):
            result = test_integration.test_listing()

        self.assertEqual(result, 1)
        self.assertIn("Google Drive error", stderr.getvalue())


class TestRunnerTests(unittest.TestCase):
    def test_runs_listing_then_upload(self):
        with mock.patch.object(
            test_integration, "test_listing", return_value=0
        ) as listing, mock.patch.object(
            test_integration, "test_upload", return_value=0
        ) as upload:
            result = test_integration.test()

        self.assertIsNone(result)
        listing.assert_called_once_with()
        upload.assert_called_once_with()

    def test_stops_on_first_failure(self):
        with mock.patch.object(
            test_integration, "test_listing", return_value=1
        ) as listing, mock.patch.object(test_integration, "test_upload") as upload:
            result = test_integration.test()

        self.assertEqual(result, 1)
        listing.assert_called_once_with()
        upload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
