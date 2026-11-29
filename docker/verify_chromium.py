"""Verify that the image contains one Chromium revision usable by every installed engine."""

import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys


def browser_revisions(engine):
    distribution = importlib.metadata.distribution(engine)
    manifest = distribution.locate_file(f"{engine}/driver/package/browsers.json")
    browsers = json.loads(manifest.read_text())["browsers"]
    revisions = {entry["name"]: entry["revision"] for entry in browsers}
    return distribution.version, (
        revisions["chromium"], revisions["chromium-headless-shell"]
    )


def main(engines):
    runtime = {engine: browser_revisions(engine) for engine in engines}
    revisions = {revision for _, revision in runtime.values()}
    if len(revisions) != 1:
        raise RuntimeError(f"Chromium revisions from the installed engines do not match: {runtime}")
    chromium, headless_shell = next(iter(revisions))
    root = Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"])
    expected = {f"chromium-{chromium}", f"chromium_headless_shell-{headless_shell}"}
    installed = {p.name for p in root.glob("chromium*") if p.is_dir()}
    if installed != expected:
        raise RuntimeError(f"Unexpected Chromium directories: {installed}. Expected {expected}.")

    paths = set()
    for engine, (version, _) in runtime.items():
        browser_api = importlib.import_module(f"{engine}.sync_api")
        with browser_api.sync_playwright() as browser_runtime:
            paths.add(Path(browser_runtime.chromium.executable_path).resolve())
            browser = browser_runtime.chromium.launch(headless=True, timeout=20_000)
            try:
                page = browser.new_page()
                page.set_content("<label>Account <input></label><button>Continue</button>")
                page.get_by_label("Account").fill("local-fixture")
                page.get_by_role("button").click()
                assert page.get_by_label("Account").input_value() == "local-fixture"
                print(f"{engine} {version}: Chromium {chromium} started; local browser smoke passed")
            finally:
                browser.close()
    if len(paths) != 1 or not paths.issubset({p for p in root.rglob("chrome") if p.is_file()}):
        raise RuntimeError(f"Unexpected Chromium executables: {paths}")


if __name__ == "__main__":
    main(sys.argv[1:])
