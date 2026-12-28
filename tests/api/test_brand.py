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
    linked = re.findall(r'<link [^>]*href="(/brand/[^"]+)"', page.partition("</head>")[0])
    assert len(linked) == 4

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
        icons = [icon["src"] for icon in manifest["icons"]]
        assert len(icons) == 3

        # A missing file is answered with the app's own page and 200, so the bytes are what counts.
        for address in linked + icons:
            assert address.startswith("/brand/")
            answer = client.get(address)
            assert answer.status_code == 200
            assert answer.content == (ASSETS / address.removeprefix("/")).read_bytes(), address
    finally:
        app.state.households.close()
