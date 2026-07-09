import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

import aiohttp
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

load_dotenv()
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("asset-bot")

app = FastAPI(title="Asset Bot — LINE + Google Sheets")

# ── LINE Config ──────────────────────────────────────────────
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
LINE_DISABLE_SIGNATURE_VERIFY = (
    os.getenv("LINE_DISABLE_SIGNATURE_VERIFY", "false").lower() == "true"
)

# ── Google Sheets Config ─────────────────────────────────────
GSHEETS_CLIENT_ID = os.getenv("GSHEETS_CLIENT_ID", "")
GSHEETS_CLIENT_SECRET = os.getenv("GSHEETS_CLIENT_SECRET", "")
GSHEETS_REFRESH_TOKEN = os.getenv("GSHEETS_REFRESH_TOKEN", "")

# ── Inventory Sheet (IT Inventory Master converted to GS) ────
INVENTORY_SPREADSHEET_ID = os.getenv("INVENTORY_SPREADSHEET_ID", "1Dz9izmL8te4cIqnpV1ablfZNIriNYBru0QFClMnETy0")
INVENTORY_SHEET_NAME = os.getenv("INVENTORY_SHEET_NAME", "Master-Update")

# ── Chat Log Sheet ───────────────────────────────────────────
LOG_SPREADSHEET_ID = os.getenv("LOG_SPREADSHEET_ID", "1lQEysK2NzRIHHsu2S8NOc74U2Upkueyw2cUj2y02jAw")
LOG_SHEET_NAME = os.getenv("LOG_SHEET_NAME", "ChatHistory")

# ── LINE parser ──────────────────────────────────────────────
_line_parser: Any = None
if LINE_CHANNEL_SECRET:
    try:
        from linebot.v3.webhook import WebhookParser
        _line_parser = WebhookParser(LINE_CHANNEL_SECRET)
    except ImportError:
        logger.warning("line-bot-sdk not installed — LINE parser unavailable")


# ═══════════════════════════════════════════════════════════════
#  GOOGLE SHEETS — Token & Helpers
# ═══════════════════════════════════════════════════════════════

async def _get_google_token() -> str:
    """Exchange refresh_token for a fresh Google access token."""
    data = {
        "client_id": GSHEETS_CLIENT_ID,
        "client_secret": GSHEETS_CLIENT_SECRET,
        "refresh_token": GSHEETS_REFRESH_TOKEN,
        "grant_type": "refresh_token",
    }
    async with aiohttp.ClientSession() as session:
        async with session.post("https://oauth2.googleapis.com/token", data=data, timeout=15) as resp:
            body = await resp.json()
            if resp.status >= 400:
                raise RuntimeError(f"Google token refresh failed: {body}")
            return body["access_token"]


async def _sheets_api(method: str, url: str, *, json_body: dict | None = None, params: dict | None = None) -> dict:
    """Call Google Sheets v4 API with auto-refreshed token."""
    token = await _get_google_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with aiohttp.ClientSession() as session:
        async with session.request(method, url, headers=headers, params=params, json=json_body, timeout=20) as resp:
            result = await resp.json()
            if resp.status >= 400:
                logger.error("Sheets API error %s: %s", resp.status, result)
                raise RuntimeError(f"Sheets API {resp.status}: {result}")
            return result


async def _values_get(spreadsheet_id: str, range_str: str) -> list[list[str]]:
    """Read values from a sheet range."""
    result = await _sheets_api(
        "GET",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range_str}",
    )
    return result.get("values", [])


async def _values_append(spreadsheet_id: str, range_str: str, values: list[list[Any]]) -> dict:
    """Append a row of values."""
    return await _sheets_api(
        "POST",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{range_str}:append",
        json_body={"values": values, "majorDimension": "ROWS"},
        params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
    )


async def _create_sheet(spreadsheet_id: str, new_sheet_name: str) -> dict:
    """Create a new sheet (tab) inside an existing spreadsheet."""
    return await _sheets_api(
        "POST",
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate",
        json_body={
            "requests": [{
                "addSheet": {"properties": {"title": new_sheet_name}}
            }]
        },
    )


# ═══════════════════════════════════════════════════════════════
#  LINE API Helpers
# ═══════════════════════════════════════════════════════════════

