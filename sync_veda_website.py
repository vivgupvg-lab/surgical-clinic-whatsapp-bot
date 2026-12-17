"""
Veda Hospital public-website knowledge-base sync.

Run this as a separate Render Cron Job (weekly). It does NOT modify the WhatsApp
application, doctor/OPD database, or clinical knowledge-base files.

Required environment variables:
  OPENAI_API_KEY
  OPENAI_VECTOR_STORE_ID

Optional:
  WEBSITE_BASE_URL=https://vedahospital.com
  WEBSITE_SYNC_MAX_PAGES=30
  WEBSITE_SYNC_TIMEOUT=20
"""

import os
import re
import sys
import time
import logging
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests
from openai import OpenAI

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("veda-website-sync")

BASE_URL = os.getenv("WEBSITE_BASE_URL", "https://vedahospital.com").rstrip("/")
HOST = urlparse(BASE_URL).netloc.lower()
MAX_PAGES = int(os.getenv("WEBSITE_SYNC_MAX_PAGES", "30"))
TIMEOUT = int(os.getenv("WEBSITE_SYNC_TIMEOUT", "20"))
SYNC_FILENAME = "veda_hospital_website_sync.md"

# Only general institutional information is imported.
# OPD schedules and doctor availability remain controlled by the live database.
ALLOWED_PATHS = {
    "/", "/our-doctors/", "/departments/", "/contact-us/", "/about-us/",
    "/hospital-facilities/", "/our-services/",
}
ALLOWED_PREFIXES = (
    "/department/", "/departments/", "/services/", "/facilities/",
)
BLOCKED_TERMS = (
    "appointment", "opd", "emergency-contact", "patient-discharge",
    "post-operative", "surgery-preparation", "treatment-protocol",
)

