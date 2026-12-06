import os
import re
import json
import html
import time
import hashlib
import logging
import requests
import feedparser

from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import (
    urlsplit, urlunsplit, urljoin, parse_qsl, urlencode
)
from html.parser import HTMLParser
from difflib import SequenceMatcher
from calendar import timegm


# =========================================================
# KONFIGURASI
# =========================================================

# =========================================================
# KONFIGURASI DIREKTORI DAN FILE
# =========================================================

BASE_DIR = os.path.dirname(
    os.path.dirname(
        os.path.abspath(__file__)
    )
)

# File sumber RSS dan kategori
SOURCES_FILE = os.path.join(
    BASE_DIR,
    "aggregator",
    "sources.json"
)

CATEGORIES_FILE = os.path.join(
    BASE_DIR,
    "aggregator",
    "categories.json"
)

# Direktori data
DATA_DIR = os.path.join(
    BASE_DIR,
    "data"
)

os.makedirs(
    DATA_DIR,
    exist_ok=True
)

# File berita lama untuk migrasi
LEGACY_OUTPUT_FILE = os.path.join(
    DATA_DIR,
    "news.json"
)

# File berita Indonesia
OUTPUT_FILE_ID = os.path.join(
    DATA_DIR,
    "news_id.json"
)

# File berita Inggris
OUTPUT_FILE_EN = os.path.join(
    DATA_DIR,
    "news_en.json"
)

# Cache terjemahan
TRANSLATION_CACHE_FILE = os.path.join(
    DATA_DIR,
    "translation_cache.json"
)

MAX_ARTICLES = 500
MAX_AGE_DAYS = 7

TIMEOUT = 25
IMAGE_TIMEOUT = 12

DUPLICATE_TIME_WINDOW_HOURS = 72
TITLE_SIMILARITY_THRESHOLD = 0.82
DESCRIPTION_SIMILARITY_THRESHOLD = 0.48

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.environ.get("GROQ_MODEL", "").strip()

PREFERRED_GROQ_MODELS = [
    GROQ_MODEL,
    "qwen/qwen3.8-27b",
    "allam-2-7b",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
]

EXCLUDED_MODEL_KEYWORDS = (
    "whisper", "guard", "tts", "orpheus", "safeguard"
)

GROQ_SLEEP_SECONDS = 2.0

ACTIVE_GROQ_MODEL = None
GROQ_LIMIT_HIT = False
GROQ_SUCCESS_COUNT = 0
ARGOS_SUCCESS_COUNT = 0

ARGOS_MODELS = {}
ARGOS_FAILED_PAIRS = set()
ARGOS_INDEX_UPDATED = False

TRANSLATION_CACHE = None
TRANSLATION_CACHE_DIRTY = False

RSS_HEADERS = {
    "User-Agent": (
        "KabarUmmahNewsBot/2.0 "
        "(+https://github.com/sscorpfam/kabar-ummah)"
    ),
    "Accept": (
        "application/rss+xml, application/atom+xml, "
        "application/xml, text/xml, */*"
    )
}

PAGE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7"
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


# =========================================================
# JSON
# =========================================================

def load_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as file:
            return json.load(file)

    except FileNotFoundError:
        logging.warning("File belum ditemukan: %s", path)
        return default

    except Exception as error:
        logging.error("Gagal membaca %s: %s", path, error)
        return default


def save_json(path, data):
    directory = os.path.dirname(path)

    if directory:
        os.makedirs(directory, exist_ok=True)

    temp_path = path + ".tmp"

    with open(temp_path, "w", encoding="utf-8") as file:
        json.dump(
            data,
            file,
            ensure_ascii=False,
            indent=2
        )

    os.replace(temp_path, path)


# =========================================================
# TEKS DAN URL
# =========================================================

def clean_text(value):
    value = html.unescape(str(value or ""))
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def normalize_text(value):
    value = clean_text(value).lower()
    value = re.sub(
        r"[^\w\s]",
        " ",
        value,
        flags=re.UNICODE
    )
    return re.sub(r"\s+", " ", value).strip()


def valid_http_url(url):
    if not url:
        return False

    try:
        parts = urlsplit(str(url).strip())

        return (
            parts.scheme.lower() in ("http", "https")
            and bool(parts.netloc)
        )

    except Exception:
        return False


def normalize_url(url):
    if not valid_http_url(url):
        return ""

    parts = urlsplit(str(url).strip())

    tracking_names = {
        "fbclid", "gclid", "dclid",
        "mc_cid", "mc_eid",
        "ref_src", "traffic_source"
    }

    query_items = []

    for key, value in parse_qsl(
        parts.query,
        keep_blank_values=True
    ):
        lower = key.lower()

        if lower.startswith("utm_"):
            continue

        if lower in tracking_names:
            continue

        query_items.append((key, value))

    return urlunsplit((
        parts.scheme.lower(),
        parts.netloc.lower(),
        parts.path.rstrip("/"),
        urlencode(sorted(query_items), doseq=True),
        ""
    ))


def generate_id(url):
    return hashlib.sha256(
        url.encode("utf-8")
    ).hexdigest()[:16]


# =========================================================
# TANGGAL
# =========================================================

def get_published_date(entry):
    parsed = (
        entry.get("published_parsed")
        or entry.get("updated_parsed")
    )

    if parsed:
        try:
            return datetime.fromtimestamp(
                timegm(parsed),
                timezone.utc
            ).isoformat()

        except Exception:
            pass

    for field in (
        "published", "updated", "pubDate", "date"
    ):
        value = entry.get(field)

        if not value:
            continue

        try:
            date = parsedate_to_datetime(value)

            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)

            return date.astimezone(timezone.utc).isoformat()

        except Exception:
            try:
                date = datetime.fromisoformat(
                    str(value).replace("Z", "+00:00")
                )

                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)

                return date.astimezone(timezone.utc).isoformat()

            except Exception:
                continue

    return datetime.now(timezone.utc).isoformat()


def get_article_datetime(article):
    value = article.get("publishedAt", "")

    if not value:
        return None

    try:
        date = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)

        return date.astimezone(timezone.utc)

    except (ValueError, TypeError):
        return None


# =========================================================
# RSS PARSER
# =========================================================

def parse_rss_safely(content, response_encoding=None):
    feed = feedparser.parse(content)

    if feed.entries and not feed.bozo:
        return feed

    encodings = []

    if response_encoding:
        encodings.append(response_encoding)

    encodings.extend(["utf-8", "latin-1"])

    for encoding in dict.fromkeys(encodings):
        try:
            text = content.decode(
                encoding,
                errors="replace"
            )

            text = re.sub(
                r"[\x00-\x08\x0B\x0C\x0E-\x1F]",
                "",
                text
            )

            text = re.sub(
                r'(<\?xml[^>]*encoding\s*=\s*)["\'][^"\']+["\']',
                r'\1"UTF-8"',
                text,
                count=1,
                flags=re.IGNORECASE
            )

            repaired = feedparser.parse(
                text.encode("utf-8")
            )

            if repaired.entries:
                logging.info(
                    "RSS berhasil dibaca setelah perbaikan XML."
                )
                return repaired

        except Exception as error:
            logging.debug(
                "Perbaikan RSS (%s) gagal: %s",
                encoding,
                error
            )

    return feed


# =========================================================
# CACHE TERJEMAHAN
# =========================================================

def load_translation_cache():
    global TRANSLATION_CACHE

    if TRANSLATION_CACHE is None:
        data = load_json(
            TRANSLATION_CACHE_FILE,
            default={}
        )

        TRANSLATION_CACHE = (
            data if isinstance(data, dict) else {}
        )

        logging.info(
            "Cache terjemahan dimuat: %d entri",
            len(TRANSLATION_CACHE)
        )

    return TRANSLATION_CACHE


def save_translation_cache():
    global TRANSLATION_CACHE_DIRTY

    if TRANSLATION_CACHE is None:
        return

    try:
        save_json(
            TRANSLATION_CACHE_FILE,
            TRANSLATION_CACHE
        )

        TRANSLATION_CACHE_DIRTY = False

        logging.info(
            "Cache terjemahan tersimpan: %d entri",
            len(TRANSLATION_CACHE)
        )

    except Exception as error:
        logging.error(
            "Gagal menyimpan cache terjemahan: %s",
            error
        )


def get_translation_cache_key(text, source, target):
    raw = (
        f"{source}|{target}|{str(text).strip()}"
    )

    return hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()


# =========================================================
# GROQ: DETEKSI MODEL YANG TERSEDIA
# =========================================================

