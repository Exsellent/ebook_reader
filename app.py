"""
ReadAloud - Flask backend (runs locally, on Vercel and on Railway).

Speech:      edge-tts (Microsoft Edge "Read Aloud" neural voices)
Translation: Azure Translator (official, needs a key) and/or the unofficial
             Google web page. Each one has a circuit breaker: after HTTP 429 it
             is left alone for a while instead of being hit again.

Environment variables (all optional):
  AZURE_TRANSLATOR_KEY       subscription key; enables Azure Translator
  AZURE_TRANSLATOR_REGION    region of the resource, e.g. westeurope
                             (empty for a global resource)
  AZURE_TRANSLATOR_ENDPOINT  default https://api.cognitive.microsofttranslator.com
  TRANSLATE_PROVIDERS        order in which providers are tried,
                             default "azure,google" (azure needs the key)
  TRANSLATE_FORCE_IPV4       1 = connect to Google over IPv4 only

Diagnostics:
  GET /api/health                 installed edge-tts, providers, active pauses
  GET /api/health?translate=1     also sends one sentence through each provider
  GET /api/health?probe=1         also runs one tiny speech request
"""

import asyncio
import math
import os
import re
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import OrderedDict
from importlib.metadata import PackageNotFoundError, version as pkg_version

import aiohttp
import edge_tts
import requests
from bs4 import BeautifulSoup
from edge_tts.exceptions import NoAudioReceived
from flask import Flask, Response, jsonify, render_template, request

app = Flask(__name__)
# Vercel itself rejects request bodies above 4.5 MB (HTTP 413); this limit only
# matters when the app runs locally or on Railway.
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024

# ── helpers ──────────────────────────────────────────────────────────────────

def rate_str(value: int) -> str:
    return f"+{value}%" if value >= 0 else f"{value}%"


def pitch_str(value: int) -> str:
    return f"+{value}Hz" if value >= 0 else f"{value}Hz"


def clean_text(text: str) -> str:
    """Normalise whitespace inside a paragraph."""
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def json_error(message: str, code: str, status: int, **extra):
    body = {"error": message, "code": code, **extra}
    resp = jsonify(body)
    resp.status_code = status
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ── EPUB parser ───────────────────────────────────────────────────────────────

