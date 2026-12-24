#!/usr/bin/env python3
import argparse
import mimetypes
import os
import sys

import requests

DEFAULT_URL = "http://localhost:9000/upload"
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
DEFAULT_FIELD_VALUES = {
    "title": "Test Sunset Photo",
    "noai": "true",
    "website": "https://example.com",
    "social": "@test_photographer",
    "contests": "Test contest entry",
    "user": "Test User",
    "email": "test@example.com",
    "star": "4",
    "width": "1400",
    "height": "1060",
    "destination": "projection",
}


def main():
    parser = argparse.ArgumentParser(
        description="Upload an image to app.py via HTTP POST."
    )
    parser.add_argument("file", help="path to the image file to upload")
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"upload endpoint (default: {DEFAULT_URL})",
    )
    parser.add_argument(
        "--field",
        default="image",
        help="multipart form field name (default: image)",
    )
    for field in UPLOAD_DESCRIPTION_FIELDS:
        if field == "star":
            help_text = "star form field (1-5)"
        elif field in ("width", "height"):
            help_text = f"{field} form field (1-1400)"
        else:
            help_text = f"{field} form field (max 512 characters)"
        parser.add_argument(
            f"--{field}",
            default=DEFAULT_FIELD_VALUES[field],
            help=help_text,
        )
    args = parser.parse_args()

    if not os.path.isfile(args.file):
        print(f"File not found: {args.file}", file=sys.stderr)
        return 1

    filename = os.path.basename(args.file)
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    fields = {field: getattr(args, field) for field in UPLOAD_DESCRIPTION_FIELDS}

    with open(args.file, "rb") as file:
        try:
            response = requests.post(
                args.url,
                files={args.field: (filename, file, content_type)},
                data=fields,
                allow_redirects=False,
                timeout=30,
            )
        except requests.RequestException as e:
            print(f"Request failed: {e}", file=sys.stderr)
            return 1

    print(f"POST {args.url} -> {response.status_code} {response.reason}")
    location = response.headers.get("Location")
    if location:
        print(f"Location: {location}")

    if response.status_code >= 400:
        if response.text:
            print(response.text)
        return 1

    if response.is_redirect and location and "m=unauth" in location:
        print("Upload was redirected to login; authenticate first.", file=sys.stderr)
        return 1

    if response.text:
        print(response.text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