def get_available_groq_models():
    if not GROQ_API_KEY:
        logging.warning(
            "GROQ_API_KEY belum tersedia. Groq dilewati."
        )
        return []

    try:
        response = requests.get(
            GROQ_MODELS_URL,
            headers={
                "Authorization": f"Bearer {GROQ_API_KEY}"
            },
            timeout=TIMEOUT
        )

        response.raise_for_status()

        data = response.json()

        available = []

        for item in data.get("data", []):
            model_id = str(
                item.get("id", "")
            ).strip()

            if not model_id:
                continue

            if any(
                keyword in model_id.lower()
                for keyword in EXCLUDED_MODEL_KEYWORDS
            ):
                continue

            available.append(model_id)

        ordered = []

        for preferred in PREFERRED_GROQ_MODELS:
            if preferred and preferred in available:
                if preferred not in ordered:
                    ordered.append(preferred)

        for model in available:
            if model not in ordered:
                ordered.append(model)

        logging.info(
            "Model Groq tersedia: %d",
            len(ordered)
        )

        return ordered

    except Exception as error:
        logging.error(
            "Gagal mengambil daftar model Groq: %s",
            error
        )
        return []


def initialize_groq():
    global ACTIVE_GROQ_MODEL

    if ACTIVE_GROQ_MODEL:
        return ACTIVE_GROQ_MODEL

    if GROQ_LIMIT_HIT:
        return None

    models = get_available_groq_models()

    if not models:
        return None

    ACTIVE_GROQ_MODEL = models[0]

    logging.info(
        "Model Groq aktif: %s",
        ACTIVE_GROQ_MODEL
    )

    return ACTIVE_GROQ_MODEL


# =========================================================
# GROQ: PENERJEMAHAN
# =========================================================

def is_groq_limit_error(response, error_text=""):
    text = str(error_text or "").lower()

    if response is not None:
        if response.status_code == 429:
            return True

        if response.status_code in (402, 403):
            if any(
                word in text
                for word in (
                    "quota",
                    "billing",
                    "limit",
                    "credits",
                    "rate"
                )
            ):
                return True

    return any(
        word in text
        for word in (
            "rate_limit",
            "rate limit",
            "tokens per day",
            "requests per minute",
            "quota exceeded",
            "billing limit",
            "insufficient_quota"
        )
    )


def groq_translate(text, source_language, target_language):
    global GROQ_LIMIT_HIT
    global GROQ_SUCCESS_COUNT

    original = str(text or "").strip()

    if not original:
        return ""

    if GROQ_LIMIT_HIT:
        return None

    model = initialize_groq()

    if not model:
        return None

    source_name = (
        "English"
        if source_language == "en"
        else "Indonesian"
    )

    target_name = (
        "Indonesian"
        if target_language == "id"
        else "English"
    )

    prompt = (
        f"Translate the following news text from "
        f"{source_name} into {target_name}. "
        f"Preserve names, places, dates, numbers, "
        f"religious terms, and factual meaning. "
        f"Do not summarize. Do not add explanations. "
        f"Return only the translated text.\n\n"
        f"TEXT:\n{original}"
    )

    try:
        response = requests.post(
            GROQ_CHAT_URL,
            headers={
                "Authorization": f"Bearer {GROQ_API_KEY}",
                "Content-Type": "application/json"
            },
            json={
                "model": model,
                "messages": [
                    {
                        "role": "user",
                        "content": prompt
                    }
                ],
                "temperature": 0.1
            },
            timeout=TIMEOUT
        )

        if response.status_code != 200:
            error_text = response.text[:2000]

            if is_groq_limit_error(
                response,
                error_text
            ):
                GROQ_LIMIT_HIT = True

                logging.warning(
                    "Batas Groq tercapai. "
                    "Semua penerjemahan selanjutnya "
                    "dialihkan ke Argos."
                )

                return None

            logging.error(
                "Groq gagal (%s): %s",
                response.status_code,
                error_text
            )

            return None

        data = response.json()

        translated = (
            data.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
        )

        translated = str(
            translated or ""
        ).strip()

        if not translated:
            return None

        GROQ_SUCCESS_COUNT += 1

        time.sleep(GROQ_SLEEP_SECONDS)

        return translated

    except requests.RequestException as error:
        logging.warning(
            "Koneksi Groq gagal: %s",
            error
        )
        return None

    except Exception as error:
        logging.exception(
            "Kesalahan penerjemahan Groq: %s",
            error
        )
        return None


# =========================================================
# ARGOS: MODEL BAHASA
# =========================================================

def initialize_argos_pair(source_code, target_code):
    global ARGOS_INDEX_UPDATED

    pair = (
        source_code,
        target_code
    )

    if pair in ARGOS_MODELS:
        return ARGOS_MODELS[pair]

    if pair in ARGOS_FAILED_PAIRS:
        return None

    try:
        import argostranslate.package
        import argostranslate.translate

        def find_translation():
            languages = (
                argostranslate.translate
                .get_installed_languages()
            )

            source = next(
                (
                    language
                    for language in languages
                    if language.code == source_code
                ),
                None
            )

            target = next(
                (
                    language
                    for language in languages
                    if language.code == target_code
                ),
                None
            )

            if not source or not target:
                return None

            return source.get_translation(target)

        translation = find_translation()

        if translation is None:
            if not ARGOS_INDEX_UPDATED:
                logging.info(
                    "Memperbarui indeks model Argos..."
                )

                argostranslate.package.update_package_index()
                ARGOS_INDEX_UPDATED = True

            packages = (
                argostranslate.package
                .get_available_packages()
            )

            package = next(
                (
                    item
                    for item in packages
                    if item.from_code == source_code
                    and item.to_code == target_code
                ),
                None
            )

            if package is None:
                raise RuntimeError(
                    f"Model Argos {source_code}-{target_code} "
                    f"tidak ditemukan."
                )

            logging.info(
                "Mengunduh model Argos %s-%s...",
                source_code,
                target_code
            )

            download_path = package.download()

            if not download_path:
                raise RuntimeError(
                    "Unduhan model Argos kosong."
                )

            argostranslate.package.install_from_path(
                download_path
            )

            translation = find_translation()

        if (
            translation is None
            or not callable(
                getattr(translation, "translate", None)
            )
        ):
            raise RuntimeError(
                "Model Argos tidak dapat digunakan."
            )

        ARGOS_MODELS[pair] = translation

        logging.info(
            "Argos siap: %s -> %s",
            source_code,
            target_code
        )

        return translation

    except Exception as error:
        ARGOS_FAILED_PAIRS.add(pair)

        logging.error(
            "Argos %s-%s tidak tersedia: %s",
            source_code,
            target_code,
            error
        )

        return None


def argos_translate(text, source_language, target_language):
    global ARGOS_SUCCESS_COUNT

    original = str(text or "").strip()

    if not original:
        return ""

    translation = initialize_argos_pair(
        source_language,
        target_language
    )

    if translation is None:
        return None

    try:
        result = str(
            translation.translate(original) or ""
        ).strip()

        if not result:
            return None

        ARGOS_SUCCESS_COUNT += 1

        return result

    except Exception as error:
        logging.error(
            "Argos gagal menerjemahkan: %s",
            error
        )

        return None


# =========================================================
# MESIN TERJEMAHAN UTAMA
# GROQ TERLEBIH DAHULU, ARGOS SEBAGAI CADANGAN
# =========================================================

def translate_text(text, source_language, target_language):
    global TRANSLATION_CACHE_DIRTY

    original = str(text or "").strip()

    if not original:
        return ""

    source_language = str(
        source_language or ""
    ).lower().strip()

    target_language = str(
        target_language or ""
    ).lower().strip()

    if source_language == target_language:
        return original

    cache = load_translation_cache()

    key = get_translation_cache_key(
        original,
        source_language,
        target_language
    )

    cached = cache.get(key)

    if isinstance(cached, str) and cached.strip():
        return cached.strip()

    translated = None

    # Groq menjadi mesin utama.
    if not GROQ_LIMIT_HIT:
        translated = groq_translate(
            original,
            source_language,
            target_language
        )

    # Argos digunakan jika Groq gagal, tidak tersedia,
    # atau batas penggunaan Groq telah tercapai.
    if not translated:
        translated = argos_translate(
            original,
            source_language,
            target_language
        )

    if not translated:
        return original

    cache[key] = translated
    TRANSLATION_CACHE_DIRTY = True

    return translated


# =========================================================
# TERJEMAHAN ARTIKEL
# =========================================================

def translate_article(title, description, language):
    original_title = str(
        title or ""
    ).strip()

    original_description = str(
        description or ""
    ).strip()

    language = str(
        language or "id"
    ).lower().strip()

    if language in ("en", "eng", "english"):
        source_language = "en"

    elif language in ("id", "ind", "indonesian"):
        source_language = "id"

    else:
        # Bahasa selain Inggris/Indonesia tidak dipaksa
        # diterjemahkan dengan pasangan bahasa yang salah.
        return {
            "title": original_title,
            "description": original_description,
            "originalTitle": original_title,
            "originalDescription": original_description,
            "originalLanguage": language,
            "translationStatus": "not_supported",
            "translated": False
        }

    target_language = (
        "id" if source_language == "en" else "en"
    )

    translated_title = translate_text(
        original_title,
        source_language,
        target_language
    )

    translated_description = (
        translate_text(
            original_description,
            source_language,
            target_language
        )
        if original_description
        else ""
    )

    title_ok = (
        bool(translated_title)
        and translated_title != original_title
    )

    description_ok = (
        not original_description
        or (
            bool(translated_description)
            and translated_description != original_description
        )
    )

    if title_ok and description_ok:
        status = "success"

    elif title_ok or description_ok:
        status = "partial"

    else:
        status = "failed"

    return {
        "title": translated_title or original_title,
        "description": (
            translated_description
            or original_description
        ),
        "originalTitle": original_title,
        "originalDescription": original_description,
        "originalLanguage": source_language,
        "translationStatus": status,
        "translated": status == "success"
    }

    # =========================================================
