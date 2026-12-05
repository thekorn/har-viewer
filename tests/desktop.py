"""Real GPUI smoke test. Run with devenv's har-smoke, never a browser mock.

Linux owns its virtual display; macOS requires explicit real-desktop opt-in.
Only the app launched by this script is targeted and terminated.
Clipboard assertions exercise public keyboard/pointer behavior and request inspection.
"""

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--binary", default="target/debug/har-viewer")
parser.add_argument("--artifacts", type=Path)
parser.add_argument("--record", action="store_true")
parser.add_argument(
    "--use-desktop",
    action="store_true",
    help="Allow macOS automation on the real, otherwise idle desktop",
)
args = parser.parse_args()
macos = sys.platform == "darwin"
if macos and not args.use_desktop:
    parser.error("macOS requires --use-desktop; automation uses your real desktop")
if macos and args.record:
    parser.error(
        "--record is unsupported on macOS; use --artifacts for owned-window screenshots"
    )
root = Path(__file__).resolve().parent.parent
fixture = root / "fixtures/sample.har"
artifacts = args.artifacts
if artifacts:
    artifacts.mkdir(parents=True, exist_ok=True)


def run(*command, **kwargs):
    return subprocess.check_output(command, text=True, timeout=15, **kwargs).strip()


desktop = None
if macos:
    from desktop_macos import MacDesktop

    desktop = MacDesktop(bool(artifacts), run)


