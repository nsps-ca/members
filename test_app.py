import io
import os
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

TEST_ENV = {
    "FLASK_SECRET_KEY": "test-secret-key",
    "SLACK_CLIENT_ID": "test-client-id",
    "SLACK_CLIENT_SECRET": "test-client-secret",
    "SLACK_REDIRECT_URI": "https://example.com/callback",
    "GOOGLE_DRIVE_MEMBER_ID": "member-folder",
    "GOOGLE_DRIVE_UPLOAD_ID": "root-folder",
}

with mock.patch.dict(os.environ, TEST_ENV), mock.patch(
    "dotenv.load_dotenv"
), mock.patch(
    "google.oauth2.service_account.Credentials.from_service_account_file"
), mock.patch(
    "googleapiclient.discovery.build"
):
    import app
    import api

app.app.config["TESTING"] = True


class FakeRequest:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error

    def execute(self):
        if self.error is not None:
            raise self.error
        return self.result


class FakeFilesResource:
    def __init__(self, meta=None, get_error=None):
        self.meta = meta
        self.get_error = get_error
        self.get_calls = []
        self.export_calls = []
        self.get_media_calls = []

    def get(self, **kwargs):
        self.get_calls.append(kwargs)
        return FakeRequest(self.meta, self.get_error)

    def export_media(self, **kwargs):
        self.export_calls.append(kwargs)
        return mock.sentinel.export_request

    def get_media(self, **kwargs):
        self.get_media_calls.append(kwargs)
        return mock.sentinel.media_request


class FakeDrive:
    def __init__(self, files):
        self._files = files

    def files(self):
        return self._files


def http_error(status=500, reason="Server Error"):
    return api.HttpError(mock.Mock(status=status, reason=reason), b"error")


def make_client(authenticated=True):
    client = app.app.test_client()
    if authenticated:
        with client.session_transaction() as sess:
            sess["user"] = {"name": "Test User", "email": "test@example.com"}
    return client


class HumanSizeTests(unittest.TestCase):
    def test_formats_sizes(self):
        self.assertEqual(app.human_size(512), "512 B")
        self.assertEqual(app.human_size(1536), "1.5 KB")
        self.assertEqual(app.human_size(1536, precision=2), "1.50 KB")
        self.assertEqual(app.human_size(1024 * 1024), "1.0 MB")

    def test_invalid_and_negative_sizes(self):
        self.assertEqual(app.human_size(None), "—")
        self.assertEqual(app.human_size("not a number"), "—")
        self.assertEqual(app.human_size(-1), "—")


class LoginTests(unittest.TestCase):
    def test_index_renders(self):
        response = make_client(authenticated=False).get("/")

        self.assertEqual(response.status_code, 200)

    def test_login_redirects_to_slack(self):
        client = make_client(authenticated=False)

        with mock.patch.object(
            app.secrets, "token_urlsafe", return_value="state123"
        ), mock.patch.object(app, "CLIENT_ID", "client-id"), mock.patch.object(
            app, "SLACK_REDIRECT_URI", "https://example.com/cb"
        ), mock.patch.object(
            app, "SLACK_TEAM", "TEAM123"
        ):
            response = client.get("/login")

        self.assertEqual(response.status_code, 302)
        location = response.headers["Location"]
        self.assertTrue(location.startswith(app.AUTHORIZE_URL + "?"))
        params = parse_qs(urlparse(location).query)
        self.assertEqual(params["client_id"], ["client-id"])
        self.assertEqual(params["redirect_uri"], ["https://example.com/cb"])
        self.assertEqual(params["state"], ["state123"])
        self.assertEqual(params["team"], ["TEAM123"])
        self.assertEqual(params["response_type"], ["code"])
        with client.session_transaction() as sess:
            self.assertEqual(sess["state"], "state123")

    def test_logout_clears_session(self):
        client = make_client()

        response = client.get("/logout")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/")
        with client.session_transaction() as sess:
            self.assertNotIn("user", sess)

    def test_unknown_route_returns_404(self):
        response = make_client(authenticated=False).get("/does-not-exist")

        self.assertEqual(response.status_code, 404)