# EKSTRAK GAMBAR DARI RSS, HTML, DAN JSON-LD
# =========================================================

class ImageHTMLParser(HTMLParser):

    def __init__(self):
        super().__init__()

        self.images = []
        self.jsonld_scripts = []
        self.inside_jsonld = False
        self.script_data = []

    def add_srcset(self, srcset):
        candidates = []

        for item in (srcset or "").split(","):
            parts = item.strip().split()

            if not parts:
                continue

            width = 0

            if len(parts) > 1:
                descriptor = parts[1].lower()

                try:
                    if descriptor.endswith("w"):
                        width = int(descriptor[:-1])

                    elif descriptor.endswith("x"):
                        width = int(
                            float(descriptor[:-1]) * 1000
                        )

                except ValueError:
                    pass

            candidates.append((width, parts[0]))

        candidates.sort(
            key=lambda item: item[0],
            reverse=True
        )

        self.images.extend(
            url for _, url in candidates
        )

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        tag = tag.lower()

        if tag == "meta":

            key = (
                attrs.get("property", "")
                or attrs.get("name", "")
                or attrs.get("itemprop", "")
            ).lower()

            if key in (
                "og:image",
                "og:image:url",
                "og:image:secure_url",
                "twitter:image",
                "twitter:image:src",
                "image",
                "thumbnail",
                "thumbnailurl"
            ):
                self.images.append(
                    attrs.get("content", "")
                )

        elif tag == "img":

            for key in (
                "src",
                "data-src",
                "data-original",
                "data-lazy-src",
                "data-original-src",
                "data-lazy",
                "data-image",
                "data-url",
                "data-actualsrc",
                "data-echo"
            ):
                if attrs.get(key):
                    self.images.append(attrs[key])

            self.add_srcset(
                attrs.get("srcset")
                or attrs.get("data-srcset")
            )

        elif tag == "source":

            self.add_srcset(
                attrs.get("srcset")
                or attrs.get("data-srcset")
            )

        elif (
            tag == "link"
            and "image_src" in attrs.get("rel", "").lower()
        ):
            self.images.append(
                attrs.get("href", "")
            )

        elif (
            tag == "script"
            and "application/ld+json"
            in attrs.get("type", "").lower()
        ):
            self.inside_jsonld = True
            self.script_data = []

    def handle_data(self, data):
        if self.inside_jsonld:
            self.script_data.append(data)

    def handle_endtag(self, tag):

        if (
            tag.lower() == "script"
            and self.inside_jsonld
        ):
            content = "".join(
                self.script_data
            ).strip()

            if content:
                self.jsonld_scripts.append(content)

            self.inside_jsonld = False
            self.script_data = []


def collect_jsonld_images(data, candidates):

    if isinstance(data, dict):

        for key, value in data.items():

            if key.lower() in (
                "image",
                "thumbnailurl",
                "contenturl",
                "thumbnail"
            ):

                if isinstance(value, str):
                    candidates.append(value)

                elif isinstance(value, (dict, list)):
                    collect_jsonld_images(
                        value,
                        candidates
                    )

            elif isinstance(value, (dict, list)):
                collect_jsonld_images(
                    value,
                    candidates
                )

    elif isinstance(data, list):

        for item in data:
            collect_jsonld_images(
                item,
                candidates
            )


def find_valid_image(candidates, base_url=""):

    rejected = (
        "favicon",
        "avatar",
        "placeholder",
        "default-image",
        "no-image",
        "blank.gif",
        "logo-placeholder",
        "loading.gif"
    )

    for candidate in candidates:

        if not isinstance(candidate, str):
            continue

        candidate = html.unescape(
            candidate.strip().strip("\"'")
        )

        if not candidate:
            continue

        if candidate.lower().startswith(
            ("data:", "javascript:", "blob:")
        ):
            continue

        if candidate.startswith("//"):
            candidate = "https:" + candidate

        elif base_url:
            candidate = urljoin(
                base_url,
                candidate
            )

        if not valid_http_url(candidate):
            continue

        lower = candidate.lower()

        if any(
            word in lower
            for word in rejected
        ):
            continue

        path = urlsplit(lower).path

        if path.endswith((".svg", ".ico")):
            continue

        return candidate

    return ""


def extract_html_image(page_html, base_url=""):

    if not page_html:
        return ""

    try:
        parser = ImageHTMLParser()
        parser.feed(page_html)

        candidates = list(parser.images)

        for script in parser.jsonld_scripts:

            try:
                collect_jsonld_images(
                    json.loads(script),
                    candidates
                )

            except (ValueError, TypeError):
                continue

        return find_valid_image(
            candidates,
            base_url
        )

    except Exception as error:

        logging.debug(
            "Gagal membaca gambar HTML: %s",
            error
        )

        return ""


def extract_image_from_article_page(article_url):

    if not valid_http_url(article_url):
        return ""

    try:
        response = requests.get(
            article_url,
            headers=PAGE_HEADERS,
            timeout=IMAGE_TIMEOUT,
            allow_redirects=True
        )

        response.raise_for_status()

        content_type = response.headers.get(
            "Content-Type",
            ""
        ).lower()

        if (
            content_type
            and "html" not in content_type
        ):
            return ""

        return extract_html_image(
            response.text,
            response.url
        )

    except Exception as error:

        logging.warning(
            "Gagal mengambil gambar %s: %s",
            article_url,
            error
        )

        return ""


def extract_image(entry, article_url=""):

    candidates = []

    def collect_media(value):

        if isinstance(value, dict):

            image_url = (
                value.get("url")
                or value.get("href")
            )

            if image_url:
                candidates.append(image_url)

            for nested in value.values():

                if isinstance(nested, (dict, list)):
                    collect_media(nested)

        elif isinstance(value, list):

            for item in value:
                collect_media(item)

    for field in (
        "media_content",
        "media_thumbnail",
        "media_group"
    ):
        collect_media(
            entry.get(field, [])
        )

    for item in entry.get("enclosures", []):

        if isinstance(item, dict):
            candidates.append(
                item.get("href")
                or item.get("url")
                or ""
            )

    for item in entry.get("links", []):

        if (
            isinstance(item, dict)
            and item.get("rel") == "enclosure"
        ):
            candidates.append(
                item.get("href", "")
            )

    html_fields = []

    for item in entry.get("content", []):

        if isinstance(item, dict):
            html_fields.append(
                item.get("value", "")
            )

    html_fields.extend([
        entry.get("summary", ""),
        entry.get("description", "")
    ])

    for content in html_fields:

        image_url = extract_html_image(
            str(content or ""),
            article_url
        )

        if image_url:
            candidates.append(image_url)

    image_url = find_valid_image(
        candidates,
        article_url
    )

    if image_url:
        return image_url

    return extract_image_from_article_page(
        article_url
    )


def refresh_missing_images(articles):

    missing = [
        article
        for article in articles
        if (
            not article.get("image")
            and article.get("originalUrl")
        )
    ]

    if not missing:

        logging.info(
            "Tidak ada gambar kosong yang perlu diperiksa."
        )

        return articles

    logging.info(
        "Memeriksa ulang gambar untuk %d berita.",
        len(missing)
    )

    recovered = 0

    for index, article in enumerate(
        missing,
        start=1
    ):

        logging.info(
            "[%d/%d] Mencari gambar: %s",
            index,
            len(missing),
            article.get("title", "")[:90]
        )

        image_url = extract_image_from_article_page(
            article.get("originalUrl", "")
        )

        if image_url:

            article["image"] = image_url
            recovered += 1

    logging.info(
        "Pemulihan gambar: %d berhasil dari %d.",
        recovered,
        len(missing)
    )

    return articles


# =========================================================
# FILTER BERITA ISLAMI
# =========================================================