def parse_epub(file_bytes: bytes) -> dict:
    """Extract title and paragraphs from an EPUB file (bytes)."""
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        raise RuntimeError("beautifulsoup4 is not installed. Run: pip install beautifulsoup4")

    fd, tmp = tempfile.mkstemp(suffix=".epub")
    try:
        os.write(fd, file_bytes)
        os.close(fd)

        with zipfile.ZipFile(tmp, "r") as z:
            names = z.namelist()

            # --- find OPF manifest via META-INF/container.xml ---
            container_xml = None
            for name in names:
                if name.endswith("container.xml"):
                    container_xml = z.read(name).decode("utf-8", errors="replace")
                    break

            opf_path = None
            if container_xml:
                root = ET.fromstring(container_xml)
                for el in root.iter():
                    if el.tag.endswith("rootfile"):
                        opf_path = el.get("full-path")
                        break

            # --- read spine order from OPF ---
            spine_ids = []
            manifest  = {}
            title     = ""
            if opf_path:
                opf_xml = z.read(opf_path).decode("utf-8", errors="replace")
                opf = ET.fromstring(opf_xml)

                for el in opf.iter("{http://purl.org/dc/elements/1.1/}title"):
                    title = el.text or ""
                    break

                for el in opf.iter():
                    if el.tag.endswith("item"):
                        item_id   = el.get("id", "")
                        item_href = el.get("href", "")
                        media     = el.get("media-type", "")
                        if "html" in media or item_href.endswith((".html", ".xhtml", ".htm")):
                            manifest[item_id] = item_href

                for el in opf.iter():
                    if el.tag.endswith("itemref"):
                        spine_ids.append(el.get("idref", ""))

            opf_dir = os.path.dirname(opf_path) if opf_path else ""

            def full_path(href):
                # handle relative paths like ../Text/chapter1.xhtml
                if opf_dir:
                    base = opf_dir.rstrip("/")
                    joined = base + "/" + href
                    # resolve ../ segments
                    parts = []
                    for seg in joined.split("/"):
                        if seg == "..":
                            if parts:
                                parts.pop()
                        elif seg and seg != ".":
                            parts.append(seg)
                    return "/".join(parts)
                return href

            paragraphs = []
            visited    = set()

            def extract_html(html_bytes):
                soup = BeautifulSoup(html_bytes, "html.parser")
                for tag in soup(["script", "style", "nav", "aside", "figure", "figcaption"]):
                    tag.decompose()
                for el in soup.find_all(["p", "div"]):
                    # skip divs that only contain block children (layout wrappers)
                    if el.name == "div" and el.find(["p", "div"]):
                        continue
                    txt = clean_text(el.get_text(" ", strip=True))
                    if len(txt) > 25:
                        paragraphs.append(txt)

            if spine_ids and manifest:
                for sid in spine_ids:
                    href = manifest.get(sid)
                    if not href:
                        continue
                    fp = full_path(href)
                    if fp in visited:
                        continue
                    visited.add(fp)
                    try:
                        extract_html(z.read(fp))
                    except KeyError:
                        try:
                            extract_html(z.read(href))
                        except KeyError:
                            pass
            else:
                # fallback: all HTML files alphabetically
                for name in sorted(names):
                    if name.endswith((".html", ".xhtml", ".htm")) and name not in visited:
                        visited.add(name)
                        extract_html(z.read(name))

    finally:
        os.unlink(tmp)

    # deduplicate consecutive identical paragraphs
    deduped = []
    for p in paragraphs:
        if not deduped or p != deduped[-1]:
            deduped.append(p)

    return {"title": title, "paragraphs": deduped}


# ── FB2 parser ────────────────────────────────────────────────────────────────

def parse_fb2(file_bytes: bytes) -> dict:
    """Extract title and paragraphs from an FB2 file (bytes)."""
    # Detect encoding from XML declaration
    raw = file_bytes
    encoding = "utf-8"
    m = re.search(rb'encoding=["\']([^"\']+)["\']', raw[:200])
    if m:
        encoding = m.group(1).decode("ascii", errors="replace")

    text = raw.decode(encoding, errors="replace")

    # Strip all namespace declarations so ElementTree tags are plain
    text = re.sub(r'\sxmlns(?::\w+)?="[^"]+"', "", text)
    # Also strip namespace prefixes from tags
    text = re.sub(r'<(/?)[\w]+:([\w\-]+)', r'<\1\2', text)

    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise RuntimeError(f"FB2 parse error: {e}")

    # --- title ---
    title = ""
    for el in root.iter("book-title"):
        t = (el.text or "").strip()
        if t:
            title = t
            break

    # --- collect paragraphs ---
    paragraphs = []

    def node_text(el) -> str:
        parts = []
        if el.text:
            parts.append(el.text)
        for child in el:
            parts.append(node_text(child))
            if child.tail:
                parts.append(child.tail)
        return " ".join(p for p in parts if p)

    for body in root.iter("body"):
        if body.get("name") in ("notes", "footnotes", "comments", "note"):
            continue
        for el in body.iter():
            tag = el.tag.lower()
            if tag == "p":
                txt = clean_text(node_text(el))
                if len(txt) > 15:
                    paragraphs.append(txt)
            elif tag in ("title", "subtitle"):
                txt = clean_text(node_text(el))
                if txt and len(txt) < 300:
                    paragraphs.append(f"\u2014 {txt} \u2014")

    return {"title": title, "paragraphs": paragraphs}


# ── speech (edge-tts) ─────────────────────────────────────────────────────────

# edge-tts splits long text internally. The cap keeps one response well below
# Vercel's 4.5 MB response limit (about 6 KB of MP3 per second of speech).
MAX_TTS_CHARS = 8000
TTS_TIMEOUT_S = 55


