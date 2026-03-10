#!/usr/bin/env python3
"""
KDocs Extractor — 从金山文档分享链接抓取内容并导出为 Markdown。

适用于 Linux / macOS，可直接作为命令行工具调用。
首次运行会自动安装所需 Python 依赖。

用法:
    chmod +x kdocs_extract.py
    ./kdocs_extract.py "https://www.kdocs.cn/l/xxxx" -o output.md
    ./kdocs_extract.py "https://www.kdocs.cn/l/xxxx" --ocr --debug
"""
from __future__ import annotations

import argparse
import atexit
import base64
import difflib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Auto-managed virtual environment & dependency bootstrap
# ---------------------------------------------------------------------------
VENV_DIR = Path.home() / ".cache" / "kdocs-extractor" / ".venv"
VENV_PYTHON = VENV_DIR / "bin" / "python"

REQUIRED_PIP = ["requests", "websocket-client"]
OPTIONAL_PIP = ["pillow", "rapidocr_onnxruntime"]

_IN_VENV = (
    hasattr(sys, "real_prefix")
    or (hasattr(sys, "base_prefix") and sys.base_prefix != sys.prefix)
)


def _bootstrap_venv() -> None:
    """Create venv, install deps, then re-exec this script inside the venv."""
    if _IN_VENV:
        return  # already inside the managed venv

    # Check if deps are already available in current Python
    try:
        import requests as _r   # noqa: F401
        import websocket as _w  # noqa: F401
        return  # deps found, no need for venv
    except ImportError:
        pass

    # Check if existing venv is ready
    if VENV_PYTHON.exists():
        # Re-exec inside venv
        os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), *sys.argv])

    # Create fresh venv
    print("[kdocs_extract] Creating virtual environment...", file=sys.stderr)
    subprocess.check_call([sys.executable, "-m", "venv", str(VENV_DIR)])
    print("[kdocs_extract] Installing dependencies...", file=sys.stderr)
    subprocess.check_call(
        [str(VENV_PYTHON), "-m", "pip", "install", "--quiet", "--upgrade", "pip", *REQUIRED_PIP],
    )
    # Re-exec inside the new venv
    os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), *sys.argv])


_bootstrap_venv()

import requests   # noqa: E402
import websocket  # noqa: E402

try:
    from rapidocr_onnxruntime import RapidOCR
except Exception:
    RapidOCR = None

# ---------------------------------------------------------------------------
# Constants & noise filtering
# ---------------------------------------------------------------------------
UI_NOISE = {
    "只读",
    "灵犀",
    "分享",
    "编辑",
    "正文",
    "插入",
    "WPS AI",
    "全部",
    "联系人",
    "云文档",
    "时间",
    "金山文档 | WPS云文档",
    "AI 伴写：点击开启",
    "AIX Downloader",
    "不再提示",
    "Howie",
    "君言",
    "AX/>",
    "11",
}