ISLAMIC_KEYWORDS = [

    r"\bislam\b",
    r"\bislamic\b",
    r"\bkeislaman\b",

    r"\bmuslim\b",
    r"\bmuslims\b",
    r"\bmuslimin\b",
    r"\bmuslimah\b",

    r"\bummah\b",
    r"\bumat islam\b",

    r"\bhajj\b",
    r"\bhaji\b",
    r"\bumrah\b",
    r"\bumroh\b",
    r"\btabung haji\b",

    r"\bramadan\b",
    r"\bramadhan\b",
    r"\bramadhani\b",
    r"\bpuasa\b",

    r"\beid\b",
    r"\bidul fitri\b",
    r"\bidul adha\b",
    r"\blebaran\b",
    r"\baidilfitri\b",
    r"\baidiladha\b",

    r"\biftar\b",
    r"\bbuka puasa\b",
    r"\bsahur\b",
    r"\bsuhoor\b",

    r"\bmosque\b",
    r"\bmosques\b",
    r"\bmasjid\b",
    r"\bsurau\b",
    r"\bmushola\b",
    r"\bmusholla\b",

    r"\bprayer\b",
    r"\bprayers\b",
    r"\bsalat\b",
    r"\bsholat\b",
    r"\bshalat\b",
    r"\bsolat\b",
    r"\bsembahyang\b",

    r"\bquran\b",
    r"\bqur'an\b",
    r"\bal-quran\b",
    r"\bkoran\b",
    r"\bsurah\b",
    r"\bayat\b",
    r"\btafsir\b",

    r"\bhadith\b",
    r"\bhadis\b",
    r"\bhadits\b",
    r"\bsunnah\b",
    r"\bbukhari\b",
    r"\briwayat\b",

    r"\bend times\b",
    r"\bakhir zaman\b",
    r"\bhari akhir\b",
    r"\bkiamat\b",
    r"\beschatology\b",

    r"\bhalal\b",
    r"\bharam\b",
    r"\bzakat\b",
    r"\binfaq\b",
    r"\bsedekah\b",
    r"\bwaqf\b",
    r"\bwakaf\b",
    r"\bsadaqah\b",

    r"\bsharia\b",
    r"\bshariah\b",
    r"\bsyariah\b",
    r"\bfiqh\b",
    r"\bfikih\b",
    r"\bfatwa\b",

    r"\bimam\b",
    r"\bmufti\b",
    r"\bshaykh\b",
    r"\bsheikh\b",
    r"\bulama\b",
    r"\bkyai\b",
    r"\bkiai\b",
    r"\bustadz\b",
    r"\bustaz\b",

    r"\bpesantren\b",
    r"\bpondok pesantren\b",
    r"\bmadrasa\b",
    r"\bmadrasah\b",

    r"\bhijab\b",
    r"\bjilbab\b",
    r"\bniqab\b",

    r"\bislamic banking\b",
    r"\bbank syariah\b",
    r"\bekonomi syariah\b",
    r"\bsukuk\b",
    r"\btakaful\b",

    r"\bmuhammadiyah\b",
    r"\bnahdlatul ulama\b",
    r"\bnu\b",
    r"\bmui\b",
    r"\bjakim\b",

    r"\bgaza\b",
    r"\bpalestine\b",
    r"\bpalestinian\b",
    r"\bpalestinians\b",
    r"\bpalestina\b",
    r"\bpalestin\b",

    r"\bwest bank\b",
    r"\btepi barat\b",
    r"\brafah\b",
    r"\bkhan yunis\b",

    r"\bjerusalem\b",
    r"\bal-quds\b",
    r"\bal-aqsa\b",
    r"\baqsa\b",

    r"\bmecca\b",
    r"\bmekah\b",
    r"\bmekkah\b",
    r"\bmakkah\b",

    r"\bmedina\b",
    r"\bmadinah\b",
    r"\bkaaba\b",
    r"\bkabah\b",
    r"\bka'bah\b",

    r"\boic\b",
    r"\boki\b",
    r"\borganisation of islamic cooperation\b",

    r"\bmiddle east\b",
    r"\btimur tengah\b",
    r"\bgulf\b",
    r"\bteluk\b",
    r"\barab league\b",
    r"\bliga arab\b",
]


# =========================================================
# KATA KUNCI AGAMA NON-ISLAM
# =========================================================

EXCLUDED_RELIGION_KEYWORDS = [

    r"\bchurch\b",
    r"\bchurches\b",
    r"\bgereja\b",

    r"\bcathedral\b",
    r"\bkatedral\b",
    r"\bchapel\b",
    r"\bkapel\b",

    r"\bvatican\b",
    r"\bvatikan\b",
    r"\bpope\b",
    r"\bpaus\b",
    r"\bpaus katolik\b",

    r"\bbishop\b",
    r"\buskup\b",
    r"\bpendeta\b",
    r"\bpastor\b",
    r"\bpastur\b",

    r"\bchristian\b",
    r"\bchristians\b",
    r"\bchristianity\b",
    r"\bkristen\b",
    r"\bkristiani\b",
    r"\bnasrani\b",

    r"\bcatholic\b",
    r"\bkatolik\b",
    r"\bprotestant\b",
    r"\bprotestan\b",

    r"\binjil\b",
    r"\balkitab\b",
    r"\bbible\b",
    r"\byesus\b",
    r"\bisa almasih\b",

    r"\bbaptis\b",
    r"\bkebaktian\b",
    r"\bmisa\b",
    r"\bjemaat gereja\b",
    r"\bsinode gereja\b",

    r"\bjewish\b",
    r"\bjudaism\b",
    r"\bsynagogue\b",
    r"\bsinagoge\b",
    r"\brabbi\b",

    r"\bhindu\b",
    r"\bhinduism\b",
    r"\btemple\b",
    r"\btemples\b",
    r"\bkuil\b",
    r"\bpura\b",
    r"\btokong\b",

    r"\bbuddhist\b",
    r"\bbuddhism\b",
    r"\bbuddha\b",
    r"\bbudha\b",

    r"\bmonastery\b",
    r"\bwihara\b",
    r"\bvihara\b",
    r"\bmonk\b",
    r"\bbiksu\b",
    r"\bbhikkhu\b",

    r"\bkonghucu\b",
    r"\bklenteng\b",

    r"\bchristmas\b",
    r"\bnatal\b",
    r"\bperayaan natal\b",
    r"\bkrismas\b",
    r"\beaster\b",
    r"\bpaskah\b",
]


# =========================================================
# FILTER OLAHRAGA
# =========================================================

EXCLUDED_SPORTS_KEYWORDS = [

    r"\bsport\b",
    r"\bsports\b",
    r"\bolahraga\b",
    r"\bsukan\b",

    r"\bfootball\b",
    r"\bsoccer\b",
    r"\bsepakbola\b",
    r"\bsepak bola\b",
    r"\bbola sepak\b",

    r"\bbasketball\b",
    r"\bbasket\b",
    r"\bbadminton\b",
    r"\bbulu tangkis\b",
    r"\bbulutangkis\b",

    r"\btennis\b",
    r"\btenis\b",
    r"\bvolleyball\b",
    r"\bvoli\b",
    r"\bgolf\b",
    r"\bcricket\b",

    r"\bboxing\b",
    r"\btinju\b",
    r"\bufc\b",
    r"\bmma\b",
    r"\bwrestling\b",
    r"\bgulat\b",

    r"\bmotogp\b",
    r"\bformula 1\b",
    r"\bf1\b",
    r"\brally\b",
    r"\bbalap\b",

    r"\bolympic\b",
    r"\bolympics\b",
    r"\bolimpiade\b",

    r"\bworld cup\b",
    r"\bpiala dunia\b",

    r"\bleague\b",
    r"\bliga\b",
    r"\btournament\b",
    r"\bturnamen\b",
    r"\bkejohanan\b",
    r"\bchampionship\b",

    r"\bmatch\b",
    r"\bmatches\b",
    r"\bpertandingan\b",
    r"\bstadium\b",
    r"\bstadion\b",

    r"\bcoach\b",
    r"\bpelatih\b",
    r"\bgoal\b",
    r"\bgoals\b",
    r"\bscore\b",
    r"\bskor\b",
]


# =========================================================
# KATA KUNCI HIBURAN / JUDI / KONTEN NON-ISLAMI
# =========================================================

EXCLUDED_OTHER_KEYWORDS = [

    r"\bhoroscope\b",
    r"\bzodiac\b",
    r"\bzodiak\b",
    r"\bramalan\b",

    r"\bcasino\b",
    r"\bgambling\b",
    r"\bjudi\b",
    r"\bperjudian\b",

    r"\balcohol\b",
    r"\bbeer\b",
    r"\bwine\b",
    r"\bmiras\b",
    r"\bminuman keras\b",

    r"\bconcert\b",
    r"\bkonser\b",
    r"\bnightclub\b",
    r"\bklub malam\b",
]


# =========================================================
# AKHIR ZAMAN
# =========================================================

END_TIMES_PATTERN = re.compile(
    r"\b(end times|akhir zaman|hari akhir|kiamat|doomsday|"
    r"apocalypse|eschatology|dajjal|mahdi|signs of the hour|"
    r"tanda kiamat)\b",
    re.IGNORECASE
)


# =========================================================
# PEMERIKSAAN KATA KUNCI UTUH
# =========================================================

