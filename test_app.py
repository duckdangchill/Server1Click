#!/usr/bin/env python3
"""Test tự động cho Server 1 Chạm (chạy: python3 -m unittest -v test_app.py)."""
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import app


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(pred, timeout=6.0, interval=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


def count_phrases(lines, phrase):
    return sum(1 for line in lines if phrase in line)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="s1c-test-"))
        self.old = (app.CONFIG_DIR, app.CONFIG_FILE, app.STATE_FILE,
                    app.AUTO_RESTART_DELAY)
        app.CONFIG_DIR = self.tmp
        app.CONFIG_FILE = self.tmp / "servers.json"
        app.STATE_FILE = self.tmp / "state.json"
        app.AUTO_RESTART_DELAY = 0.12
        self.ports = []
        self.cards = []

    def tearDown(self):
        for card in list(self.cards):
            try:
                pm = getattr(self, "pm", None)
                if pm is not None:
                    pm.stop(card)
            except Exception:
                pass
        for port in self.ports:
            for pid in app.pids_on_port(port):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        app.CONFIG_DIR, app.CONFIG_FILE, app.STATE_FILE, \
            app.AUTO_RESTART_DELAY = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def http_card(self, name="web", extra_ok=True):
        port = free_port()
        self.ports.append(port)
        card = app.ServerCard(
            name=name, cwd=str(self.tmp),
            command=f"python3 -m http.server {port} --bind 127.0.0.1",
            port=port)
        self.cards.append(card)
        return card, port

    def bg_card(self, name="bg", stop_command=""):
        port = free_port()
        self.ports.append(port)
        card = app.ServerCard(
            name=name, cwd=str(self.tmp),
            command=(f"python3 -m http.server {port} --bind 127.0.0.1 "
                     ">/dev/null 2>&1 &"),
            port=port, stop_command=stop_command)
        self.cards.append(card)
        return card, port


class LifecycleTests(Base):
    def test_start_stop_basic(self):
        self.pm = app.ProcessManager()
        card, port = self.http_card()
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(lambda: app.port_in_use(port)))
        self.assertEqual(self.pm.status(card), "running")
        self.pm.stop(card)
        self.assertTrue(wait_until(lambda: not app.port_in_use(port)))
        self.assertEqual(self.pm.status(card), "stopped")
        lines = self.pm.get(card).log
        self.assertEqual(count_phrases(lines, "Đã tắt theo yêu cầu."), 1)

    def test_stop_background_without_stop_command_kills_listener(self):
        self.pm = app.ProcessManager()
        card, port = self.bg_card()
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(lambda: app.port_in_use(port)))
        self.assertTrue(wait_until(
            lambda: count_phrases(self.pm.get(card).log,
                                  "server đang chạy nền") == 1))
        self.assertEqual(self.pm.status(card), "running")
        self.pm.stop(card)
        self.assertFalse(app.port_in_use(port),
                         "tắt xong cổng vẫn còn nghe")
        self.assertEqual(self.pm.status(card), "stopped")
        lines = self.pm.get(card).log
        self.assertEqual(count_phrases(lines, "Đã tắt theo yêu cầu."), 1)

    def test_stop_background_with_stop_command_runs_once(self):
        marker = self.tmp / "marker.txt"
        card, port = self.bg_card(
            stop_command=f"echo ran >> {marker}")
        self.pm = app.ProcessManager()
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(lambda: app.port_in_use(port)))
        self.pm.stop(card)
        self.assertFalse(app.port_in_use(port))
        self.assertEqual(marker.read_text().count("ran"), 1)

    def test_stop_unstarted_does_not_run_stop_command(self):
        marker = self.tmp / "marker2.txt"
        card = app.ServerCard(
            name="never", cwd=str(self.tmp), command="true",
            stop_command=f"echo x >> {marker}")
        self.cards.append(card)
        self.pm = app.ProcessManager()
        self.pm.stop(card)
        self.assertFalse(marker.exists())

    def test_dead_server_not_marked_running_when_port_taken_later(self):
        self.pm = app.ProcessManager()
        port = free_port()
        self.ports.append(port)
        card = app.ServerCard(
            name="dies", cwd=str(self.tmp),
            command="python3 -c \"raise SystemExit(1)\"", port=port)
        self.cards.append(card)
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(
            lambda: self.pm.status(card) == "crashed"))
        # một chương trình khác mở cổng đó sau khi server đã chết
        import threading
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", port))
        srv.listen(1)
        try:
            time.sleep(0.2)
            self.assertEqual(self.pm.status(card), "crashed")
        finally:
            srv.close()

    def test_stop_all_only_stops_running(self):
        marker = self.tmp / "marker3.txt"
        running, port = self.http_card("running")
        other = app.ServerCard(
            name="other", cwd=str(self.tmp), command="true",
            stop_command=f"echo x >> {marker}")
        self.cards.append(other)
        self.pm = app.ProcessManager()
        self.assertIsNone(self.pm.start(running))
        self.assertTrue(wait_until(lambda: app.port_in_use(port)))
        self.pm.stop_all([running, other])
        self.assertFalse(app.port_in_use(port))
        self.assertFalse(marker.exists(),
                         "stop_all chạy stop_command của thẻ chưa bật")

    def test_stop_all_stops_running_with_stop_command(self):
        marker = self.tmp / "marker4.txt"
        card, port = self.http_card("running")
        card.stop_command = f"echo stop >> {marker}"
        self.pm = app.ProcessManager()
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(lambda: app.port_in_use(port)))
        self.pm.stop_all([card])
        self.assertFalse(app.port_in_use(port))
        self.assertEqual(marker.read_text().count("stop"), 1)


