"""Browser end-to-end tests for Kaptive-Web powered by pytest-playwright."""

from __future__ import annotations

import re
import socket
import sqlite3
import threading
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

import pytest
import uvicorn
from kaptive.db import Database
from kaptive.serotyping import Serotyper
from playwright.sync_api import Page, expect

from kaptive_web.core.auth import Authorizer
from kaptive_web.core.config import settings
from kaptive_web.core.state import AppState
from kaptive_web.db.repository import Repository
from kaptive_web.main import app
from tests.conftest import TEST_DB_KEY, TEST_SPECIES


@dataclass(frozen=True, slots=True)
class LiveServer:
    """Running ephemeral Uvicorn instance for Playwright tests."""

    base_url: str
    api_key: str
    sample_fasta: bytes


def _free_port() -> int:
    """Bind an ephemeral localhost socket and return an available TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed_sqlite_user(db_path: Path, user_id: str, api_key: str) -> None:
    """Pre-create schema and test user synchronously before Uvicorn lifespan boots."""
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, api_key TEXT NOT NULL)")
        conn.execute(
            "INSERT OR REPLACE INTO users (id, api_key) VALUES (?, ?)",
            (user_id, api_key),
        )
        conn.commit()


@pytest.fixture(scope="module")
def live_server(
    tmp_path_factory: pytest.TempPathFactory,
    synthetic_bundle: tuple[Database, bytes],
) -> Generator[LiveServer, None, None]:
    """Start Kaptive-Web on an ephemeral localhost port backed by an isolated SQLite DB."""
    db_obj, fasta_bytes = synthetic_bundle
    tmp_dir = tmp_path_factory.mktemp("e2e_server")
    sqlite_path = tmp_dir / "e2e_kaptive_web.db"
    api_key = Authorizer.generate_api_key()
    _seed_sqlite_user(sqlite_path, "e2e_user_01", api_key)

    prev_db_url = settings.database_url
    prev_load = AppState.load_databases
    prev_dbs = AppState.databases.copy()
    prev_serotypers = AppState.serotypers.copy()

    settings.database_url = f"sqlite+aiosqlite:///{sqlite_path}"

    def _seed_synthetic_state() -> None:
        AppState.databases = {TEST_SPECIES: {TEST_DB_KEY: db_obj}}
        AppState.serotypers = {TEST_SPECIES: {TEST_DB_KEY: Serotyper(db_obj, threads=1)}}

    AppState.load_databases = classmethod(lambda cls: _seed_synthetic_state())  # type: ignore[assignment]
    Repository._db = None

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # Wait for server socket readiness
    deadline = time.monotonic() + 10.0
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("Timed out waiting for live Uvicorn E2E server to start.")
        time.sleep(0.02)

    try:
        yield LiveServer(
            base_url=f"http://127.0.0.1:{port}",
            api_key=api_key,
            sample_fasta=fasta_bytes,
        )
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        settings.database_url = prev_db_url
        AppState.load_databases = prev_load  # type: ignore[method-assign]
        AppState.databases = prev_dbs
        AppState.serotypers = prev_serotypers
        Repository._db = None


@pytest.fixture
def offline_page(page: Page) -> Page:
    """Abort third-party CDN requests so E2E tests run fast and deterministically offline."""
    page.route("https://**", lambda route: route.abort())
    return page


@pytest.mark.e2e
@pytest.mark.xdist_group("e2e")
def test_guest_login_tabs_and_theme_toggle(
    offline_page: Page,
    live_server: LiveServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify OAuth-configured login view, guest mode, header tab navigation, and theme cycling."""
    monkeypatch.setattr(settings, "github_client_id", "test_gh_id")
    monkeypatch.setattr(settings, "github_client_secret", "test_gh_secret")
    monkeypatch.setattr(settings, "orcid_client_id", "")
    monkeypatch.setattr(settings, "orcid_client_secret", "")

    page = offline_page
    page.goto(live_server.base_url)

    auth_view = page.locator("#auth-view")
    dashboard_view = page.locator("#dashboard-view")
    expect(auth_view).to_have_class(re.compile(r"\bactive\b"))
    expect(page.locator("#github-login-btn")).to_be_visible()
    expect(page.locator("#orcid-login-btn")).to_be_hidden()
    expect(page.locator("#local-login-btn")).to_be_visible()

    # Enter guest view-only mode (species dropdown still loads publicly)
    page.locator("#guest-btn").click()
    expect(dashboard_view).to_have_class(re.compile(r"\bactive\b"))
    expect(page.locator("#upload-lock")).to_be_visible()
    expect(page.locator("#login-nav-btn")).to_be_visible()
    expect(page.locator("#db-list .db-card")).to_have_count(1)

    # Cycle theme: system -> light -> dark -> system
    theme_btn = page.locator("#theme-toggle-btn")
    expect(theme_btn).to_have_attribute("title", "Toggle Theme (System)")
    theme_btn.click()
    expect(theme_btn).to_have_attribute("title", "Toggle Theme (Light)")
    expect(page.locator("body")).to_have_class("theme-light")
    theme_btn.click()
    expect(theme_btn).to_have_attribute("title", "Toggle Theme (Dark)")
    expect(page.locator("body")).to_have_class("theme-dark")
    theme_btn.click()
    expect(theme_btn).to_have_attribute("title", "Toggle Theme (System)")

    # Navigate across all four dashboard tabs
    for tab_id in ("analysis-tab", "api-tab", "about-tab", "home-tab"):
        page.locator(f'.tab-btn[data-tab="{tab_id}"]').click()
        expect(page.locator(f"#{tab_id}")).to_have_class(re.compile(r"\bactive\b"))


