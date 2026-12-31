"""One real-browser import, edit, synthesis, and export workflow."""

import threading
from pathlib import Path
from xml.etree import ElementTree

import pytest
from playwright.sync_api import expect
from werkzeug.serving import make_server

from mnt.designer import app as designer


@pytest.fixture
def live_url(monkeypatch):
    for name in ("layouts", "sources"):
        monkeypatch.setattr(designer, name, {})
    server = make_server("127.0.0.1", 0, designer.app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_import_edit_and_export(page, live_url):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(live_url)
    page.locator("#import-verilog-file-input").set_input_files(
        {
            "name": "and.v",
            "mimeType": "text/plain",
            "buffer": b"module top(a, b, y);\ninput a, b;\noutput y;\nassign y = a & b;\nendmodule\n",
        }
    )
    expect(page.locator("#editor-status")).to_have_attribute("data-state", "saved", timeout=30_000)
    editor = page.locator("#editor-container textarea")
    editor.focus()
    page.keyboard.press("ControlOrMeta+End")
    page.keyboard.insert_text("\n// Browser edit\n")
    expect(page.locator("#editor-status")).to_have_attribute("data-state", "saved")
    page.locator("#ortho-button").click()
    expect(page.locator("#layout-gates")).not_to_have_text("0 occupied tiles", timeout=30_000)
    page.locator("#layout-export-menu").click()
    with page.expect_download() as download:
        page.locator("#export-fgl-layout-button").click()
    assert download.value.suggested_filename == "layout.fgl"
    layout = ElementTree.fromstring(Path(download.value.path()).read_text())
    assert layout.find(".//gate") is not None
    page.locator("#inspect-button").click()
    expect(page.locator("#cell-count")).to_contain_text("QCA ONE")
    with page.expect_download() as native:
        page.locator("#cell-native").click()
    assert native.value.suggested_filename == "layout_qca.qca"
    page.keyboard.press("Escape")
    expect(page.locator("#inspectorModal")).to_be_hidden()
    page.locator("#inspect-button").click()
    page.get_by_role("button", name="Molecular QCA", exact=True).click()
    expect(page.locator("#cell-count")).to_contain_text("SIM(7)")
    page.locator("#cell-in").click()
    page.locator("#cell-fit").click()
    page.keyboard.press("Escape")
    expect(page.locator("#inspectorModal")).to_be_hidden()
    page.locator("#hexagonalization-button").click()
    expect(page.locator("#layout-grid")).to_have_value("hexagonal")
    expect(page.locator("#layout-scheme")).to_have_value("ROW")
    page.locator("#inspect-button").click()
    expect(page.locator("#cell-count")).to_contain_text("Bestagon")
    page.keyboard.press("Escape")
    expect(page.locator("#inspectorModal")).to_be_hidden()
    page.locator("#x-dimension").fill("200")
    page.locator("#y-dimension").fill("200")
    page.locator("#resize-button").click()
    expect(page.locator("#layout-gates")).to_contain_text("Zoom in to edit empty tiles")
    expect(page.locator("#layout-gates")).not_to_contain_text("0 occupied tiles")
    # Simulate another tab replacing the layout while this canvas still shows the original.
    token = page.locator('meta[name="csrf-token"]').get_attribute("content")
    replaced = page.request.post(f"{live_url}reset_layout", headers={"X-CSRF-Token": token}, data={"x": 2, "y": 2})
    assert replaced.ok
    page.locator("#inspect-button").click()
    expect(page.locator("#cell-message")).to_contain_text("layout changed")
    expect(page.locator("#cell-native")).to_be_hidden()
    assert not errors