def contains_complete_keyword(text, keywords):

    normalized = normalize_text(text)

    if not normalized:
        return False

    for raw_keyword in keywords:

        keyword = normalize_text(raw_keyword)

        if not keyword:
            continue

        pattern = (
            r"(?<!\w)"
            + re.escape(keyword)
            + r"(?!\w)"
        )

        if re.search(
            pattern,
            normalized,
            flags=re.UNICODE
        ):
            return True

    return False


def has_islamic_keyword(text):

    return contains_complete_keyword(
        text,
        ISLAMIC_KEYWORDS
    )


def has_non_islamic_religion_keyword(text):

    return contains_complete_keyword(
        text,
        EXCLUDED_RELIGION_KEYWORDS
    )


# =========================================================
# FILTER SEPAK BOLA
# =========================================================

FOOTBALL_DIRECT_KEYWORDS = [

    "sepak bola",
    "football",
    "soccer",
    "fifa",
    "uefa",

    "fifa world cup",
    "world cup qualifiers",
    "kualifikasi piala dunia",
    "piala dunia sepak bola",
    "world cup football",

    "timnas",
    "timnas indonesia",
    "timnas malaysia",
    "timnas arab saudi",
    "tim nasional sepak bola",
    "national football team",
    "national soccer team",

    "afc asian cup",
    "piala asia sepak bola",
    "asian football",
    "afc champions league",
    "afc cup",
    "uefa champions league",
    "champions league",
    "europa league",
    "conference league",
    "copa america",
    "copa del rey",
    "euro 2028",
    "uefa nations league",

    "premier league",
    "english premier league",
    "la liga",
    "serie a",
    "bundesliga",
    "ligue 1",
    "saudi pro league",
    "liga arab saudi",
    "liga inggris",
    "liga spanyol",
    "liga italia",
    "liga jerman",
    "liga prancis",
    "liga indonesia",
    "liga 1 indonesia",
    "bri liga 1",
    "liga 2 indonesia",

    "pertandingan sepak bola",
    "laga sepak bola",
    "skor sepak bola",
    "hasil pertandingan sepak bola",
    "jadwal sepak bola",
    "klasemen sepak bola",
    "transfer pemain sepak bola",
    "bursa transfer sepak bola",

    "striker",
    "center forward",
    "centre forward",
    "goalkeeper",
    "penjaga gawang",
    "kiper",
    "bek tengah",
    "bek sayap",
    "gelandang",
    "winger",
    "penyerang",
    "penalti",
    "offside",
    "hat trick",
    "clean sheet",
    "kick off",
    "kickoff",
    "extra time",
    "adu penalti",
    "tendangan bebas",
    "tendangan sudut",
    "kartu merah",
    "kartu kuning"
]


# Daftar klub sepak bola.
# Tidak boleh diisi kata-kata agama.
FOOTBALL_TEAM_KEYWORDS = [

    # Klub internasional
    "real madrid",
    "barcelona",
    "atletico madrid",
    "manchester united",
    "manchester city",
    "liverpool",
    "arsenal",
    "chelsea",
    "tottenham hotspur",
    "tottenham",
    "bayern munich",
    "borussia dortmund",
    "paris saint germain",
    "paris saint-germain",
    "psg",
    "juventus",
    "inter milan",
    "ac milan",
    "napoli",
    "ajax",
    "benfica",
    "porto",
    "sporting lisbon",

    # Klub Arab Saudi
    "al nassr",
    "al hilal",
    "al ittihad",
    "al ahli",
    "al shabab",
    "al fateh",
    "al ettifaq",

    # Klub Indonesia
    "persib bandung",
    "persija jakarta",
    "persebaya surabaya",
    "psm makassar",
    "arema fc",
    "borneo fc",
    "bali united",
    "persik kediri",
    "persis solo",
    "psis semarang",
    "madura united",
    "dewa united"
]


FOOTBALL_CONTEXT_KEYWORDS = [

    "pemain",
    "pelatih",
    "klub",
    "tim",
    "liga",
    "pertandingan",
    "laga",
    "kompetisi",
    "transfer",
    "mencetak gol",
    "cetak gol",
    "gol kemenangan",
    "menang",
    "kalah",
    "imbang",
    "imbang tanpa gol",
    "skor",
    "klasemen",
    "juara",
    "runner up",
    "top skor",
    "pencetak gol",
    "kapten",
    "debut",
    "kartu merah",
    "kartu kuning",
    "penalti",
    "babak pertama",
    "babak kedua",
    "semifinal",
    "final"
]


def is_football_news(
    title,
    description,
    original_title="",
    original_description=""
):

    combined_text = " ".join([
        str(title or ""),
        str(description or ""),
        str(original_title or ""),
        str(original_description or "")
    ])

    normalized = normalize_text(
        combined_text
    )

    if not normalized:
        return False

    if contains_complete_keyword(
        normalized,
        FOOTBALL_DIRECT_KEYWORDS
    ):
        return True

    if contains_complete_keyword(
        normalized,
        FOOTBALL_TEAM_KEYWORDS
    ):
        return True

    has_context = contains_complete_keyword(
        normalized,
        FOOTBALL_CONTEXT_KEYWORDS
    )

    has_anchor = contains_complete_keyword(
        normalized,
        [
            "football",
            "soccer",
            "sepak bola",
            "fifa",
            "uefa",
            "liga inggris",
            "liga spanyol",
            "liga italia",
            "liga arab saudi",
            "saudi pro league",
            "premier league",
            "la liga",
            "bundesliga",
            "serie a",
            "liga 1 indonesia",
            "bri liga 1",
            "afc champions league",
            "champions league",
            "timnas",
            "tim nasional sepak bola"
        ]
    )

    return bool(
        has_context and has_anchor
    )


# =========================================================
# FILTER SEMUA OLAHRAGA
# =========================================================

def is_sports_news(
    title,
    description,
    original_title="",
    original_description=""
):

    combined_text = " ".join([
        str(title or ""),
        str(description or ""),
        str(original_title or ""),
        str(original_description or "")
    ])

    if not normalize_text(combined_text):
        return False

    # Sepak bola diperiksa terlebih dahulu.
    if is_football_news(
        title,
        description,
        original_title,
        original_description
    ):
        return True

    return contains_complete_keyword(
        combined_text,
        EXCLUDED_SPORTS_KEYWORDS
    )


# =========================================================
# FILTER BERITA ISLAMI
# =========================================================

def is_islamic_news(
    title,
    description,
    original_title="",
    original_description=""
):

    combined_text = " ".join([
        str(title or ""),
        str(description or ""),
        str(original_title or ""),
        str(original_description or "")
    ])

    normalized = normalize_text(
        combined_text
    )

    if not normalized:
        return False

    # Berita olahraga tidak boleh lolos.
    if is_sports_news(
        title,
        description,
        original_title,
        original_description
    ):
        return False

    # Harus mempunyai minimal satu indikator relevansi Islam.
    if not has_islamic_keyword(combined_text):
        return False

    # Kata agama lain tidak otomatis menggugurkan berita.
    # Berita Islam yang membahas komunitas non-Muslim,
    # diskriminasi, dialog antaragama, atau konflik agama
    # tetap dapat diterima selama mempunyai indikator Islam.
    #
    # Namun, jika tidak ada indikator Islam, berita tersebut
    # sudah ditolak oleh pemeriksaan di atas.

    return True


# =========================================================
# KATEGORISASI BERITA
# =========================================================

def categorize(title, description, categories):

    text = normalize_text(
        f"{title or ''} {description or ''}"
    )

    scores = {}
    matched = {}

    if not isinstance(categories, dict):
        return None, []

    for category, keywords in categories.items():

        if not isinstance(keywords, list):
            continue

        score = 0
        found = []

        for raw_keyword in keywords:

            keyword = normalize_text(
                raw_keyword
            )

            if not keyword:
                continue

            pattern = (
                r"(?<!\w)"
                + re.escape(keyword)
                + r"(?!\w)"
            )

            if re.search(
                pattern,
                text,
                flags=re.UNICODE
            ):

                found.append(
                    str(raw_keyword).strip()
                )

                score += (
                    3 if len(keyword.split()) > 1
                    else 2
                )

        if found:

            scores[category] = score
            matched[category] = found

    if not scores:
        return None, []

    # Kategori dengan skor tertinggi menjadi kategori utama.
    best = max(
        scores,
        key=scores.get
    )

    tags = sorted(
        matched,
        key=lambda item: scores[item],
        reverse=True
    )

    return best, tags


# =========================================================
# PENANDA PRIORITAS AKHIR ZAMAN
# =========================================================

def is_end_times_news(
    title,
    description,
    original_title="",
    original_description=""
):

    combined_text = " ".join([
        str(title or ""),
        str(description or ""),
        str(original_title or ""),
        str(original_description or "")
    ])

    return bool(
        END_TIMES_PATTERN.search(
            combined_text
        )
    )

    # =========================================================
# PENGAMBILAN BERITA RSS
# =========================================================

