"""Browser tests for the minimal theme's look, toolbar and colour scheme (P3a).

Covers work/minimal-theme-dag.md § 1.3 and § 1.5: the Auto / Light / Dark
toggle (``data-theme`` on ``<html>``, persisted in localStorage, following
``prefers-color-scheme`` in Auto), and that every classic floating control
is reachable — and still works — from the minimal toolbar. Also guards the
two places the minimal row layout could silently break classic behaviour:
cards hidden by the filter or search must stay hidden although the theme
makes every card a grid, and a phone-width page must not scroll sideways.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from claude_code_log.converter import load_transcript
from claude_code_log.html.renderer import generate_html

TEST_DATA = Path(__file__).parent / "test_data"
REPRESENTATIVE = TEST_DATA / "representative_messages.jsonl"
EDGE_CASES = TEST_DATA / "edge_cases.jsonl"
SIDECHAIN = TEST_DATA / "sidechain.jsonl"

THEME_KEY = "claude-code-log:theme"
DARK_BG = "rgb(20, 22, 26)"  # --bg #14161a
LIGHT_BG = "rgb(255, 255, 255)"  # --bg #ffffff

# Every classic floating control, by the id the page's scripts bind to.
TOOLBAR_IDS = (
    "filterMessages",
    "toggleTimeline",
    "followUpdates",
    "resumeSession",
    "toggleDetails",
    "toggleUserView",
    "toggleDebug",
)


def _render(tmp_path: Path, source: Path, name: str = "minimal.html") -> Path:
    html = generate_html(
        load_transcript(source, silent=True),
        "Minimal",
        theme="minimal",
        output_dir=tmp_path,
    )
    out = tmp_path / name
    out.write_text(html, encoding="utf-8")
    return out


def _short_thinking_pair_jsonl(thought: str) -> str:
    """A prompt, a one-line thought paired with a one-line reply (the
    issue #405 usage), then the next prompt."""
    import json

    def entry(uuid: str, parent: str | None, ts: str, kind: str, **rest: object):
        return {
            "type": kind,
            "uuid": uuid,
            "parentUuid": parent,
            "sessionId": "sess-short-pair",
            "timestamp": f"2026-11-01T10:00:{ts}Z",
            "isSidechain": False,
            "userType": "external",
            "cwd": "/tmp/p",
            "version": "2.0.0",
            **rest,
        }

    def user(uuid: str, parent: str | None, ts: str, text: str):
        content = [{"type": "text", "text": text}]
        return entry(
            uuid, parent, ts, "user", message={"role": "user", "content": content}
        )

    def assistant(uuid: str, parent: str, ts: str, block: dict[str, str]):
        usage = {
            "input_tokens": 2,
            "cache_creation_input_tokens": 20012,
            "cache_read_input_tokens": 97521,
            "output_tokens": 364,
        }
        message = {
            "id": "msg-1",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-4",
            "content": [block],
            "usage": usage,
        }
        return entry(uuid, parent, ts, "assistant", requestId="req-1", message=message)

    rows = [
        user("u1", None, "00", "hello there"),
        assistant(
            "t1",
            "u1",
            "05",
            {"type": "thinking", "thinking": thought, "signature": "x"},
        ),
        assistant("a1", "t1", "06", {"type": "text", "text": "Ok."}),
        user("u2", "a1", "10", "next prompt"),
    ]
    return "\n".join(json.dumps(row) for row in rows) + "\n"


def _open(page: Page, path: Path) -> None:
    """Load a page with no stored colour-scheme choice.

    The browser context is shared by every browser test (persistent, for
    the HTTP cache), and so is file:// localStorage — clear the key before
    and after each visit so no test inherits another's choice.
    """
    page.goto(path.as_uri())
    page.evaluate(f"localStorage.removeItem('{THEME_KEY}')")
    page.reload()


def _body_bg(page: Page) -> str:
    return page.evaluate("getComputedStyle(document.body).backgroundColor")


@pytest.fixture
def clean_theme(page: Page):
    yield page
    try:
        page.evaluate(f"localStorage.removeItem('{THEME_KEY}')")
    except Exception:  # page already closed or navigated away
        pass
    page.emulate_media(color_scheme="light")


@pytest.mark.browser
class TestColourScheme:
    def test_toggle_sets_data_theme_and_survives_reload(
        self, clean_theme: Page, tmp_path: Path
    ) -> None:
        page = clean_theme
        page.emulate_media(color_scheme="light")
        _open(page, _render(tmp_path, REPRESENTATIVE))
        html = page.locator("html")
        auto = page.locator("[data-mn-theme='auto']")
        light = page.locator("[data-mn-theme='light']")
        dark = page.locator("[data-mn-theme='dark']")

        # Auto by default: no attribute, the Auto segment pressed.
        expect(html).not_to_have_attribute("data-theme", re.compile(".*"))
        expect(auto).to_have_attribute("aria-pressed", "true")
        assert _body_bg(page) == LIGHT_BG

        dark.click()
        expect(html).to_have_attribute("data-theme", "dark")
        expect(dark).to_have_attribute("aria-pressed", "true")
        expect(auto).to_have_attribute("aria-pressed", "false")
        assert _body_bg(page) == DARK_BG
        assert page.evaluate(f"localStorage.getItem('{THEME_KEY}')") == "dark"

        page.reload()
        expect(html).to_have_attribute("data-theme", "dark")
        expect(dark).to_have_attribute("aria-pressed", "true")
        assert _body_bg(page) == DARK_BG

        light.click()
        expect(html).to_have_attribute("data-theme", "light")
        assert _body_bg(page) == LIGHT_BG
        page.reload()
        expect(html).to_have_attribute("data-theme", "light")

        # Back to Auto forgets the choice rather than storing "auto".
        auto.click()
        expect(html).not_to_have_attribute("data-theme", re.compile(".*"))
        assert page.evaluate(f"localStorage.getItem('{THEME_KEY}')") is None

    def test_auto_follows_prefers_color_scheme(
        self, clean_theme: Page, tmp_path: Path
    ) -> None:
        page = clean_theme
        page.emulate_media(color_scheme="dark")
        _open(page, _render(tmp_path, REPRESENTATIVE))
        expect(page.locator("html")).not_to_have_attribute(
            "data-theme", re.compile(".*")
        )
        assert _body_bg(page) == DARK_BG
        assert page.evaluate(
            "getComputedStyle(document.documentElement).colorScheme"
        ) == ("light dark")

        page.emulate_media(color_scheme="light")
        assert _body_bg(page) == LIGHT_BG

    def test_explicit_choice_beats_the_system_setting(
        self, clean_theme: Page, tmp_path: Path
    ) -> None:
        page = clean_theme
        page.emulate_media(color_scheme="dark")
        _open(page, _render(tmp_path, REPRESENTATIVE))
        page.locator("[data-mn-theme='light']").click()
        assert _body_bg(page) == LIGHT_BG
        assert page.evaluate(
            "getComputedStyle(document.documentElement).colorScheme"
        ) == ("light")

        page.emulate_media(color_scheme="light")
        page.locator("[data-mn-theme='dark']").click()
        assert _body_bg(page) == DARK_BG
        assert page.evaluate(
            "getComputedStyle(document.documentElement).colorScheme"
        ) == ("dark")

    def test_stored_choice_applies_before_the_body_paints(
        self, clean_theme: Page, tmp_path: Path
    ) -> None:
        """theme_init.js runs in <head>: data-theme is set before <body> exists."""
        page = clean_theme
        path = _render(tmp_path, REPRESENTATIVE)
        page.goto(path.as_uri())
        page.evaluate(f"localStorage.setItem('{THEME_KEY}', 'dark')")
        page.add_init_script(
            """
            document.addEventListener('readystatechange', () => {
                if (!window.__themeAtBody && document.body) {
                    window.__themeAtBody = document.documentElement.getAttribute('data-theme');
                }
            });
            new MutationObserver((_, obs) => {
                if (document.body) {
                    window.__themeAtBody = document.documentElement.getAttribute('data-theme');
                    obs.disconnect();
                }
            }).observe(document, {childList: true, subtree: true});
            """
        )
        page.reload()
        assert page.evaluate("window.__themeAtBody") == "dark"

    def test_unavailable_storage_degrades_to_auto(
        self, page: Page, tmp_path: Path
    ) -> None:
        """Blocked storage (private mode, sandboxed file://) must not break the page."""
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.add_init_script(
            """
            Object.defineProperty(window, 'localStorage', {
                configurable: true,
                get() { throw new DOMException('blocked', 'SecurityError'); },
            });
            """
        )
        page.emulate_media(color_scheme="light")
        page.goto(_render(tmp_path, REPRESENTATIVE).as_uri())
        html = page.locator("html")
        expect(html).not_to_have_attribute("data-theme", re.compile(".*"))
        page.locator("[data-mn-theme='dark']").click()
        expect(html).to_have_attribute("data-theme", "dark")
        assert _body_bg(page) == DARK_BG
        # Nothing on the page may throw — the search panel's saved-state
        # restore (search.html) included, since P4 guards it too.
        assert errors == []


@pytest.mark.browser
class TestToolbarReachability:
    def test_every_classic_control_lives_in_the_toolbar(
        self, page: Page, tmp_path: Path
    ) -> None:
        page.goto(_render(tmp_path, REPRESENTATIVE).as_uri())
        for control_id in TOOLBAR_IDS:
            # Exactly one element per id, and it is inside the toolbar.
            assert page.locator(f"#{control_id}").count() == 1, control_id
            assert page.locator(f".mn-toolbar #{control_id}").count() == 1, control_id
        assert page.locator(".mn-toolbar a.scroll-top[href='#title']").count() == 1
        # No classic floating stack is left outside the toolbar.
        assert page.locator(".floating-btn:not(.mn-toolbar *)").count() == 0

    def test_toolbar_is_sticky(self, page: Page, tmp_path: Path) -> None:
        page.set_viewport_size({"width": 1100, "height": 500})
        page.goto(_render(tmp_path, EDGE_CASES).as_uri())
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(100)
        top = page.evaluate(
            "document.querySelector('.mn-toolbar').getBoundingClientRect().top"
        )
        assert top == 0

    def test_search_and_filter_button_opens_the_panel(
        self, page: Page, tmp_path: Path
    ) -> None:
        page.goto(_render(tmp_path, REPRESENTATIVE).as_uri())
        button = page.locator("#filterMessages")
        expect(button).to_be_visible()
        button.click()
        expect(page.locator(".filter-toolbar")).to_be_visible()
        expect(button).to_have_class(re.compile(r"\bactive\b"))
        expect(page.locator("#searchInput")).to_be_focused()
        # The panel stacks under the sticky toolbar, not behind it.
        offsets = page.evaluate(
            """() => [getComputedStyle(document.querySelector('.filter-toolbar')).top,
                      document.querySelector('.mn-toolbar').offsetHeight + 'px']"""
        )
        assert offsets[0] == offsets[1]
        button.click()
        expect(page.locator(".filter-toolbar")).to_be_hidden()

    def test_timeline_button_shows_the_timeline(
        self, page: Page, tmp_path: Path
    ) -> None:
        page.goto(_render(tmp_path, SIDECHAIN).as_uri())
        button = page.locator("#toggleTimeline")
        expect(button).to_be_visible()
        button.click()
        page.wait_for_selector(".vis-timeline", timeout=30000)
        expect(page.locator("#timeline-container")).to_be_visible()
        expect(button).to_have_class(re.compile(r"\bactive\b"))
        # The script rewrote the button's text; the icon (a ::before mask)
        # is untouched and the emoji text stays invisible.
        assert button.inner_text() == "🗓️"
        assert (
            page.evaluate(
                "getComputedStyle(document.getElementById('toggleTimeline')).fontSize"
            )
            == "0px"
        )
        assert (
            page.evaluate(
                "getComputedStyle(document.getElementById('toggleTimeline'), '::before').content"
            )
            == '""'
        )

    def test_overflow_menu_controls_work(self, page: Page, tmp_path: Path) -> None:
        page.goto(_render(tmp_path, EDGE_CASES).as_uri())
        menu = page.locator(".mn-menu")
        expect(menu).to_be_hidden()
        page.locator(".mn-more > summary").click()
        expect(menu).to_be_visible()

        page.locator("#toggleDebug").click()
        expect(page.locator("body")).to_have_class(re.compile(r"\bshow-debug-info\b"))
        expect(page.locator(".debug-info").first).to_be_visible()

        # md/raw is a stored preference shared by every test page: assert
        # that it flips, then flip it back.
        raw_before = page.evaluate("document.body.classList.contains('show-raw-user')")
        page.locator("#toggleUserView").click()
        assert (
            page.evaluate("document.body.classList.contains('show-raw-user')")
            is not raw_before
        )
        page.locator("#toggleUserView").click()
        assert (
            page.evaluate("document.body.classList.contains('show-raw-user')")
            is raw_before
        )

        details = "details.collapsible-details, details.collapsible-code, details.tool-param-collapsible"
        before = page.evaluate(f"document.querySelectorAll('{details}').length")
        assert before > 0
        page.locator("#toggleDetails").click()
        opened = page.evaluate(
            f"Array.from(document.querySelectorAll('{details}')).filter(d => d.open).length"
        )
        assert opened == before
        # The item labels itself from the title the page's script keeps current.
        label = page.evaluate(
            "getComputedStyle(document.getElementById('toggleDetails'), '::before').content"
        )
        assert label == '"Close all details"'

        # A click outside closes the menu; Escape does too.
        page.locator("#title").click()
        expect(menu).to_be_hidden()
        page.locator(".mn-more > summary").click()
        expect(menu).to_be_visible()
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()

    def test_follow_stays_hidden_until_live_updates_start(
        self, page: Page, tmp_path: Path
    ) -> None:
        # A page rendered whole, not as a session page, can't be followed
        # from disk (only session pages answer the probe:
        # test_follow_from_disk.py), so from file:// nothing adds
        # `live-active`, and the toolbar keeps the button hidden until
        # something does.
        page.goto(_render(tmp_path, REPRESENTATIVE).as_uri())
        follow = page.locator("#followUpdates")
        expect(follow).to_be_hidden()
        page.evaluate(
            "document.getElementById('followUpdates').classList.add('live-active')"
        )
        expect(follow).to_be_visible()

    def test_resume_button_copies_the_command(self, page: Page, tmp_path: Path) -> None:
        page.goto(_render(tmp_path, REPRESENTATIVE).as_uri())
        page.evaluate(
            """() => {
                window.__copied = null;
                Object.defineProperty(navigator, 'clipboard', {
                    configurable: true,
                    value: { writeText: (text) => { window.__copied = text; return Promise.resolve(); } },
                });
            }"""
        )
        button = page.locator("#resumeSession")
        expect(button).to_be_visible()
        button.click()
        expect(page.locator("#resumeToast")).to_have_class(re.compile(r"\bvisible\b"))
        assert page.evaluate("window.__copied") == button.get_attribute("data-command")
        # The toast sits below the toolbar, not at the classic stack's bottom.
        toast_top = page.evaluate(
            "document.getElementById('resumeToast').getBoundingClientRect().top"
        )
        bar_bottom = page.evaluate(
            "document.querySelector('.mn-toolbar').getBoundingClientRect().bottom"
        )
        assert toast_top >= bar_bottom

    def test_scroll_to_top(self, page: Page, tmp_path: Path) -> None:
        page.set_viewport_size({"width": 1100, "height": 500})
        page.goto(_render(tmp_path, EDGE_CASES).as_uri())
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.locator(".mn-toolbar a.scroll-top").click()
        page.wait_for_function("window.scrollY < 50")


@pytest.mark.browser
class TestRowLayout:
    def test_filter_and_search_still_hide_grid_cards(
        self, page: Page, tmp_path: Path
    ) -> None:
        """Cards are grids in this theme; the classic hide rules must still win."""
        page.goto(_render(tmp_path, REPRESENTATIVE).as_uri())
        displays = page.evaluate(
            "Array.from(document.querySelectorAll('#transcript .message.assistant'))"
            ".map(m => getComputedStyle(m).display)"
        )
        assert displays and set(displays) == {"grid"}

        page.locator("#filterMessages").click()
        page.locator('.filter-toggle[data-type="assistant"]').click()
        hidden = page.evaluate(
            "Array.from(document.querySelectorAll('#transcript .message.assistant'))"
            ".map(m => [m.classList.contains('filtered-hidden'), getComputedStyle(m).display])"
        )
        assert hidden and all(flag and disp == "none" for flag, disp in hidden)

        page.evaluate(
            """() => {
                const card = document.querySelector('#transcript .message.user');
                card.classList.add('search-hidden');
                window.__searchDisplay = getComputedStyle(card).display;
            }"""
        )
        assert page.evaluate("window.__searchDisplay") == "none"

    def test_timeline_follows_the_filter(self, page: Page, tmp_path: Path) -> None:
        """Filter/timeline parity (CLAUDE.md) holds in the minimal theme."""
        page.goto(_render(tmp_path, SIDECHAIN).as_uri())
        page.locator("#toggleTimeline").click()
        page.wait_for_selector(".vis-item", timeout=30000)
        page.wait_for_timeout(500)
        before = page.locator(".vis-item").count()
        page.locator("#filterMessages").click()
        page.locator('.filter-toggle[data-type="sidechain"]').click()
        page.wait_for_timeout(500)
        after = page.locator(".vis-item").count()
        assert 0 < after < before
        sidechain_cards = page.evaluate(
            "Array.from(document.querySelectorAll('#transcript .message.sidechain'))"
            ".map(m => getComputedStyle(m).display)"
        )
        assert sidechain_cards and set(sidechain_cards) == {"none"}

    def test_tool_call_and_output_read_as_one_unit(
        self, page: Page, tmp_path: Path
    ) -> None:
        """P5: the call half's two-line gutter no longer sizes its row — it
        hangs into the output half's empty gutter — so the output box sits
        right under the call, the gutter stays readable and the dot stays on
        the call line."""
        sample = (
            TEST_DATA
            / "real_projects"
            / "-Users-dain-workspace-claude-code-log-sample"
            / "fe869ecb-c176-478f-9734-7e4b8ef12cff.jsonl"
        )
        page.set_viewport_size({"width": 1100, "height": 900})
        page.goto(_render(tmp_path, sample).as_uri())
        geometry = page.evaluate(
            """() => Array.from(document.querySelectorAll(
                    '#transcript .message.tool_use.pair_first')).map(call => {
                const out = call.closest('.message-node').nextElementSibling
                    .querySelector(':scope > .message.pair_last');
                const title = call.querySelector('.mn-title').getBoundingClientRect();
                const time = call.querySelector('.mn-time').getBoundingClientRect();
                const role = call.querySelector('.mn-role').getBoundingClientRect();
                const dot = getComputedStyle(call, '::before');
                const box = call.getBoundingClientRect();
                const body = call.querySelector('.content').getBoundingClientRect();
                return {
                    gap: out.querySelector('.content').getBoundingClientRect().top
                        - (body.height ? body.bottom : title.bottom),
                    timeH: time.height, roleH: role.height,
                    // A one-line call is shorter than its gutter: the role
                    // label then hangs below the call, beside the output.
                    oneLine: !body.height,
                    roleBelowCall: role.bottom > box.bottom,
                    dotTop: parseFloat(dot.marginTop),
                    // A generic title is hidden: the call starts with its body.
                    titleTop: (title.height ? title.top : body.top) - box.top,
                };
            })"""
        )
        assert any(row["oneLine"] for row in geometry)
        for row in geometry:
            assert 0 <= row["gap"] <= 4, row
            assert row["timeH"] > 0 and row["roleH"] > 0, row
            if row["oneLine"]:
                assert row["roleBelowCall"], row  # hangs beside the output
            # The dot's centre sits on the call line's first line.
            assert row["titleTop"] <= row["dotTop"] + 3.5 <= row["titleTop"] + 18

    def test_gutter_shows_role_time_and_tokens(
        self, page: Page, tmp_path: Path
    ) -> None:
        page.goto(_render(tmp_path, REPRESENTATIVE).as_uri())
        card = page.locator("#transcript .message.assistant").first
        expect(card.locator(".mn-role")).to_have_text("Assistant")
        expect(card.locator(".mn-time")).to_have_text(
            re.compile(r"^\d{2}:\d{2}:\d{2}$")
        )
        expect(card.locator(".mn-tok")).to_have_text(["25", "120"])
        # The generic "🤖 Assistant" title is redundant with the gutter.
        expect(card.locator(".header > .mn-title")).to_be_hidden()
        # The gutter sits left of the content, the dot between them.
        boxes = page.evaluate(
            """() => {
                const card = document.querySelector('#transcript .message.assistant');
                const gut = card.querySelector('.header-info').getBoundingClientRect();
                const body = card.querySelector('.content').getBoundingClientRect();
                return [gut.right, body.left];
            }"""
        )
        assert boxes[0] <= boxes[1]

    # A redacted thought has no text at all: its card is ~3px tall.
    @pytest.mark.parametrize("thought", ["short", ""])
    def test_a_short_thinking_pairs_tokens_stay_out_of_the_next_row(
        self, page: Page, tmp_path: Path, thought: str
    ) -> None:
        """A pair's first-half gutter hangs into its last half. With the
        pair's two token lines that made four, more than a short Thinking +
        reply is tall: the output figure printed over the next row's time.
        Wide, the figures sit in the last half's gutter, which grows to fit;
        on a phone they stay on the first half's line, joined by a ``·``."""
        source = tmp_path / "short_thinking.jsonl"
        source.write_text(_short_thinking_pair_jsonl(thought), encoding="utf-8")
        page.goto(_render(tmp_path, source).as_uri())
        measure = """() => {
            const cards = [...document.querySelectorAll('#transcript .message')]
                .filter(m => m.getClientRects().length);
            const i = cards.findIndex(m => m.matches('.thinking.pair_first'));
            const shown = el => [...el.querySelectorAll('.header-info > *')]
                .filter(c => c.getClientRects().length && c.textContent.trim());
            const toks = [cards[i], cards[i + 1]].flatMap(m =>
                shown(m).filter(c => c.matches('.mn-tok')));
            const next = cards[i + 2];
            return {
                toks: toks.map(t => [t.textContent, t.closest('.message').classList.contains('pair_last')]),
                tokBottom: Math.max(...toks.map(t => t.getBoundingClientRect().bottom)),
                nextTop: Math.min(...shown(next).map(c => c.getBoundingClientRect().top)),
                roleBottom: cards[i].querySelector('.mn-role').getBoundingClientRect().bottom,
                tokTop: Math.min(...toks.map(t => t.getBoundingClientRect().top)),
                dot: getComputedStyle(toks[toks.length - 1], '::before').content,
            };
        }"""
        wide = page.evaluate(measure)
        assert wide["toks"] == [["98k+20k", True], ["364", True]]
        assert wide["tokBottom"] <= wide["nextTop"]
        # …and below the pair's own role, which hangs into the same gutter.
        assert wide["roleBottom"] <= wide["tokTop"] + 1

        page.set_viewport_size({"width": 400, "height": 800})
        phone = page.evaluate(measure)
        assert phone["toks"] == [["98k+20k", False], ["364", False]]
        assert phone["dot"] == '"· "'

    @pytest.mark.parametrize("branches", ["main", "interleaved", "columns"])
    @pytest.mark.parametrize("width", [1200, 400])
    @pytest.mark.parametrize(
        "hide", ["reply-filter", "reply-search", "thought-filter", "thought-search"]
    )
    def test_a_half_shown_alone_keeps_its_pairs_tokens(
        self, page: Page, tmp_path: Path, hide: str, width: int, branches: str
    ) -> None:
        """With one half of a Thinking + reply pair hidden (its type's
        filter off, or a search that misses it), the shown half carries the
        pair's figures, once, without running into the next row: a thought
        alone keeps its own, in a gutter of its own height; a reply alone
        becomes a row of its own (time, role, dot) with the relayed copy.
        The engine marks the shown half (``dag-alone``), so no rule has to
        read the other half's state."""
        source = tmp_path / "short_thinking.jsonl"
        source.write_text(_short_thinking_pair_jsonl("short"), encoding="utf-8")
        page.set_viewport_size({"width": width, "height": 800})
        page.goto(_render(tmp_path, source).as_uri())
        page.evaluate(
            "(b) => localStorage.setItem('claude-code-log:branches', b)", branches
        )
        page.reload()
        page.wait_for_function("window.claudeLogDag && window.claudeLogDag.timing()")
        gone, kept = (
            ("assistant", "thinking")
            if hide.startswith("reply")
            else ("thinking", "assistant")
        )
        if hide.endswith("filter"):
            page.click("#filterMessages")
            page.click(f'.filter-toggle[data-type="{gone}"]')
        else:  # what a search that misses one half leaves on it
            page.evaluate(
                f"document.querySelector('#transcript .message.{gone}')"
                ".classList.add('search-hidden')"
            )
        expect(page.locator(f"#transcript .message.{gone}")).to_be_hidden()
        expect(page.locator(f"#transcript .message.{kept}")).to_have_class(
            re.compile(r"\bdag-alone\b")
        )
        shown = page.evaluate(
            """(kept) => {
                const cards = [...document.querySelectorAll('#transcript .message')]
                    .filter(m => m.getClientRects().length);
                const i = cards.findIndex(m => m.matches('.' + kept));
                const shown = el => [...el.querySelectorAll('.header-info > *')]
                    .filter(c => c.getClientRects().length && c.textContent.trim());
                const toks = shown(cards[i]).filter(c => c.matches('.mn-tok'));
                return {
                    toks: toks.map(t => t.textContent),
                    role: shown(cards[i]).some(c => c.matches('.mn-role')),
                    tokBottom: Math.max(...toks.map(t => t.getBoundingClientRect().bottom)),
                    nextTop: Math.min(...shown(cards[i + 1]).map(c => c.getBoundingClientRect().top)),
                };
            }""",
            kept,
        )
        assert shown["toks"] == ["98k+20k", "364"]
        assert shown["role"]
        assert shown["tokBottom"] <= shown["nextTop"]

    # Where the pair sits: the main line; inside a sub-agent lane
    # interleaved with it (``dag-in``, whose lane tag rules in dag.css the
    # mark exempts); inside a sub-agent's column (``dag-col``); and an error
    # result, whose gutter is a pill.
    @pytest.mark.parametrize(
        "where",
        [
            ("main", "representative_messages.jsonl", "main", ".tool_use", ""),
            ("lane", "nested_agents", "interleaved", ".tool_use.dag-in", ""),
            ("column", "nested_agents", "columns", ".tool_use.dag-col", ""),
            ("error", "edge_cases.jsonl", "main", ".tool_use", ".error"),
        ],
        ids=lambda w: w[0],
    )
    @pytest.mark.parametrize("width", [1200, 400])
    @pytest.mark.parametrize("gone", ["first", "last"])
    def test_a_tool_pair_half_shown_alone_is_a_row_of_its_own(
        self,
        page: Page,
        tmp_path: Path,
        gone: str,
        width: int,
        where: tuple[str, str, str, str, str],
    ) -> None:
        """Any pair, not only one with token figures: a search that hides one
        half of a tool call + result leaves the other a row of its own, with
        its time, role and dot, clear of the next row. The call's gutter used
        to hang into the hidden result's and so over the next row; a result
        shown alone had no time, role or dot at all (an error one, its pill
        only)."""
        _, name, branches, first_sel, last_sel = where
        source = TEST_DATA / name
        if source.is_dir():
            from claude_code_log.converter import load_directory_transcripts
            from claude_code_log.html.renderer import HtmlRenderer

            entries, tree = load_directory_transcripts(source, silent=True)
            renderer = HtmlRenderer()
            renderer.theme = "minimal"
            out = tmp_path / "lanes.html"
            out.write_text(
                renderer.generate(entries, "L", output_dir=tmp_path, session_tree=tree),
                encoding="utf-8",
            )
        else:
            out = _render(tmp_path, source)
        page.set_viewport_size({"width": width, "height": 800})
        page.goto(out.as_uri())
        page.evaluate(
            "(b) => localStorage.setItem('claude-code-log:branches', b)", branches
        )
        page.reload()
        page.wait_for_function("window.claudeLogDag && window.claudeLogDag.timing()")
        pair = page.evaluate(
            """([gone, firstSel, lastSel]) => {
                const shown = el => el.getClientRects().length > 0;
                const partner = f => {
                    const next = f.parentElement.nextElementSibling;
                    return next && next.querySelector(':scope > .message.pair_last' + lastSel);
                };
                const first = [...document.querySelectorAll(
                    '#transcript .message.pair_first' + firstSel)]
                    .find(f => shown(f) && partner(f) && shown(partner(f)));
                const last = partner(first);
                (gone === 'first' ? first : last).classList.add('search-hidden');
                return [first.id, last.id];
            }""",
            [gone, first_sel, last_sel],
        )
        kept = pair[1] if gone == "first" else pair[0]
        expect(page.locator(f"#{kept}")).to_have_class(re.compile(r"\bdag-alone\b"))
        shown = page.evaluate(
            """(id) => {
                const card = document.getElementById(id);
                const kids = el => [...el.querySelectorAll(':scope > .header > .header-info > *')]
                    .filter(c => c.getClientRects().length && c.textContent.trim());
                const own = kids(card);
                const box = card.getBoundingClientRect();
                // The next row in the same column (columns sit side by side).
                const below = [...document.querySelectorAll('#transcript .message')]
                    .filter(m => m !== card && m.getClientRects().length)
                    .filter(m => {
                        const r = m.getBoundingClientRect();
                        return r.top >= box.top + 1 && r.left < box.right && r.right > box.left;
                    })
                    .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
                const tops = below.length ? kids(below[0]).map(c => c.getBoundingClientRect().top) : [];
                return {
                    role: own.some(c => c.matches('.mn-role')),
                    time: own.some(c => c.matches('.timestamp-row')),
                    dot: getComputedStyle(card, '::before').display !== 'none',
                    bottom: Math.max(...own.map(c => c.getBoundingClientRect().bottom)),
                    nextTop: tops.length ? Math.min(...tops) : Infinity,
                };
            }""",
            kept,
        )
        assert shown["role"] and shown["time"] and shown["dot"], shown
        assert shown["bottom"] <= shown["nextTop"], shown

    @pytest.mark.parametrize("source", [REPRESENTATIVE, EDGE_CASES, SIDECHAIN])
    def test_no_horizontal_scroll_at_phone_width(
        self, page: Page, tmp_path: Path, source: Path
    ) -> None:
        page.set_viewport_size({"width": 375, "height": 800})
        page.goto(_render(tmp_path, source).as_uri())
        # Unfold everything so the widest content is laid out.
        page.evaluate(
            "document.querySelectorAll('#transcript .children').forEach(c => c.style.display = '')"
        )
        widths = page.evaluate(
            "[document.documentElement.scrollWidth, document.documentElement.clientWidth]"
        )
        assert widths[0] <= widths[1], widths


# A card's hairline (its ::after): drawn?, height, colour and --hair as rgb.
_HAIRLINE = """(id) => {
    const card = document.getElementById(id);
    const after = getComputedStyle(card, '::after');
    const probe = document.createElement('span');
    probe.style.color = getComputedStyle(document.documentElement).getPropertyValue('--hair').trim();
    document.body.append(probe);
    const hair = getComputedStyle(probe).color;
    probe.remove();
    return {content: after.content, height: parseFloat(after.height),
            colour: after.backgroundColor, hair: hair};
}"""

# Visible cards in reading order, split into rows that follow another row
# (no tool-pair half, turn rule or first row under a session header) and
# the result halves of tool pairs.
_ROWS = """() => {
    const cards = [...document.querySelectorAll('#transcript .message:not(.session-header)')]
        .filter(c => c.checkVisibility());
    const firstUnderHeader = c => {
        const node = c.parentElement;
        const parent = node.parentElement && node.parentElement.parentElement;
        return !node.previousElementSibling && !!parent
            && !!parent.querySelector(':scope > .message.session-header');
    };
    const following = cards.filter((c, i) => i > 0
        && !/\\bpair_(middle|last)\\b/.test(c.className)
        && getComputedStyle(c).borderTopStyle !== 'solid'
        && !firstUnderHeader(c));
    const halves = cards.filter(c => /\\bpair_(middle|last)\\b/.test(c.className));
    return {following: following.map(c => c.id), halves: halves.map(c => c.id)};
}"""


@pytest.mark.browser
class TestHairlines:
    """A barely-there rule between rows, across the content column only."""

    @pytest.mark.parametrize("scheme", ["light", "dark"])
    @pytest.mark.parametrize("width", [1280, 390])
    def test_between_rows_but_not_inside_a_pair(
        self, clean_theme: Page, tmp_path: Path, scheme: str, width: int
    ) -> None:
        page = clean_theme
        page.emulate_media(color_scheme="dark" if scheme == "dark" else "light")
        page.set_viewport_size({"width": width, "height": 800})
        _open(page, _render(tmp_path, REPRESENTATIVE))
        rows = page.evaluate(_ROWS)
        assert len(rows["following"]) >= 3 and rows["halves"]
        for card_id in rows["following"]:
            line = page.evaluate(_HAIRLINE, card_id)
            assert line["content"] != "none", (card_id, line)
            assert line["height"] == 1, line
            assert line["colour"] == line["hair"], line
        for card_id in rows["halves"]:
            assert page.evaluate(_HAIRLINE, card_id)["content"] == "none", card_id

    @pytest.mark.parametrize("width", [1280, 390])
    def test_content_column_only(
        self, clean_theme: Page, tmp_path: Path, width: int
    ) -> None:
        """Gutter and rail stay clear: the line starts where the content
        does, right of the dot, and sits on the row's top edge."""
        page = clean_theme
        page.set_viewport_size({"width": width, "height": 800})
        _open(page, _render(tmp_path, REPRESENTATIVE))
        card_id = page.evaluate(_ROWS)["following"][0]
        # Probe the pseudo-element's box through a real element styled alike.
        geometry = page.evaluate(
            """(id) => {
                const card = document.getElementById(id);
                const after = getComputedStyle(card, '::after');
                const probe = document.createElement('i');
                probe.style.cssText = `grid-column:${after.gridColumnStart};grid-row:1;`
                    + `align-self:start;position:relative;top:${after.top};height:1px;margin-bottom:-1px`;
                card.append(probe);
                const line = probe.getBoundingClientRect();
                probe.remove();
                const dot = card.getBoundingClientRect();
                const cols = getComputedStyle(card).gridTemplateColumns.split(' ').map(parseFloat);
                const railRight = dot.left + cols.slice(0, -1).reduce((a, b) => a + b, 0);
                const content = card.querySelector(':scope > .content').getBoundingClientRect();
                return {lineLeft: line.left, lineTop: line.top, railRight: railRight,
                        contentLeft: content.left, cardTop: dot.top};
            }""",
            card_id,
        )
        assert abs(geometry["lineLeft"] - geometry["contentLeft"]) < 1, geometry
        assert geometry["lineLeft"] >= geometry["railRight"] - 0.5, geometry
        assert abs(geometry["lineTop"] - geometry["cardTop"]) < 1, geometry

    def test_turn_rule_rows_have_no_hairline(
        self, clean_theme: Page, tmp_path: Path
    ) -> None:
        page = clean_theme
        _open(page, _render(tmp_path, REPRESENTATIVE))
        turns = page.evaluate(
            """() => [...document.querySelectorAll('#transcript .message.user')]
                .filter(c => getComputedStyle(c).borderTopStyle === 'solid').map(c => c.id)"""
        )
        assert turns
        for card_id in turns:
            assert page.evaluate(_HAIRLINE, card_id)["content"] == "none"