def edge_tts_version() -> str:
    try:
        return pkg_version("edge-tts")
    except PackageNotFoundError:
        return "unknown"


async def _synthesize(text: str, voice: str, rate: str, pitch: str) -> bytes:
    """Collect the MP3 in memory: no temp files, nothing to clean up."""
    communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
    audio = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio.extend(chunk["data"])
    return bytes(audio)


def synthesize(text: str, voice: str, rate: str, pitch: str) -> bytes:
    async def _run():
        return await asyncio.wait_for(
            _synthesize(text, voice, rate, pitch), TTS_TIMEOUT_S
        )

    return asyncio.run(_run())


def describe_tts_error(exc: Exception) -> tuple[int, dict]:
    """Turn an exception into (HTTP status, JSON body) the UI can show as is."""
    ver = edge_tts_version()
    if isinstance(exc, aiohttp.ClientResponseError) and exc.status == 403:
        return 502, {
            "error": (
                f"Microsoft rejected the speech request (HTTP 403). edge-tts {ver} "
                "is installed; if it is outdated, run `pip install -U edge-tts` "
                "(or raise the edge-tts line in requirements.txt) and redeploy."
            ),
            "code": "tts_forbidden",
            "edge_tts": ver,
        }
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return 504, {
            "error": "The speech service did not answer in time. Try again.",
            "code": "tts_timeout",
            "edge_tts": ver,
        }
    if isinstance(exc, NoAudioReceived):
        return 502, {
            "error": f"The speech service returned no audio: {exc}",
            "code": "tts_no_audio",
            "edge_tts": ver,
        }
    return 502, {
        "error": f"{type(exc).__name__}: {exc}",
        "code": "tts_failed",
        "edge_tts": ver,
    }


_voices_cache = {"at": 0.0, "data": None}
VOICES_TTL_S = 6 * 3600


def load_voices() -> dict:
    now = time.time()
    if _voices_cache["data"] is not None and now - _voices_cache["at"] < VOICES_TTL_S:
        return _voices_cache["data"]

    voices = asyncio.run(edge_tts.list_voices())
    grouped: dict[str, list] = {}
    for v in sorted(voices, key=lambda x: x["Locale"]):
        grouped.setdefault(v["Locale"], []).append({
            "name":    v["ShortName"],
            "display": v["FriendlyName"],
            "gender":  v["Gender"],
            "locale":  v["Locale"],
        })
    _voices_cache.update(at=now, data=grouped)
    return grouped


# ── translation ───────────────────────────────────────────────────────────────
#
# Google: unofficial endpoints (no key). Prefer the gtx JSON API
#         (translate.googleapis.com) — the old /m page is frequently 429.
# Azure:  the official Azure Translator API (key required, free tier F0).
#
# Each provider sits behind a circuit breaker: after an HTTP 429 it is not
# called again until a cool-down has passed. Requests that cannot succeed are
# not sent, and the block does not get longer because of them.

TRANSLATE_CHUNK = 4500      # characters per request
HTTP_TIMEOUT = (5, 12)      # (connect, read) seconds: never wait forever
GOOGLE_GTX_URL = "https://translate.googleapis.com/translate_a/single"
GOOGLE_M_URL = "https://translate.google.com/m"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36")
_LANG_RE = re.compile(r"^(auto|[A-Za-z]{2,3}(-[A-Za-z]{2,4})?)$")
_AZURE_CODES = {"zh-CN": "zh-Hans", "zh-TW": "zh-Hant"}

_tr_cache: "OrderedDict[tuple, str]" = OrderedDict()
_tr_cache_lock = threading.Lock()
_TR_CACHE_MAX = 2000