class CallbackTests(unittest.TestCase):
    def test_error_parameter_redirects(self):
        client = make_client(authenticated=False)

        response = client.get("/callback?error=cancelled")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/?m=cancelled")

    def test_state_mismatch_redirects(self):
        client = make_client(authenticated=False)
        with client.session_transaction() as sess:
            sess["state"] = "expected"

        response = client.get("/callback?state=wrong&code=abc")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/?m=login-error")

    def test_successful_callback_stores_user(self):
        client = make_client(authenticated=False)
        with client.session_transaction() as sess:
            sess["state"] = "state123"
        token_response = mock.Mock()
        token_response.json.return_value = {"ok": True, "access_token": "token123"}
        info_response = mock.Mock()
        info_response.json.return_value = {
            "ok": True,
            "name": "Test User",
            "email": "test@example.com",
            "picture": "https://example.com/pic.png",
            "https://slack.com/team_id": "T1",
            "https://slack.com/user_id": "U1",
        }

        with mock.patch.object(
            app.requests, "post", return_value=token_response
        ) as post, mock.patch.object(
            app.requests, "get", return_value=info_response
        ) as get:
            response = client.get("/callback?state=state123&code=abc")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/files/")
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["data"]["code"], "abc")
        get.assert_called_once()
        self.assertEqual(
            get.call_args.kwargs["headers"], {"Authorization": "Bearer token123"}
        )
        with client.session_transaction() as sess:
            self.assertEqual(
                sess["user"],
                {
                    "name": "Test User",
                    "email": "test@example.com",
                    "picture": "https://example.com/pic.png",
                    "team_id": "T1",
                    "user_id": "U1",
                },
            )

    def test_token_failure_redirects(self):
        client = make_client(authenticated=False)
        with client.session_transaction() as sess:
            sess["state"] = "state123"
        token_response = mock.Mock()
        token_response.json.return_value = {"ok": False, "error": "invalid_code"}

        with mock.patch.object(app.requests, "post", return_value=token_response):
            response = client.get("/callback?state=state123&code=abc")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/?m=invalid_code")

    def test_userinfo_failure_redirects(self):
        client = make_client(authenticated=False)
        with client.session_transaction() as sess:
            sess["state"] = "state123"
        token_response = mock.Mock()
        token_response.json.return_value = {"ok": True, "access_token": "token123"}
        info_response = mock.Mock()
        info_response.json.return_value = {"ok": False, "error": "userinfo_error"}

        with mock.patch.object(
            app.requests, "post", return_value=token_response
        ), mock.patch.object(app.requests, "get", return_value=info_response):
            response = client.get("/callback?state=state123&code=abc")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/?m=userinfo_error")