UI_NOISE_PATTERNS = [
    re.compile(r"^\d+%$"),
    re.compile(r"^\d+\s*个字$"),
    re.compile(r"^Drag & drop here to download$"),
    re.compile(r"^图片将完成下载$"),
    re.compile(r"^浏览器插件.+建议关闭此插件。$"),
    re.compile(r"^公众号.+VIP专属内容.*$"),
    re.compile(r"^内容2026$"),
    re.compile(r"^务容2026$"),
    re.compile(r"^首戏语V.*$"),
    re.compile(r"^属内容2026$"),
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def eprint(*args: Any) -> None:
    print(*args, file=sys.stderr)


def normalize_space(text: str) -> str:
    text = text.replace("\ufeff", "")
    text = re.sub(r"[\u00a0\u1680\u180e\u2000-\u200f\u2028-\u202f\u205f\u2060\u3000]", " ", text)
    text = text.replace(" ", " ")
    text = text.replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def normalize_line(line: str) -> str:
    line = normalize_space(line)
    line = re.sub(r"\s+", " ", line).strip()
    return line


def is_noise(line: str) -> bool:
    if not line:
        return True
    if line in UI_NOISE:
        return True
    for pattern in UI_NOISE_PATTERNS:
        if pattern.match(line):
            return True
    return False


def clean_lines(text: str) -> list[str]:
    out: list[str] = []
    for raw_line in normalize_space(text).splitlines():
        line = normalize_line(raw_line)
        if not line or is_noise(line):
            continue
        out.append(line)
    return out


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip()
    name = re.sub(r"\s+", " ", name)
    return name or "kdocs_extract"


def find_free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# ---------------------------------------------------------------------------
# Cross-platform Chrome discovery
# ---------------------------------------------------------------------------
def _detect_system() -> str:
    s = platform.system().lower()
    if s == "darwin":
        return "macos"
    if s == "linux":
        return "linux"
    if s == "windows":
        return "windows"
    return s


SYSTEM = _detect_system()


def default_chrome_user_data_dir() -> Path:
    if SYSTEM == "macos":
        return Path.home() / "Library/Application Support/Google/Chrome"
    if SYSTEM == "linux":
        return Path.home() / ".config/google-chrome"
    # Fallback — try common Chromium locations on Linux
    for candidate in [
        Path.home() / ".config/chromium",
        Path.home() / ".config/google-chrome",
    ]:
        if candidate.exists():
            return candidate
    return Path.home() / ".config/google-chrome"


def default_profile_name() -> str:
    local_state = default_chrome_user_data_dir() / "Local State"
    if not local_state.exists():
        return "Default"
    try:
        data = json.loads(local_state.read_text())
        return data.get("profile", {}).get("last_used") or "Default"
    except Exception:
        return "Default"


def find_chrome_binary(explicit: str | None) -> str:
    if explicit:
        return explicit

    if SYSTEM == "macos":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    elif SYSTEM == "linux":
        candidates = [
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/snap/bin/chromium",
            "/opt/google/chrome/google-chrome",
        ]
    else:
        candidates = []

    # Also try which
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            candidates.append(found)

    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return str(candidate)

    raise SystemExit(
        "No Chrome/Chromium binary found.\n"
        "  Install: sudo apt install chromium-browser   OR   google-chrome-stable\n"
        "  Or set --chrome-bin or env KDOCS_CHROME_BIN."
    )


# ---------------------------------------------------------------------------
# Chrome profile cloning (cross-platform)
# ---------------------------------------------------------------------------
def clone_profile(profile_name: str, debug: bool) -> tuple[Path, str]:
    chrome_root = default_chrome_user_data_dir()
    local_state = chrome_root / "Local State"
    source_profile = chrome_root / profile_name

    if not source_profile.exists():
        eprint(f"[warn] Chrome profile not found: {source_profile}")
        eprint("[warn] Launching Chrome without cloned profile — page must be publicly accessible.")
        temp_root = Path(tempfile.mkdtemp(prefix="kdocs-profile-"))
        return temp_root, "Default"

    temp_root = Path(tempfile.mkdtemp(prefix="kdocs-profile-"))
    if local_state.exists():
        shutil.copy2(local_state, temp_root / "Local State")

    dest_profile = temp_root / profile_name
    exclude_args = [
        "--exclude=Cache",
        "--exclude=Code Cache",
        "--exclude=GPUCache",
        "--exclude=Dawn*",
        "--exclude=GrShaderCache",
        "--exclude=ShaderCache",
        "--exclude=Crashpad",
        "--exclude=blob_storage",
        "--exclude=Session Storage",
        "--exclude=Sessions",
        "--exclude=Service Worker/CacheStorage",
        "--exclude=Service Worker/ScriptCache",
    ]
    rsync = shutil.which("rsync")
    if rsync:
        cmd = [rsync, "-a", *exclude_args, f"{source_profile}/", str(dest_profile)]
        if debug:
            eprint("Cloning Chrome profile:", " ".join(cmd))
        subprocess.run(cmd, check=True)
    else:
        shutil.copytree(source_profile, dest_profile, dirs_exist_ok=True)
    return temp_root, profile_name


# ---------------------------------------------------------------------------
# DevTools Protocol client
# ---------------------------------------------------------------------------
class DevToolsPage:
    def __init__(self, port: int, page_url: str, debug: bool) -> None:
        self.port = port
        self.page_url = page_url
        self.debug = debug
        self.ws: websocket.WebSocket | None = None
        self.msg_id = 0
        self.http = requests.Session()
        self.http.trust_env = False

    def connect(self) -> None:
        for attempt in range(60):
            try:
                tabs = self.http.get(f"http://127.0.0.1:{self.port}/json/list", timeout=2).json()
            except Exception as exc:
                if self.debug and attempt in {0, 4, 9, 19, 39, 59}:
                    eprint(f"[connect] attempt={attempt + 1} port={self.port} error={exc}")
                time.sleep(0.5)
                continue
            pages = [tab for tab in tabs if tab.get("type") == "page"]
            if self.debug and attempt in {0, 4, 9, 19, 39, 59}:
                eprint(f"[connect] attempt={attempt + 1} port={self.port} pages={len(pages)}")
            page = next(
                (
                    tab
                    for tab in pages
                    if "kdocs.cn" in tab.get("url", "") or self.page_url in tab.get("url", "")
                ),
                None,
            )
            if page is None and pages:
                page = pages[0]
            if page:
                self.ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=120)
                self.ws.settimeout(120)
                self.send("Page.enable")
                self.send("Runtime.enable")
                return
            time.sleep(0.5)
        raise SystemExit("Could not connect to the KDocs page via Chrome DevTools.")

    def close(self) -> None:
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None

    def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        last_error: Exception | None = None
        for _ in range(2):
            if not self.ws:
                self.connect()
            assert self.ws is not None
            self.msg_id += 1
            current_id = self.msg_id
            payload = {"id": current_id, "method": method, "params": params or {}}
            try:
                self.ws.send(json.dumps(payload))
                while True:
                    response = json.loads(self.ws.recv())
                    if response.get("id") == current_id:
                        if "error" in response:
                            raise RuntimeError(f"DevTools error on {method}: {response['error']}")
                        return response
            except (
                websocket.WebSocketTimeoutException,
                websocket.WebSocketConnectionClosedException,
            ) as exc:
                last_error = exc
                self.close()
                time.sleep(0.5)
        raise RuntimeError(f"DevTools connection failed on {method}: {last_error}")

    def eval(self, expression: str) -> Any:
        response = self.send("Runtime.evaluate", {"expression": expression, "returnByValue": True})
        return response["result"]["result"].get("value")

    def capture_screenshot(self) -> bytes:
        response = self.send("Page.captureScreenshot", {"format": "png"})
        return base64.b64decode(response["result"]["data"])


