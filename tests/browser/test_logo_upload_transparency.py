#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Alpha preservation across production logo, profile and team upload pipelines."""

import io
from base64 import b64decode

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw
from playwright.async_api import Browser
from sqlalchemy.ext.asyncio import AsyncSession

from arena.models.arena_affiliations import ArenaAffiliation
from shared.enumerations import ArenaRole
from tests.arena._admin_problem_app import OfflineValkeyRuntime
from tests.arena.conftest import (
    _google_oauth_disabled_by_default,  # noqa: F401
    _reset_auth_fallback_limiters,  # noqa: F401
    _sqlite_arena_number,  # noqa: F401
)
from tests.arena.test_admin_affiliations import _build_admin_app, _create_arena_user, _login_token
from tests.browser.test_editorial_ui import _load_document, chromium  # noqa: F401


@pytest.mark.asyncio
async def test_cropped_logo_retains_alpha_in_full_image_and_thumbnail(
    chromium: Browser,  # noqa: F811
    session: AsyncSession,
) -> None:
    """Upload through the real browser modal, then inspect persisted full/thumbnail PNGs."""
    app = _build_admin_app(session)
    app.state.valkey_runtime = OfflineValkeyRuntime()
    admin = await _create_arena_user(session, role=ArenaRole.ARENA_ADMIN)
    affiliation = ArenaAffiliation(name="Transparent logo")
    session.add(affiliation)
    await session.commit()
    source = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    ImageDraw.Draw(source).rectangle((40, 40, 88, 88), fill=(255, 0, 0, 255))
    image_bytes = io.BytesIO()
    source.save(image_bytes, format="PNG")
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
        cookies={"arena_access_token": _login_token(app, admin)},
    ) as client:
        page = await chromium.new_page()
        response = await client.get("/admin/affiliations")
        assert response.status_code == 200
        await _load_document(page, client, "/admin/affiliations", response, "arena")
        await page.get_by_role("button", name="Manage logo", exact=True).click()
        await page.locator("#logo-modal-file-input").set_input_files(
            {"name": "transparent.png", "mimeType": "image/png", "buffer": image_bytes.getvalue()}
        )
        await page.locator(".cropper-container").wait_for(state="visible")
        async with page.expect_response(
            lambda result: result.url.endswith(f"/affiliations/{affiliation.id}/logo")
        ) as saved:
            await page.locator("#logo-modal-save").click()
        assert (await saved.value).status == 200
        await page.locator("#logo-modal-save").wait_for(state="hidden")
        await page.close()
    await session.refresh(affiliation)
    assert affiliation.logo_mime == "image/png"
    for payload in (affiliation.logo_base64, affiliation.logo_thumbnail_base64):
        assert payload is not None
        with Image.open(io.BytesIO(b64decode(payload))) as stored:
            assert stored.format == "PNG"
            assert stored.mode == "RGBA"
            assert stored.getchannel("A").getextrema() == (0, 255)
            assert stored.getpixel((0, 0))[3] == 0
            assert stored.getpixel((stored.width // 2, stored.height // 2))[3] == 255


@pytest.mark.asyncio
@pytest.mark.parametrize("context", ["arena", "arena-legacy", "web-user", "web-team"])
@pytest.mark.parametrize("image_format,mime", [("PNG", "image/png"), ("WEBP", "image/webp")])
async def test_profile_and_team_croppers_preserve_transparency(
    chromium: Browser,  # noqa: F811
    context: str,
    image_format: str,
    mime: str,
) -> None:
    """Exercise both production crop controllers, including legacy Arena profile wiring."""
    module = "arena" if context.startswith("arena") else "web"
    if context == "arena":
        input_control = '<input type="file" name="source" data-crop-modal-id="cropModal">'
    else:
        field = {"arena-legacy": "profile_photo", "web-user": "foto", "web-team": "team"}[context]
        input_control = f'<input type="file" name="{field}">'
    script = "arena-image-cropper.js" if module == "arena" else "image-cropper.js"
    document = f"""<!doctype html><html><head>
      <link rel="stylesheet" href="/static/vendor/bootstrap.min.css">
      <link rel="stylesheet" href="/static/vendor/cropper.min.css">
      <script src="/static/vendor/bootstrap.bundle.min.js" defer></script>
      <script src="/static/vendor/cropper.min.js" defer></script>
      <script src="/static/js/{script}" defer></script></head><body>
      <form>{input_control}</form>
      <div class="modal" id="cropModal"><div class="modal-dialog"><div class="modal-content">
        <div class="modal-body"><img id="cropImage" alt="Crop"><div id="cropPreview"></div></div>
        <button type="button" id="cropConfirm">Crop</button>
      </div></div></div></body></html>"""
    app = FastAPI()

    @app.get("/crop", response_class=HTMLResponse)
    async def crop_page() -> str:
        """Render the supported DOM contract with real Bootstrap and Cropper assets."""
        return document

    source = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    ImageDraw.Draw(source).rectangle((40, 40, 88, 88), fill=(255, 0, 0, 255))
    image_bytes = io.BytesIO()
    source.save(image_bytes, format=image_format)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        page = await chromium.new_page()
        response = await client.get("/crop")
        await _load_document(page, client, "/crop", response, module)
        await page.locator('input[type="file"]').set_input_files(
            {"name": "transparent." + image_format.lower(), "mimeType": mime, "buffer": image_bytes.getvalue()}
        )
        await page.locator(".cropper-container").wait_for(state="visible")
        await page.locator("#cropConfirm").click()
        cropped = page.locator('input[name="foto_cropada"]')
        await cropped.wait_for(state="attached")
        data = await cropped.evaluate("""el => new Promise(resolve => {
            const reader = new FileReader();
            reader.onload = () => resolve({mime: el.files[0].type, encoded: reader.result.split(',')[1]});
            reader.readAsDataURL(el.files[0]);
        })""")
        assert data["mime"] == mime
        with Image.open(io.BytesIO(b64decode(data["encoded"]))) as stored:
            alpha = stored.convert("RGBA").getchannel("A")
            assert alpha.getextrema() == (0, 255)
            assert alpha.getpixel((0, 0)) == 0
            assert alpha.getpixel((stored.width // 2, stored.height // 2)) == 255
        await page.close()