def fetch_source(source, categories):

    result = {
        "name": source.get("name", "Unknown"),
        "status": "error",
        "raw": 0,
        "accepted": 0,
        "filtered": 0,
        "filteredFootball": 0,
        "filteredSports": 0,
        "filteredNonIslamic": 0,
        "translated": 0,
        "translationPartial": 0,
        "translationFailed": 0,
        "error": None
    }

    articles = []

    try:
        source_url = source.get("url", "")

        if not valid_http_url(source_url):
            raise ValueError("URL RSS tidak valid.")

        response = requests.get(
            source_url,
            headers=RSS_HEADERS,
            timeout=TIMEOUT
        )

        response.raise_for_status()

        feed = parse_rss_safely(
            response.content,
            response.encoding
        )

        entries = feed.entries
        result["raw"] = len(entries)

        if not entries:
            reason = getattr(
                feed,
                "bozo_exception",
                None
            )

            raise ValueError(
                "RSS tidak menghasilkan artikel yang dapat dibaca."
                + (f" Detail: {reason}" if reason else "")
            )

        result["status"] = "success"

        source_language = str(
            source.get("language", "id")
        ).lower().strip()

        for entry in entries:

            original_title = clean_text(
                entry.get("title", "")
            )

            original_description = clean_text(
                entry.get("summary", "")
                or entry.get("description", "")
            )

            url = normalize_url(
                entry.get("link", "")
            )

            if not original_title or not url:
                result["filtered"] += 1
                continue

            # -------------------------------------------------
            # TERJEMAHKAN ARTIKEL
            # Groq terlebih dahulu, Argos sebagai cadangan.
            # -------------------------------------------------

            translation = translate_article(
                original_title,
                original_description,
                source_language
            )

            title = translation["title"]
            description = translation["description"]

            original_title = (
                translation.get("originalTitle")
                or original_title
            )

            original_description = (
                translation.get("originalDescription")
                or original_description
            )

            translation_status = translation.get(
                "translationStatus",
                "failed"
            )

            if translation_status == "success":
                result["translated"] += 1

            elif translation_status == "partial":
                result["translationPartial"] += 1

            else:
                result["translationFailed"] += 1

            # -------------------------------------------------
            # FILTER SEPAK BOLA
            # -------------------------------------------------

            if is_football_news(
                title,
                description,
                original_title,
                original_description
            ):

                result["filtered"] += 1
                result["filteredFootball"] += 1

                logging.info(
                    "SEPAK BOLA DITOLAK: %s",
                    title[:150]
                )

                continue

            # -------------------------------------------------
            # FILTER OLAHRAGA LAIN
            # -------------------------------------------------

            if is_sports_news(
                title,
                description,
                original_title,
                original_description
            ):

                result["filtered"] += 1
                result["filteredSports"] += 1

                logging.info(
                    "OLAHRAGA DITOLAK: %s",
                    title[:150]
                )

                continue

            # -------------------------------------------------
            # FILTER BERITA NON-ISLAMI
            # -------------------------------------------------

            if not is_islamic_news(
                title,
                description,
                original_title,
                original_description
            ):

                result["filtered"] += 1
                result["filteredNonIslamic"] += 1

                logging.info(
                    "BUKAN BERITA ISLAMI: %s",
                    title[:150]
                )

                continue

            # -------------------------------------------------
            # KATEGORISASI
            # -------------------------------------------------

            category, tags = categorize(
                title,
                description,
                categories
            )

            if not category:
                result["filtered"] += 1
                continue

            # -------------------------------------------------
            # PRIORITAS AKHIR ZAMAN
            # Tidak membuat kategori baru.
            # Kategori tetap mengikuti categories.json.
            # -------------------------------------------------

            end_times = is_end_times_news(
                title,
                description,
                original_title,
                original_description
            )

            if end_times:
                logging.info(
                    "BERITA AKHIR ZAMAN: %s",
                    title[:150]
                )

            # -------------------------------------------------
            # GAMBAR
            # -------------------------------------------------

            image_url = extract_image(
                entry,
                url
            )

            source_name = source.get(
                "name",
                "Unknown"
            )

            source_country = source.get(
                "country",
                source.get("sourceCountry", "")
            )

            article = {
                "id": generate_id(url),

                "title": title,
                "description": description[:2000],

                "originalTitle": original_title,
                "originalDescription": original_description[:2000],

                "translated": translation.get(
                    "translated",
                    False
                ),

                "translationStatus": translation_status,

                "originalLanguage": translation.get(
                    "originalLanguage",
                    source_language
                ),

                "language": translation.get(
                    "language",
                    source_language
                ),

                "image": image_url,

                "category": category,
                "tags": tags,

                "source": source_name,
                "sources": [source_name],

                "country": source_country,
                "sourceCountry": source_country,

                "region": source.get(
                    "region",
                    ""
                ),

                "publishedAt": get_published_date(entry),

                "originalUrl": url
            }

            articles.append(article)

        result["accepted"] = len(articles)

        logging.info(
            "%s | RSS: %d | Lolos: %d | Filter: %d | "
            "Sepak bola: %d | Olahraga: %d | "
            "Non-Islami: %d | Terjemahan sukses: %d | "
            "Sebagian: %d | Gagal: %d",

            result["name"],
            result["raw"],
            result["accepted"],
            result["filtered"],
            result["filteredFootball"],
            result["filteredSports"],
            result["filteredNonIslamic"],
            result["translated"],
            result["translationPartial"],
            result["translationFailed"]
        )

        return articles, result

    except Exception as error:

        result["status"] = "error"
        result["error"] = str(error)

        logging.exception(
            "Sumber RSS %s gagal: %s",
            result["name"],
            error
        )

        return [], result


# =========================================================
# DEDUPLIKASI BERITA
# =========================================================

STOPWORDS = {
    "yang", "dan", "di", "ke", "dari", "untuk",
    "pada", "dengan", "ini", "itu", "dalam",
    "oleh", "karena", "akan", "telah",

    "the", "a", "an", "of", "to", "in",
    "on", "at", "for", "with", "and",
    "is", "are", "as", "by", "from"
}


WORD_NORMALIZATION = {
    "killed": "kill",
    "kills": "kill",
    "killing": "kill",

    "attacked": "attack",
    "attacks": "attack",
    "attacking": "attack",

    "wounded": "wound",
    "wounds": "wound",
    "wounding": "wound",

    "injured": "injure",
    "injures": "injure",
    "injuring": "injure",

    "flooded": "flood",
    "floods": "flood",
    "flooding": "flood",

    "died": "die",
    "dies": "die",
    "dying": "die",

    "burned": "burn",
    "burns": "burn",
    "burning": "burn",

    "collapsed": "collapse",
    "collapses": "collapse",
    "collapsing": "collapse",

    "arrested": "arrest",
    "arrests": "arrest",
    "arresting": "arrest",

    "detained": "detain",
    "detains": "detain",
    "detaining": "detain",

    "bombed": "bomb",
    "bombs": "bomb",
    "bombing": "bomb",

    "struck": "strike",
    "strikes": "strike",
    "striking": "strike",

    "rescued": "rescue",
    "rescues": "rescue",
    "rescuing": "rescue"
}


EVENT_ACTIONS = {
    "kill", "attack", "bomb", "strike",
    "wound", "injure", "arrest", "detain",
    "flood", "fire", "burn", "collapse",
    "die", "rescue", "release", "capture",
    "evacuate", "explode", "destroy"
}


def news_tokens(value):

    tokens = normalize_text(value).split()

    return {
        WORD_NORMALIZATION.get(token, token)
        for token in tokens
        if len(token) >= 3 and token not in STOPWORDS
    }


def token_jaccard(a, b):

    union = a | b

    return (
        len(a & b) / len(union)
        if union else 0.0
    )


def token_overlap(a, b):

    smaller = min(len(a), len(b))

    return (
        len(a & b) / smaller
        if smaller else 0.0
    )


def is_within_duplicate_window(
    article_a,
    article_b
):

    date_a = get_article_datetime(article_a)
    date_b = get_article_datetime(article_b)

    if not date_a or not date_b:
        return False

    seconds = abs(
        (date_a - date_b).total_seconds()
    )

    return (
        seconds
        <= DUPLICATE_TIME_WINDOW_HOURS * 3600
    )