# ---------------------------------------------------------------------------
# Chrome launcher
# ---------------------------------------------------------------------------
def launch_chrome(
    chrome_bin: str,
    page_url: str,
    profile_root: Path,
    profile_name: str,
    port: int,
) -> subprocess.Popen[str]:
    cmd = [
        chrome_bin,
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-software-rasterizer",
        "--no-sandbox",                   # often needed on Linux servers
        "--disable-dev-shm-usage",        # prevent /dev/shm issues in Docker
        "--force-device-scale-factor=1",
        "--window-size=1440,1800",
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile_root}",
        f"--profile-directory={profile_name}",
        page_url,
    ]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)


# ---------------------------------------------------------------------------
# JavaScript helpers
# ---------------------------------------------------------------------------
def js_find_scroll_container() -> str:
    return r"""
(() => {
  const candidates = [...document.querySelectorAll('*')]
    .filter(el => el.scrollHeight > el.clientHeight + 200)
    .map(el => ({
      el,
      sh: el.scrollHeight,
      ch: el.clientHeight,
      oy: getComputedStyle(el).overflowY,
      score: el.scrollHeight - el.clientHeight
    }))
    .filter(item => ['auto', 'scroll'].includes(item.oy) || item.el === document.scrollingElement)
    .sort((a, b) => b.score - a.score);
  const target = candidates[0]?.el || document.scrollingElement || document.documentElement;
  target.setAttribute('data-codex-kdocs-scroll', '1');
  return {
    scrollHeight: target.scrollHeight,
    clientHeight: target.clientHeight,
    tagName: target.tagName,
    className: target.className || '',
    id: target.id || ''
  };
})()
"""


