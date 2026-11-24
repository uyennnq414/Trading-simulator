from html import escape
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from trading_simulator.api.ssi.client import RealSSIAdapter
from trading_simulator.api.ssi.exceptions import SSIAuthenticationError
from trading_simulator.config.settings import ConfigError, get_settings
from trading_simulator.data.database.connection import SessionFactory
from trading_simulator.services.ssi_credential_service import SSICredentialService

router = APIRouter()

_FIELDS = (
    ("consumer_id", "SSI Consumer ID"),
    ("consumer_secret", "SSI Consumer Secret"),
    ("private_key_path", "SSI Private Key Path"),
)


def _render_page(*, saved: bool = False, message: str = "", status_code: int = 200) -> HTMLResponse:
    settings = get_settings()
    try:
        with SessionFactory() as session:
            statuses = SSICredentialService(session, settings).describe()
    except ConfigError as exc:
        statuses = {}
        message = str(exc)
        status_code = 503

    fields_html: list[str] = []
    for field, label in _FIELDS:
        state = statuses.get(field)
        source = state.source if state else None
        masked = state.masked_value if state else None
        placeholder = (
            f"Đã lưu {escape(masked)}; để trống để giữ nguyên"
            if masked and source == "database"
            else f"Được cấu hình từ .env: {escape(masked)}"
            if source == "environment"
            else "Nhập giá trị"
        )
        disabled = " disabled" if source == "environment" else ""
        fields_html.append(
            f'<label>{escape(label)}'
            f'<input type="password" name="{field}" autocomplete="new-password" '
            f'placeholder="{placeholder}"{disabled}></label>'
        )

    notice = "<p role='status'>Đã lưu credentials.</p>" if saved else ""
    if message:
        notice += f"<p role='status'>{escape(message)}</p>"
    body = f"""<!doctype html>
<html lang="vi">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>SSI credentials - Trading Simulator</title>
<style>
body{{font:16px system-ui;max-width:680px;margin:3rem auto;padding:0 1rem}}
label{{display:block;margin:1rem 0}}input{{display:block;box-sizing:border-box;width:100%;padding:.65rem}}
button{{margin-right:.5rem;padding:.65rem 1rem}}#test-result{{white-space:pre-wrap}}
</style></head>
<body>
<h1>Cài đặt SSI</h1>
{notice}
<p>Giá trị từ .env được ưu tiên và khóa sửa tại đây. Giá trị đã lưu chỉ hiển thị dạng che.</p>
<form method="post" action="/settings/ssi-credentials">
{''.join(fields_html)}
<button type="submit">Lưu</button>
<button type="button" id="test-connection">Test connection</button>
</form>
<p id="test-result" role="status"></p>
<script>
document.getElementById("test-connection").addEventListener("click", async () => {{
  const output = document.getElementById("test-result");
  output.textContent = "Đang kiểm tra token endpoint SSI...";
  try {{
    const response = await fetch("/settings/ssi-credentials/test", {{method: "POST"}});
    const result = await response.json();
    output.textContent = result.message;
  }} catch (_) {{
    output.textContent = "Không thể hoàn tất kiểm tra kết nối.";
  }}
}});
</script>
</body></html>"""
    return HTMLResponse(body, status_code=status_code)


def _require_same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    host = request.headers.get("host")
    expected = f"{request.url.scheme}://{host}" if host else ""
    if not origin or origin.rstrip("/") != expected:
        raise HTTPException(status_code=403, detail="Same-origin request required.")


@router.get("/settings", response_class=HTMLResponse, include_in_schema=False)
def settings_page(saved: bool = False) -> HTMLResponse:
    return _render_page(saved=saved)


@router.post("/settings/ssi-credentials", include_in_schema=False)
async def save_ssi_credentials(request: Request) -> RedirectResponse:
    _require_same_origin(request)
    if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
        raise HTTPException(status_code=415, detail="Form URL encoding is required.")
    body = await request.body()
    if len(body) > 8192:
        raise HTTPException(status_code=413, detail="Credential form is too large.")
    form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    submitted = {
        field: form.get(field, [""])[0]
        for field, _ in _FIELDS
    }
    settings = get_settings()
    with SessionFactory() as session:
        try:
            SSICredentialService(session, settings).save_from_ui(submitted)
            session.commit()
        except ConfigError as exc:
            session.rollback()
            return _render_page(message=str(exc), status_code=400)
    return RedirectResponse("/settings?saved=true", status_code=303)


@router.post("/settings/ssi-credentials/test", include_in_schema=False)
async def test_ssi_connection(request: Request) -> JSONResponse:
    _require_same_origin(request)
    settings = get_settings()
    with SessionFactory() as session:
        try:
            credentials = SSICredentialService(session, settings).resolve()
        except ConfigError as exc:
            return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)

    adapter = RealSSIAdapter(settings, credentials)
    try:
        await adapter.test_connection()
    except SSIAuthenticationError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=502)
    except ConfigError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=502)
    finally:
        await adapter.aclose()
    return JSONResponse(
        {
            "ok": True,
            "message": (
                "SSI token endpoint xác thực thành công. Chưa kiểm tra market/UAT endpoint "
                "vì SSI chưa công bố endpoint UAT cố định."
            ),
        }
    )
