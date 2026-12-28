import json
import re
import shutil
from hashlib import sha256
from pathlib import Path

from fastapi.testclient import TestClient

from duckets.app import create_app

REPO = Path(__file__).parents[2]
ASSETS = REPO / "assets"
BRAND = ASSETS / "brand"


def test_brand_files_are_the_approved_ones():
    lines = (BRAND / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    sums = {name: digest for digest, name in (line.split("  ") for line in lines)}

    assert len(lines) == len(sums) == 7
    assert {path.name for path in BRAND.iterdir()} == {*sums, "SHA256SUMS", "manifest.webmanifest"}
    assert {name: sha256((BRAND / name).read_bytes()).hexdigest() for name in sums} == sums


def test_the_page_and_the_manifest_name_files_duckets_serves(settings, tmp_path):
    page = (REPO / "frontend" / "index.html").read_text(encoding="utf-8")
    links = re.findall(r'<link rel="([^"]+)" href="([^"]+)"', page.partition("</head>")[0])
    assert links == [
        ("icon", "/brand/favicon.ico"),
        ("icon", "/brand/favicon.svg"),
        ("apple-touch-icon", "/brand/apple-touch-icon.png"),
        ("manifest", "/brand/manifest.webmanifest"),
    ]

    dist = tmp_path / "dist"
    shutil.copytree(ASSETS, dist)
    (dist / "index.html").write_text(page, encoding="utf-8")
    app = create_app(settings, web_dist=dist)
    try:
        client = TestClient(app, base_url="https://localhost", client=("127.0.0.1", 50000))
        answer = client.get("/brand/manifest.webmanifest")
        assert answer.headers["content-type"] == "application/manifest+json"
        manifest = json.loads(answer.content)
        assert manifest["background_color"] == manifest["theme_color"] == "#112a72"
        icons = [(icon["src"], icon["sizes"], icon["purpose"]) for icon in manifest["icons"]]
        assert icons == [
            ("/brand/icon-192.png", "192x192", "any"),
            ("/brand/icon-512.png", "512x512", "any"),
            ("/brand/maskable-512.png", "512x512", "maskable"),
        ]

        # A missing file is answered with the app's own page and 200, so the bytes are what counts.
        for address in [href for _, href in links] + [src for src, _, _ in icons]:
            answer = client.get(address)
            assert answer.status_code == 200
            assert answer.content == (ASSETS / address.removeprefix("/")).read_bytes(), address
    finally:
        app.state.households.close()