def js_scroll_to(position: int) -> str:
    return rf"""
(() => {{
  const target = document.querySelector('[data-codex-kdocs-scroll="1"]') || document.scrollingElement || document.documentElement;
  target.scrollTop = {position};
  return {{
    scrollTop: target.scrollTop,
    scrollHeight: target.scrollHeight,
    clientHeight: target.clientHeight
  }};
}})()
"""


def js_get_visible_text() -> str:
    return r"""
(() => {
  const target = document.querySelector('[data-codex-kdocs-scroll="1"]') || document.scrollingElement || document.documentElement;
  return {
    title:
      window.__WPSENV__?.file_info?.file?.name ||
      window.__WPSENV__?.file_info?.meta?.file?.name ||
      document.title ||
      '',
    text: target.innerText || ''
  };
})()
"""


# ---------------------------------------------------------------------------
# Page wait logic
# ---------------------------------------------------------------------------
def wait_for_article(page: DevToolsPage, debug: bool) -> str:
    text = ""
    for _ in range(60):
        result = page.eval(js_get_visible_text())
        text = normalize_space((result or {}).get("text", ""))
        if "kdocs" not in text.lower() and any(
            token in text for token in ("最近", "思考", "内容由 AI 生成", "龙虾")
        ):
            return text
        time.sleep(0.5)
    if debug:
        eprint("Timed out waiting for article text; proceeding with current content.")
    return text


def wait_for_scroll_container(page: DevToolsPage, debug: bool) -> dict[str, Any]:
    last_metrics: dict[str, Any] = {}
    for attempt in range(60):
        metrics = page.eval(js_find_scroll_container()) or {}
        last_metrics = metrics
        scroll_height = int(metrics.get("scrollHeight") or 0)
        client_height = int(metrics.get("clientHeight") or 0)
        if scroll_height > client_height + 200:
            return metrics
        if debug and attempt in {0, 4, 9, 19, 39, 59}:
            eprint(
                "[scroll-container]",
                json.dumps(
                    {
                        "attempt": attempt + 1,
                        "scrollHeight": scroll_height,
                        "clientHeight": client_height,
                        "tagName": metrics.get("tagName"),
                        "className": metrics.get("className"),
                    },
                    ensure_ascii=False,
                ),
            )
        time.sleep(0.5)
    return last_metrics


# ---------------------------------------------------------------------------
# OCR helpers
# ---------------------------------------------------------------------------
def ocr_lines_from_png(png_bytes: bytes, engine: Any) -> list[str]:
    if engine is None:
        return []
    fd, tmp_path = tempfile.mkstemp(prefix="kdocs-shot-", suffix=".png")
    os.close(fd)
    tmp = Path(tmp_path)
    try:
        tmp.write_bytes(png_bytes)
        result, _ = engine(str(tmp))
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
    if not result:
        return []

    def sort_key(item: Any) -> tuple[float, float]:
        box = item[0]
        xs = [float(point[0]) for point in box]
        ys = [float(point[1]) for point in box]
        return (min(ys), min(xs))

    ordered = sorted(result, key=sort_key)
    lines: list[str] = []
    for _, text, score in ordered:
        try:
            score_value = float(score)
        except (TypeError, ValueError):
            continue
        line = normalize_line(text)
        if score_value < 0.65 or is_noise(line):
            continue
        lines.append(line)
    return lines


