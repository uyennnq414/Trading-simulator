from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from trading_simulator.api.ssi.client import RealSSIAdapter
from trading_simulator.api.ssi.exceptions import SSIAuthenticationError
from trading_simulator.config.settings import get_settings
from trading_simulator.services.ssi_credential_service import SSICredentialService

router = APIRouter()

_FIELDS = (
    ("api_key", "SSI API Key"),
    ("api_secret", "SSI API Secret"),
    ("private_key", "SSI Private Key"),
)


def _render_page(*, message: str = "", status_code: int = 200) -> HTMLResponse:
    settings = get_settings()
    statuses = SSICredentialService(settings).describe()
    fields_html = "".join(
        "<li>{}: {}</li>".format(
            label,
            "Đã cấu hình" if statuses[field].configured else "Chưa cấu hình",
        )
        for field, label in _FIELDS
    )
    notice = f"<p role='status'>{escape(message)}</p>" if message else ""
    body = f"""<!doctype html>
<html lang="vi">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>SSI credentials - Trading Simulator</title>
<style>
body{{font:16px system-ui;max-width:680px;margin:3rem auto;padding:0 1rem}}
button{{margin-right:.5rem;padding:.65rem 1rem}}#test-result{{white-space:pre-wrap}}
</style></head>
<body>
<h1>Cài đặt SSI</h1>
{notice}
<p>Credential được đọc từ tệp .env. Trang này chỉ hiển thị trạng thái cấu hình.</p>
<ul>{fields_html}</ul>
<button type="button" id="test-connection">Test connection</button>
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
def settings_page() -> HTMLResponse:
    return _render_page()


@router.post("/settings/ssi-credentials/test", include_in_schema=False)
async def test_ssi_connection(request: Request) -> JSONResponse:
    _require_same_origin(request)
    adapter = getattr(request.app.state, "ssi_adapter", None)
    if not isinstance(adapter, RealSSIAdapter):
        return JSONResponse(
            {"ok": False, "message": "SSI adapter chưa được cấu hình trong runtime."},
            status_code=503,
        )
    try:
        await adapter.test_connection()
    except SSIAuthenticationError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=502)
    return JSONResponse(
        {
            "ok": True,
            "message": (
                "SSI token endpoint xác thực thành công. Chưa kiểm tra market/UAT endpoint "
                "vì SSI chưa công bố endpoint UAT cố định."
            ),
        }
    )
from html import escape