class TranslateError(Exception):
    def __init__(self, message: str, code: str, status: int = 502,
                 retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retry_after = retry_after


def _exc_summary(exc: Exception) -> str:
    """Root cause of a requests error in one short line (proxy, DNS, timeout ...)."""
    reason = exc
    for _ in range(4):
        nxt = getattr(reason, "reason", None)
        if nxt is None and reason.args and isinstance(reason.args[0], Exception):
            nxt = reason.args[0]
        if nxt is None:
            break
        reason = nxt
    text = re.sub(r"<[^>]*object at 0x[0-9A-Fa-f]+>:?\s*", "", str(reason))
    return f"{type(reason).__name__}: {' '.join(text.split())[:140]}"


def _retry_after_header(headers) -> int | None:
    try:
        return max(1, min(int(float(headers.get("Retry-After"))), 600))
    except (TypeError, ValueError):
        return None


class _IPv4Adapter(requests.adapters.HTTPAdapter):
    """Binds outgoing connections to an IPv4 address, which forces IPv4."""

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["source_address"] = ("0.0.0.0", 0)
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


def make_session(force_ipv4: bool = False) -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": BROWSER_UA,
                            "Accept-Language": "en-US,en;q=0.9"})
    if force_ipv4:
        session.mount("https://", _IPv4Adapter())
        session.mount("http://", _IPv4Adapter())
    return session


_session: requests.Session | None = None


def _http() -> requests.Session:
    global _session
    if _session is None:
        force = os.environ.get("TRANSLATE_FORCE_IPV4", "").strip().lower()
        _session = make_session(force in ("1", "true", "yes", "on"))
    return _session


def _parse_gtx(data) -> str | None:
    """Extract translation from translate.googleapis.com (client=gtx) JSON."""
    try:
        return "".join(seg[0] for seg in data[0] if seg and seg[0]) or None
    except (TypeError, IndexError, KeyError):
        return None