class AdoptionTests(Base):
    def test_reopen_adopts_background_wrapper_server(self):
        self.pm = app.ProcessManager()
        card, port = self.bg_card()
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(lambda: app.port_in_use(port)))
        self.assertTrue(wait_until(
            lambda: self.pm.get(card).adopted_pid == 0 and
            self.pm.state.get(card.id, {}).get("pid") == 0))
        # mô phỏng đóng app, mở lại
        pm2 = app.ProcessManager()
        self.assertEqual(pm2.status(card), "running")
        pm2.stop(card)
        self.assertFalse(app.port_in_use(port))

    def test_reopen_adopts_live_pid(self):
        self.pm = app.ProcessManager()
        card, port = self.http_card()
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(lambda: app.port_in_use(port)))
        pid = self.pm.get(card).pid
        pm2 = app.ProcessManager()
        self.assertEqual(pm2.status(card), "running")
        self.assertEqual(pm2.get(card).adopted_pid, pid)
        pm2.stop(card)
        self.assertTrue(wait_until(lambda: not app.port_in_use(port)))
        self.assertFalse(app.pid_alive(pid))

    def test_pid_reuse_wrong_start_time_not_adopted(self):
        card = app.ServerCard(name="reuse", cwd=str(self.tmp),
                              command="true", port=0)
        self.cards.append(card)
        state = {
            card.id: {
                "pid": os.getpid(),
                "pid_start": "wrong-start-time",
                "pgid": os.getpid(),
                "port": 0,
                "started_at": time.time(),
            }
        }
        app.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        self.pm = app.ProcessManager()
        self.assertEqual(self.pm.status(card), "stopped")
        self.assertEqual(self.pm.get(card).adopted_pid, 0)
        self.pm.stop(card)  # không được kill chính tiến trình test
        self.assertTrue(app.pid_alive(os.getpid()))

    def test_old_state_port_only_adopted_and_stopped(self):
        port = free_port()
        self.ports.append(port)
        child = subprocess.Popen(
            [sys.executable, "-m", "http.server", str(port),
             "--bind", "127.0.0.1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        try:
            self.assertTrue(wait_until(lambda: app.port_in_use(port)))
            card = app.ServerCard(
                name="old", cwd=str(self.tmp), command="true", port=port)
            self.cards.append(card)
            app.STATE_FILE.write_text(json.dumps({
                card.id: {"port": port, "started_at": time.time()}
            }), encoding="utf-8")
            self.pm = app.ProcessManager()
            self.assertEqual(self.pm.status(card), "running")
            self.pm.stop(card)
            self.assertFalse(app.port_in_use(port))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_stale_state_cleaned(self):
        card = app.ServerCard(name="stale", cwd=str(self.tmp),
                              command="true", port=free_port())
        self.cards.append(card)
        app.STATE_FILE.write_text(json.dumps({
            card.id: {"pid": 999999999, "port": card.port,
                      "started_at": time.time()}
        }), encoding="utf-8")
        self.pm = app.ProcessManager()
        self.assertEqual(self.pm.status(card), "stopped")
        saved = json.loads(app.STATE_FILE.read_text(encoding="utf-8"))
        self.assertNotIn(card.id, saved)


class RestartAutoTests(Base):
    def test_restart_race_no_duplicate_exit(self):
        self.pm = app.ProcessManager()
        card = app.ServerCard(
            name="race", cwd=str(self.tmp),
            command=("python3 -c \"import time; time.sleep(0.6); "
                     "print('finished')\""))
        self.cards.append(card)
        self.assertIsNone(self.pm.start(card))
        time.sleep(0.1)
        self.assertIsNone(self.pm.restart(card))
        self.assertTrue(wait_until(
            lambda: count_phrases(self.pm.get(card).log,
                                  "Server tự tắt ngay sau khi bật") == 1,
            timeout=5))
        time.sleep(0.3)
        lines = self.pm.get(card).log
        self.assertEqual(count_phrases(
            lines, "Server tự tắt ngay sau khi bật"), 1)
        self.assertEqual(self.pm.get(card).exit_code, 0)

    def test_auto_restart_limit_and_manual_reset(self):
        self.pm = app.ProcessManager()
        card = app.ServerCard(
            name="auto", cwd=str(self.tmp),
            command="python3 -c \"print('boom'); raise SystemExit(2)\"",
            auto_restart=True)
        self.cards.append(card)
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(
            lambda: count_phrases(self.pm.get(card).log,
                                  "Tự bật lại lần") == 5,
            timeout=8))
        time.sleep(0.5)
        lines = self.pm.get(card).log
        self.assertEqual(count_phrases(lines, "Tự bật lại lần"), 5)
        self.assertEqual(self.pm.get(card).restarts, 5)
        self.assertEqual(self.pm.status(card), "crashed")
        card.auto_restart = False
        self.assertIsNone(self.pm.start(card))
        self.assertEqual(self.pm.get(card).restarts, 0)
        wait_until(lambda: self.pm.status(card) == "crashed")

    def test_auto_restart_cancelled_by_stop(self):
        app.AUTO_RESTART_DELAY = 0.4
        self.pm = app.ProcessManager()
        card = app.ServerCard(
            name="cancel", cwd=str(self.tmp),
            command="python3 -c \"print('boom'); raise SystemExit(2)\"",
            auto_restart=True)
        self.cards.append(card)
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(
            lambda: count_phrases(self.pm.get(card).log,
                                  "Tự bật lại lần") >= 1))
        self.pm.stop(card)
        time.sleep(0.8)
        lines = self.pm.get(card).log
        self.assertEqual(count_phrases(lines, "Tự bật lại lần"), 1)
        self.assertEqual(self.pm.status(card), "stopped")