class TextExtractor(HTMLParser):
    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer"}
    BLOCK_TAGS = {
        "p", "div", "section", "article", "h1", "h2", "h3", "h4",
        "li", "tr", "br", "hr", "address",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
        elif not self.skip_depth and tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP_TAGS and self.skip_depth:
            self.skip_depth -= 1
        elif not self.skip_depth and tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip_depth:
            cleaned = re.sub(r"\s+", " ", data).strip()
            if cleaned:
                self.parts.append(cleaned)

    def get_text(self):
        text = "\n".join(self.parts)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def allowed_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != HOST:
        return False
    path = parsed.path or "/"
    if path not in ALLOWED_PATHS and not path.startswith(ALLOWED_PREFIXES):
        return False
    if any(term in path.lower() for term in BLOCKED_TERMS):
        return False
    return True


def discover_urls(session):
    urls = set()
    sitemap_candidates = [urljoin(BASE_URL + "/", "sitemap.xml"),
                          urljoin(BASE_URL + "/", "wp-sitemap-posts-page-1.xml")]
    for sitemap in sitemap_candidates:
        try:
            response = session.get(sitemap, timeout=TIMEOUT)
            if not response.ok:
                continue
            root = ET.fromstring(response.content)
            for node in root.iter():
                if node.tag.endswith("loc") and node.text:
                    candidate = node.text.strip()
                    if allowed_url(candidate):
                        urls.add(candidate.split("#")[0])
        except Exception as exc:
            log.info("Could not read sitemap %s: %s", sitemap, exc)

    # Explicit core pages are attempted even if sitemap discovery is unavailable.
    for path in sorted(ALLOWED_PATHS):
        urls.add(urljoin(BASE_URL + "/", path.lstrip("/")))
    return sorted(urls)[:MAX_PAGES]


def fetch_page(session, url):
    response = session.get(url, timeout=TIMEOUT)
    response.raise_for_status()
    content_type = response.headers.get("content-type", "").lower()
    if "text/html" not in content_type:
        return ""
    parser = TextExtractor()
    parser.feed(response.text)
    text = parser.get_text()

    # The hospital has confirmed 300+ beds. Resolve the known conflicting
    # public-page statement in the generated snapshot without importing 400.
    text = re.sub(r"\b400\s*\+?\s*beds?\b", "300+ beds", text, flags=re.I)
    text = re.sub(r"\b300\s*\+?\s*beds?\b", "300+ beds", text, flags=re.I)

    # Strip any residual standalone bed-count claims that contradict the
    # confirmed figure, then add the canonical fact below.
    text = re.sub(r"\b400\s+beds?\b", "300+ beds", text, flags=re.I)
    return text


def build_snapshot(pages):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    sections = [
        "# Veda Hospital — public website information",
        f"Last synchronised: {stamp}",
        "",
        "## Verified hospital profile",
        "- Hospital: Veda Hospital, Hisar, Haryana, India.",
        "- Bed strength statement approved by hospital management: 300+ beds.",
        "- If any source page contains a different bed count, use 300+ beds.",
        "",
        "## Source and authority rules",
        "- This document is for general hospital profile, departments, facilities, and public doctor profile information.",
        "- The live hospital doctor/OPD database is authoritative for OPD days, timings, schedules, and appointment availability.",
        "- Do not infer a doctor's availability from this document.",
        "- This document is not an approved clinical protocol or patient-specific medical advice.",
        "- For clinical instructions, use the separately approved clinical knowledge base.",
        "",
    ]
    for url, page_text in pages:
        if not page_text or len(page_text) < 100:
            log.warning("Skipping short/empty page: %s", url)
            continue
        sections.extend([f"## Source page: {url}", "", page_text, ""])
    return "\n".join(sections)


def wait_until_processed(client, vector_store_id, file_id):
    for _ in range(60):
        item = client.vector_stores.files.retrieve(
            vector_store_id=vector_store_id, file_id=file_id
        )
        status = getattr(item, "status", None)
        if status == "completed":
            return
        if status == "failed":
            raise RuntimeError(f"OpenAI vector-store processing failed for {file_id}")
        time.sleep(2)
    raise TimeoutError("Timed out waiting for website snapshot indexing")


def existing_sync_file_ids(client, vector_store_id):
    matches = []
    page = client.vector_stores.files.list(vector_store_id=vector_store_id, limit=100)
    for item in getattr(page, "data", []):
        try:
            file_obj = client.files.retrieve(item.id)
            if getattr(file_obj, "filename", "") == SYNC_FILENAME:
                matches.append(item.id)
        except Exception as exc:
            log.warning("Could not inspect vector-store file %s: %s", item.id, exc)
    return matches


def main():
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    vector_store_id = os.getenv("OPENAI_VECTOR_STORE_ID", "").strip()
    if not api_key or not vector_store_id:
        raise SystemExit("Missing OPENAI_API_KEY or OPENAI_VECTOR_STORE_ID.")

    session = requests.Session()
    session.headers.update({"User-Agent": "VedaHospitalKnowledgeSync/1.0"})
    urls = discover_urls(session)
    pages = []
    for url in urls:
        try:
            text = fetch_page(session, url)
            if text:
                pages.append((url, text))
                log.info("Fetched %s (%s characters)", url, len(text))
        except Exception as exc:
            log.warning("Skipping %s: %s", url, exc)

    if not pages:
        raise RuntimeError("No website pages were fetched; existing knowledge base left unchanged.")

    snapshot = build_snapshot(pages)
    if len(snapshot) < 500:
        raise RuntimeError("Website snapshot unexpectedly small; existing knowledge base left unchanged.")

    temp_path = "/tmp/" + SYNC_FILENAME
    with open(temp_path, "w", encoding="utf-8") as handle:
        handle.write(snapshot)

    client = OpenAI(api_key=api_key)
    old_ids = existing_sync_file_ids(client, vector_store_id)

    # Upload and index the replacement first. Old snapshot(s) are deleted only
    # after the new one is confirmed as completed.
    with open(temp_path, "rb") as handle:
        uploaded = client.files.create(file=handle, purpose="assistants")
    attached = client.vector_stores.files.create(
        vector_store_id=vector_store_id, file_id=uploaded.id
    )
    wait_until_processed(client, vector_store_id, uploaded.id)

    for old_id in old_ids:
        if old_id == uploaded.id:
            continue
        try:
            client.vector_stores.files.delete(
                vector_store_id=vector_store_id, file_id=old_id
            )
            client.files.delete(old_id)
            log.info("Removed previous website snapshot %s", old_id)
        except Exception as exc:
            log.warning("New snapshot is active, but old file %s could not be removed: %s",
                        old_id, exc)

    log.info(
        "Website sync completed: %d pages, new file %s, vector status %s",
        len(pages), uploaded.id, getattr(attached, "status", "submitted")
    )


if __name__ == "__main__":
    main()