# ---------------------------------------------------------------------------
# Merge logic
# ---------------------------------------------------------------------------
def merge_ocr_runtime(ocr_lines: list[str], runtime_lines: list[str]) -> list[str]:
    if not ocr_lines:
        return runtime_lines[:]
    if not runtime_lines:
        return ocr_lines[:]

    a = [normalize_line(line) for line in ocr_lines]
    b = [normalize_line(line) for line in runtime_lines]
    matcher = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    merged: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in {"equal", "insert"}:
            merged.extend(runtime_lines[j1:j2])
            continue
        if tag == "delete":
            merged.extend(ocr_lines[i1:i2])
            continue
        # replace
        ocr_chunk = [line for line in ocr_lines[i1:i2] if not is_noise(line)]
        runtime_chunk = [line for line in runtime_lines[j1:j2] if not is_noise(line)]
        if ocr_chunk and len(ocr_chunk) <= 8:
            merged.extend(ocr_chunk)
        merged.extend(runtime_chunk)
    return dedupe_consecutive(merged)


def dedupe_consecutive(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        if out and out[-1] == line:
            continue
        out.append(line)
    return out


def merge_segments(base: list[str], segment: list[str]) -> list[str]:
    if not segment:
        return base
    if not base:
        return segment[:]

    max_overlap = min(len(base), len(segment), 120)
    for size in range(max_overlap, 2, -1):
        if base[-size:] == segment[:size]:
            return base + segment[size:]

    tail_start = max(0, len(base) - 150)
    for idx in range(tail_start, len(base)):
        if base[idx] != segment[0]:
            continue
        size = 0
        while idx + size < len(base) and size < len(segment) and base[idx + size] == segment[size]:
            size += 1
        if size >= 3:
            return base + segment[size:]

    if len(segment) >= 3:
        for idx in range(tail_start, max(tail_start, len(base) - 2)):
            if base[idx : idx + 3] == segment[:3]:
                return base + segment[3:]

    return base + segment


# ---------------------------------------------------------------------------
# Markdown builder
# ---------------------------------------------------------------------------
def build_markdown(title: str, lines: list[str]) -> str:
    clean = dedupe_consecutive(lines)
    while clean and clean[0] == title:
        clean = clean[1:]

    summary_lines: list[str] = []
    body_lines = clean[:]
    if "内容由 AI 生成" in clean:
        start = clean.index("内容由 AI 生成") + 1
        if "对照要点阅读" in clean[start:]:
            end = clean.index("对照要点阅读", start)
            summary_lines = clean[start:end]
            body_lines = clean[end + 1 :]

    parts = [f"# {title}", "", "> 说明：由 `kdocs-extractor` 自动抓取生成，必要时可再做人工校对。", ""]
    if summary_lines:
        parts.append("## AI 摘要")
        parts.append("")
        for line in summary_lines:
            parts.append(f"- {line}")
        parts.append("")

    parts.append("## 正文")
    parts.append("")
    for line in body_lines:
        if line == title:
            continue
        parts.append(line)
        parts.append("")
    return "\n".join(parts).strip() + "\n"


# ---------------------------------------------------------------------------
# Main extraction pipeline
# ---------------------------------------------------------------------------
def extract(
    url: str,
    output: Path | None,
    chrome_bin: str | None,
    profile_name: str | None,
    use_ocr: bool,
    keep_temp: bool,
    debug: bool,
) -> Path:
    profile_name = profile_name or default_profile_name()
    chrome_bin = find_chrome_binary(chrome_bin or os.environ.get("KDOCS_CHROME_BIN"))
    temp_profile_root, profile_name = clone_profile(profile_name, debug)
    port = find_free_port()
    chrome = launch_chrome(chrome_bin, url, temp_profile_root, profile_name, port)

    def cleanup() -> None:
        if chrome.poll() is None:
            try:
                chrome.terminate()
                chrome.wait(timeout=5)
            except Exception:
                try:
                    chrome.kill()
                except Exception:
                    pass
        if not keep_temp:
            shutil.rmtree(temp_profile_root, ignore_errors=True)

    atexit.register(cleanup)

    page = DevToolsPage(port=port, page_url=url, debug=debug)
    page.connect()
    wait_for_article(page, debug)
    metrics = wait_for_scroll_container(page, debug)
    page.eval(js_scroll_to(0))
    time.sleep(0.5)
    if debug:
        eprint("Scroll container:", json.dumps(metrics, ensure_ascii=False))

    initial = page.eval(js_get_visible_text()) or {}
    raw_title = str(initial.get("title") or "KDocs Export").strip()
    title = sanitize_filename(re.sub(r"\.(otl|docx?|wps|txt)$", "", raw_title, flags=re.IGNORECASE))

    if output is None:
        output = Path.cwd() / f"{title}.md"
    else:
        output = output.expanduser().resolve()

    scroll_height = int(metrics.get("scrollHeight") or 0)
    client_height = int(metrics.get("clientHeight") or 0)
    step = max(250, int(client_height * 0.85)) if client_height else 500
    positions = list(range(0, max(scroll_height - client_height, 0) + 1, step))
    if positions[-1] != max(scroll_height - client_height, 0):
        positions.append(max(scroll_height - client_height, 0))

    ocr_engine = RapidOCR() if use_ocr and RapidOCR else None
    merged_lines: list[str] = []

    for idx, position in enumerate(positions):
        page.eval(js_scroll_to(position))
        time.sleep(0.8)
        result = page.eval(js_get_visible_text()) or {}
        runtime_lines = clean_lines(str(result.get("text") or ""))
        if not runtime_lines:
            continue
        if debug:
            eprint(
                f"[segment {idx + 1}/{len(positions)}] pos={position} "
                f"runtime_lines={len(runtime_lines)}"
            )
            eprint("[segment-preview]", " | ".join(runtime_lines[:3]))

        segment_lines = runtime_lines
        if ocr_engine is not None:
            try:
                shot = page.capture_screenshot()
                ocr_lines = ocr_lines_from_png(shot, ocr_engine)
                if ocr_lines:
                    segment_lines = merge_ocr_runtime(ocr_lines, runtime_lines)
            except Exception as exc:
                if debug:
                    eprint("OCR failed on segment", idx + 1, exc)

        merged_lines = merge_segments(merged_lines, segment_lines)

    markdown = build_markdown(title, merged_lines)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(markdown, encoding="utf-8")
    page.close()
    cleanup()
    atexit.unregister(cleanup)
    return output


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract a KDocs (金山文档) share page into Markdown.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
  %(prog)s "https://www.kdocs.cn/l/xxxx"
  %(prog)s "https://www.kdocs.cn/l/xxxx" -o output.md
  %(prog)s "https://www.kdocs.cn/l/xxxx" --ocr --debug
  %(prog)s "https://www.kdocs.cn/l/xxxx" --chrome-bin /usr/bin/chromium-browser

Environment variables:
  KDOCS_CHROME_BIN   Path to Chrome/Chromium binary
""",
    )
    parser.add_argument("url", help="KDocs share link, e.g. https://www.kdocs.cn/l/xxxx")
    parser.add_argument("-o", "--output", type=Path, help="Output Markdown path (default: <title>.md)")
    parser.add_argument("--chrome-bin", help="Chrome or Chromium binary path")
    parser.add_argument(
        "--profile-name",
        help="Chrome profile name, e.g. 'Profile 1' (default: last used profile)",
    )
    parser.add_argument(
        "--ocr",
        action="store_true",
        help="Enable OCR supplements for quote cards and image-like blocks",
    )
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help="Keep temp Chrome profile for debugging",
    )
    parser.add_argument("--debug", action="store_true", help="Print debug information")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    eprint(f"[kdocs_extract] Target URL: {args.url}")
    eprint(f"[kdocs_extract] System: {SYSTEM}")
    try:
        output = extract(
            url=args.url,
            output=args.output,
            chrome_bin=args.chrome_bin,
            profile_name=args.profile_name,
            use_ocr=args.ocr,
            keep_temp=args.keep_temp,
            debug=args.debug,
        )
        eprint(f"[kdocs_extract] ✅ Saved to: {output}")
        print(output)
        return 0
    except SystemExit as exc:
        eprint(f"[kdocs_extract] ❌ {exc}")
        return 1
    except Exception as exc:
        eprint(f"[kdocs_extract] ❌ Unexpected error: {exc}")
        if args.debug:
            import traceback
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