with (
    tempfile.TemporaryDirectory(prefix="har-desktop-") as temp,
    open(Path(temp) / "desktop.log", "w+") as log,
):
    processes = []
    recorder = None
    window = None
    app = None
    try:
        if not desktop:
            read_fd, write_fd = os.pipe()
            try:
                display = subprocess.Popen(
                    [
                        "Xvfb",
                        # Keep the owned server ready between app launches.
                        "-noreset",
                        "-displayfd",
                        str(write_fd),
                        "-screen",
                        "0",
                        "1440x900x24",
                        "-nolisten",
                        "tcp",
                    ],
                    pass_fds=(write_fd,),
                    stdout=log,
                    stderr=log,
                )
                processes.append(display)
            finally:
                os.close(write_fd)
            import select

            try:
                assert select.select([read_fd], [], [], 15)[0], "Xvfb did not start"
                number = os.read(read_fd, 32).decode().strip()
                assert number.isdigit(), "Xvfb did not provide a display number"
            finally:
                os.close(read_fd)
            os.environ["DISPLAY"] = f":{number}"
            os.environ.pop("WAYLAND_DISPLAY", None)
            os.environ["XDG_RUNTIME_DIR"] = temp
        startup_capture = json.loads(fixture.read_text())
        startup_capture["log"]["entries"][0]["request"]["url"] = (
            "https://shop.lantern.test/?source=cli"
        )
        original = startup_capture["log"]["entries"]
        startup_file = Path(temp) / "startup capture ü.har"
        startup_file.write_text(json.dumps(startup_capture))
        # Never read or overwrite the desktop user's appearance preference.
        config_home = Path(temp) / "config"
        settings_file = config_home / "har-viewer/settings.json"

        def launch(*arguments):
            app = subprocess.Popen(
                [str(Path(args.binary).resolve()), *arguments],
                env={**os.environ, "XDG_CONFIG_HOME": str(config_home)},
                stdout=log,
                stderr=log,
            )
            processes.append(app)
            window = None
            if desktop:
                desktop.start(app)
                window = str(app.pid)
            else:
                for _ in range(100):
                    result = subprocess.run(
                        ["xdotool", "search", "--name", "^HAR Viewer$"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if result.returncode == 0:
                        window = result.stdout.splitlines()[0]
                        break
                    assert app.poll() is None, "App exited before opening a window"
                    time.sleep(0.2)
                assert window, "No native window appeared"
                run(
                    "xdotool",
                    "windowmap",
                    window,
                    "windowmove",
                    window,
                    "0",
                    "0",
                    "windowsize",
                    window,
                    "1440",
                    "900",
                    "windowfocus",
                    window,
                )
            time.sleep(1)
            return app, window

        app, window = launch("--input", str(startup_file))

        def key(keys, repeat=1):
            if desktop:
                return desktop.key(keys, repeat)
            run(
                "xdotool",
                "key",
                "--clearmodifiers",
                "--repeat",
                str(repeat),
                "--delay",
                "35",
                keys,
            )
            time.sleep(0.25)

        def type_text(text):
            if desktop:
                return desktop.type_text(text)
            run("xdotool", "type", "--clearmodifiers", "--delay", "35", text)

        def resize(width, height):
            if desktop:
                return desktop.resize(width, height)
            run("xdotool", "windowsize", window, str(width), str(height))

        pointer = [700, 400]

        def click(x, y, clicks=1):
            if desktop:
                return desktop.click(x, y, clicks)
            # Genuine pointer motion passes over neighbors; useful in recordings too.
            start = pointer[:]
            for step in range(1, 9):
                run(
                    "xdotool",
                    "mousemove",
                    str(round(start[0] + (x - start[0]) * step / 8)),
                    str(round(start[1] + (y - start[1]) * step / 8)),
                )
                time.sleep(0.015)
            pointer[:] = [x, y]
            run("xdotool", "click", "--repeat", str(clicks), "--delay", "100", "1")
            time.sleep(0.3)

        def clipboard(expected=None):
            if desktop:
                return desktop.clipboard(expected)
            # X11 selection transfer is asynchronous; wait for the requested value,
            # without sending the copy action again or accepting stale clipboard data.
            deadline = time.monotonic() + 5
            while True:
                result = subprocess.run(
                    ["xclip", "-selection", "clipboard", "-o"],
                    text=True,
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
                if result.returncode:
                    if time.monotonic() >= deadline:
                        result.check_returncode()
                    time.sleep(0.1)
                    continue
                value = result.stdout.strip()
                if (
                    expected is None
                    or value == expected
                    or time.monotonic() >= deadline
                ):
                    return value
                time.sleep(0.1)

        def selected_url(expected=None):
            key("ctrl+shift+c")
            return clipboard(expected)

        def click_histogram(index, full_width=False):
            # 230 px sidebar, 12 px chart insets, optional 480 px inspector.
            width = 1440 - 230 - 24 - (0 if full_width else 480)
            click(round(242 + (index + 0.5) * width / 64), 150)

        def unchanged_clipboard(keys):
            # Seed a sentinel so a removed/no-selection copy action cannot pass
            # by returning stale request data. Read directly: the macOS adapter
            # normally waits for a clipboard change, which must not happen here.
            sentinel = "HAR smoke: no copy expected"
            if desktop:
                desktop.prepare_copy()
                sentinel = run("/usr/bin/pbpaste")
                key(keys)
                assert run("/usr/bin/pbpaste") == sentinel
            else:
                subprocess.run(
                    ["xclip", "-selection", "clipboard"],
                    input=sentinel,
                    text=True,
                    check=True,
                    timeout=15,
                )
                key(keys)
                actual = clipboard()
                assert actual == sentinel, f"Unexpected copy from {keys}: {actual!r}"

        def assert_visible(expected):
            # Inspect the visible ordering through navigation and Copy URL,
            # rather than retaining an export backdoor just for the test.
            key("Escape")
            # Filtering is asynchronous: previous rows remain usable until the
            # newest result arrives. Retry input too, not just a stale clipboard.
            deadline = time.monotonic() + 15
            while True:
                try:
                    if not expected:
                        unchanged_clipboard("ctrl+shift+c")
                        return
                    key("Up", repeat=len(original))
                    actual = selected_url(expected[0]["request"]["url"])
                    assert actual == expected[0]["request"]["url"], (
                        f"First result did not become {expected[0]['request']['url']}: {actual}"
                    )
                    break
                except AssertionError:
                    if time.monotonic() >= deadline:
                        raise
                time.sleep(0.1)
            for index, entry in enumerate(expected):
                if index:
                    key("Down")
                actual = selected_url(entry["request"]["url"])
                assert actual == entry["request"]["url"], (
                    f"Visible request {index}: expected {entry['request']['url']}, got {actual}"
                )
            key("Down")
            assert selected_url() == expected[-1]["request"]["url"], (
                "Navigation must stop at the last visible request"
            )
            key("Up", repeat=len(expected))
            assert (
                selected_url(expected[0]["request"]["url"])
                == expected[0]["request"]["url"]
            ), (
                "Navigation must return to the first visible request before the next interaction"
            )

        def search(text):
            key("ctrl+f")
            key("ctrl+a")
            if text:
                type_text(text)
            else:
                key("BackSpace")
            key("Escape")

        def screenshot(name):
            if artifacts:
                time.sleep(0.3)
                if desktop:
                    return desktop.screenshot(artifacts / f"{name}.png")
                run(
                    "magick",
                    "import",
                    "-window",
                    window,
                    str(artifacts / f"{name}.png"),
                )

        def assert_theme(expected):
            if not desktop:
                # Actual native window pixels, not just the saved preference.
                # Frames arrive late under Xvfb: a closing dialog's backdrop lingers
                # on slow runners, and a new window may not present its first frame
                # until an input event. Wait for the frame, waking the window with a
                # net-zero pointer nudge instead of sampling once after a fixed delay.
                deadline = time.monotonic() + 10
                while True:
                    color = run(
                        "magick",
                        "import",
                        "-window",
                        window,
                        "-crop",
                        "1x1+1430+880",
                        "-depth",
                        "8",
                        "-format",
                        "%[hex:p{0,0}]",
                        "info:",
                    )
                    if color[:6].lower() == expected or time.monotonic() >= deadline:
                        break
                    run("xdotool", "mousemove_relative", "--", "1", "0")
                    run("xdotool", "mousemove_relative", "--", "-1", "0")
                    time.sleep(0.2)
                assert color[:6].lower() == expected, f"Theme background: {color}"

        assert_theme("282828")
        assert selected_url() == original[0]["request"]["url"], (
            "--input must load the specified file, not a bundled sample"
        )
        unchanged_clipboard("ctrl+shift+e")
        key("ctrl+o")  # Removed shortcut must not steal focus into a path field.
        screenshot("requests")
        if artifacts and args.record:
            recorder = subprocess.Popen(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "x11grab",
                    "-framerate",
                    "15",
                    "-video_size",
                    "1440x900",
                    "-i",
                    os.environ["DISPLAY"],
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-crf",
                    "23",
                    "-pix_fmt",
                    "yuv420p",
                    str(artifacts / "interaction.mp4"),
                ],
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=log,
            )
            processes.append(recorder)

        # Settings changes are immediate, do not reset the capture, and retain
        # input focus after closing. Exercise both the button and shortcut.
        search("/v1/catalog?")
        catalog = next(e for e in original if "/v1/catalog?" in e["request"]["url"])
        assert_visible([catalog])
        click(1163, 158)  # Response
        key("ctrl+f")
        key("ctrl+comma" if not desktop else "ctrl+,")
        screenshot("settings-dark")
        unchanged_clipboard(
            "ctrl+shift+c"
        )  # Request shortcuts cannot escape the modal.
        key("ctrl+f")
        click(513, 255)  # Gruvbox Light
        assert json.loads(settings_file.read_text()) == {"theme": "Gruvbox Light"}
        screenshot("settings-light")
        key("Escape")
        assert_theme("fbf1c7")
        # Escape restores the search input, not request navigation.
        key("ctrl+a")
        type_text("response:Amber")
        key("Escape")
        assert_visible([original[5], original[15]])
        assert selected_url() == original[5]["request"]["url"]
        click(1237, 192)
        assert "Amber reading lamp" in clipboard()
        screenshot("theme-light-response")
        click(1380, 16)  # Settings button
        click(513, 227)  # Gruvbox Dark
        assert json.loads(settings_file.read_text()) == {"theme": "Gruvbox Dark"}
        click(896, 334)  # Done
        assert_theme("282828")
        assert selected_url() == original[5]["request"]["url"]
        click(1237, 192)
        assert "Amber reading lamp" in clipboard(), (
            "Theme switching retains inspector tab"
        )
        screenshot("theme-dark-response")
        click(1380, 16)
        click(513, 255)
        key("Escape")
        assert_theme("fbf1c7")
        key("ctrl+comma" if not desktop else "ctrl+,")
        key("Tab", repeat=2)  # Close, then Gruvbox Dark.
        key("space")
        assert json.loads(settings_file.read_text()) == {"theme": "Gruvbox Dark"}
        key("Tab")  # Gruvbox Light.
        key("Return")
        assert json.loads(settings_file.read_text()) == {"theme": "Gruvbox Light"}
        unchanged_clipboard("ctrl+shift+c")  # Enter selects, not dismisses the dialog.
        screenshot("settings-keyboard")
        key("Escape")
        assert_theme("fbf1c7")
        search("")
        assert_visible(original)
        click(990, 158)  # Restore Headers; remaining checks exercise Light.
        screenshot("theme-light-requests")

        # Late bars reveal off-screen rows; empty windows leave selection alone.
        # The 6.8 s window contains checkout.css followed by checkout.js.
        click_histogram(46)
        assert selected_url() == original[31]["request"]["url"]
        screenshot("histogram-requests")
        click_histogram(3)
        assert selected_url() == original[31]["request"]["url"]
        click_histogram(0)
        key("ctrl+shift+c")
        assert clipboard() == original[0]["request"]["url"]
        key("Down")
        key("ctrl+shift+c")
        assert clipboard() == "https://cdn.lantern.test/assets/shop.css", (
            "Arrow navigation"
        )
        key("Up")

        click(350, 288)  # Select a row through the component table.
        key("Down")
        key("ctrl+shift+c")
        assert clipboard() == original[2]["request"]["url"], "Table keyboard selection"
        key("Escape")
        key("ctrl+f")
        key("Down")
        key("ctrl+shift+c")
        assert clipboard() == original[2]["request"]["url"], (
            "Input arrows must not navigate requests"
        )
        key("Return")

        # Request search must remain reachable even while the library editor is focused.
        click(1100, 290)
        search("503")
        expected = [e for e in original if e["response"]["status"] == 503]
        assert_visible(expected)
        screenshot("search")
        search("no-such-request-98765")
        assert_visible([])
        screenshot("empty-filter")
        search("")

        # Fulltext finds bodies absent from the URL and preserves native navigation.
        click(836, 56)  # Search help; pointer passes across the input.
        time.sleep(1)
        screenshot("search-help")
        click(400, 56)
        search('response:"Amber reading lamp"')
        assert_visible([original[5], original[15]])
        click(1163, 158)  # Response
        click(1237, 192)  # Copy content from the selected fulltext result.
        assert "Amber reading lamp" in clipboard()
        screenshot("fulltext-response")
        search("POST request:SPRING-DEMO response:coupon_expired")
        assert_visible([original[24]])
        click(1080, 158)  # Payload
        click(1237, 192)
        assert json.loads(clipboard()) == {"code": "SPRING-DEMO"}
        screenshot("fulltext-request")
        search("text:coupon -response:coupon_expired")
        assert_visible([])
        screenshot("fulltext-excluded")
        search("text:coupon")
        click(90, 170)  # 2xx excludes the 422 fulltext match.
        assert_visible([])
        click(90, 134)  # Uncheck the promoted 2xx facet; query remains active.
        assert_visible([original[24]])
        search("")
        click(990, 158)  # Restore Headers for the existing smoke checks.

        # Independent facets combine AND (within-facet OR is covered in har.rs).
        click(90, 170)
        click(90, 434)
        expected = [
            e
            for e in original
            if e["response"]["status"] // 100 == 2 and e["request"]["method"] == "POST"
        ]
        assert_visible(expected)
        screenshot("filtered")

        # Checked facets move to the first row of their own group, and the
        # moved row still toggles the same value rather than its old neighbor.
        click(90, 134)  # Uncheck 2xx at the top of Status.
        assert_visible([e for e in original if e["request"]["method"] == "POST"])
        click(90, 326)  # Uncheck POST at the top of Method.
        assert_visible(original)

        click(90, 278)  # Check 5xx from the restored Status order.
        # Wait for the filtered result before targeting a row moved by the render.
        assert_visible([e for e in original if e["response"]["status"] // 100 == 5])
        click(90, 206)  # Check 2xx below the promoted 5xx and unchecked Failed.
        assert_visible(
            [e for e in original if e["response"]["status"] // 100 in (2, 5)]
        )
        screenshot("checked-facets")
        click(90, 134)  # Checked values retain their original order: 2xx then 5xx.
        assert_visible([e for e in original if e["response"]["status"] // 100 == 5])
        click(183, 56)  # Reset
        assert_visible(original)

        click(20, 848)  # Slow-request checkbox remains independent of the facets.
        assert_visible([e for e in original if e["time"] >= 1000])
        click(20, 848)
        assert_visible(original)

        # Time sorting, then selection and response inspection.
        key("ctrl+shift+c")
        before_sort = clipboard()
        click(880, 207)  # Component sort icon: descending first.
        key("ctrl+shift+c")
        assert clipboard() == before_sort, "Sorting retains entry identity"
        assert_visible(sorted(original, key=lambda e: e["time"], reverse=True))
        click_histogram(46)
        assert (
            selected_url()
            == max(original[31:33], key=lambda e: e["time"])["request"]["url"]
        ), "Histogram selection respects table sorting"
        click(880, 207)
        assert_visible(sorted(original, key=lambda e: e["time"]))
        click(880, 207)
        assert_visible(original)
        search("/v1/catalog?")
        catalog = next(e for e in original if "/v1/catalog?" in e["request"]["url"])
        assert_visible([catalog])
        click(1163, 158)  # Response
        click(1237, 192)  # Copy content
        expected_body = catalog["response"]["content"]["text"]
        assert json.loads(clipboard()) == json.loads(expected_body), (
            "Response copies actual body"
        )
        screenshot("response")
        click(1382, 158)  # Raw entry, not the preview/editor state.
        click(1237, 192)
        assert json.loads(clipboard()) == catalog, "Raw copy preserves entry metadata"
        screenshot("raw")
        search("/v1/cart/coupon")
        coupon = next(e for e in original if "/v1/cart/coupon" in e["request"]["url"])
        assert_visible([coupon])
        click(1080, 158)  # Payload
        click(1237, 192)
        assert json.loads(clipboard()) == json.loads(
            coupon["request"]["postData"]["text"]
        )
        screenshot("payload")
        click(1115, 192)  # Copy cURL without executing the captured request.
        curl = shlex.split(clipboard())
        assert curl[0] == "curl" and coupon["request"]["url"] in curl
        assert curl[curl.index("--request") + 1] == "POST"
        assert coupon["request"]["postData"]["text"] in curl, "cURL retains payload"
        search("https://shop.lantern.test/")
        assert_visible(
            [e for e in original if "https://shop.lantern.test/" in e["request"]["url"]]
        )
        click(350, 247)  # First matching request owns the fictional response cookie.
        click(1244, 158)
        click(1237, 192)
        assert '"demo_session"' in clipboard() and '"fictional"' in clipboard(), (
            "Cookies copy"
        )
        screenshot("cookies")
        click(1320, 158)
        click(1237, 192)
        assert "wait:" in clipboard(), "Timing content copy"
        screenshot("timing")
        search("")
        click(135, 16)
        # Capture-time ascending and unsorted are equivalent; the timeline must
        # still be able to cycle back to descending after restoring that order.
        for descending in (True, False, True, False):
            click(1190, 237)
            assert_visible(
                sorted(original, key=lambda e: e["startedDateTime"], reverse=descending)
            )
            click_histogram(46, full_width=True)
            assert (
                selected_url() == original[32 if descending else 31]["request"]["url"]
            )
        screenshot("histogram-waterfall")
        click(45, 16)
        assert selected_url() == original[31]["request"]["url"], (
            "Selection survives switching from Waterfall to Requests"
        )

        # Double-click must open the clicked identity, not its visible row index,
        # including an already-selected row and clicks on the timeline itself.
        search("/assets/")
        click(880, 207)  # Descending duration, not capture order.
        assets = sorted(
            [e for e in original if "/assets/" in e["request"]["url"]],
            key=lambda e: e["time"],
            reverse=True,
        )
        assert_visible(assets)  # Wait for the sorted result and reveal its first row.
        click(1382, 158)  # Preserve the Raw inspector tab across navigation.
        click(1416, 56)  # Double-click must also reopen a closed inspector.
        click(135, 16)
        click(350, 317)
        assert selected_url() == assets[1]["request"]["url"]
        screenshot("waterfall-single-click")
        for name, x, y, entry in [
            ("name", 350, 317, assets[1]),
            ("timeline", 800, 277, assets[0]),
        ]:
            click(x, y, clicks=2)
            click(1237, 192)  # Copy content exists only in the Requests inspector.
            assert json.loads(clipboard()) == entry, (
                "Waterfall double-click opens the same request and inspector"
            )
            assert selected_url() == entry["request"]["url"]
            screenshot(f"waterfall-double-click-{name}")
            if name == "name":
                click(135, 16)
        assert_visible(assets)  # Switching views preserves filtering and sorting.
        click(880, 207)  # Ascending duration.
        click(880, 207)  # Restore capture order for the remaining checks.
        search("checkout.js")
        assert_visible([original[32]])
        click_histogram(46)
        assert selected_url() == original[32]["request"]["url"], (
            "Histogram selection respects filters without rescaling time"
        )
        search("")
        assert_visible(original)
        click(135, 16)
        click_histogram(0, full_width=True)
        screenshot("waterfall")
        click(225, 16)
        screenshot("overview")
        unchanged_clipboard("ctrl+shift+e")
        click(305, 16)
        screenshot("issues")
        click(45, 16)
        if recorder:
            recorder.communicate(b"q", timeout=15)
            assert recorder.returncode == 0, "Recording failed"

        click(1416, 56)  # Close inspector.
        screenshot("full-table")
        click(350, 247)  # Reopen the same selected entry, not only a different row.
        unchanged_clipboard("ctrl+shift+e")
        click(1020, 192)
        assert clipboard() == original[0]["request"]["url"], "Row reopens inspector"
        resize(1100, 650 if desktop else 700)
        screenshot("compact")
        key("ctrl+comma" if not desktop else "ctrl+,")
        screenshot("settings-compact")
        key("Escape")
        resize(1440, 900)
        key("ctrl+q")
        assert app.wait(timeout=10) == 0

        # A FIFO holds startup in the real asynchronous read without a test-only
        # delay in the app. Closing the writer transitions to the loaded screen.
        pending = Path(temp) / "loading.har"
        os.mkfifo(pending)
        app, window = launch("--input", str(pending))
        assert_theme("fbf1c7")  # The preference survives a fresh process.
        screenshot("loading")
        with pending.open("w") as writer:
            writer.write(startup_file.read_text())
        time.sleep(1)
        assert selected_url() == original[0]["request"]["url"]
        key("ctrl+q")
        assert app.wait(timeout=10) == 0

        for name, path in [
            ("invalid-file", root / "Cargo.toml"),
            ("missing-file", Path(temp) / "missing.har"),
        ]:
            app, window = launch("--input", str(path))
            screenshot(name)
            key("Escape")  # Must not dismiss the error into a loading screen.
            screenshot(f"{name}-after-escape")
            key("ctrl+q")
            assert app.wait(timeout=10) == 0

        # Invalid preferences fall back without preventing capture loading;
        # persistence failures must not prevent applying a theme for this session.
        settings_file.write_text('{"theme":"unknown-theme"}')
        app, window = launch("--input", str(startup_file))
        assert_theme("282828")
        assert selected_url() == original[0]["request"]["url"]
        key("ctrl+comma" if not desktop else "ctrl+,")
        screenshot("settings-invalid-preference")
        key("Escape")
        key("ctrl+q")
        assert app.wait(timeout=10) == 0
        settings_file.write_text("not json")
        app, window = launch("--input", str(startup_file))
        assert_theme("282828")
        # Only this test-owned directory is made unwritable.
        settings_file.parent.chmod(0o500)
        try:
            key("ctrl+comma" if not desktop else "ctrl+,")
            click(513, 255)
            screenshot("settings-save-error")
            key("Escape")
            assert_theme("fbf1c7")
            assert settings_file.read_text() == "not json"
            assert selected_url() == original[0]["request"]["url"]
            key("ctrl+q")
            assert app.wait(timeout=10) == 0
        finally:
            settings_file.parent.chmod(0o700)
        print(
            "PASS: native --input launch, theme switching/persistence/fallback, modal focus isolation/restoration, removed open/export shortcuts, clipboard, keyboard/input focus, search, fulltext request/response phrases and exclusions, empty state, facets, slow filter, sort cycle, histogram navigation in both views, waterfall double-click navigation, inspector tabs/copies, loading transition, resize, quit"
        )
        if artifacts:
            print("Startup error screenshots require visual review.")
    except BaseException:
        if artifacts and window and app and app.poll() is None:
            try:
                screenshot("failure")
            except (
                OSError,
                RuntimeError,
                subprocess.SubprocessError,
                AssertionError,
                ValueError,
            ) as error:
                print(f"Failure screenshot unavailable: {type(error).__name__}")
        log.flush()
        log.seek(0)
        print(log.read())
        raise
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if desktop:
            desktop.close()