@pytest.mark.e2e
@pytest.mark.xdist_group("e2e")
def test_local_auto_login_upload_and_serotyping_flow(
    offline_page: Page,
    live_server: LiveServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify out-of-the-box loopback auto-login (no OAuth or ?api_key), FASTA upload, and bdata plot."""
    monkeypatch.setattr(settings, "github_client_id", "")
    monkeypatch.setattr(settings, "github_client_secret", "")
    monkeypatch.setattr(settings, "orcid_client_id", "")
    monkeypatch.setattr(settings, "orcid_client_secret", "")

    page = offline_page
    page.goto(live_server.base_url)

    expect(page.locator("#dashboard-view")).to_have_class(re.compile(r"\bactive\b"))
    expect(page.locator("#upload-lock")).to_be_hidden()

    # Database card for synthetic organism should render on the Home tab
    db_card = page.locator("#db-list .db-card")
    expect(db_card).to_have_count(1)
    expect(db_card).to_contain_text("2 Loci | 4 Genes")

    # Upload synthetic FASTA via the file input and start serotyping
    page.locator("#file-input").set_input_files(
        {
            "name": "sample_01.fasta",
            "mimeType": "application/octet-stream",
            "buffer": live_server.sample_fasta,
        }
    )
    expect(page.locator("#file-count")).to_have_text("1 file(s) selected")
    expect(page.locator("#start-run-btn")).to_be_enabled()

    page.locator("#start-run-btn").click()

    # App automatically switches to Serotyping Results tab and renders completed KL1 / K1 row
    expect(page.locator("#analysis-tab")).to_have_class(re.compile(r"\bactive\b"))
    rows = page.locator("#results-tbody tr")
    expect(rows.first).to_contain_text("sample_01", timeout=10000)
    expect(rows.first).to_contain_text("KL1")
    expect(rows.first).to_contain_text("K1")

    # Click View to verify local plotly.min.js v4+ decodes and renders bdata typed-array SVG traces offline
    rows.first.locator(".view-btn").click()
    expect(page.locator("#plotly-container svg.main-svg").first).to_be_visible(timeout=10000)

    # Logging out in local mode shows Continue Locally without broken OAuth buttons
    page.locator("#settings-nav-btn").click()
    page.locator("#logout-btn").click()
    expect(page.locator("#auth-view")).to_have_class(re.compile(r"\bactive\b"))
    expect(page.locator("#local-login-btn")).to_be_visible()
    expect(page.locator("#github-login-btn")).to_be_hidden()
    expect(page.locator("#orcid-login-btn")).to_be_hidden()
