"""Browser tests for the second foreman release, driven through the page the way a person uses it.

Exercise the request preview, batch selection and scoped rules.
"""

import json

import pytest
from test_acceptance import enc, home, tool_result, wait_for  # noqa: F401
from test_foreman_approvals import request  # noqa: F401
from test_foreman_core import append, call, now_ms  # noqa: F401
from test_ui_e2e import browser, page, portal, sleeper  # noqa: F401

playwright = pytest.importorskip("playwright.sync_api")


def open_attention_row(page, sid):  # noqa: F811
    page.click(f".panel.attn tr[data-sid={sid}] [data-review]")
    page.wait_for_selector("#drawer .approval")


def test_the_card_shows_the_diff_of_an_edit(page, home, sleeper):  # noqa: F811
    inp = {
        "file_path": "/work/beta/app.py",
        "old_string": "retries = 1\n",
        "new_string": "retries = 5\n",
    }
    request(home["control"], "ue1", sleeper(), "sid-beta", "Edit", inp)
    open_attention_row(page, "sid-beta")
    page.wait_for_selector("#drawer .ap-diff")
    diff = page.text_content("#drawer .ap-diff")
    assert "-retries = 1" in diff and "+retries = 5" in diff


def test_batch_keeps_the_reviewed_ids(page, home, sleeper):  # noqa: F811
    ctl = home["control"]
    request(
        ctl,
        "us1",
        sleeper(),
        "sid-beta",
        "Bash",
        {"command": "npm test -- --shard=1"},
        now_ms() - 2000,
    )
    request(
        ctl,
        "us2",
        sleeper(),
        "sid-gamma",
        "Bash",
        {"command": "npm test -- --shard=2"},
        now_ms() - 1000,
    )
    open_attention_row(page, "sid-beta")
    review = page.locator("#drawer [data-approve-similar]")
    assert review.inner_text() == "Review 2 similar"
    review.click()
    preview = page.locator("#drawer .batch-options")
    assert preview.locator("pre").all_text_contents() == [
        "npm test -- --shard=1",
        "npm test -- --shard=2",
    ]
    assert not (ctl / "decisions" / "us1.json").exists()
    request(
        ctl,
        "late-batch",
        sleeper(),
        "sid-beta",
        "Bash",
        {"command": "npm test -- --shard=3"},
    )
    page.wait_for_selector("[data-request-row=late-batch]", state="attached")
    preview.locator("[data-batch-select=us2]").uncheck()
    with page.expect_response("**/api/approve") as response:
        page.click("#drawer [data-confirm-batch]")
    payload = response.value.request.post_data_json
    assert len(payload["requests"]) == 1
    assert payload["requests"][0]["request_id"] == "us1"
    assert payload["requests"][0]["revision"]
    assert response.value.ok
    assert (ctl / "decisions" / "us1.json").exists()
    assert not (ctl / "decisions" / "us2.json").exists()
    assert not (ctl / "decisions" / "late-batch.json").exists()
    page.wait_for_selector("#drawer .ap-hint", state="visible")
    assert "Submitted" in preview.inner_text()


def test_always_allow_adds_the_rule(page, home, sleeper):  # noqa: F811
    request(
        home["control"], "ua1", sleeper(), "sid-beta", "Bash", {"command": "npm test"}
    )
    open_attention_row(page, "sid-beta")
    page.wait_for_selector("#drawer [data-always-allow]")
    page.click("#drawer [data-always-allow]")
    assert "Bash(npm test)" in page.text_content("#drawer .rule-form")
    assert page.locator("#drawer [data-rule-scope]").input_value() == "project"
    assert page.locator("#drawer [data-rule-observe]").is_checked()
    page.click("#drawer [data-save-rule]")
    path = home["control"] / "rules.json"
    wait_for(lambda: path.exists() and json.loads(path.read_text())["items"])
    item = json.loads(path.read_text())["items"][0]
    assert item["rule"] == "Bash(npm test)"
    assert item["cwd"] == "/work/beta"
    assert item["observe"] is True
    assert item["expires_ms"] > now_ms()


def test_the_rules_page_turns_rules_on(page, home):  # noqa: F811
    page.goto(page.url.split("#")[0] + "#rules")
    switch = "#content [data-rules-enabled]"
    page.wait_for_selector(switch)
    assert (
        not (home["control"] / "rules.json").exists()
        or not json.loads((home["control"] / "rules.json").read_text())["enabled"]
    )
    page.click(switch)
    path = home["control"] / "rules.json"
    wait_for(lambda: path.exists() and json.loads(path.read_text())["enabled"])


def test_the_overview_shows_files_that_two_sessions_edit(page, home):  # noqa: F811
    eps = home["claude"] / "projects" / enc("/work/epsilon") / "sid-eps-new.jsonl"
    edit = {"file_path": "/work/shared/app.py", "old_string": "a", "new_string": "b"}
    append(home["trans_a"], call("sid-alpha", "us9", "Edit", edit, -20))
    append(eps, call("sid-eps", "us8", "Edit", edit, -10))
    append(home["trans_a"], tool_result("sid-alpha", "us9", -18))
    append(eps, tool_result("sid-eps", "us8", -8))
    page.wait_for_selector("#content .shared-files", timeout=10000)
    text = page.text_content("#content .shared-files")
    assert "/work/shared/app.py" in text and "alpha-1" in text and "eps-1" in text


def test_deny_with_instructions_submits_without_claiming_delivery(page, home, sleeper):  # noqa: F811
    ctl = home["control"]
    request(ctl, "deny-note", sleeper(), "sid-beta", "Bash", {"command": "npm test"})
    open_attention_row(page, "sid-beta")
    page.click("#drawer [data-deny-with-note]")
    page.fill("#denial-note", "Run the unit tests first.")
    page.click("#drawer button[type=submit]")
    saved = ctl / "decisions" / "deny-note.json"
    wait_for(saved.exists)
    data = json.loads(saved.read_text())
    assert data["behavior"] == "deny"
    assert data["message"] == "Run the unit tests first."
    page.wait_for_selector("#toast:not([hidden])")
    assert "Decision submitted" in page.text_content("#toast")


@pytest.mark.parametrize("width", [375, 900])
def test_narrow_queue_and_keyboard_review(page, home, sleeper, width):  # noqa: F811
    request(
        home["control"],
        "key-review",
        sleeper(),
        "sid-beta",
        "Bash",
        {"command": "npm test -- --shard=1"},
    )
    page.set_viewport_size({"width": width, "height": 780})
    button = page.locator("[data-review=key-review]")
    button.focus()
    assert (
        "npm test -- --shard=1"
        in page.locator("[data-request-row=key-review]").inner_text()
    )
    button.press("Enter")
    dialog = page.get_by_role("dialog", name="beta-1")
    dialog.get_by_role("button", name="Approve", exact=True).wait_for()
    assert dialog.locator("h3").evaluate("(e) => document.activeElement === e")
    for _ in range(10):
        page.keyboard.press("Tab")
        assert dialog.evaluate("(e) => e.contains(document.activeElement)")
    for name in ("Approve", "Deny"):
        target = dialog.get_by_role("button", name=name, exact=True)
        target.scroll_into_view_if_needed()
        box = target.bounding_box()
        assert box and 0 <= box["x"] < box["x"] + box["width"] <= width
    page.keyboard.press("Escape")
    assert button.evaluate("(e) => document.activeElement === e")
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