class ConfigHelperTests(Base):
    def test_load_cards_creates_samples_and_permissions(self):
        cards = app.load_cards()
        self.assertEqual(len(cards), 2)
        self.assertTrue(app.CONFIG_FILE.exists())
        self.assertEqual(stat.S_IMODE(os.stat(app.CONFIG_FILE).st_mode),
                         0o600)
        self.assertEqual(stat.S_IMODE(os.stat(app.CONFIG_DIR).st_mode),
                         0o700)
        app.save_state({"a": {"pid": 1}})
        self.assertEqual(stat.S_IMODE(os.stat(app.STATE_FILE).st_mode),
                         0o600)
        self.assertEqual(app.load_state(), {"a": {"pid": 1}})

    def test_corrupt_config_not_overwritten(self):
        app.CONFIG_FILE.write_text("{hỏng", encoding="utf-8")
        cards = app.load_cards()
        self.assertEqual(len(cards), 2)
        self.assertEqual(app.CONFIG_FILE.read_text(encoding="utf-8"),
                         "{hỏng")
        self.assertTrue(app.CONFIG_FILE.with_suffix(".json.hong").exists())
        self.assertTrue(app.last_load_warning)

    def test_partial_invalid_config_keeps_valid_cards(self):
        payload = [
            {"name": "Good", "cwd": "/tmp", "command": "echo hi",
             "port": 3001},
            {"name": "BadPort", "cwd": "/tmp", "command": "echo hi",
             "port": "abc"},
            {"name": "", "cwd": "/tmp", "command": "echo hi"},
            {"name": "NumericStringPort", "cwd": "/tmp",
             "command": "echo hi", "port": "3002"},
        ]
        text = json.dumps(payload)
        app.CONFIG_FILE.write_text(text, encoding="utf-8")
        cards = app.load_cards()
        names = [c.name for c in cards]
        self.assertEqual(names, ["Good", "NumericStringPort"])
        self.assertEqual(cards[1].port, 3002)
        self.assertEqual(app.CONFIG_FILE.read_text(encoding="utf-8"), text)
        self.assertTrue(app.last_load_warning)

    def test_import_cards_validates(self):
        existing = [app.ServerCard(name="A", cwd="/tmp", command="true")]
        path = self.tmp / "import.json"
        path.write_text(json.dumps([
            {"name": "A", "cwd": "/tmp", "command": "true"},
            {"name": "B", "cwd": "/tmp", "command": "echo b",
             "port": 1234},
            {"name": "C", "cwd": "/tmp", "command": "true", "port": "x"},
            "junk",
        ]), encoding="utf-8")
        added, skipped = app.import_cards(path, existing)
        self.assertEqual(added, 1)
        self.assertEqual(skipped, 3)
        self.assertEqual([c.name for c in existing], ["A", "B"])
        self.assertNotEqual(existing[1].id, "")
        path.write_text("{\"not\": \"a list\"}", encoding="utf-8")
        with self.assertRaises(ValueError):
            app.import_cards(path, existing)

    def test_export_import_roundtrip(self):
        cards = [app.ServerCard(name="X", cwd="/tmp", command="true",
                                port=4000, pinned=True)]
        out = self.tmp / "out.json"
        app.export_cards(out, cards)
        imported = []
        added, skipped = app.import_cards(out, imported)
        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(imported[0].name, "X")
        self.assertEqual(imported[0].port, 4000)
        self.assertTrue(imported[0].pinned)

    def test_parse_env_and_guess_command(self):
        env = app.parse_env("# c\n A = 1 \nB='x y'\nexport=no\nBAD\n")
        self.assertEqual(env["A"], "1")
        self.assertEqual(env["B"], "x y")
        self.assertNotIn("BAD", env)

        proj = self.tmp / "proj"
        proj.mkdir()
        (proj / "package.json").write_text(json.dumps({
            "scripts": {"start": "node server.js"},
            "port": "localhost:4567",
        }), encoding="utf-8")
        cmd, port, url = app.guess_command(str(proj))
        self.assertEqual(cmd, "npm start")
        self.assertEqual(port, 4567)
        self.assertEqual(url, "http://localhost:4567")

        pyproj = self.tmp / "pyproj"
        pyproj.mkdir()
        (pyproj / "server.py").write_text(
            "PORT = 5123\n", encoding="utf-8")
        cmd, port, url = app.guess_command(str(pyproj))
        self.assertEqual(cmd, "python3 server.py")
        self.assertEqual(port, 5123)

        empty = self.tmp / "empty"
        empty.mkdir()
        self.assertEqual(app.guess_command(str(empty)), ("", 0, ""))

    def test_validate_form_and_filter(self):
        cards = [
            app.ServerCard(name="Học Sinh", cwd="/tmp", command="true",
                           pinned=False),
            app.ServerCard(name="IOE Bot", cwd="/tmp", command="true",
                           pinned=True),
        ]
        clean, problems = app.validate_card_form({
            "name": "Học Sinh", "cwd": "/tmp", "command": "true",
            "port": "", "url": "", "stop_command": "", "env": "",
        }, cards)
        self.assertIsNone(clean)
        self.assertIn("đã có thẻ trùng tên", problems)

        clean, problems = app.validate_card_form({
            "name": "Học Sinh", "cwd": "/tmp", "command": "true",
            "port": "abc", "url": "ftp://x", "stop_command": "", "env": "",
        }, cards)
        self.assertIsNone(clean)
        self.assertTrue(any("cổng" in p for p in problems))
        self.assertTrue(any("URL" in p for p in problems))

        clean, problems = app.validate_card_form({
            "name": "Học Sinh", "cwd": "/tmp", "command": "true",
            "port": "", "url": "", "stop_command": "", "env": "",
        }, cards, editing_card=cards[0])
        self.assertEqual(problems, [])
        self.assertEqual(clean["port"], 0)

        self.assertEqual([c.name for c in app.filter_sort_cards(cards, "hoc")],
                         ["Học Sinh"])
        self.assertEqual([c.name for c in app.filter_sort_cards(cards, "ioe")],
                         ["IOE Bot"])

    def test_fmt_uptime(self):
        self.assertEqual(app.fmt_uptime(-5), "0 giây")
        self.assertEqual(app.fmt_uptime(65), "1 phút 5 giây")
        self.assertEqual(app.fmt_uptime(3660), "1 giờ 1 phút")

    def test_non_utf8_output_does_not_kill_reader(self):
        self.pm = app.ProcessManager()
        cmd = (
            "python3 -u -c \""
            "import sys; "
            "sys.stdout.buffer.write(b'\\xff\\xfe\\n'); "
            "sys.stdout.buffer.flush(); "
            "print('after-bad-bytes', flush=True)\""
        )
        card = app.ServerCard(name="utf8", cwd=str(self.tmp), command=cmd)
        self.cards.append(card)
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(
            lambda: any("after-bad-bytes" in l for l in self.pm.get(card).log)
        ))

    def test_stop_command_receives_card_env(self):
        self.pm = app.ProcessManager()
        marker = self.tmp / "stop_env.txt"
        card = app.ServerCard(
            name="stop-env",
            cwd=str(self.tmp),
            command="sleep 30",
            stop_command=f'printf "%s" "$MY_STOP_TOKEN" > "{marker}"',
            env="MY_STOP_TOKEN=ok-123",
        )
        self.cards.append(card)
        self.assertIsNone(self.pm.start(card))
        self.assertTrue(wait_until(lambda: self.pm.status(card) == "running"))
        self.pm.stop(card)
        self.assertTrue(marker.exists())
        self.assertEqual(marker.read_text(encoding="utf-8"), "ok-123")

    def test_parse_env_uses_resolved_path_and_allows_override(self):
        env_default = app.parse_env("FOO=bar")
        self.assertEqual(env_default["FOO"], "bar")
        self.assertTrue(env_default.get("PATH"))
        env_custom = app.parse_env("PATH=/custom/bin:/usr/bin")
        self.assertEqual(env_custom["PATH"], "/custom/bin:/usr/bin")

    def test_app_ctk_imports_shared_helpers(self):
        try:
            import app_ctk  # noqa: F401
        except (ImportError, SystemExit) as e:
            self.skipTest(f"Không import được app_ctk: {e}")


if __name__ == "__main__":
    unittest.main()