def _google_translate_gtx(text: str, source: str, target: str) -> str:
    """Primary path: JSON endpoint that still works when /m is rate-limited."""
    try:
        r = _http().get(
            GOOGLE_GTX_URL,
            params={"client": "gtx", "sl": source, "tl": target, "dt": "t", "q": text},
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise TranslateError(
            f"Google Translate (gtx) is unreachable ({_exc_summary(exc)}).",
            "translate_failed", 502) from None

    if r.status_code == 429:
        raise TranslateError(
            "Google Translate (gtx) answered HTTP 429 (too many requests).",
            "rate_limited", 429, retry_after=_retry_after_header(r.headers))
    if r.status_code != 200:
        raise TranslateError(
            f"Google Translate (gtx) answered HTTP {r.status_code}.",
            "translate_failed", 502)

    try:
        data = r.json()
    except ValueError:
        raise TranslateError(
            "Google Translate (gtx) returned non-JSON response.",
            "translate_failed", 502)

    translated = _parse_gtx(data)
    if translated is None:
        raise TranslateError(
            "Google Translate (gtx) returned a response without a translation.",
            "translate_failed", 502)
    return translated or text


def _google_translate_m(text: str, source: str, target: str) -> str:
    """Fallback: scrape the mobile page (often blocked with HTTP 429)."""
    try:
        r = _http().get(
            GOOGLE_M_URL,
            params={"sl": source, "tl": target, "q": text},
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise TranslateError(
            f"Google Translate (/m) is unreachable ({_exc_summary(exc)}).",
            "translate_failed", 502) from None

    if r.status_code == 429:
        raise TranslateError(
            "Google Translate (/m) answered HTTP 429 (too many requests).",
            "rate_limited", 429, retry_after=_retry_after_header(r.headers))
    if r.status_code != 200:
        raise TranslateError(
            f"Google Translate (/m) answered HTTP {r.status_code}.",
            "translate_failed", 502)

    soup = BeautifulSoup(r.text, "html.parser")
    node = soup.find("div", {"class": "result-container"}) or soup.find("div", {"class": "t0"})
    if node is None:
        if "unusual traffic" in r.text.lower():
            raise TranslateError(
                "Google Translate asked for a CAPTCHA (unusual traffic).",
                "rate_limited", 429)
        raise TranslateError(
            "Google Translate (/m) returned a page without a translation.",
            "translate_failed", 502)
    return node.get_text(strip=True) or text


def _google_translate(text: str, source: str, target: str) -> str:
    """Try gtx first (works when /m is blocked), fall back to /m only if gtx fails soft."""
    try:
        return _google_translate_gtx(text, source, target)
    except TranslateError as primary:
        # If gtx is rate-limited, do not bother with /m (it is usually blocked too).
        if primary.code == "rate_limited":
            raise
        try:
            return _google_translate_m(text, source, target)
        except TranslateError:
            raise primary from None


def _azure_translate(text: str, source: str, target: str) -> str:
    endpoint = os.environ.get(
        "AZURE_TRANSLATOR_ENDPOINT", "https://api.cognitive.microsofttranslator.com"
    ).rstrip("/")
    params = {"api-version": "3.0", "to": _AZURE_CODES.get(target, target)}
    if source != "auto":
        params["from"] = _AZURE_CODES.get(source, source)
    headers = {
        "Ocp-Apim-Subscription-Key": os.environ["AZURE_TRANSLATOR_KEY"],
        "Content-Type": "application/json; charset=UTF-8",
    }
    region = os.environ.get("AZURE_TRANSLATOR_REGION", "").strip()
    if region:
        headers["Ocp-Apim-Subscription-Region"] = region

    try:
        r = requests.post(f"{endpoint}/translate", params=params, headers=headers,
                          json=[{"Text": text}], timeout=HTTP_TIMEOUT)
    except requests.RequestException as exc:
        raise TranslateError(
            f"Azure Translator is unreachable ({_exc_summary(exc)}).",
            "translate_failed", 502) from None

    if r.status_code == 429:
        raise TranslateError("Azure Translator answered HTTP 429 (rate limit).",
                             "rate_limited", 429, retry_after=_retry_after_header(r.headers))
    if r.status_code in (401, 403):
        raise TranslateError(
            "Azure Translator rejected the request: wrong key or region, or the "
            "monthly free quota is used up.", "translate_auth", 502)
    if not r.ok:
        raise TranslateError(f"Azure Translator answered HTTP {r.status_code}.",
                             "translate_failed", 502)
    try:
        return r.json()[0]["translations"][0]["text"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise TranslateError("Unexpected response from Azure Translator.",
                             "translate_failed", 502) from None


class Breaker:
    """Circuit breaker for one provider.

    The lock is held for the whole request on purpose. If it only guarded the
    state, several concurrent requests would all pass the check before the
    first one fails and would all reach the provider. The request has a
    timeout, so the lock is never held for long.
    """

    def __init__(self, name: str, base_cooldown: int = 45, max_cooldown: int = 300):
        self.name = name
        self.base = base_cooldown
        self.max = max_cooldown
        self.lock = threading.Lock()
        self.blocked_until = 0.0      # time.monotonic() value
        self.strikes = 0              # consecutive HTTP 429 answers

    def remaining(self) -> int:
        return max(0, math.ceil(self.blocked_until - time.monotonic()))

    def run(self, fn, *args):
        with self.lock:
            wait = self.remaining()
            if wait:
                raise TranslateError(
                    f"{self.name} is paused after HTTP 429. Retry in {wait} s.",
                    "rate_limited", 429, retry_after=wait)
            try:
                result = fn(*args)
            except TranslateError as exc:
                if exc.code != "rate_limited":
                    raise
                self.strikes += 1
                # The provider's own Retry-After wins; otherwise 45 s, 90 s, 180 s, 300 s.
                cooldown = exc.retry_after or min(self.max, self.base * 2 ** (self.strikes - 1))
                self.blocked_until = time.monotonic() + cooldown
                raise TranslateError(f"{exc} Paused for {cooldown} s.", "rate_limited",
                                     429, retry_after=cooldown) from None
            self.strikes = 0
            return result


PROVIDERS = {"azure": _azure_translate, "google": _google_translate}
BREAKERS = {"azure": Breaker("Azure Translator"), "google": Breaker("Google Translate")}


def provider_names() -> list[str]:
    """Providers in the order they are tried (TRANSLATE_PROVIDERS, default 'azure,google')."""
    names: list[str] = []
    for raw in os.environ.get("TRANSLATE_PROVIDERS", "azure,google").split(","):
        name = raw.strip().lower()
        if name not in PROVIDERS or name in names:
            continue
        if name == "azure" and not os.environ.get("AZURE_TRANSLATOR_KEY"):
            continue
        names.append(name)
    return names or ["google"]


def split_for_translation(text: str, limit: int = TRANSLATE_CHUNK) -> list[str]:
    """Split at sentence boundaries into pieces of at most `limit` characters."""
    pieces: list[str] = []
    buf = ""
    for sentence in re.split(r"(?<=[.!?\u2026])\s+", text):
        while len(sentence) > limit:  # no punctuation at all: cut hard
            if buf:
                pieces.append(buf)
                buf = ""
            pieces.append(sentence[:limit])
            sentence = sentence[limit:]
        if buf and len(buf) + 1 + len(sentence) > limit:
            pieces.append(buf)
            buf = sentence
        else:
            buf = f"{buf} {sentence}" if buf else sentence
    if buf:
        pieces.append(buf)
    return pieces


def _translate_with(name: str, text: str, source: str, target: str) -> str:
    pieces = [text] if len(text) <= TRANSLATE_CHUNK else split_for_translation(text)
    return " ".join(PROVIDERS[name](p, source, target) for p in pieces).strip()


def _combine_failures(failures: list[TranslateError]) -> TranslateError:
    message = " ".join(str(f) for f in failures)
    if all(f.code == "rate_limited" for f in failures):
        if "azure" not in provider_names():
            message += (" Setting AZURE_TRANSLATOR_KEY switches translation to "
                        "Azure Translator, which does not depend on Google.")
        waits = [f.retry_after for f in failures if f.retry_after]
        return TranslateError(message, "rate_limited", 429,
                              retry_after=min(waits) if waits else None)
    code = next((f.code for f in failures if f.code != "rate_limited"), "translate_failed")
    return TranslateError(message, code, 502)


def translate_text(text: str, source: str, target: str) -> tuple[str, str, bool]:
    """Return (translation, provider that produced it, served_from_cache)."""
    key = (source, target, text)
    with _tr_cache_lock:
        hit = _tr_cache.get(key)
        if hit is not None:
            _tr_cache.move_to_end(key)
            return hit[0], hit[1], True

    failures: list[TranslateError] = []
    for name in provider_names():
        try:
            translated = BREAKERS[name].run(_translate_with, name, text, source, target)
        except TranslateError as exc:
            failures.append(exc)
            continue
        with _tr_cache_lock:
            _tr_cache[key] = (translated, name)
            while len(_tr_cache) > _TR_CACHE_MAX:
                _tr_cache.popitem(last=False)
        return translated, name, False
    raise _combine_failures(failures)


def probe_translators(sample: str = "Hello, how are you today?", target: str = "ru") -> dict:
    """Send one short sentence through every configured provider (breakers apply)."""
    report = {}
    for name in provider_names():
        started = time.time()
        try:
            text = BREAKERS[name].run(PROVIDERS[name], sample, "auto", target)
            report[name] = {"ok": True, "seconds": round(time.time() - started, 2),
                            "sample": text}
        except TranslateError as exc:
            report[name] = {"ok": False, "code": exc.code, "error": str(exc),
                            "retry_after": exc.retry_after}
        except Exception as exc:
            report[name] = {"ok": False, "code": "internal",
                            "error": f"{type(exc).__name__}: {exc}"}
    return report


# ── routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/health")
def health():
    info = {
        "ok": True,
        "edge_tts": edge_tts_version(),
        "python": sys.version.split()[0],
        "translate_providers": provider_names(),
        "translate_paused_s": {n: BREAKERS[n].remaining() for n in provider_names()
                               if BREAKERS[n].remaining()},
    }
    if request.args.get("translate"):
        info["translate_probe"] = probe_translators()
    if request.args.get("probe"):
        started = time.time()
        try:
            audio = synthesize("Hello.", "en-US-AriaNeural", "+0%", "+0Hz")
            info["tts_probe"] = {"ok": True, "bytes": len(audio),
                                 "seconds": round(time.time() - started, 2)}
        except Exception as exc:
            _, body = describe_tts_error(exc)
            info["ok"] = False
            info["tts_probe"] = {"ok": False, **body}
            resp = jsonify(info)
            resp.status_code = 502
            resp.headers["Cache-Control"] = "no-store"
            return resp
    resp = jsonify(info)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/voices")
def get_voices():
    try:
        grouped = load_voices()
    except Exception as exc:
        status, body = describe_tts_error(exc)
        return json_error(body["error"], body["code"], status)
    resp = jsonify(grouped)
    # The voice list barely changes: let the browser and Vercel's CDN keep it.
    resp.headers["Cache-Control"] = "public, max-age=3600, s-maxage=86400"
    return resp


@app.route("/api/upload", methods=["POST"])
def upload():
    """Parse EPUB or FB2 and return {title, paragraphs}."""
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    f     = request.files["file"]
    fname = (f.filename or "").lower()
    data  = f.read()

    try:
        if fname.endswith(".epub"):
            result = parse_epub(data)
        elif fname.endswith(".fb2"):
            result = parse_fb2(data)
        else:
            return jsonify({"error": "Unsupported format. Please use .epub or .fb2"}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    if not result["paragraphs"]:
        return jsonify({"error": "No readable text found in the file."}), 400

    return jsonify(result)


@app.route("/api/tts", methods=["POST"])
def tts():
    data  = request.get_json(silent=True) or {}
    text  = (data.get("text") or "").strip()
    voice = data.get("voice") or "en-US-AriaNeural"
    try:
        rate  = rate_str(int(data.get("rate", 0)))
        pitch = pitch_str(int(data.get("pitch", 0)))
    except (TypeError, ValueError):
        return json_error("rate and pitch must be integers", "bad_request", 400)

    if not text:
        return json_error("No text", "bad_request", 400)
    if len(text) > MAX_TTS_CHARS:
        return json_error(
            f"Paragraph is too long for speech ({len(text)} > {MAX_TTS_CHARS} characters)",
            "too_long", 400)

    try:
        audio = synthesize(text, voice, rate, pitch)
    except Exception as exc:
        status, body = describe_tts_error(exc)
        return json_error(body.pop("error"), body.pop("code"), status, **body)

    return Response(audio, mimetype="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.route("/api/translate", methods=["POST"])
def translate():
    data   = request.get_json(silent=True) or {}
    text   = (data.get("text") or "").strip()
    source = data.get("source") or "auto"
    target = data.get("target") or "ru"

    if not text:
        return jsonify({"translated": "", "provider": provider_names()[0]})
    if not (isinstance(source, str) and isinstance(target, str)
            and _LANG_RE.match(source) and _LANG_RE.match(target)):
        return json_error("Invalid language code", "bad_request", 400)

    try:
        translated, provider, cached = translate_text(text, source, target)
    except TranslateError as exc:
        extra = {"retry_after": exc.retry_after} if exc.retry_after else {}
        resp = json_error(str(exc), exc.code, exc.status, **extra)
        if exc.retry_after:
            resp.headers["Retry-After"] = str(exc.retry_after)
        return resp

    return jsonify({"translated": translated, "provider": provider, "cached": cached})


# ── entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import webbrowser

    def _open():
        time.sleep(1.5)
        webbrowser.open("http://localhost:5000")

    threading.Thread(target=_open, daemon=True).start()
    print("\n\U0001F50A  ReadAloud starting \u2192 http://localhost:5000\n")
    app.run(debug=False, port=5000, host="0.0.0.0")