def is_same_news(article_a, article_b):

    title_a = normalize_text(
        article_a.get("title", "")
    )

    title_b = normalize_text(
        article_b.get("title", "")
    )

    if not title_a or not title_b:
        return False

    if not is_within_duplicate_window(
        article_a,
        article_b
    ):
        return False

    tokens_a = news_tokens(title_a)
    tokens_b = news_tokens(title_b)

    common_title = tokens_a & tokens_b

    if (
        not tokens_a
        or not tokens_b
        or len(common_title) < 3
    ):
        return False

    jaccard = token_jaccard(
        tokens_a,
        tokens_b
    )

    overlap = token_overlap(
        tokens_a,
        tokens_b
    )

    sequence = SequenceMatcher(
        None,
        title_a,
        title_b
    ).ratio()

    if (
        sequence >= TITLE_SIMILARITY_THRESHOLD
        and len(common_title) >= 3
    ):
        return True

    if (
        jaccard >= 0.68
        and len(common_title) >= 4
    ):
        return True

    shared_actions = common_title & EVENT_ACTIONS

    if (
        len(common_title) >= 5
        and overlap >= 0.65
        and shared_actions
    ):
        return True

    desc_a = news_tokens(
        article_a.get("description", "")
    )

    desc_b = news_tokens(
        article_b.get("description", "")
    )

    common_desc = desc_a & desc_b

    if (
        len(common_desc) >= 8
        and token_jaccard(desc_a, desc_b)
        >= DESCRIPTION_SIMILARITY_THRESHOLD
        and len(common_title) >= 2
        and jaccard >= 0.25
    ):
        return True

    combined_a = tokens_a | desc_a
    combined_b = tokens_b | desc_b

    return (
        len(combined_a & combined_b) >= 10
        and token_jaccard(
            combined_a,
            combined_b
        ) >= 0.50
        and len(common_title) >= 3
        and overlap >= 0.50
    )


# =========================================================
# KUALITAS ARTIKEL
# =========================================================

def article_quality(article):

    return (
        1 if article.get("image") else 0,

        len(
            clean_text(
                article.get("description", "")
            )
        ),

        len(
            clean_text(
                article.get("title", "")
            )
        )
    )


def translation_succeeded(article):

    return (
        article.get("translated") is True

        and str(
            article.get("language", "")
        ).lower() == "id"

        and article.get(
            "translationStatus"
        ) == "success"
    )


# =========================================================
# MENGGABUNGKAN METADATA BERITA DUPLIKAT
# =========================================================

def merge_duplicate_metadata(
    preferred,
    other
):

    result = dict(preferred)

    # Prioritaskan artikel yang mempunyai terjemahan Indonesia.
    if (
        translation_succeeded(other)
        and not translation_succeeded(preferred)
    ):

        for key in (
            "title",
            "description",
            "originalTitle",
            "originalDescription",
            "originalLanguage",
            "language",
            "translated",
            "translationStatus"
        ):

            if key in other:
                result[key] = other[key]

    # Pilih deskripsi lebih lengkap.
    if translation_succeeded(result):

        if (
            len(clean_text(other.get("description", "")))
            >
            len(clean_text(result.get("description", "")))
            and other.get("language") == "id"
        ):

            result["description"] = other.get(
                "description",
                ""
            )

    elif (
        len(clean_text(other.get("description", "")))
        >
        len(clean_text(result.get("description", "")))
    ):

        result["description"] = other.get(
            "description",
            ""
        )

    # Lengkapi informasi yang kosong.
    for field in (
        "image",
        "originalUrl",
        "originalTitle",
        "originalDescription",
        "country",
        "sourceCountry",
        "region"
    ):

        if not result.get(field) and other.get(field):
            result[field] = other[field]

    # Gabungkan tag.
    tags = []

    for tag in (
        (result.get("tags") or [])
        + (other.get("tags") or [])
    ):

        if tag and tag not in tags:
            tags.append(tag)

    result["tags"] = tags

    # Gabungkan daftar sumber.
    sources = []

    for source in (
        (result.get("sources") or [])
        + [result.get("source", "")]
        + (other.get("sources") or [])
        + [other.get("source", "")]
    ):

        if source and source not in sources:
            sources.append(source)

    if sources:
        result["sources"] = sources

    if translation_succeeded(result):

        result["translated"] = True
        result["translationStatus"] = "success"
        result["language"] = "id"

    return result


# =========================================================
# MEMUAT BERITA LAMA
# =========================================================

def load_previous_articles():
    """
    Memuat artikel sebelumnya.
    Prioritas:
    1. news_id.json sebagai database utama.
    2. news.json sebagai file lama untuk migrasi.
    """

    if os.path.exists(OUTPUT_FILE_ID):
        return load_articles_from_file(OUTPUT_FILE_ID)

    if os.path.exists(LEGACY_OUTPUT_FILE):
        print(
            "[MIGRASI] Menggunakan news.json "
            "karena news_id.json belum tersedia."
        )
        return load_articles_from_file(LEGACY_OUTPUT_FILE)

    return []


def load_articles_from_file(path):

    if not os.path.exists(path):
        return []

    data = load_json(
        path,
        default={}
    )

    if not isinstance(data, dict):
        return []

    articles = data.get(
        "articles",
        []
    )

    return (
        articles
        if isinstance(articles, list)
        else []
    )


# =========================================================
# MERGE BERITA LAMA DAN BARU
# =========================================================

def merge_articles(
    new_articles,
    old_articles
):

    url_map = {}

    for article in old_articles + new_articles:

        if not isinstance(article, dict):
            continue

        url = normalize_url(
            article.get("originalUrl", "")
        )

        if not url:
            continue

        article = dict(article)

        article["originalUrl"] = url
        article["id"] = generate_id(url)

        existing = url_map.get(url)

        if existing:

            if article_quality(article) > article_quality(existing):

                article = merge_duplicate_metadata(
                    article,
                    existing
                )

            else:

                article = merge_duplicate_metadata(
                    existing,
                    article
                )

        url_map[url] = article

    # -----------------------------------------------------
    # HAPUS BERITA LEBIH DARI 7 HARI
    # -----------------------------------------------------

    cutoff = (
        datetime.now(timezone.utc)
        - timedelta(days=MAX_AGE_DAYS)
    )

    candidates = []

    expired_count = 0
    invalid_date_count = 0

    for article in url_map.values():

        date = get_article_datetime(article)

        if date is None:
            invalid_date_count += 1
            continue

        if date < cutoff:
            expired_count += 1
            continue

        candidates.append(article)

    logging.info(
        "Pembersihan: %d kedaluwarsa, "
        "%d tanggal tidak valid, "
        "%d dipertahankan.",
        expired_count,
        invalid_date_count,
        len(candidates)
    )

    candidates.sort(
        key=lambda item: item.get(
            "publishedAt",
            ""
        ),
        reverse=True
    )

    # -----------------------------------------------------
    # PERBAIKI TERJEMAHAN ARTIKEL LAMA
    # -----------------------------------------------------

    checked = 0
    succeeded = 0
    partial = 0
    failed = 0

    for article in candidates:

        language = str(
            article.get(
                "originalLanguage",
                article.get("language", "id")
            )
            or "id"
        ).lower().strip()

        if language not in (
            "en",
            "eng",
            "english"
        ):
            continue

        if translation_succeeded(article):
            continue

        original_title = str(
            article.get("originalTitle")
            or article.get("title")
            or ""
        ).strip()

        original_description = str(
            article.get("originalDescription")
            or article.get("description")
            or ""
        ).strip()

        if not original_title:
            failed += 1
            continue

        checked += 1

        translated = translate_article(
            original_title,
            original_description,
            "en"
        )

        article["title"] = translated["title"]

        article["description"] = (
            translated["description"][:2000]
        )

        article["originalTitle"] = (
            translated["originalTitle"]
        )

        article["originalDescription"] = (
            translated["originalDescription"][:2000]
        )

        article["originalLanguage"] = "en"

        article["language"] = (
            translated["language"]
        )

        article["translated"] = (
            translated["translated"]
        )

        article["translationStatus"] = (
            translated["translationStatus"]
        )

        if translated["translationStatus"] == "success":
            succeeded += 1

        elif translated["translationStatus"] == "partial":
            partial += 1

        else:
            failed += 1

    logging.info(
        "Perbaikan terjemahan lama: "
        "diperiksa=%d, sukses=%d, sebagian=%d, gagal=%d",
        checked,
        succeeded,
        partial,
        failed
    )

    save_translation_cache()

    # -----------------------------------------------------
    # DEDUPLIKASI BERDASARKAN ID
    # -----------------------------------------------------

    id_map = {}

    for article in candidates:

        article_id = (
            article.get("id")
            or generate_id(
                article.get("originalUrl", "")
            )
        )

        article["id"] = article_id

        if article_id in id_map:

            existing = id_map[article_id]

            if article_quality(article) > article_quality(existing):

                id_map[article_id] = merge_duplicate_metadata(
                    article,
                    existing
                )

            else:

                id_map[article_id] = merge_duplicate_metadata(
                    existing,
                    article
                )

        else:
            id_map[article_id] = article

    valid_articles = sorted(
        id_map.values(),
        key=lambda item: item.get(
            "publishedAt",
            ""
        ),
        reverse=True
    )

    # -----------------------------------------------------
    # DEDUPLIKASI PERISTIWA LINTAS MEDIA
    # -----------------------------------------------------

    unique = []
    duplicate_count = 0

    for article in valid_articles:

        match_index = None

        for index, existing in enumerate(unique):

            if is_same_news(
                article,
                existing
            ):

                match_index = index
                break

        if match_index is None:

            unique.append(article)

        else:

            duplicate_count += 1

            existing = unique[match_index]

            if article_quality(article) > article_quality(existing):

                unique[match_index] = merge_duplicate_metadata(
                    article,
                    existing
                )

            else:

                unique[match_index] = merge_duplicate_metadata(
                    existing,
                    article
                )

    unique.sort(
        key=lambda item: item.get(
            "publishedAt",
            ""
        ),
        reverse=True
    )

    final_articles = unique[:MAX_ARTICLES]

    logging.info(
        "Artikel setelah penggabungan URL: %d",
        len(candidates)
    )

    logging.info(
        "Duplikasi peristiwa digabung: %d",
        duplicate_count
    )

    logging.info(
        "Total berita unik: %d",
        len(final_articles)
    )

    return final_articles


