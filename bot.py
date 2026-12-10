import asyncio
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.async_api import (
    async_playwright,
    TimeoutError as PlaywrightTimeoutError,
)
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ============================================================
# CONFIG
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
APPLEJR_URL = "https://applejr.net/delta"
DELTA_BYPASS_URL = "https://bypass.tools/"

PAGE_TIMEOUT_MS = 45_000
APPLE_RESULT_TIMEOUT_SECONDS = 45
DELTA_AFTER_CLICK_WAIT_SECONDS = 10
MAX_CONCURRENT_BROWSERS = 2
DEBUG_DIR = Path("getkey_debug")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("getkey_bot")
browser_semaphore = asyncio.Semaphore(MAX_CONCURRENT_BROWSERS)


# ============================================================
# URL HELPERS
# ============================================================

def is_http_url(value: str) -> bool:
    try:
        parsed = urlparse(value.strip())
        return parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname)
    except (TypeError, ValueError):
        return False


def hostname(value: str) -> str:
    try:
        return (urlparse(value).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def is_applejr_url(value: str) -> bool:
    host = hostname(value)
    return host == "applejr.net" or host.endswith(".applejr.net")


def normalized_url(value: str) -> str:
    parsed = urlparse(value.strip())
    path = parsed.path.rstrip("/") or "/"
    return (
        f"{parsed.scheme.lower()}://{(parsed.netloc or '').lower()}"
        f"{path}?{parsed.query}"
    ).rstrip("?")


def validate_input_url(value: str) -> bool:
    return is_http_url(value)


def validate_applejr_destination(value: str, original_input: str) -> bool:
    return (
        is_http_url(value)
        and not is_applejr_url(value)
        and normalized_url(value) != normalized_url(original_input)
    )


# ============================================================
# DEBUG HELPERS
# ============================================================

async def visible_page_text(page, limit: int = 1800) -> str:
    """Collect visible body text from the main page and accessible frames."""
    chunks = []
    for frame in page.frames:
        try:
            body = frame.locator("body")
            text = await body.inner_text(timeout=1500)
            text = re.sub(r"\s+", " ", text).strip()
            if text:
                chunks.append(text[:limit])
        except Exception:
            continue
    return " | ".join(chunks)[:limit]


async def save_debug_artifacts(page, label: str) -> str:
    """Save screenshot and rendered HTML locally when a site step fails."""
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        base = DEBUG_DIR / f"{label}_{stamp}"
        screenshot_path = base.with_suffix(".png")
        html_path = base.with_suffix(".html")

        if not page.is_closed():
            try:
                await page.screenshot(path=str(screenshot_path), full_page=True)
            except Exception:
                screenshot_path = None
            try:
                html_path.write_text(await page.content(), encoding="utf-8")
            except Exception:
                html_path = None

        paths = [str(p) for p in (screenshot_path, html_path) if p]
        return ", ".join(paths) if paths else "không lưu được ảnh/HTML debug"
    except Exception as exc:
        logger.warning("Could not save debug files: %s", exc)
        return "không lưu được ảnh/HTML debug"


# ============================================================
# SHARED PLAYWRIGHT HELPERS
# ============================================================

async def launch_fresh_page(playwright, target_url: str):
    """Create an isolated browser/context for one request."""
    browser = await playwright.chromium.launch(headless=True)
    try:
        context = await browser.new_context(
            accept_downloads=False,
            java_script_enabled=True,
        )
        page = await context.new_page()
        page.set_default_timeout(PAGE_TIMEOUT_MS)
        await page.goto(
            target_url,
            wait_until="domcontentloaded",
            timeout=PAGE_TIMEOUT_MS,
        )
        return browser, context, page
    except Exception:
        await browser.close()
        raise


async def find_visible_textbox(page):
    """Find an enabled, visible textbox; exclude hidden inputs like force-refresh."""
    deadline = time.monotonic() + 20

    while time.monotonic() < deadline:
        # Prefer semantic textboxes.
        role_textboxes = page.get_by_role("textbox")
        for index in range(await role_textboxes.count()):
            candidate = role_textboxes.nth(index)
            try:
                if await candidate.is_visible() and await candidate.is_enabled():
                    return candidate
            except Exception:
                continue

        # Then inspect visible input/textarea elements by type.
        candidates = page.locator("input:visible, textarea:visible")
        for index in range(await candidates.count()):
            candidate = candidates.nth(index)
            try:
                input_type = (await candidate.get_attribute("type") or "text").lower()
                if input_type in {"text", "url", "search", "email"}:
                    if await candidate.is_visible() and await candidate.is_enabled():
                        return candidate
            except Exception:
                continue

        await asyncio.sleep(0.25)

    raise RuntimeError("Không tìm thấy ô nhập link đang hiển thị trên trang.")


async def find_sub2s_textbox(page):
    """Prefer the field labelled 'Sub2s link'; fall back to visible textbox."""
    label_pattern = re.compile(r"Sub2s\s+link", re.IGNORECASE)
    deadline = time.monotonic() + 20

    while time.monotonic() < deadline:
        try:
            labeled = page.get_by_label(label_pattern)
            for index in range(await labeled.count()):
                candidate = labeled.nth(index)
                if await candidate.is_visible() and await candidate.is_enabled():
                    return candidate
        except Exception:
            pass

        try:
            candidates = page.locator("input:visible, textarea:visible")
            for index in range(await candidates.count()):
                candidate = candidates.nth(index)
                input_type = (await candidate.get_attribute("type") or "text").lower()
                placeholder = (await candidate.get_attribute("placeholder") or "").lower()
                aria_label = (await candidate.get_attribute("aria-label") or "").lower()
                if input_type in {"text", "url", "search"}:
                    label_text = f"{placeholder} {aria_label}"
                    if "sub2s" in label_text or await candidate.is_visible():
                        if await candidate.is_visible() and await candidate.is_enabled():
                            return candidate
        except Exception:
            pass

        await asyncio.sleep(0.25)

    raise RuntimeError("Không tìm thấy ô Sub2s link đang hiển thị.")


async def click_visible_button_by_name(page, pattern: re.Pattern, description: str):
    """Wait for and click a visible, enabled button/link matching its label."""
    deadline = time.monotonic() + 25

    while time.monotonic() < deadline:
        candidates = [
            page.get_by_role("button", name=pattern),
            page.get_by_role("link", name=pattern),
            page.get_by_text(pattern, exact=False),
        ]

        for locator in candidates:
            try:
                count = await locator.count()
            except Exception:
                continue

            for index in range(count):
                candidate = locator.nth(index)
                try:
                    if await candidate.is_visible() and await candidate.is_enabled():
                        await candidate.click(timeout=15_000)
                        return
                except PlaywrightTimeoutError:
                    raise
                except Exception:
                    continue

        await asyncio.sleep(0.25)

    raise RuntimeError(f"Không tìm thấy nút {description} đang hiển thị.")


# ============================================================
# APPLEJR: WAIT FOR RESULT AND CAPTURE DESTINATION
# ============================================================

async def wait_for_open_destination(page, timeout_seconds: float = 60):
    """Poll for the dynamically-rendered Open destination control after submit."""
    pattern = re.compile(r"Open\s+destination", re.IGNORECASE)
    deadline = time.monotonic() + timeout_seconds

    while time.monotonic() < deadline:
        selectors = [
            page.get_by_role("link", name=pattern),
            page.get_by_role("button", name=pattern),
            page.locator("a:visible").filter(has_text=pattern),
            page.get_by_text(pattern, exact=False),
        ]

        for locator in selectors:
            try:
                for index in range(await locator.count()):
                    candidate = locator.nth(index)
                    if await candidate.is_visible() and await candidate.is_enabled():
                        return candidate
            except Exception:
                continue

        await asyncio.sleep(0.3)

    text = await visible_page_text(page, 900)
    debug_paths = await save_debug_artifacts(page, "applejr_no_open_destination")
    raise RuntimeError(
        "AppleJR chưa hiển thị nút Open destination sau khi gửi link. "
        f"Nội dung trang hiện tại: {text or '(không đọc được nội dung)'}. "
        f"Debug: {debug_paths}"
    )


async def capture_destination_after_click(context, page, destination_control, original_input: str) -> str:
    """Click Open destination and return only a non-AppleJR destination URL."""
    href = None
    try:
        href = await destination_control.get_attribute("href")
        if href:
            href = urljoin(page.url, href)
    except Exception:
        href = None

    pages_before = set(context.pages)
    original_page_url = page.url
    await destination_control.click(timeout=20_000)

    deadline = time.monotonic() + APPLE_RESULT_TIMEOUT_SECONDS
    observed = {}

    while time.monotonic() < deadline:
        candidates = [p for p in context.pages if p not in pages_before or p is page]

        for candidate in candidates:
            try:
                if candidate.is_closed():
                    continue
                current = candidate.url
            except Exception:
                continue

            if not current or current == "about:blank":
                continue
            if normalized_url(current) == normalized_url(original_input):
                continue
            if is_applejr_url(current):
                continue

            previous = observed.get(candidate)
            now = time.monotonic()
            if previous and previous[0] == current:
                if now - previous[1] >= 1.5:
                    return current
            else:
                observed[candidate] = (current, now)

        await asyncio.sleep(0.25)

    # A direct external href is acceptable only if it is not the input or AppleJR.
    if href and validate_applejr_destination(href, original_input):
        return href

    text = await visible_page_text(page, 900)
    debug_paths = await save_debug_artifacts(page, "applejr_destination_not_captured")
    raise RuntimeError(
        "Đã bấm Open destination nhưng không phát hiện được URL đích bên ngoài. "
        f"URL trang: {page.url}. Nội dung: {text or '(không đọc được)'}. "
        f"Debug: {debug_paths}"
    )


async def process_link_with_applejr(short_url: str) -> str:
    async with browser_semaphore:
        async with async_playwright() as playwright:
            browser, context, page = await launch_fresh_page(playwright, APPLEJR_URL)
            try:
                textbox = await find_sub2s_textbox(page)
                await textbox.fill(short_url)

                await click_visible_button_by_name(
                    page,
                    re.compile(r"Get\s+API\s+Server", re.IGNORECASE),
                    "Get API Server",
                )

                # Important fix: wait for the dynamically-created result control.
                open_destination = await wait_for_open_destination(
                    page, timeout_seconds=60
                )

                result = await capture_destination_after_click(
                    context, page, open_destination, short_url
                )

                if not validate_applejr_destination(result, short_url):
                    raise RuntimeError("Kết quả không phải URL đích hợp lệ.")
                return result
            except Exception:
                logger.exception("AppleJR workflow failed")
                raise
            finally:
                await context.close()
                await browser.close()


# ============================================================
# BYPASS.TOOLS: ENTER URL, CLICK BYPASS, WAIT 10 SECONDS
# ============================================================

async def find_delta_url_input(page):
    """Find the specific visible 'Enter URL to bypass...' field."""
    deadline = time.monotonic() + 30
    placeholder_pattern = re.compile(r"Enter\s+URL\s+to\s+bypass", re.IGNORECASE)

    while time.monotonic() < deadline:
        # First choice: the exact field described by the user.
        locators = [
            page.get_by_placeholder(placeholder_pattern),
            page.locator('input[placeholder*="Enter URL to bypass" i]:visible'),
            page.locator('textarea[placeholder*="Enter URL to bypass" i]:visible'),
        ]

        for locator in locators:
            try:
                for index in range(await locator.count()):
                    candidate = locator.nth(index)
                    if await candidate.is_visible() and await candidate.is_enabled():
                        return candidate
            except Exception:
                continue

        # Fallback only to a visible textbox, never a hidden input.
        try:
            textboxes = page.get_by_role("textbox")
            for index in range(await textboxes.count()):
                candidate = textboxes.nth(index)
                if not await candidate.is_visible() or not await candidate.is_enabled():
                    continue
                placeholder = (await candidate.get_attribute("placeholder") or "").strip()
                aria_label = (await candidate.get_attribute("aria-label") or "").strip()
                if placeholder_pattern.search(placeholder) or placeholder_pattern.search(aria_label):
                    return candidate
        except Exception:
            pass

        await asyncio.sleep(0.3)

    # Do not attempt to solve or bypass a site's human/security verification.
    page_text = await visible_page_text(page, 1400)
    security_terms = (
        "security check",
        "complete the check to continue",
        "verify you are human",
        "captcha",
        "recaptcha",
    )
    if any(term in page_text.lower() for term in security_terms):
        debug_paths = await save_debug_artifacts(page, "delta_security_check")
        raise RuntimeError(
            "bypass.tools đang yêu cầu hoàn tất kiểm tra bảo mật/xác minh người dùng. "
            "Bot không tự giải hoặc vượt bước xác minh này. "
            f"Debug: {debug_paths}"
        )

    debug_paths = await save_debug_artifacts(page, "delta_input_not_found")
    raise RuntimeError(
        "Không tìm thấy ô 'Enter URL to bypass...' đang hiển thị trên bypass.tools. "
        f"Nội dung trang: {page_text or '(không đọc được)'}. Debug: {debug_paths}"
    )


async def click_delta_bypass(page):
    """Click the visible Bypass control, preferring an exact accessible name."""
    deadline = time.monotonic() + 25
    pattern = re.compile(r"^\s*Bypass\s*$", re.IGNORECASE)

    while time.monotonic() < deadline:
        locators = [
            page.get_by_role("button", name=pattern),
            page.get_by_role("link", name=pattern),
            page.locator('button:visible').filter(has_text=pattern),
            page.get_by_text(pattern, exact=True),
        ]

        for locator in locators:
            try:
                for index in range(await locator.count()):
                    candidate = locator.nth(index)
                    if await candidate.is_visible() and await candidate.is_enabled():
                        await candidate.click(timeout=10_000)
                        return
            except PlaywrightTimeoutError:
                raise
            except Exception:
                continue

        await asyncio.sleep(0.3)

    page_text = await visible_page_text(page, 1200)
    debug_paths = await save_debug_artifacts(page, "delta_bypass_button_not_found")
    raise RuntimeError(
        "Đã tìm thấy trang bypass.tools nhưng không thấy nút Bypass đang hiển thị. "
        f"Nội dung trang: {page_text or '(không đọc được)'}. Debug: {debug_paths}"
    )


async def process_link_with_delta_bypass(short_url: str) -> None:
    """Submit a URL on bypass.tools and wait 10 seconds after clicking Bypass."""
    async with browser_semaphore:
        async with async_playwright() as playwright:
            browser, context, page = await launch_fresh_page(
                playwright, DELTA_BYPASS_URL
            )
            try:
                # The URL is pinned to the requested homepage.
                if hostname(page.url) not in {"bypass.tools", "www.bypass.tools"}:
                    raise RuntimeError(
                        "Trang không mở đúng https://bypass.tools/. "
                        f"URL hiện tại: {page.url}"
                    )

                textbox = await find_delta_url_input(page)
                await textbox.fill(short_url)

                # Verify the requested link was entered before submitting.
                entered_value = (await textbox.input_value()).strip()
                if entered_value != short_url:
                    raise RuntimeError("Không xác nhận được link đã điền vào ô bypass.")

                await click_delta_bypass(page)

                # User requested a fixed 10-second wait after pressing Bypass.
                await asyncio.sleep(DELTA_AFTER_CLICK_WAIT_SECONDS)
                logger.info("Clicked Bypass on bypass.tools; waited 10 seconds")

            except Exception:
                logger.exception("bypass.tools workflow failed")
                raise
            finally:
                # A new browser/context is created for every request.
                await context.close()
                await browser.close()


# ============================================================
# TELEGRAM MENUS AND USER STATE
# ============================================================

MAIN_MENU_TEXT = (
    "GETKEY BOT\n\n"
    "Chào mừng bạn!\n"
    "Chọn chức năng bên dưới:"
)

DELTA_SUCCESS_MESSAGE = (
    "QUÁ TRÌNH GETKEY ĐÃ XONG.\n\n"
    "VUI LÒNG ẤN LẠI LINK GỐC ĐỂ LẤY KEY."
)


def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("GETKEY", callback_data="flow_applejr")],
        [InlineKeyboardButton("GetKeyDELTA", callback_data="flow_delta")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("flow_state", "menu")

    if state == "processing":
        await update.effective_message.reply_text(
            "Yêu cầu của bạn vẫn đang được xử lý. Vui lòng đợi bot trả kết quả."
        )
        return

    context.user_data["flow_state"] = "menu"
    context.user_data.pop("active_flow", None)
    await update.effective_message.reply_text(
        MAIN_MENU_TEXT,
        reply_markup=main_menu_keyboard(),
    )


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    state = context.user_data.get("flow_state", "menu")
    if state != "menu":
        await query.message.reply_text(
            "Bạn cần gửi /start để bắt đầu một lượt GetKey mới."
        )
        return

    if query.data == "flow_applejr":
        context.user_data["active_flow"] = "applejr"
        context.user_data["flow_state"] = "waiting_link"
        await query.message.reply_text(
            "GETKEY\n\nVui lòng gửi link cần xử lý.\nGửi /cancel để hủy."
        )

    elif query.data == "flow_delta":
        context.user_data["active_flow"] = "delta"
        context.user_data["flow_state"] = "waiting_link"
        await query.message.reply_text(
            "GETKEY DELTA\n\nVui lòng gửi link cần xử lý.\nGửi /cancel để hủy."
        )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("flow_state", "menu")

    if state == "processing":
        await update.effective_message.reply_text(
            "Bot đang xử lý yêu cầu; hiện không thể hủy giữa chừng."
        )
        return

    if state == "waiting_link":
        context.user_data["flow_state"] = "restart_required"
        context.user_data.pop("active_flow", None)
        await update.effective_message.reply_text(
            "Đã hủy yêu cầu. Gửi /start để mở lại menu."
        )
        return

    await update.effective_message.reply_text(
        "Không có yêu cầu nào đang chờ. Gửi /start để mở menu."
    )


async def receive_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("flow_state", "menu")
    if state != "waiting_link":
        if state == "restart_required":
            await update.effective_message.reply_text(
                "Lượt trước đã kết thúc. Vui lòng gửi /start để bắt đầu lượt mới."
            )
        return

    message_text = (update.effective_message.text or "").strip()
    if not validate_input_url(message_text):
        await update.effective_message.reply_text(
            "Link không hợp lệ. Hãy gửi link bắt đầu bằng http:// hoặc https://."
        )
        return

    flow = context.user_data.get("active_flow")
    if flow not in {"applejr", "delta"}:
        context.user_data["flow_state"] = "restart_required"
        await update.effective_message.reply_text(
            "Không xác định được chức năng. Gửi /start để thử lại."
        )
        return

    context.user_data["flow_state"] = "processing"
    status_message = await update.effective_message.reply_text(
        "Đã nhận link. Bot đang xử lý, vui lòng chờ..."
    )

    try:
        if flow == "applejr":
            result = await asyncio.wait_for(
                process_link_with_applejr(message_text), timeout=150
            )
            if not validate_applejr_destination(result, message_text):
                raise RuntimeError("Kết quả không phải URL đích hợp lệ.")
            await status_message.edit_text(
                "GETKEY THÀNH CÔNG\n\n" + result,
                disable_web_page_preview=True,
            )
        else:
            await asyncio.wait_for(
                process_link_with_delta_bypass(message_text), timeout=150
            )
            await status_message.edit_text(DELTA_SUCCESS_MESSAGE)

        logger.info(
            "Completed %s request for user %s",
            flow,
            update.effective_user.id if update.effective_user else "unknown",
        )

    except asyncio.TimeoutError:
        await status_message.edit_text(
            "HẾT THỜI GIAN XỬ LÝ\n\nTrang không trả kết quả trong thời gian cho phép."
        )
    except PlaywrightTimeoutError as exc:
        logger.exception("Playwright timeout during %s", flow)
        await status_message.edit_text(
            "KHÔNG THỂ XỬ LÝ LINK\n\n"
            f"Một thành phần trên trang không xuất hiện đúng hạn: {str(exc)[:220]}"
        )
    except Exception as exc:
        logger.exception("Processing failed during %s", flow)
        safe_error = str(exc).replace("\n", " ")[:900]
        await status_message.edit_text(
            "KHÔNG THỂ XỬ LÝ LINK\n\nLý do: " + safe_error
        )
    finally:
        # Each attempt requires /start before another GetKey operation.
        context.user_data["flow_state"] = "restart_required"
        context.user_data.pop("active_flow", None)


# ============================================================
# MAIN
# ============================================================

def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Thiếu BOT_TOKEN. Hãy chạy set BOT_TOKEN=TOKEN_MOI trong CMD trước."
        )

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CallbackQueryHandler(menu_callback))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, receive_link)
    )

    logger.info("GETKEY BOT is running")
    app.run_polling()


if __name__ == "__main__":
    main()