async def _line_api(method: str, path: str, *, json_body: dict | None = None) -> dict:
    """Call LINE Messaging API."""
    headers = {
        "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    async with aiohttp.ClientSession() as session:
        async with session.request(method, f"https://api.line.me{path}", headers=headers, json=json_body, timeout=10) as resp:
            text = await resp.text()
            if resp.status >= 400:
                logger.warning("LINE API %s %s: %s", method, path, text)
            return json.loads(text) if text else {"status": resp.status}


async def _show_loading(user_id: str) -> None:
    """Show brief loading animation."""
    try:
        await _line_api("POST", "/v2/bot/chat/loading/start", json_body={"chatId": user_id, "loadingSeconds": 5})
    except Exception as e:
        logger.warning("Loading: %s", e)


async def _reply(reply_token: str, text: str) -> None:
    """Quick reply using reply token (time-sensitive)."""
    await _line_api("POST", "/v2/bot/message/reply", json_body={
        "replyToken": reply_token,
        "messages": [{"type": "text", "text": text}],
    })


async def _push(user_id: str, text: str) -> None:
    """Push a message anytime (no token expiry)."""
    await _line_api("POST", "/v2/bot/message/push", json_body={
        "to": user_id,
        "messages": [{"type": "text", "text": text}],
    })


async def _get_profile(user_id: str) -> dict:
    """Get LINE user profile."""
    return await _line_api("GET", f"/v2/bot/profile/{user_id}")


# ═══════════════════════════════════════════════════════════════
#  INVENTORY QUERY ENGINE
# ═══════════════════════════════════════════════════════════════

_INVENTORY_CACHE: dict[str, Any] = {"data": None, "headers": None, "ts": 0}


async def _load_inventory() -> tuple[list[str], list[list[str]]]:
    """Load inventory data from Google Sheet (cached 60s)."""
    now = datetime.now().timestamp()
    if _INVENTORY_CACHE["data"] and now - _INVENTORY_CACHE["ts"] < 60:
        return _INVENTORY_CACHE["headers"], _INVENTORY_CACHE["data"]

    try:
        rows = await _values_get(INVENTORY_SPREADSHEET_ID, f"{INVENTORY_SHEET_NAME}!A:Z")
        if not rows:
            return [], []
        headers = [str(h).strip() for h in rows[0]]
        data = rows[1:] if len(rows) > 1 else []
        _INVENTORY_CACHE.update({"headers": headers, "data": data, "ts": now})
        logger.info("Inventory cache refreshed: %d rows", len(data))
        return headers, data
    except Exception as e:
        logger.error("Inventory load failed: %s", e)
        if _INVENTORY_CACHE["data"]:
            return _INVENTORY_CACHE["headers"], _INVENTORY_CACHE["data"]
        return [], []


# ═══════════════════════════════════════════════════════════════
#  QUERY PARSER — Asset / CRM only
# ═══════════════════════════════════════════════════════════════

async def _search_inventory(query: str) -> str:
    """Search inventory sheet for matching records."""
    headers, rows = await _load_inventory()
    if not rows:
        return "⚠️ ยังไม่มีข้อมูล Inventory ในระบบ"

    # Build column index map
    col_map = {h.lower(): i for i, h in enumerate(headers)}

    q = query.strip().lower()
    results = []
    score_threshold = 1

    # Try to match across multiple columns
    for row in rows:
        row_str = " ".join(str(c).lower() for c in row if c)
        if q in row_str:
            score = row_str.count(q)
            if score >= score_threshold:
                results.append(row)

    # Also match individual column
    if not results:
        for row in rows:
            for cell in row:
                if cell and q in str(cell).lower():
                    results.append(row)
                    break

    if not results:
        return f"❌ ไม่พบ '{query}' ใน Inventory กรุณาลองชื่ออื่น (ชื่อคอม, ชื่อคน, แผนก, Serial)"

    # Format results (max 5)
    name_idx = col_map.get("comname", col_map.get("ชื่อเครื่อง", 0))
    user_idx = col_map.get("current user", col_map.get("ชื่อผู้ใช้", col_map.get("name", 0)))
    dept_idx = col_map.get("dept", col_map.get("แผนก", 0))
    status_idx = col_map.get("status", col_map.get("สถานะ", 0))
    model_idx = col_map.get("model", col_map.get("รุ่น", 0))

    max_show = min(5, len(results))
    lines = [f"🔍 พบ {len(results)} รายการ (แสดง {max_show}):"]

    for row in results[:max_show]:
        name = row[name_idx] if name_idx < len(row) else ""
        user = row[user_idx] if user_idx < len(row) else ""
        dept = row[dept_idx] if dept_idx < len(row) else ""
        status = row[status_idx] if status_idx < len(row) else ""
        model = row[model_idx] if model_idx < len(row) else ""

        parts = []
        if name: parts.append(f"💻 {name}")
        if user: parts.append(f"👤 {user}")
        if dept: parts.append(f"🏢 {dept}")
        if status and status.lower() not in ("", "n/a", "na"):
            parts.append(f"📌 {status}")
        if model: parts.append(f"🔧 {model}")

        lines.append("  " + " | ".join(parts))

    if len(results) > 5:
        lines.append(f"\n   พบอีก {len(results)-5} รายการ — พิมพ์ละเอียดกว่านี้เพื่อจำกัดผลลัพธ์")

    return "\n".join(lines)


async def _handle_query(text: str) -> str:
    """Main query handler — Asset/CRM only, no system commands."""
    t = text.strip().lower()

    # ===== BLOCKED: system / computer control =====
    BLOCKED = ["shutdown", "reboot", "restart", "cmd", "terminal", "shell",
               "exec", "run ", "exploit", "delete", "format", "rm -rf",
               "powershell", "ssh ", "ping ", "tracert", "nslookup",
               "ipconfig", "system", "control"]
    for b in BLOCKED:
        if b in t:
            return "⛔ คำสั่งนี้ไม่ได้รับอนุญาตให้ใช้งานผ่าน LINE Bot"

    # ===== HELP =====
    if t in ("help", "ช่วย", "คำสั่ง", "?", "เริ่มต้น"):
        return (
            "🤖 *Asset Bot* — ระบบสอบถามครุภัณฑ์ IT\n\n"
            "📌 *ค้นหา Asset*\n"
            "  • พิมพ์ชื่อคอมฯ เช่น `GP-CCS-L05`\n"
            "  • พิมพ์ชื่อคน เช่น `Chalida`\n"
            "  • พิมพ์แผนก เช่น `CCS`\n"
            "  • พิมพ์ Serial เช่น `GVDZX1S`\n\n"
            "📌 *คำสั่งพิเศษ*\n"
            "  • `help` — ดูคำสั่ง\n"
            "  • `สรุป` — ดูจำนวน Assets\n\n"
            "🔒 *ระบบปลอดภัย*\n"
            "  • ใช้ได้เฉพาะสอบถาม Asset / CRM เท่านั้น\n"
            "  • ไม่สามารถควบคุมคอมพิวเตอร์ผ่าน LINE"
        )

    # ===== SUMMARY =====
    if t in ("สรุป", "summary", "ทั้งหมด", "นับ"):
        headers, rows = await _load_inventory()
        if not rows:
            return "⚠️ ไม่มีข้อมูล"
        
        dept_idx = next((i for i, h in enumerate(headers) if h.lower() in ("dept", "department", "แผนก")), 0)
        status_idx = next((i for i, h in enumerate(headers) if h.lower() in ("status", "สถานะ")), 0)
        type_idx = next((i for i, h in enumerate(headers) if h.lower() in ("comtype", "computer type", "type", "ประเภท")), 0)

        total = len(rows)
        active = sum(1 for r in rows if status_idx < len(r) and r[status_idx].strip().lower() == "active")
        failed = sum(1 for r in rows if status_idx < len(r) and r[status_idx].strip().lower() == "failed")
        standby = sum(1 for r in rows if status_idx < len(r) and r[status_idx].strip().lower() == "standby")
        nb = sum(1 for r in rows if type_idx < len(r) and "note" in str(r[type_idx]).lower())
        desktop = sum(1 for r in rows if type_idx < len(r) and "desktop" in str(r[type_idx]).lower())

        return (
            f"📊 *สรุป Inventory*\n\n"
            f"• รวมทั้งหมด: *{total}* รายการ\n"
            f"• Active: *{active}* | Standby: *{standby}* | Failed: *{failed}*\n"
            f"• Notebook: *{nb}* | Desktop: *{desktop}*\n\n"
            f"พิมพ์ ชื่อคอม ชื่อคน หรือแผนก เพื่อค้นหา"
        )

    # ===== SEARCH =====
    return await _search_inventory(text)


# ═══════════════════════════════════════════════════════════════
#  MESSAGE PIPELINE
# ═══════════════════════════════════════════════════════════════

async def _process_message(event: Any) -> None:
    """Full pipeline: loading -> reply (ack) -> push (result)."""
    user_id = event.source.user_id
    reply_token = event.reply_token
    text = event.message.text.strip()

    # 1. Loading animation (brief)
    await _show_loading(user_id)

    # 2. Get profile
    profile = await _get_profile(user_id)
    display_name = profile.get("displayName", "") if isinstance(profile, dict) else ""

    # 3. Quick acknowledgment via reply token
    await _reply(reply_token, f"⏳ กำลังค้นหา '{text}'...")

    # 4. Process the query
    result = await _handle_query(text)

    # 5. Push final result
    await _push(user_id, result)

    # 6. Log to Google Sheets
    try:
        await _values_append(LOG_SPREADSHEET_ID, f"{LOG_SHEET_NAME}!A:F", [[
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            user_id,
            display_name,
            text,
            result[:500],
            "LINE",
        ]])
    except Exception as e:
        logger.error("Log failed: %s", e)


# ═══════════════════════════════════════════════════════════════
#  FASTAPI ROUTES
# ═══════════════════════════════════════════════════════════════

@app.get("/")
async def health():
    return {"status": "alive", "name": "Asset Bot", "version": "2.0"}


@app.get("/oauth2callback")
async def google_callback(request: Request):
    params = dict(request.query_params)
    return HTMLResponse(f"<pre>{json.dumps(params, indent=2)}</pre>")


@app.post("/webhook")
async def line_webhook(request: Request):
    signature = request.headers.get("X-Line-Signature", "")
    body = (await request.body()).decode("utf-8")

    try:
        if LINE_DISABLE_SIGNATURE_VERIFY:
            return {"status": "OK"}

        if not _line_parser:
            return {"status": "OK", "warning": "parser not ready"}

        events = _line_parser.parse(body, signature)

        for ev in events:
            if hasattr(ev, "message") and hasattr(ev.message, "text"):
                import asyncio
                asyncio.ensure_future(_process_message(ev))

        return {"status": "OK"}

    except Exception as exc:
        logger.exception("Webhook error: %s", exc)
        return JSONResponse(status_code=200, content={"status": "OK"})