# =========================================================
# MEMBUAT VERSI JSON INDONESIA
# =========================================================

def build_indonesian_articles(articles):

    result = []

    for article in articles:

        item = dict(article)

        # Versi Indonesia menggunakan hasil terjemahan.
        item["language"] = "id"

        result.append(item)

    return result


# =========================================================
# MEMBUAT VERSI JSON INGGRIS
# =========================================================

def build_english_articles(articles):

    result = []

    for article in articles:

        item = dict(article)

        original_title = str(
            article.get("originalTitle")
            or article.get("title")
            or ""
        )

        original_description = str(
            article.get("originalDescription")
            or article.get("description")
            or ""
        )

        original_language = str(
            article.get("originalLanguage", "en")
        ).lower()

        # Jika sumber aslinya bahasa Inggris,
        # gunakan teks asli sebagai versi Inggris.
        if original_language in (
            "en",
            "eng",
            "english"
        ):

            item["title"] = original_title

            item["description"] = (
                original_description[:2000]
            )

        else:

            # Artikel non-Inggris tidak boleh diklaim
            # sebagai bahasa Inggris jika belum diterjemahkan.
            item["title"] = original_title

            item["description"] = (
                original_description[:2000]
            )

        item["language"] = "en"

        result.append(item)

    return result


# =========================================================
# MEMBENTUK OUTPUT JSON
# =========================================================

def create_output(
    articles,
    source_stats,
    status,
    language
):

    images_found = sum(
        1
        for item in articles
        if item.get("image")
    )

    images_missing = (
        len(articles) - images_found
    )

    return {

        "status": status,

        "language": language,

        "lastUpdated": datetime.now(
            timezone.utc
        ).isoformat(),

        "total": len(articles),

        "sourcesChecked": len(source_stats),

        "sourcesSucceeded": sum(
            1
            for item in source_stats
            if item.get("status") == "success"
        ),

        "sourcesFailed": sum(
            1
            for item in source_stats
            if item.get("status") != "success"
        ),

        "sourceStats": source_stats,

        "translation": {

            "primaryEngine": "Groq",

            "fallbackEngine": "Argos Translate",

            "activeGroqModel": ACTIVE_GROQ_MODEL,

            "groqLimitHit": GROQ_LIMIT_HIT,

            "groqSuccessCount": GROQ_SUCCESS_COUNT,

            "argosSuccessCount": ARGOS_SUCCESS_COUNT,

            "cacheEntries": len(
                TRANSLATION_CACHE
                if isinstance(TRANSLATION_CACHE, dict)
                else {}
            )
        },

        "images": {

            "found": images_found,

            "missing": images_missing
        },

        "articles": articles
    }


# =========================================================
# MAIN
# =========================================================

def main():

    logging.info(
        "========== MEMULAI UPDATE KABAR UMMAH =========="
    )

    # -----------------------------------------------------
    # MEMUAT SUMBER RSS DAN KATEGORI
    # -----------------------------------------------------

    sources = load_json(
        SOURCES_FILE,
        default=[]
    )

    categories = load_json(
        CATEGORIES_FILE,
        default={}
    )

    if not isinstance(sources, list) or not sources:
        raise RuntimeError(
            "Daftar sumber RSS kosong atau tidak valid."
        )

    if not isinstance(categories, dict) or not categories:
        raise RuntimeError(
            "Daftar kategori kosong atau tidak valid."
        )

    # -----------------------------------------------------
    # MEMUAT CACHE TERJEMAHAN
    # -----------------------------------------------------

    load_translation_cache()

    # -----------------------------------------------------
    # MIGRASI DATA LAMA
    # -----------------------------------------------------

    previous_articles = load_previous_articles()

    old_id_articles = load_articles_from_file(
        OUTPUT_ID_FILE
    )

    old_en_articles = load_articles_from_file(
        OUTPUT_EN_FILE
    )

    # Gabungkan seluruh data lama.
    # URL yang sama akan disatukan pada merge_articles().
    previous_articles.extend(old_id_articles)
    previous_articles.extend(old_en_articles)

    logging.info(
        "Berita lama yang ditemukan: %d",
        len(previous_articles)
    )

    # -----------------------------------------------------
    # AMBIL RSS
    # -----------------------------------------------------

    all_new_articles = []
    source_stats = []

    for index, source in enumerate(
        sources,
        start=1
    ):

        logging.info(
            "Memproses sumber %d/%d: %s",
            index,
            len(sources),
            source.get("name", "Unknown")
        )

        articles, stats = fetch_source(
            source,
            categories
        )

        all_new_articles.extend(articles)
        source_stats.append(stats)

    successful = sum(
        1
        for item in source_stats
        if item.get("status") == "success"
    )

    failed_sources = (
        len(source_stats) - successful
    )

    logging.info(
        "RSS selesai: %d berhasil, %d gagal.",
        successful,
        failed_sources
    )

    # -----------------------------------------------------
    # PERLINDUNGAN DATA LAMA
    # -----------------------------------------------------

    if successful == 0:

        for item in source_stats:

            logging.error(
                "%s | status=%s | error=%s",
                item.get("name"),
                item.get("status"),
                item.get("error")
            )

        save_translation_cache()

        raise RuntimeError(
            "Semua sumber RSS gagal. "
            "File berita lama tidak diubah."
        )

    # -----------------------------------------------------
    # GABUNGKAN DAN DEDUPLIKASI
    # -----------------------------------------------------

    final_articles = merge_articles(
        all_new_articles,
        previous_articles
    )

    # -----------------------------------------------------
    # PERBAIKI GAMBAR KOSONG
    # -----------------------------------------------------

    final_articles = refresh_missing_images(
        final_articles
    )

    save_translation_cache()

    # -----------------------------------------------------
    # SIAPKAN DUA VERSI BAHASA
    # -----------------------------------------------------

    indonesian_articles = build_indonesian_articles(
        final_articles
    )

    english_articles = build_english_articles(
        final_articles
    )

    # -----------------------------------------------------
    # STATUS UPDATE
    # -----------------------------------------------------

    status = (
        "success"
        if failed_sources == 0
        else "partial"
    )

    output_id = create_output(
        indonesian_articles,
        source_stats,
        status,
        "id"
    )

    output_en = create_output(
        english_articles,
        source_stats,
        status,
        "en"
    )

    # -----------------------------------------------------
    # SIMPAN FILE
    # -----------------------------------------------------

    save_json(
        OUTPUT_ID_FILE,
        output_id
    )

    save_json(
        OUTPUT_EN_FILE,
        output_en
    )

    # -----------------------------------------------------
    # RINGKASAN LOG
    # -----------------------------------------------------

    translated_count = sum(
        1
        for item in final_articles
        if item.get("translationStatus") == "success"
    )

    partial_count = sum(
        1
        for item in final_articles
        if item.get("translationStatus") == "partial"
    )

    failed_translation_count = sum(
        1
        for item in final_articles
        if item.get("translationStatus") == "failed"
    )

    images_found = sum(
        1
        for item in final_articles
        if item.get("image")
    )

    logging.info(
        "========== UPDATE SELESAI =========="
    )

    logging.info(
        "Status                 : %s",
        status
    )

    logging.info(
        "Sumber RSS berhasil    : %d/%d",
        successful,
        len(sources)
    )

    logging.info(
        "Berita baru lolos      : %d",
        len(all_new_articles)
    )

    logging.info(
        "Total berita tersimpan : %d",
        len(final_articles)
    )

    logging.info(
        "Terjemahan berhasil    : %d",
        translated_count
    )

    logging.info(
        "Terjemahan sebagian    : %d",
        partial_count
    )

    logging.info(
        "Terjemahan gagal       : %d",
        failed_translation_count
    )

    logging.info(
        "Groq berhasil          : %d",
        GROQ_SUCCESS_COUNT
    )

    logging.info(
        "Argos berhasil         : %d",
        ARGOS_SUCCESS_COUNT
    )

    logging.info(
        "Groq terkena limit     : %s",
        GROQ_LIMIT_HIT
    )

    logging.info(
        "Gambar ditemukan       : %d",
        images_found
    )

    logging.info(
        "File Indonesia         : %s",
        OUTPUT_ID_FILE
    )

    logging.info(
        "File Inggris           : %s",
        OUTPUT_EN_FILE
    )

    logging.info(
        "======================================"
    )


if __name__ == "__main__":
    main()