class ListingTests(unittest.TestCase):
    def test_requires_login(self):
        response = make_client(authenticated=False).get("/files/?folder=folder123")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/?m=unauth")

    def test_missing_folder_returns_404(self):
        response = make_client().get("/files/")

        self.assertEqual(response.status_code, 404)

    def test_invalid_folder_id_returns_404(self):
        response = make_client().get("/files/?folder=bad%20id")

        self.assertEqual(response.status_code, 404)

    def test_lists_folder_contents(self):
        drive = object()
        files = [
            {
                "id": "file1",
                "name": "photo.jpg",
                "mimeType": "image/jpeg",
                "modifiedTime": "2024-01-01T00:00:00Z",
                "size": "1024",
                "is_folder": False,
            }
        ]
        trail = [{"id": "folder123", "name": "Photos"}]

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(
            api, "list_drive_files", return_value=(files, trail)
        ) as list_mock:
            response = make_client().get("/files/?folder=folder123")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"photo.jpg", response.data)
        list_mock.assert_called_once_with(drive, "folder123")

    def test_folder_not_found_returns_404(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(api, "list_drive_files", side_effect=api.DriveNotFound()):
            response = make_client().get("/files/?folder=folder123")

        self.assertEqual(response.status_code, 404)

    def test_drive_404_returns_404(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(
            api, "list_drive_files", side_effect=http_error(404, "Not Found")
        ):
            response = make_client().get("/files/?folder=folder123")

        self.assertEqual(response.status_code, 404)

    def test_other_drive_error_returns_502(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(api, "list_drive_files", side_effect=http_error(500)):
            response = make_client().get("/files/?folder=folder123")

        self.assertEqual(response.status_code, 502)


class CorsTests(unittest.TestCase):
    def test_upload_preflight_allows_other_domains(self):
        response = make_client().options(
            "/upload",
            headers={
                "Origin": "https://other.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type",
            },
        )

        self.assertIn(response.status_code, (200, 204))
        self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), "*")
        self.assertIn("POST", response.headers.get("Access-Control-Allow-Methods", ""))
        self.assertEqual(
            response.headers.get("Access-Control-Allow-Headers"), "Content-Type"
        )

    def test_upload_error_response_includes_cors_headers(self):
        response = make_client().post(
            "/upload",
            data={},
            headers={"Origin": "https://other.example"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), "*")

    def test_upload_respects_allowed_origin_allowlist(self):
        with mock.patch.object(
            app, "CORS_ALLOWED_ORIGINS", ["https://allowed.example"]
        ):
            allowed = make_client().options(
                "/upload", headers={"Origin": "https://allowed.example"}
            )
            blocked = make_client().options(
                "/upload", headers={"Origin": "https://blocked.example"}
            )

        self.assertEqual(
            allowed.headers.get("Access-Control-Allow-Origin"),
            "https://allowed.example",
        )
        self.assertIn("Origin", allowed.headers.get("Vary", ""))
        self.assertIsNone(blocked.headers.get("Access-Control-Allow-Origin"))


class UploadTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(
            app.uuid, "uuid4", return_value=mock.Mock(hex="deadbeef")
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def post_upload(
        self,
        client,
        filename="photo.jpg",
        content_type=None,
        data=b"x",
        field="image",
        fields=None,
    ):
        file_tuple = (io.BytesIO(data), filename)
        if content_type is not None:
            file_tuple = (io.BytesIO(data), filename, content_type)
        form = {
            field: file_tuple,
            "noai": "true",
            "destination": "Test destination",
        }
        if fields:
            form.update(fields)
        return client.post("/upload", data=form)

    def test_missing_file_returns_json_error(self):
        response = make_client().post("/upload", data={})

        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.is_json)
        self.assertIn("error", response.get_json())

    def test_non_image_mimetype_returns_json_error(self):
        response = self.post_upload(
            make_client(), filename="photo.jpg", content_type="text/plain"
        )

        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.is_json)
        self.assertIn("error", response.get_json())

    def test_disallowed_extension_returns_json_error(self):
        response = self.post_upload(
            make_client(), filename="photo.png", content_type="image/jpeg"
        )

        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.is_json)
        self.assertIn("JPG/JPEG", response.get_json()["error"])

    def test_oversized_file_returns_413_json_error(self):
        response = self.post_upload(
            make_client(),
            filename="photo.jpg",
            data=b"a" * (2 * 1024 * 1024 + 1),
        )

        self.assertEqual(response.status_code, 413)
        self.assertTrue(response.is_json)
        self.assertIn("error", response.get_json())

    def test_exact_size_limit_is_allowed(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(
            api, "upload_file", return_value={"id": "file1", "name": "photo.jpg"}
        ) as upload_mock:
            response = self.post_upload(
                make_client(),
                filename="photo.jpg",
                data=b"a" * (2 * 1024 * 1024),
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.is_json)
        self.assertEqual(response.get_json(), {"id": "file1", "name": "photo.jpg"})
        upload_mock.assert_called_once()

    def test_uploads_jpg_through_api_and_cleans_temp_file(self):
        drive = object()
        seen = {}

        def fake_upload(drive_arg, path, fields=None):
            seen["drive"] = drive_arg
            seen["path"] = path
            seen["exists"] = os.path.exists(path)
            seen["name"] = os.path.basename(path)
            seen["fields"] = fields
            with open(path, "rb") as f:
                seen["data"] = f.read()
            return {"id": "file1", "name": "photo.jpg"}

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(
            api, "upload_file", side_effect=fake_upload
        ) as upload_mock:
            response = self.post_upload(
                make_client(), filename="photo.jpg", data=b"jpegdata"
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.is_json)
        self.assertEqual(response.get_json(), {"id": "file1", "name": "photo.jpg"})
        self.assertTrue(seen["exists"])
        self.assertEqual(seen["name"], "deadbeef.jpg")
        self.assertEqual(seen["data"], b"jpegdata")
        self.assertFalse(os.path.exists(seen["path"]))
        self.assertEqual(
            seen["fields"],
            {
                "title": "",
                "noai": "true",
                "website": "",
                "social": "",
                "contests": "",
                "user": "",
                "email": "",
                "star": "",
                "width": "",
                "height": "",
                "destination": "Test destination",
            },
        )
        upload_mock.assert_called_once_with(drive, seen["path"], fields=seen["fields"])

    def test_accepts_file_field_alias(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(api, "upload_file", return_value={"id": "file1"}):
            response = self.post_upload(make_client(), field="file")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.is_json)

    def test_accepts_uppercase_jpeg_extension_and_randomizes_name(self):
        drive = object()
        seen = {}

        def fake_upload(drive_arg, path, fields=None):
            seen["name"] = os.path.basename(path)
            return {"id": "file1"}

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(api, "upload_file", side_effect=fake_upload):
            response = self.post_upload(make_client(), filename="photo.JPEG")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.is_json)
        self.assertEqual(seen["name"], "deadbeef.jpeg")

    def test_filename_is_randomized(self):
        drive = object()
        seen = {}

        def fake_upload(drive_arg, path, fields=None):
            seen["name"] = os.path.basename(path)
            return {"id": "file1"}

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(api, "upload_file", side_effect=fake_upload):
            response = self.post_upload(make_client(), filename="../../photo.jpg")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen["name"], "deadbeef.jpg")

    def test_passes_description_fields_to_upload(self):
        drive = object()
        upload_fields = {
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

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(
            api, "upload_file", return_value={"id": "file1"}
        ) as upload_mock:
            response = self.post_upload(make_client(), fields=upload_fields)

        self.assertEqual(response.status_code, 200)
        upload_mock.assert_called_once()
        self.assertEqual(upload_mock.call_args.kwargs["fields"], upload_fields)

    def test_field_over_512_characters_returns_400_json(self):
        drive = object()

        for field in (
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
        ):
            with self.subTest(field=field), mock.patch.dict(
                api.DRIVE_SERVICES, {"file-upload": drive}
            ), mock.patch.object(api, "upload_file") as upload_mock:
                response = self.post_upload(make_client(), fields={field: "a" * 513})

                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.is_json)
                self.assertIn(field, response.get_json()["error"])
                upload_mock.assert_not_called()

    def test_star_field_must_be_1_to_5(self):
        drive = object()

        for value in ("0", "6", "abc"):
            with self.subTest(value=value), mock.patch.dict(
                api.DRIVE_SERVICES, {"file-upload": drive}
            ), mock.patch.object(api, "upload_file") as upload_mock:
                response = self.post_upload(make_client(), fields={"star": value})

                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.is_json)
                self.assertIn("star", response.get_json()["error"])
                upload_mock.assert_not_called()

    def test_width_and_height_must_be_between_1_and_1400(self):
        drive = object()

        for field in ("width", "height"):
            for value in ("0", "1401", "-1", "abc"):
                with self.subTest(field=field, value=value), mock.patch.dict(
                    api.DRIVE_SERVICES, {"file-upload": drive}
                ), mock.patch.object(api, "upload_file") as upload_mock:
                    response = self.post_upload(make_client(), fields={field: value})

                    self.assertEqual(response.status_code, 400)
                    self.assertTrue(response.is_json)
                    self.assertIn(field, response.get_json()["error"])
                    upload_mock.assert_not_called()

    def test_width_and_height_allow_1400(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(
            api, "upload_file", return_value={"id": "file1"}
        ) as upload_mock:
            response = self.post_upload(
                make_client(), fields={"width": "1400", "height": "1400"}
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(upload_mock.call_args.kwargs["fields"]["width"], "1400")
        self.assertEqual(upload_mock.call_args.kwargs["fields"]["height"], "1400")

    def test_destination_is_required(self):
        drive = object()

        for value in ("", "   "):
            with self.subTest(value=value), mock.patch.dict(
                api.DRIVE_SERVICES, {"file-upload": drive}
            ), mock.patch.object(api, "upload_file") as upload_mock:
                response = self.post_upload(
                    make_client(), fields={"destination": value}
                )

                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.is_json)
                self.assertIn("destination", response.get_json()["error"])
                upload_mock.assert_not_called()

    def test_noai_must_be_true(self):
        drive = object()

        for value in ("false", "True", "1", ""):
            with self.subTest(value=value), mock.patch.dict(
                api.DRIVE_SERVICES, {"file-upload": drive}
            ), mock.patch.object(api, "upload_file") as upload_mock:
                response = self.post_upload(make_client(), fields={"noai": value})

                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.is_json)
                self.assertIn("noai", response.get_json()["error"])
                upload_mock.assert_not_called()

    def test_field_of_512_characters_is_allowed(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(
            api, "upload_file", return_value={"id": "file1"}
        ) as upload_mock:
            response = self.post_upload(make_client(), fields={"title": "a" * 512})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(upload_mock.call_args.kwargs["fields"]["title"], "a" * 512)

    def test_upload_drive_not_found_returns_404_json(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(api, "upload_file", side_effect=api.DriveNotFound()):
            response = self.post_upload(make_client())

        self.assertEqual(response.status_code, 404)
        self.assertTrue(response.is_json)
        self.assertIn("error", response.get_json())

    def test_unknown_destination_returns_400_json(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(api, "upload_file", side_effect=api.DestinationNotFound()):
            response = self.post_upload(make_client())

        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.is_json)
        self.assertIn("Unknown destination", response.get_json()["error"])

    def test_upload_http_error_returns_502_json(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(api, "upload_file", side_effect=http_error()):
            response = self.post_upload(make_client())

        self.assertEqual(response.status_code, 502)
        self.assertTrue(response.is_json)
        self.assertIn("Google Drive upload failed", response.get_json()["error"])

    def test_upload_value_error_returns_500_json(self):
        drive = object()

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-upload": drive}
        ), mock.patch.object(
            api, "upload_file", side_effect=ValueError("bad folder id")
        ):
            response = self.post_upload(make_client())

        self.assertEqual(response.status_code, 500)
        self.assertTrue(response.is_json)
        self.assertEqual(response.get_json()["error"], "bad folder id")


class DownloadTests(unittest.TestCase):
    def test_requires_login(self):
        response = make_client(authenticated=False).get("/files/file1/download")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/?m=unauth")

    def test_metadata_404_returns_404(self):
        files = FakeFilesResource(get_error=http_error(404, "Not Found"))
        drive = FakeDrive(files)

        with mock.patch.dict(api.DRIVE_SERVICES, {"file-listing": drive}):
            response = make_client().get("/files/file1/download")

        self.assertEqual(response.status_code, 404)

    def test_metadata_error_returns_502(self):
        files = FakeFilesResource(get_error=http_error(500))
        drive = FakeDrive(files)

        with mock.patch.dict(api.DRIVE_SERVICES, {"file-listing": drive}):
            response = make_client().get("/files/file1/download")

        self.assertEqual(response.status_code, 502)

    def test_downloads_binary_file(self):
        files = FakeFilesResource(
            meta={
                "name": "photo.jpg",
                "mimeType": "image/jpeg",
                "parents": ["parent1"],
                "size": "5",
            }
        )
        drive = FakeDrive(files)

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(
            api, "folder_chain", return_value=[]
        ) as folder_chain, mock.patch.object(
            api, "drive_chunks", return_value=iter([b"hello"])
        ) as chunks:
            response = make_client().get("/files/file1/download")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"hello")
        self.assertEqual(response.mimetype, "image/jpeg")
        self.assertEqual(response.headers["Content-Length"], "5")
        self.assertIn('filename="photo.jpg"', response.headers["Content-Disposition"])
        self.assertEqual(
            files.get_calls,
            [
                {
                    "fileId": "file1",
                    "fields": "id, name, mimeType, parents",
                    "supportsAllDrives": True,
                }
            ],
        )
        self.assertEqual(
            files.get_media_calls,
            [{"fileId": "file1", "supportsAllDrives": True}],
        )
        folder_chain.assert_called_once_with(drive, "parent1")
        chunks.assert_called_once_with(mock.sentinel.media_request)

    def test_exports_google_document_as_pdf(self):
        files = FakeFilesResource(
            meta={
                "name": "doc",
                "mimeType": "application/vnd.google-apps.document",
                "parents": ["parent1"],
            }
        )
        drive = FakeDrive(files)

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(api, "folder_chain", return_value=[]), mock.patch.object(
            api, "drive_chunks", return_value=iter([b"pdf"])
        ):
            response = make_client().get("/files/file1/download")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"pdf")
        self.assertEqual(response.mimetype, "application/pdf")
        self.assertIn('filename="doc.pdf"', response.headers["Content-Disposition"])
        self.assertEqual(
            files.export_calls,
            [{"fileId": "file1", "mimeType": "application/pdf"}],
        )

    def test_unsupported_google_type_returns_400(self):
        files = FakeFilesResource(
            meta={
                "name": "form",
                "mimeType": "application/vnd.google-apps.form",
                "parents": ["parent1"],
            }
        )
        drive = FakeDrive(files)

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(api, "folder_chain", return_value=[]):
            response = make_client().get("/files/file1/download")

        self.assertEqual(response.status_code, 400)

    def test_folder_chain_error_returns_502(self):
        files = FakeFilesResource(
            meta={"name": "photo.jpg", "mimeType": "image/jpeg", "parents": ["p"]}
        )
        drive = FakeDrive(files)

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(api, "folder_chain", side_effect=http_error(500)):
            response = make_client().get("/files/file1/download")

        self.assertEqual(response.status_code, 502)

    def test_first_chunk_error_returns_502(self):
        files = FakeFilesResource(
            meta={"name": "photo.jpg", "mimeType": "image/jpeg", "parents": []}
        )
        drive = FakeDrive(files)

        def failing_chunks(media_request):
            raise http_error(500)
            yield b""

        with mock.patch.dict(
            api.DRIVE_SERVICES, {"file-listing": drive}
        ), mock.patch.object(api, "folder_chain") as folder_chain, mock.patch.object(
            api,
            "drive_chunks",
            return_value=failing_chunks(mock.sentinel.media_request),
        ):
            response = make_client().get("/files/file1/download")

        self.assertEqual(response.status_code, 502)
        folder_chain.assert_not_called()


if __name__ == "__main__":
    unittest.main()
