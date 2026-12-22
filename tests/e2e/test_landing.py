"""Round 2 R1-L gate: the public landing page and the dark theme, in a real browser.

Own live ``python -m code0`` on port 8017 (own database ``code0_r1l_e2e_test``, ``CODE0_DEMOS_PORT=0``,
``CODE0_DEV_LOGIN=1``, Zer0 configured against ``tests/fixtures/fake_issuer.py`` so the CTA shows) at 375×800
and 1280×900. Screenshots (``landing-375/1280.png``, ``home-375/1280.png``) go to ``$CODE0_SHOTS_DIR`` when
set, else to the test's tmp dir.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect, sync_playwright

from e2e_support import FIXTURES, db_url, prepare_database, start_server, stop_server

pytestmark = pytest.mark.timeout(300)

PORT = 8017
DB_NAME = "code0_r1l_e2e_test"
VIEWPORTS = [(375, 800), (1280, 900)]
IDS = [f"{w}" for w, _ in VIEWPORTS]


def _load_fake_issuer():
    name = "code0_tests_fake_issuer"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "fake_issuer.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    base = tmp_path_factory.mktemp("landing")
    mod = _load_fake_issuer()
    issuer = mod.FakeIssuer().start()
    url = db_url(DB_NAME)
    prepare_database(url)
    srv = start_server(PORT, {
        "CODE0_ENV_FILE": "", "CODE0_DATABASE_URL": url, "CODE0_SESSION_SECRET": "e2e-secret-" + "z" * 40,
        "CODE0_DEMOS_PORT": "0", "CODE0_DEV_LOGIN": "1", "CODE0_NOTIFIER": "none",
        "CODE0_ZER0_ISSUER": issuer.url, "CODE0_ZER0_CLIENT_ID": mod.CLIENT_ID,
        "CODE0_ZER0_CLIENT_SECRET": mod.CLIENT_SECRET, "CODE0_ZER0_TENANT": mod.TENANT,
    }, data_dir=base / "data", log_path=base / "server.log", demos_port=0)
    yield srv
    stop_server(srv)
    issuer.stop()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture(scope="module")
def shots_dir(tmp_path_factory) -> Path:
    env = os.environ.get("CODE0_SHOTS_DIR")
    d = Path(env) if env else tmp_path_factory.mktemp("shots")
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_page(browser, width: int, height: int) -> Page:
    ctx = browser.new_context(viewport={"width": width, "height": height})
    ctx.set_default_timeout(20_000)
    return ctx.new_page()


CONTRAST_JS = """([fg, bg]) => {
  const rgb = (s) => s.match(/\\d+(\\.\\d+)?/g).slice(0, 3).map(Number);
  const lum = (c) => { const [r, g, b] = c.map(v => { v /= 255;
    return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const a = lum(rgb(fg)), b = lum(rgb(bg));
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}"""
LUMINANCE_JS = """(c) => { const [r, g, b] = c.match(/\\d+(\\.\\d+)?/g).slice(0, 3).map(Number).map(v => { v /= 255;
  return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b; }"""


def page_bg(page: Page) -> str:
    return page.evaluate("() => getComputedStyle(document.documentElement).backgroundColor")


def ratio(page: Page, fg: str, bg: str) -> float:
    return page.evaluate(CONTRAST_JS, [fg, bg])


def colour(page: Page, selector: str) -> str:
    return page.locator(selector).first.evaluate("n => getComputedStyle(n).color")


def no_sideways_scroll(page: Page) -> None:
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth"), "horizontal overflow"


@pytest.mark.parametrize("width,height", VIEWPORTS, ids=IDS)
def test_signed_out_home_is_the_landing(server, browser, shots_dir, width, height):
    page = new_page(browser, width, height)
    try:
        page.goto(server.url + "/")
        expect(page).to_have_url(server.url + "/")                       # no redirect
        expect(page.get_by_test_id("landing-hero")).to_be_visible()
        expect(page.locator("h1")).to_have_text("Describe an idea. Get a working app.")
        expect(page.get_by_test_id("how-it-works").get_by_test_id("how-step")).to_have_count(4)
        expect(page.get_by_test_id("coming-next")).to_be_visible()
        expect(page.get_by_test_id("landing-footer")).to_contain_text("smallTech")
        expect(page.get_by_test_id("idea-form")).to_have_count(0)
        cta = page.get_by_test_id("signin-zer0")
        expect(cta).to_be_visible()
        expect(cta).to_have_text("Sign in with Zer0")
        assert cta.get_attribute("href").startswith("/auth/zer0/start")
        box = cta.bounding_box()
        assert box["height"] >= 44 and box["width"] >= 44, box
        expect(page.get_by_test_id("header-signin")).to_be_visible()
        expect(page.get_by_test_id("dev-login-form")).to_be_visible()
        expect(page.get_by_test_id("dev-tenant")).to_be_visible()
        no_sideways_scroll(page)
        # dark everywhere: colour-scheme, a near-black ground, and no third-party request was needed
        assert "dark" in page.evaluate("() => getComputedStyle(document.documentElement).colorScheme")
        bg = page_bg(page)
        assert page.evaluate(LUMINANCE_JS, bg) <= 0.05, bg
        for name, sel in (("h1", "h1"), ("lead", '[data-testid="landing-lead"]')):
            assert ratio(page, colour(page, sel), bg) >= 4.5, name
        cta_colours = cta.evaluate("n => [getComputedStyle(n).color, getComputedStyle(n).backgroundColor]")
        assert page.evaluate(CONTRAST_JS, cta_colours) >= 4.5, cta_colours
        # nothing is wider than the viewport and nothing is clipped inside the hero
        assert page.evaluate("() => [...document.querySelectorAll('main *')].every("
                             "e => e.getBoundingClientRect().right <= window.innerWidth + 1)")
        page.screenshot(path=str(shots_dir / f"landing-{width}.png"), full_page=True)
    finally:
        page.context.close()


def test_keyboard_reaches_the_cta_with_a_visible_ring(server, browser):
    page = new_page(browser, 1280, 900)
    try:
        page.goto(server.url + "/")
        page.keyboard.press("Tab")
        expect(page.get_by_test_id("skip-link")).to_be_focused()
        for _ in range(6):
            page.keyboard.press("Tab")
            if page.evaluate("() => document.activeElement.dataset.testid") == "signin-zer0":
                break
        expect(page.get_by_test_id("signin-zer0")).to_be_focused()
        ring = page.evaluate("() => { const s = getComputedStyle(document.activeElement); "
                             "return [s.outlineStyle, s.outlineWidth, s.outlineColor]; }")
        assert ring[0] == "solid" and ring[1] == "2px", ring
        assert ratio(page, ring[2], page_bg(page)) >= 3.0, ring
    finally:
        page.context.close()


@pytest.mark.parametrize("width,height", VIEWPORTS, ids=IDS)
def test_signed_in_home_is_the_app(server, browser, shots_dir, width, height):
    page = new_page(browser, width, height)
    try:
        page.goto(server.url + "/")
        email = f"lena{width}@smalltech.in"
        page.get_by_test_id("dev-email").fill(email)
        page.get_by_test_id("dev-name").fill("Lena Landing")
        page.get_by_test_id("dev-role").select_option("editor")
        page.get_by_test_id("dev-submit").click()
        expect(page).to_have_url(server.url + "/")
        expect(page.get_by_test_id("idea-form")).to_be_visible()
        expect(page.get_by_test_id("landing-hero")).to_have_count(0)
        expect(page.get_by_test_id("current-user")).to_contain_text("Lena Landing")
        no_sideways_scroll(page)
        assert page.evaluate(LUMINANCE_JS, page_bg(page)) <= 0.05          # the app is dark too
        page.screenshot(path=str(shots_dir / f"home-{width}.png"), full_page=True)
    finally:
        page.context.close()


def test_next_is_carried_and_must_be_path_only(server, browser):
    page = new_page(browser, 1280, 900)
    try:
        page.goto(server.url + "/login?next=/b/b_x")
        expect(page.get_by_test_id("landing-hero")).to_be_visible()
        expect(page.get_by_test_id("signin-zer0")).to_have_attribute("href", "/auth/zer0/start?next=/b/b_x")
        expect(page.get_by_test_id("header-signin")).to_have_attribute("href", "/auth/zer0/start?next=/b/b_x")
        assert page.locator("#dev-next").input_value() == "/b/b_x"
        page.goto(server.url + "/login?next=https://evil.example/")
        expect(page.get_by_test_id("signin-zer0")).to_have_attribute("href", "/auth/zer0/start")
        assert page.locator("#dev-next").input_value() == "/"
        page.goto(server.url + "/login?next=//evil.example/x")
        expect(page.get_by_test_id("signin-zer0")).to_have_attribute("href", "/auth/zer0/start")
        for bad in ("/%5Cevil.example", "/a%5Cb", "/a%0Ab", "/a%7Fb"):     # "/\\", backslash, control chars
            page.goto(server.url + "/login?next=" + bad)
            expect(page.get_by_test_id("signin-zer0")).to_have_attribute("href", "/auth/zer0/start")
            assert page.locator("#dev-next").input_value() == "/", bad
        page.goto(server.url + "/login?error=not_allowed")
        expect(page.get_by_test_id("login-error")).to_have_text(
            "You don't have access to code0. Ask a Zer0 admin to add you.")
    finally:
        page.context.close()


# ---- the dark token table: every pair spec/ui.md → "Contrast rules" lists --------------------------


def _hex(value: str) -> tuple[int, int, int]:
    value = value.strip().lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _lum(rgb: tuple[int, int, int]) -> float:
    def c(v: int) -> float:
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (c(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _ratio(a: str, b: str) -> float:
    la, lb = _lum(_hex(a)), _lum(_hex(b))
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_dark_token_contrast_pairs(server, browser, tmp_path):
    page = new_page(browser, 1280, 900)
    try:
        page.goto(server.url + "/")
        names = ("bg card soft ink muted field-line accent accent-ink accent-bg green green-bg amber amber-bg red "
                 "red-bg purple purple-bg grey-bg amber-dot").split()
        tok = page.evaluate("(names) => Object.fromEntries(names.map(n => [n, "
                            "getComputedStyle(document.documentElement).getPropertyValue('--' + n).trim()]))", names)
    finally:
        page.context.close()
    pairs = [(f"{fg} on {bg}", tok[fg], tok[bg], 4.5) for fg in ("ink", "muted") for bg in ("bg", "card", "soft")]
    pairs += [(f"{fg} on {bg} (badge)", tok[fg], tok[bg], 4.5) for fg, bg in (
        ("green", "green-bg"), ("amber", "amber-bg"), ("red", "red-bg"), ("purple", "purple-bg"),
        ("muted", "grey-bg"), ("accent", "accent-bg"))]
    pairs += [("accent-ink on accent", tok["accent-ink"], tok["accent"], 4.5),
              ("field-line on card", tok["field-line"], tok["card"], 3.0),
              ("focus ring (accent) on bg", tok["accent"], tok["bg"], 3.0),
              ("focus ring (accent) on card", tok["accent"], tok["card"], 3.0)]
    lines = [f"{label}: {_ratio(fg, bg):.2f} (need {need})" for label, fg, bg, need in pairs]
    (tmp_path / "ratios.txt").write_text("\n".join(lines))
    print("\n".join(lines))
    low = [line for (label, fg, bg, need), line in zip(pairs, lines) if _ratio(fg, bg) < need]
    assert not low, low
    r, g, b = _hex(tok["amber-dot"])
    assert r > g > b and 0.45 <= g / r <= 0.75 and r >= 150
