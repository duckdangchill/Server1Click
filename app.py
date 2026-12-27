#!/usr/bin/env python3
"""Server 1 Chạm v3 — bật/tắt các server local bằng một nút bấm.

Chỉ dùng thư viện chuẩn Python (tkinter). Không cần cài thêm gì.
Cấu hình: ~/.config/server-1-cham/servers.json
Trạng thái chạy nền: ~/.config/server-1-cham/state.json
"""
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import uuid
import webbrowser
from dataclasses import dataclass, field, asdict
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "server-1-cham"
CONFIG_FILE = CONFIG_DIR / "servers.json"
STATE_FILE = CONFIG_DIR / "state.json"
MAX_LOG_LINES = 2000
MAX_EVENTS = 10000
AUTO_RESTART_MAX = 5
AUTO_RESTART_DELAY = 3.0
QUICK_EXIT_SECONDS = 5.0
KILL_WAIT_SECONDS = 5.0
PORT_RELEASE_WAIT = 5.0
BACKGROUND_PROBE_SECONDS = 2.0
ERROR_RE = re.compile(
    r"\b(error|exception|traceback|fatal|eaddrinuse)\b|\bfailed\b", re.I)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")

last_load_warning = ""


def clean_line(line):
    return ANSI_RE.sub("", line)


# ---------------------------------------------------------------- cấu hình
@dataclass
class ServerCard:
    name: str
    cwd: str = ""
    command: str = ""
    port: int = 0
    url: str = ""
    stop_command: str = ""
    env: str = ""            # mỗi dòng KEY=VALUE
    pinned: bool = False
    auto_restart: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


def sample_cards():
    home = str(Path.home())
    return [
        ServerCard(
            name="Web Node.js (mẫu)",
            cwd=home,
            command="npm run dev",
            port=3000,
            url="http://localhost:3000",
            pinned=True,
        ),
        ServerCard(
            name="API Python (mẫu)",
            cwd=home,
            command="python3 -m http.server 8000",
            port=8000,
            url="http://localhost:8000",
        ),
    ]


def _secure_dir(path):
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _secure_dir(path.parent)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _str_field(raw, key):
    val = raw.get(key, "")
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    return str(val).strip()


def _bool_field(raw, key):
    val = raw.get(key, False)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def card_from_dict(data, keep_id=True):
    """Chuyển dict -> ServerCard, kiểm tra kiểu dữ liệu chặt chẽ."""
    if not isinstance(data, dict):
        raise ValueError("thẻ không phải object")
    fields = ServerCard.__dataclass_fields__
    raw = {k: v for k, v in data.items() if k in fields}

    name = _str_field(raw, "name")
    if not name:
        raise ValueError("thiếu tên")

    port_raw = raw.get("port", 0)
    if port_raw in (None, ""):
        port = 0
    elif isinstance(port_raw, bool):
        raise ValueError("cổng không hợp lệ")
    elif isinstance(port_raw, int):
        port = port_raw
    elif isinstance(port_raw, str):
        text = port_raw.strip()
        if not text.isdigit():
            raise ValueError("cổng phải là số")
        port = int(text)
    else:
        raise ValueError("cổng không hợp lệ")
    if not 0 <= port <= 65535:
        raise ValueError("cổng phải từ 0 đến 65535")

    env = raw.get("env", "")
    if not isinstance(env, str):
        env = ""

    card_id = _str_field(raw, "id") if keep_id else ""
    if not card_id:
        card_id = uuid.uuid4().hex[:12]

    return ServerCard(
        name=name,
        cwd=_str_field(raw, "cwd"),
        command=_str_field(raw, "command"),
        port=port,
        url=_str_field(raw, "url"),
        stop_command=_str_field(raw, "stop_command"),
        env=env,
        pinned=_bool_field(raw, "pinned"),
        auto_restart=_bool_field(raw, "auto_restart"),
        id=card_id,
    )


def _backup_corrupt_config():
    if not CONFIG_FILE.exists():
        return
    dest = CONFIG_FILE.with_suffix(".json.hong")
    if dest.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = CONFIG_FILE.with_name(f"servers.json.hong-{stamp}")
    try:
        shutil.copy2(CONFIG_FILE, dest)
    except Exception:
        pass


def load_cards():
    global last_load_warning
    last_load_warning = ""
    if not CONFIG_FILE.exists():
        cards = sample_cards()
        save_cards(cards)
        return cards
    _secure_dir(CONFIG_DIR)
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except OSError:
        pass

    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("cấu hình không phải danh sách")
    except Exception as e:
        _backup_corrupt_config()
        last_load_warning = (
            f"Không đọc được cấu hình ({e}). Đã giữ bản sao lưu; "
            "đang tạm dùng thẻ mẫu, file cũ chưa bị ghi đè.")
        return sample_cards()

    cards = []
    skipped = 0
    for item in data:
        try:
            cards.append(card_from_dict(item))
        except Exception:
            skipped += 1

    if skipped:
        _backup_corrupt_config()
        last_load_warning = (
            f"Đã bỏ qua {skipped} thẻ không hợp lệ trong cấu hình "
            "(bản gốc đã được sao lưu).")

    # đảm bảo id không trùng
    seen = set()
    for c in cards:
        if not c.id or c.id in seen:
            c.id = uuid.uuid4().hex[:12]
        seen.add(c.id)
    return cards


def save_cards(cards):
    _atomic_write(CONFIG_FILE, json.dumps(
        [asdict(c) for c in cards], ensure_ascii=False, indent=2))


def load_state():
    if STATE_FILE.exists():
        _secure_dir(STATE_FILE.parent)
        try:
            os.chmod(STATE_FILE, 0o600)
        except OSError:
            pass
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items()
                if isinstance(k, str) and isinstance(v, dict)}
    except Exception:
        return {}


def save_state(state):
    try:
        _atomic_write(STATE_FILE, json.dumps(state, ensure_ascii=False))
    except Exception:
        pass


def parse_cards_payload(data):
    """Kiểm tra dữ liệu JSON nhập vào -> (danh sách thẻ hợp lệ, số bỏ qua)."""
    if not isinstance(data, list):
        raise ValueError("Tệp phải chứa một danh sách thẻ (JSON array).")
    parsed = []
    skipped = 0
    for item in data:
        try:
            parsed.append(card_from_dict(item, keep_id=False))
        except Exception:
            skipped += 1
    return parsed, skipped


def import_cards(path, existing):
    """Nhập thẻ từ file JSON vào danh sách existing. -> (đã thêm, bỏ qua)"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    parsed, skipped = parse_cards_payload(data)
    names = {c.name for c in existing}
    added = 0
    for card in parsed:
        if card.name in names:
            skipped += 1
            continue
        card.id = uuid.uuid4().hex[:12]
        existing.append(card)
        names.add(card.name)
        added += 1
    return added, skipped


def export_cards(path, cards):
    Path(path).write_text(json.dumps(
        [asdict(c) for c in cards], ensure_ascii=False, indent=2),
        encoding="utf-8")


# ---------------------------------------------------------------- tiện ích
def _proc_stat(pid):
    """-> (state, starttime) từ /proc/<pid>/stat, hoặc (None, None)."""
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8")
        rest = raw.rsplit(") ", 1)[1].split()
        return rest[0], rest[19]
    except Exception:
        return None, None


def _pid_start_time(pid):
    return _proc_stat(pid)[1]


def pid_alive(pid, expected_start=None):
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except Exception:
        return False
    state, start = _proc_stat(pid)
    if state is None:
        # không có /proc (hiếm): chỉ tin được khi không cần xác minh
        return expected_start in (None, "")
    if state == "Z":
        return False
    if expected_start not in (None, ""):
        return str(expected_start) == str(start)
    return True


def _connect_port(family, addr, port):
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            return s.connect_ex((addr, port)) == 0
    except OSError:
        return False


def port_in_use(port):
    try:
        port = int(port)
    except Exception:
        return False
    if not 1 <= port <= 65535:
        return False
    if _connect_port(socket.AF_INET, "127.0.0.1", port):
        return True
    if socket.has_ipv6 and _connect_port(socket.AF_INET6, "::1", port):
        return True
    return False


def pids_on_port(port):
    """Các PID (cùng UID) đang LISTEN trên cổng, dùng /proc (Linux)."""
    try:
        port = int(port)
    except Exception:
        return []
    if not 1 <= port <= 65535:
        return []
    inodes = set()
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name, encoding="utf-8") as f:
                next(f, None)
                for line in f:
                    parts = line.split()
                    if len(parts) < 10:
                        continue
                    local, state, inode = parts[1], parts[3], parts[9]
                    try:
                        if state != "0A" or inode == "0":
                            continue
                        if int(local.rsplit(":", 1)[1], 16) == port:
                            inodes.add(inode)
                    except Exception:
                        continue
        except OSError:
            continue
    if not inodes:
        return []
    wanted = {f"socket:[{i}]" for i in inodes}
    uid = os.getuid()
    found = set()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            fd_dir = f"/proc/{pid}/fd"
            for fd in os.listdir(fd_dir):
                try:
                    if os.readlink(f"{fd_dir}/{fd}") in wanted:
                        found.add(pid)
                        break
                except OSError:
                    continue
        except OSError:
            continue
    return sorted(found)


_USER_PATH_CACHE = None
_USER_PATH_LOCK = threading.Lock()
_PATH_MARK_START = "__S1C_PATH_START__"
_PATH_MARK_END = "__S1C_PATH_END__"


def _merge_paths(*path_lists):
    seen = set()
    merged = []
    for raw in path_lists:
        if not raw:
            continue
        for part in str(raw).split(os.pathsep):
            part = part.strip()
            if part and part not in seen:
                seen.add(part)
                merged.append(part)
    return os.pathsep.join(merged)


def resolve_user_path(force_refresh=False):
    """Lấy PATH thật từ login+interactive shell của user 1 lần (để nhận nvm/fnm/volta/pyenv
    kể cả khi mở app từ icon .desktop)."""
    global _USER_PATH_CACHE
    with _USER_PATH_LOCK:
        if _USER_PATH_CACHE is not None and not force_refresh:
            return _USER_PATH_CACHE
        shell_path = ""
        if os.path.exists("/bin/bash"):
            try:
                out = subprocess.run(
                    [
                        "/bin/bash", "-lic",
                        f'printf "{_PATH_MARK_START}%s{_PATH_MARK_END}" "$PATH"',
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=3,
                )
                s = out.stdout or ""
                if _PATH_MARK_START in s and _PATH_MARK_END in s:
                    shell_path = s.split(_PATH_MARK_START, 1)[1].split(
                        _PATH_MARK_END, 1
                    )[0]
            except Exception:
                shell_path = ""
        home = Path.home()
        extra_dirs = [
            str(p) for p in (
                home / ".volta" / "bin",
                home / ".bun" / "bin",
                home / ".local" / "share" / "mise" / "shims",
                home / ".asdf" / "shims",
                home / ".pyenv" / "shims",
                home / ".cargo" / "bin",
                home / ".local" / "bin",
            )
            if p.is_dir()
        ]
        _USER_PATH_CACHE = _merge_paths(
            shell_path,
            os.pathsep.join(extra_dirs),
            os.environ.get("PATH", ""),
        )
        return _USER_PATH_CACHE


def parse_env(text):
    env = dict(os.environ)
    resolved_path = resolve_user_path()
    if resolved_path:
        env["PATH"] = resolved_path
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if not k:
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        env[k] = v
    return env


def guess_command(cwd):
    """Tự nhận diện lệnh chạy + cổng từ thư mục dự án. -> (command, port, url)"""
    p = Path(os.path.expanduser(cwd))
    pkg = p / "package.json"
    if pkg.exists():
        try:
            text = pkg.read_text(encoding="utf-8")
            data = json.loads(text)
            scripts = data.get("scripts", {}) if isinstance(data, dict) else {}
            if not isinstance(scripts, dict):
                scripts = {}
            if "start" in scripts:
                cmd = "npm start"
            elif "dev" in scripts:
                cmd = "npm run dev"
            elif (p / "index.js").exists():
                cmd = "node index.js"
            else:
                cmd = "npm start"
            m = re.search(r"(?:\bPORT\s*[=:]\s*|localhost:)(\d{4,5})\b", text)
            port = int(m.group(1)) if m else 3000
            if not 1 <= port <= 65535:
                port = 3000
            return cmd, port, f"http://localhost:{port}"
        except Exception:
            return "npm start", 3000, "http://localhost:3000"
    for name in ("server.py", "app.py", "main.py", "run_server.py"):
        if (p / name).exists():
            cmd = f"python3 {name}"
            port = 0
            try:
                text = (p / name).read_text(
                    encoding="utf-8", errors="ignore")
                m = re.search(r"\bport\s*=\s*(\d{4,5})\b", text, re.I)
                if m:
                    cand = int(m.group(1))
                    if 1 <= cand <= 65535:
                        port = cand
            except Exception:
                pass
            url = f"http://localhost:{port}" if port else ""
            return cmd, port, url
    return "", 0, ""


def validate_card_form(vals, cards, editing_card=None):
    """Kiểm tra dữ liệu form. -> (dict đã chuẩn hóa hoặc None, list lỗi)"""
    vals = {k: (v or "").strip() for k, v in vals.items()}
    problems = []
    if not vals.get("name"):
        problems.append("thiếu tên")
    cwd = vals.get("cwd", "")
    if not cwd:
        problems.append("thiếu thư mục")
    elif not os.path.isdir(os.path.expanduser(cwd)):
        problems.append("thư mục không tồn tại")
    if not vals.get("command"):
        problems.append("thiếu lệnh chạy")
    port = 0
    if vals.get("port"):
        try:
            port = int(vals["port"])
            if not 1 <= port <= 65535:
                problems.append("cổng phải từ 1 đến 65535")
        except ValueError:
            problems.append("cổng phải là số")
    url = vals.get("url", "")
    if url and not url.startswith(("http://", "https://")):
        problems.append("URL phải bắt đầu bằng http:// hoặc https://")
    if any(c.name == vals.get("name") and c is not editing_card
           for c in cards):
        problems.append("đã có thẻ trùng tên")
    if problems:
        return None, problems
    clean = dict(vals)
    clean["port"] = port
    return clean, []


def _fold(text):
    text = unicodedata.normalize("NFD", (text or "").casefold())
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    return text.replace("đ", "d")


def filter_sort_cards(cards, query):
    q = _fold(query)
    visible = [c for c in cards if q in _fold(c.name)]
    return sorted(visible, key=lambda c: (not c.pinned, _fold(c.name), c.name))


class UiBridge:
    """Đưa callback từ thread phụ về main thread (thread-safe)."""

    def __init__(self):
        self._q = queue.Queue()

    def post(self, fn):
        self._q.put(fn)

    def drain(self):
        while True:
            try:
                fn = self._q.get_nowait()
            except queue.Empty:
                return
            try:
                fn()
            except Exception:
                traceback.print_exc()


# ---------------------------------------------------------------- tiến trình
@dataclass
class RunHandle:
    proc: subprocess.Popen
    pgid: int
    started_at: float
    intentional: bool = False
    token: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass
class RunningServer:
    card: ServerCard
    current: RunHandle = None
    log: list = field(default_factory=list)
    exit_code: int = None
    exit_time: float = 0.0
    started_at: float = 0.0
    intentional_stop: bool = False
    adopted_pid: int = 0
    adopted_pgid: int = 0
    adopted_start: str = ""
    port_tracked: bool = False
    port_value: int = 0
    has_new_error: bool = False
    restarts: int = 0
    op_lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False)
    auto_gen: int = 0

    @property
    def alive(self):
        run = self.current
        if run is not None and run.proc.poll() is None:
            return True
        if self.adopted_pid and pid_alive(
                self.adopted_pid, self.adopted_start or None):
            return True
        port = self.port_value or self.card.port
        if (self.started_at and port and self.port_tracked
                and not self.intentional_stop
                and port_in_use(port)):
            return True
        return False

    @property
    def pid(self):
        run = self.current
        if run is not None and run.proc.poll() is None:
            return run.proc.pid
        return self.adopted_pid or 0


class ProcessManager:
    def __init__(self):
        self._lock = threading.RLock()
        self.servers = {}            # card.id -> RunningServer
        self.events = queue.Queue(maxsize=MAX_EVENTS)  # (card.id, dòng log)
        self.state = load_state()    # card.id -> {...}

    # ----- tiện ích nội bộ
    def _save_state_locked(self):
        try:
            save_state(self.state)
        except Exception:
            pass

    def _put_event(self, item):
        try:
            self.events.put_nowait(item)
        except queue.Full:
            try:
                self.events.get_nowait()
            except queue.Empty:
                pass
            try:
                self.events.put_nowait(item)
            except queue.Full:
                pass

    def _push(self, rs, line):
        line = clean_line(line)
        if not line.startswith("["):
            line = time.strftime("[%H:%M:%S] ") + line
        with self._lock:
            rs.log.append(line)
            if len(rs.log) > MAX_LOG_LINES:
                del rs.log[: len(rs.log) - MAX_LOG_LINES]
            if ERROR_RE.search(line) and not line.startswith("[app]"):
                rs.has_new_error = True
        self._put_event((rs.card.id, line))

    def ack_errors(self, card_id):
        with self._lock:
            rs = self.servers.get(card_id)
            if rs is not None:
                rs.has_new_error = False

    @staticmethod
    def _to_int(value, default=0):
        try:
            return int(value)
        except Exception:
            return default

    @staticmethod
    def _to_float(value, default=0.0):
        try:
            return float(value)
        except Exception:
            return default

    def get(self, card):
        with self._lock:
            rs = self.servers.get(card.id)
            if rs is None:
                rs = RunningServer(card=card)
                saved = self.state.get(card.id)
                if not isinstance(saved, dict):
                    saved = {}
                adopted = False
                pid = self._to_int(saved.get("pid"), 0)
                pid_start = saved.get("pid_start")
                if pid > 0 and pid_alive(
                        pid, str(pid_start) if pid_start not in (None, "") else None):
                    rs.adopted_pid = pid
                    rs.adopted_pgid = self._to_int(
                        saved.get("pgid"), pid) or pid
                    rs.adopted_start = str(pid_start) if pid_start not in (
                        None, "") else ""
                    rs.started_at = self._to_float(saved.get("started_at"), 0.0)
                    rs.port_value = self._to_int(saved.get("port"), 0) or card.port
                    rs.port_tracked = bool(rs.port_value)
                    rs.log.append(
                        "[app] Nhận lại server đang chạy nền từ phiên trước.")
                    adopted = True
                elif saved.get("started_at") and card.port:
                    saved_port = self._to_int(saved.get("port"), card.port)
                    if not 1 <= saved_port <= 65535:
                        saved_port = card.port
                    if port_in_use(saved_port):
                        rs.started_at = self._to_float(
                            saved.get("started_at"), time.time())
                        rs.port_value = saved_port
                        rs.port_tracked = True
                        pg = self._to_int(
                            saved.get("pgid") or saved.get("pid"), 0)
                        if pg > 0:
                            rs.adopted_pgid = pg
                        rs.log.append(
                            "[app] Nhận lại server đang chạy nền qua cổng "
                            f"{saved_port} từ phiên trước.")
                        adopted = True
                if not adopted and card.id in self.state:
                    self.state.pop(card.id, None)
                    self._save_state_locked()
                self.servers[card.id] = rs
            rs.card = card
            return rs

    def forget(self, card):
        with self._lock:
            self.servers.pop(card.id, None)
            if card.id in self.state:
                self.state.pop(card.id, None)
                self._save_state_locked()

    def start(self, card, from_auto=False):
        rs = self.get(card)
        with rs.op_lock:
            if not from_auto:
                rs.restarts = 0
                with self._lock:
                    rs.auto_gen += 1
            with self._lock:
                if rs.alive:
                    return "đang chạy rồi"
            cwd = os.path.expanduser(card.cwd or "~")
            if not os.path.isdir(cwd):
                return f"thư mục không tồn tại: {cwd}"
            if not card.command.strip():
                return "chưa có lệnh chạy"
            port_before = port_in_use(card.port) if card.port else False
            started = time.time()
            with self._lock:
                rs.current = None
                rs.intentional_stop = False
                rs.exit_code = None
                rs.exit_time = 0.0
                rs.has_new_error = False
                rs.adopted_pid = 0
                rs.adopted_pgid = 0
                rs.adopted_start = ""
                rs.started_at = started
                rs.port_value = card.port
                rs.port_tracked = bool(card.port) and not port_before
            try:
                proc = subprocess.Popen(
                    card.command, shell=True, cwd=cwd,
                    env=parse_env(card.env),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    bufsize=1, start_new_session=True,
                    executable="/bin/bash",
                )
            except Exception as e:
                with self._lock:
                    rs.exit_code = -1
                    rs.exit_time = time.time()
                    self.state.pop(card.id, None)
                    self._save_state_locked()
                self._push(rs, f"[app] Không chạy được lệnh: {e}")
                return str(e)
            run = RunHandle(proc=proc, pgid=proc.pid, started_at=started)
            with self._lock:
                rs.current = run
                self.state[card.id] = {
                    "pid": proc.pid,
                    "pid_start": _pid_start_time(proc.pid) or "",
                    "pgid": run.pgid,
                    "port": card.port,
                    "started_at": started,
                    "command": card.command,
                }
                self._save_state_locked()
            self._push(rs, f"[app] ▶ {card.command}  (cwd: {cwd})")
            threading.Thread(
                target=self._reader, args=(rs, run), daemon=True).start()
            return None

    def _reader(self, rs, run):
        proc = run.proc
        code = -1
        try:
            try:
                for line in proc.stdout:
                    self._push(rs, line.rstrip("\n"))
            except Exception:
                pass
            try:
                code = proc.wait()
            except Exception:
                pass
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
        now = time.time()
        with self._lock:
            is_current = rs.current is run
            if is_current:
                rs.exit_code = code
                rs.exit_time = now
        if not is_current or run.intentional:
            return

        port = rs.port_value or rs.card.port
        # Script bật nền có thể thoát trước khi server kịp mở cổng:
        # chờ một chút để tránh báo nhầm "tự tắt ngay sau khi bật".
        if port and rs.port_tracked and code == 0:
            deadline = time.time() + BACKGROUND_PROBE_SECONDS
            while not port_in_use(port) and time.time() < deadline:
                with self._lock:
                    if run.intentional or rs.current is not run:
                        return
                time.sleep(0.05)
        with self._lock:
            if rs.current is not run:
                return
            rs.current = None
        if port and rs.port_tracked and port_in_use(port):
            self._push(
                rs,
                "[app] Script bật đã xong, server đang chạy nền "
                f"(cổng {port} đang nghe).")
            with self._lock:
                entry = self.state.get(rs.card.id)
                if entry is not None:
                    entry["pid"] = 0
                    entry["pgid"] = run.pgid
                    entry["port"] = port
                    self._save_state_locked()
            return

        # Tiến trình đã chết và cổng không còn nghe: tắt theo dõi cổng để
        # không nhận nhầm server khác mở cùng cổng sau này.
        with self._lock:
            rs.port_tracked = False
        ran = now - run.started_at
        if code == 0 and ran < QUICK_EXIT_SECONDS:
            self._push(
                rs, "[app] ■ Server tự tắt ngay sau khi bật, "
                    "xem log ở trên để biết lý do.")
        else:
            self._push(
                rs, f"[app] ■ Tiến trình kết thúc, mã thoát {code}")
        with self._lock:
            self.state.pop(rs.card.id, None)
            self._save_state_locked()
            should_restart = (rs.card.auto_restart
                              and not run.intentional
                              and rs.restarts < AUTO_RESTART_MAX)
            gen = rs.auto_gen
            attempt = 0
            if should_restart:
                rs.restarts += 1
                attempt = rs.restarts
        if not should_restart:
            return
        self._push(
            rs,
            f"[app] Tự bật lại lần {attempt}/{AUTO_RESTART_MAX} "
            f"sau {AUTO_RESTART_DELAY:g} giây…")
        if self._wait_auto_cancel(rs, gen, AUTO_RESTART_DELAY):
            return
        with rs.op_lock:
            with self._lock:
                if rs.intentional_stop or rs.auto_gen != gen:
                    return
            err = self.start(rs.card, from_auto=True)
        if err and err != "đang chạy rồi":
            self._push(rs, f"[app] Không tự bật lại được: {err}")

    @staticmethod
    def _wait_auto_cancel(rs, gen, seconds):
        end = time.time() + max(0.0, seconds)
        while True:
            with rs.op_lock:
                if rs.auto_gen != gen or rs.intentional_stop:
                    return True
            remaining = end - time.time()
            if remaining <= 0:
                return False
            time.sleep(min(0.1, remaining))

    def _terminate_pid(self, pid, expected_start=None, pgid=0, group=True):
        if not pid_alive(pid, expected_start):
            return

        def send(sig):
            if group and pgid and pgid > 0:
                try:
                    os.killpg(pgid, sig)
                    return
                except OSError:
                    pass
            try:
                os.kill(pid, sig)
            except OSError:
                pass

        send(signal.SIGTERM)
        deadline = time.time() + KILL_WAIT_SECONDS
        while time.time() < deadline:
            if not pid_alive(pid, expected_start):
                return
            time.sleep(0.05)
        send(signal.SIGKILL)
        deadline = time.time() + 1.0
        while time.time() < deadline and pid_alive(pid, expected_start):
            time.sleep(0.05)

    def stop(self, card):
        rs = self.get(card)
        with rs.op_lock:
            with self._lock:
                rs.auto_gen += 1
                alive = rs.alive
                run = rs.current
                adopted_pid = rs.adopted_pid
                adopted_start = rs.adopted_start
                adopted_pgid = rs.adopted_pgid
                port = rs.port_value or card.port
                port_tracked = rs.port_tracked
            if not alive:
                with self._lock:
                    rs.intentional_stop = True
                    if run is not None:
                        run.intentional = True
                    rs.current = None
                    rs.adopted_pid = 0
                    rs.adopted_pgid = 0
                    rs.adopted_start = ""
                    rs.port_tracked = False
                    rs.started_at = 0.0
                    if card.id in self.state:
                        self.state.pop(card.id, None)
                        self._save_state_locked()
                return None

            with self._lock:
                rs.intentional_stop = True
                if run is not None:
                    run.intentional = True

            if card.stop_command.strip():
                self._push(rs, f"[app] Chạy lệnh tắt: {card.stop_command}")
                stop_cwd = os.path.expanduser(card.cwd or "~")
                if not os.path.isdir(stop_cwd):
                    stop_cwd = str(Path.home())
                try:
                    out = subprocess.run(
                        card.stop_command, shell=True,
                        executable="/bin/bash",
                        cwd=stop_cwd,
                        env=parse_env(card.env),
                        capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=30)
                    for line in (out.stdout + out.stderr).splitlines():
                        self._push(rs, line)
                except Exception as e:
                    self._push(rs, f"[app] Lệnh tắt lỗi: {e}")

            if run is not None and run.proc.poll() is None:
                self._terminate_pid(
                    run.proc.pid, expected_start=None,
                    pgid=run.pgid, group=True)
            if adopted_pid and pid_alive(
                    adopted_pid, adopted_start or None):
                self._terminate_pid(
                    adopted_pid, expected_start=adopted_start or None,
                    pgid=adopted_pgid or adopted_pid, group=True)

            # server nền không còn process trực tiếp: tìm process đang giữ cổng
            if port and (port_tracked or run is not None or adopted_pid):
                if port_in_use(port):
                    pids = pids_on_port(port)
                    if pids:
                        self._push(
                            rs, f"[app] Tắt tiến trình đang giữ cổng {port}: "
                                + ", ".join(f"pid {p}" for p in pids))
                    for pid in pids:
                        self._terminate_pid(
                            pid, expected_start=None, pgid=0, group=False)
                deadline = time.time() + PORT_RELEASE_WAIT
                while time.time() < deadline and port_in_use(port):
                    time.sleep(0.1)
                if port_in_use(port):
                    self._push(
                        rs, f"[app] ⚠ Cổng {port} vẫn còn chương trình khác "
                            "đang nghe.")

            with self._lock:
                if rs.current is run:
                    rs.current = None
                rs.adopted_pid = 0
                rs.adopted_pgid = 0
                rs.adopted_start = ""
                rs.port_tracked = False
                rs.started_at = 0.0
                if card.id in self.state:
                    self.state.pop(card.id, None)
                    self._save_state_locked()
            self._push(rs, "[app] ■ Đã tắt theo yêu cầu.")
            return None

    def restart(self, card):
        self.stop(card)
        if card.port:
            deadline = time.time() + PORT_RELEASE_WAIT
            while time.time() < deadline and port_in_use(card.port):
                time.sleep(0.1)
        rs = self.get(card)
        with rs.op_lock:
            rs.restarts = 0
        return self.start(card)

    def status(self, card):
        """-> 'running' | 'crashed' | 'stopped'"""
        rs = self.get(card)
        with self._lock:
            if rs.alive:
                return "running"
            if rs.intentional_stop:
                return "stopped"
            if rs.exit_code is None:
                return "stopped"
            if rs.exit_code != 0:
                return "crashed"
            if (rs.exit_time and rs.started_at
                    and rs.exit_time - rs.started_at < QUICK_EXIT_SECONDS):
                return "crashed"
            return "stopped"

    def any_running(self, cards):
        for c in cards:
            rs = self.get(c)
            with self._lock:
                if rs.alive:
                    return True
        return False

    def stop_all(self, cards):
        for c in cards:
            rs = self.get(c)
            with self._lock:
                alive = rs.alive
            if alive:
                self.stop(c)


# ---------------------------------------------------------------- giao diện
C = {
    "bg": "#16181d", "panel": "#1e2128", "card": "#262b34",
    "card_sel": "#2f3644", "text": "#e8eaf0", "muted": "#9aa3b2",
    "green": "#3fb96f", "red": "#e5534b", "grey": "#6b7280",
    "accent": "#4c8dff", "danger": "#c93a34",
    "log_bg": "#101216", "border": "#333a47", "yellow": "#e3b341",
}
STATUS_STYLE = {
    "running": ("● ĐANG CHẠY", C["green"]),
    "crashed": ("● ĐÃ CHẾT / LỖI", C["red"]),
    "stopped": ("● ĐÃ DỪNG", C["grey"]),
}
FONT = "DejaVu Sans"
MONO = "DejaVu Sans Mono"


def fmt_uptime(sec):
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec} giây"
    if sec < 3600:
        return f"{sec // 60} phút {sec % 60} giây"
    return f"{sec // 3600} giờ {(sec % 3600) // 60} phút"


def build_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox

    pm = ProcessManager()
    cards = load_cards()
    ui = UiBridge()
    state = {"selected": cards[0].id if cards else None,
             "search": "", "closing": False, "closed": False}

    def btn(parent, text, cmd, bg, fg="#ffffff", size=11):
        return tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg,
                         activebackground=bg, activeforeground=fg,
                         font=(FONT, size, "bold"), relief="flat", bd=0,
                         padx=14, pady=7, cursor="hand2")

    root = tk.Tk()
    root.title("Server 1 Chạm")
    root.geometry("1100x700")
    root.minsize(900, 560)
    root.configure(bg=C["bg"])

    # ----- thanh trên
    top = tk.Frame(root, bg=C["bg"])
    top.pack(fill="x", padx=16, pady=(14, 8))
    tk.Label(top, text="⚡ Server 1 Chạm", bg=C["bg"], fg=C["text"],
             font=(FONT, 18, "bold")).pack(side="left")
    tk.Label(top, text="bấm là chạy, khỏi cd, khỏi gõ lệnh",
             bg=C["bg"], fg=C["muted"], font=(FONT, 11)).pack(
                 side="left", padx=12, pady=(6, 0))
    btn(top, "＋ Thêm server", lambda: edit_dialog(None),
        C["accent"]).pack(side="right")
    btn(top, "⤓ Nhập", lambda: do_import(), C["card"],
        fg=C["text"]).pack(side="right", padx=6)
    btn(top, "⤒ Xuất", lambda: do_export(), C["card"],
        fg=C["text"]).pack(side="right")

    body = tk.Frame(root, bg=C["bg"])
    body.pack(fill="both", expand=True, padx=16, pady=(0, 16))

    # ----- cột trái
    left = tk.Frame(body, bg=C["panel"], width=340,
                    highlightbackground=C["border"], highlightthickness=1)
    left.pack(side="left", fill="y")
    left.pack_propagate(False)
    tk.Label(left, text="SERVER CỦA TÔI", bg=C["panel"], fg=C["muted"],
             font=(FONT, 10, "bold")).pack(anchor="w", padx=14, pady=(12, 6))
    search_var = tk.StringVar()
    search_entry = tk.Entry(left, textvariable=search_var, bg=C["log_bg"],
                            fg=C["text"], insertbackground=C["text"],
                            font=(FONT, 11), relief="flat",
                            highlightbackground=C["border"],
                            highlightthickness=1)
    search_entry.pack(fill="x", padx=12, pady=(0, 8), ipady=5)
    search_var.trace_add("write", lambda *a: (
        state.update(search=search_var.get()), refresh_list()))

    canvas = tk.Canvas(left, bg=C["panel"], highlightthickness=0)
    canvas.pack(side="left", fill="both", expand=True, padx=(10, 0))
    vscroll = tk.Scrollbar(left, orient="vertical", command=canvas.yview)
    vscroll.pack(side="right", fill="y")
    canvas.configure(yscrollcommand=vscroll.set)
    list_frame = tk.Frame(canvas, bg=C["panel"])
    canvas_window = canvas.create_window((0, 0), window=list_frame, anchor="nw")
    list_frame.bind("<Configure>", lambda e: canvas.configure(
        scrollregion=canvas.bbox("all")))
    canvas.bind("<Configure>", lambda e: canvas.itemconfig(
        canvas_window, width=e.width))

    def _in_left(widget):
        w = widget
        while w is not None:
            if w is left:
                return True
            w = getattr(w, "master", None)
        return False

    def _on_wheel(event, step):
        try:
            w = root.winfo_containing(event.x_root, event.y_root)
        except Exception:
            w = None
        if _in_left(w):
            canvas.yview_scroll(step, "units")
            return "break"
        return None

    root.bind_all("<MouseWheel>", lambda e: _on_wheel(
        e, -1 if getattr(e, "delta", 0) > 0 else 1))
    root.bind_all("<Button-4>", lambda e: _on_wheel(e, -1))
    root.bind_all("<Button-5>", lambda e: _on_wheel(e, 1))

    # ----- cột phải
    right = tk.Frame(body, bg=C["panel"],
                     highlightbackground=C["border"], highlightthickness=1)
    right.pack(side="left", fill="both", expand=True, padx=(12, 0))
    detail = tk.Frame(right, bg=C["panel"])
    detail.pack(fill="x", padx=16, pady=14)
    title_lbl = tk.Label(detail, text="", bg=C["panel"], fg=C["text"],
                         font=(FONT, 16, "bold"))
    title_lbl.pack(anchor="w")
    info_lbl = tk.Label(detail, text="", bg=C["panel"], fg=C["muted"],
                        font=(MONO, 10), justify="left")
    info_lbl.pack(anchor="w", pady=(4, 10))

    actions = tk.Frame(detail, bg=C["panel"])
    actions.pack(anchor="w")
    start_btn = btn(actions, "▶  BẬT", lambda: do_start(), C["green"], size=12)
    start_btn.pack(side="left")
    stop_btn = btn(actions, "■  TẮT", lambda: do_stop(), C["danger"], size=12)
    stop_btn.pack(side="left", padx=8)
    btn(actions, "↻ Khởi động lại", lambda: do_restart(),
        C["card"], fg=C["text"]).pack(side="left")
    btn(actions, "🌐 Mở trình duyệt", lambda: do_open(),
        C["card"], fg=C["text"]).pack(side="left", padx=8)
    actions2 = tk.Frame(detail, bg=C["panel"])
    actions2.pack(anchor="w", pady=(8, 0))
    btn(actions2, "✎ Sửa thẻ", lambda: edit_dialog(selected_card()),
        C["card"], fg=C["text"]).pack(side="left")
    btn(actions2, "📌 Ghim/Bỏ ghim", lambda: do_pin(),
        C["card"], fg=C["text"]).pack(side="left", padx=8)
    btn(actions2, "📁 Mở thư mục", lambda: do_open_folder(),
        C["card"], fg=C["text"]).pack(side="left")
    btn(actions2, "🗑 Xóa thẻ", lambda: do_delete(),
        C["card"], fg=C["red"]).pack(side="left", padx=8)

    log_head = tk.Frame(right, bg=C["panel"])
    log_head.pack(fill="x", padx=16)
    tk.Label(log_head, text="LOG", bg=C["panel"], fg=C["muted"],
             font=(FONT, 10, "bold")).pack(side="left")
    btn(log_head, "Sao chép log", lambda: do_copy_log(), C["card"],
        fg=C["text"], size=9).pack(side="right")
    btn(log_head, "Xóa log", lambda: do_clear_log(), C["card"],
        fg=C["text"], size=9).pack(side="right", padx=6)
    log_frame = tk.Frame(right, bg=C["log_bg"],
                         highlightbackground=C["border"], highlightthickness=1)
    log_frame.pack(fill="both", expand=True, padx=16, pady=(4, 16))
    log_text = tk.Text(log_frame, bg=C["log_bg"], fg="#c9d1d9",
                       font=(MONO, 10), relief="flat", bd=0,
                       wrap="none", state="disabled")
    log_text.tag_configure("err", foreground="#ff7b72")
    log_text.tag_configure("app", foreground="#79b8ff")
    scroll = tk.Scrollbar(log_frame, command=log_text.yview)
    log_text.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    log_text.pack(fill="both", expand=True, padx=10, pady=8)

    # ----- logic
    def sorted_cards():
        return filter_sort_cards(cards, state["search"])

    def selected_card():
        for c in cards:
            if c.id == state["selected"]:
                return c
        return cards[0] if cards else None

    card_widgets = {}
    list_state = {"sig": None}
    detail_cache = {"title": None, "info": None, "btn": None}

    def _list_sig(cards_now):
        return (state["search"],
                tuple((c.id, c.name, c.pinned) for c in cards_now))

    def update_card_widget(card, st=None):
        w = card_widgets.get(card.id)
        if not w:
            return
        if st is None:
            st = pm.status(card)
        rs = pm.get(card)
        label, color = STATUS_STYLE[st]
        sel = card.id == state["selected"]
        if w.get("sel") != sel:
            bg = C["card_sel"] if sel else C["card"]
            w["frame"].config(
                bg=bg,
                highlightbackground=C["accent"] if sel else C["border"])
            w["name"].config(bg=bg)
            w["sub"].config(bg=bg)
            w["row"].config(bg=bg)
            w["sel"] = sel
        badge = "  ⚠ lỗi mới" if rs.has_new_error and not sel else ""
        pin = "📌 " if card.pinned else ""
        name_text = f"{pin}{card.name}{badge}"
        name_color = C["yellow"] if badge else C["text"]
        if w.get("name_text") != name_text:
            w["name"].config(text=name_text)
            w["name_text"] = name_text
        if w.get("name_color") != name_color:
            w["name"].config(fg=name_color)
            w["name_color"] = name_color
        sub = label + (f"   ·   cổng {card.port}" if card.port else "")
        if st == "running" and rs.started_at:
            sub += f"   ·   {fmt_uptime(time.time() - rs.started_at)}"
        if w.get("sub_text") != sub:
            w["sub"].config(text=sub)
            w["sub_text"] = sub
        if w.get("sub_color") != color:
            w["sub"].config(fg=color)
            w["sub_color"] = color
        if w["state"] != st:
            w["state"] = st
            if st == "running":
                w["action"].config(text="■ Tắt", bg=C["danger"],
                                   activebackground=C["danger"],
                                   command=lambda c=card: act_stop(c))
            else:
                w["action"].config(text="▶ Bật", bg=C["green"],
                                   activebackground=C["green"],
                                   command=lambda c=card: act_start(c))

    def refresh_list(force=False, statuses=None):
        cards_now = sorted_cards()
        sig = _list_sig(cards_now)
        if not force and list_state["sig"] == sig:
            for card in cards_now:
                st = statuses.get(card.id) if statuses else None
                update_card_widget(card, st)
            return
        pos = canvas.yview()
        for w in list_frame.winfo_children():
            w.destroy()
        card_widgets.clear()
        for card in cards_now:
            st = (statuses.get(card.id) if statuses
                  else pm.status(card))
            rs = pm.get(card)
            label, color = STATUS_STYLE[st]
            sel = card.id == state["selected"]
            f = tk.Frame(list_frame, bg=C["card_sel"] if sel else C["card"],
                         highlightbackground=C["accent"] if sel else C["border"],
                         highlightthickness=1, cursor="hand2")
            f.pack(fill="x", pady=4, padx=(0, 6))
            badge = "  ⚠ lỗi mới" if rs.has_new_error and not sel else ""
            pin = "📌 " if card.pinned else ""
            name_text = f"{pin}{card.name}{badge}"
            name_color = C["yellow"] if badge else C["text"]
            name_lbl = tk.Label(f, text=name_text,
                                bg=f["bg"], fg=name_color,
                                font=(FONT, 13, "bold"), anchor="w")
            name_lbl.pack(fill="x", padx=12, pady=(10, 0))
            sub = label + (f"   ·   cổng {card.port}" if card.port else "")
            if st == "running" and rs.started_at:
                sub += f"   ·   {fmt_uptime(time.time() - rs.started_at)}"
            sub_lbl = tk.Label(f, text=sub, bg=f["bg"], fg=color,
                               font=(FONT, 10, "bold"), anchor="w")
            sub_lbl.pack(fill="x", padx=12, pady=(2, 0))
            row = tk.Frame(f, bg=f["bg"])
            row.pack(fill="x", padx=12, pady=(8, 10))
            action_btn = btn(
                row, "■ Tắt" if st == "running" else "▶ Bật",
                (lambda c=card: act_stop(c)) if st == "running"
                else (lambda c=card: act_start(c)),
                C["danger"] if st == "running" else C["green"], size=10)
            action_btn.pack(side="left")
            if card.url:
                btn(row, "🌐 Mở", lambda c=card: webbrowser.open(c.url),
                    C["panel"], fg=C["text"], size=10).pack(side="left", padx=6)
            for w in (f, name_lbl, sub_lbl):
                w.bind("<Button-1>",
                       lambda e, i=card.id: select(i))
            card_widgets[card.id] = {
                "frame": f, "row": row, "name": name_lbl,
                "sub": sub_lbl, "action": action_btn,
                "state": st, "sel": sel, "name_text": name_text,
                "name_color": name_color, "sub_text": sub,
                "sub_color": color,
            }
        list_state["sig"] = sig
        canvas.yview_moveto(pos[0])

    def refresh_detail(statuses=None):
        card = selected_card()
        if not card:
            title = "Chưa có server nào"
            info = "Bấm ＋ Thêm server để tạo thẻ đầu tiên."
            if detail_cache["title"] != title:
                title_lbl.config(text=title)
                detail_cache["title"] = title
            if detail_cache["info"] != info:
                info_lbl.config(text=info)
                detail_cache["info"] = info
            if detail_cache["btn"] != "empty":
                start_btn.config(state="disabled", bg=C["grey"])
                stop_btn.config(state="disabled", bg=C["grey"])
                detail_cache["btn"] = "empty"
            return
        st = (statuses.get(card.id) if statuses else pm.status(card))
        rs = pm.get(card)
        label, color = STATUS_STYLE[st]
        if detail_cache["title"] != card.name:
            title_lbl.config(text=card.name)
            detail_cache["title"] = card.name
        lines = [f"Trạng thái: {label}",
                 f"Lệnh chạy:  {card.command}",
                 f"Thư mục:    {card.cwd}"]
        if card.port or card.url:
            lines.append(f"Cổng: {card.port or '—'}   URL: {card.url or '—'}")
        if card.stop_command:
            lines.append(f"Lệnh tắt:   {card.stop_command}")
        if st == "running":
            extra = []
            if rs.pid:
                extra.append(f"pid {rs.pid}")
            if rs.started_at:
                extra.append(f"đã chạy {fmt_uptime(time.time() - rs.started_at)}")
            if extra:
                lines.append("Đang chạy:  " + " · ".join(extra))
        if card.auto_restart:
            lines.append("Tự bật lại khi crash: bật (tối đa 5 lần)")
        info = "\n".join(lines)
        if detail_cache["info"] != info:
            info_lbl.config(text=info)
            detail_cache["info"] = info
        if detail_cache["btn"] != st:
            detail_cache["btn"] = st
            start_btn.config(state="disabled" if st == "running" else "normal",
                             bg=C["grey"] if st == "running" else C["green"])
            stop_btn.config(state="normal" if st == "running" else "disabled",
                            bg=C["danger"] if st == "running" else C["grey"])

    def append_line(line):
        tag = "app" if line.startswith("[app]") else \
            "err" if ERROR_RE.search(line) else None
        log_text.insert("end", line + "\n", tag or ())

    def show_log(card_id):
        log_text.config(state="normal")
        log_text.delete("1.0", "end")
        card = selected_card()
        if card and card.id == card_id:
            rs = pm.get(card)
            pm.ack_errors(card.id)
            for line in rs.log:
                append_line(line)
        log_text.config(state="disabled")
        log_text.see("end")

    def select(card_id):
        state["selected"] = card_id
        refresh_list()
        refresh_detail()
        show_log(card_id)

    def _after_action(card_id, err=None, title="Không bật được"):
        if err:
            messagebox.showerror(title, err)
        if state["closing"]:
            return
        refresh_list()
        refresh_detail()
        if state["selected"] == card_id:
            show_log(card_id)

    def act_start(card):
        if state["closing"]:
            return
        state["selected"] = card.id
        if card.port and port_in_use(card.port) \
                and pm.status(card) != "running":
            if not messagebox.askyesno(
                    "Cổng đang bị chiếm",
                    f"Cổng {card.port} đã có chương trình khác đang nghe.\n"
                    f"Vẫn bật {card.name} chứ? (thường sẽ lỗi trùng cổng)"):
                refresh_list()
                refresh_detail()
                return
        err = pm.start(card)
        _after_action(card.id, err, "Không bật được")

    def act_stop(card):
        if state["closing"]:
            return
        state["selected"] = card.id

        def work():
            pm.stop(card)
            ui.post(lambda cid=card.id: _after_action(cid))

        threading.Thread(target=work, daemon=True).start()

    def do_start():
        c = selected_card()
        if c:
            act_start(c)

    def do_stop():
        c = selected_card()
        if c:
            act_stop(c)

    def do_restart():
        c = selected_card()
        if not c or state["closing"]:
            return

        def work():
            err = pm.restart(c)

            def done():
                _after_action(c.id, err, "Không khởi động lại được")
            ui.post(done)

        threading.Thread(target=work, daemon=True).start()

    def do_open():
        c = selected_card()
        if c and c.url:
            webbrowser.open(c.url)
        elif c:
            messagebox.showinfo("Chưa có URL", "Thẻ này chưa điền URL.")

    def do_open_folder():
        c = selected_card()
        if c:
            path = os.path.expanduser(c.cwd)
            if os.path.isdir(path):
                subprocess.Popen(["xdg-open", path])
            else:
                messagebox.showerror("Không có thư mục", path)

    def do_pin():
        c = selected_card()
        if c:
            c.pinned = not c.pinned
            save_cards(cards)
            refresh_list()

    def do_delete():
        c = selected_card()
        if not c:
            return
        if pm.status(c) == "running":
            messagebox.showwarning("Đang chạy", "Tắt server trước khi xóa thẻ.")
            return
        if messagebox.askyesno("Xóa thẻ", f"Xóa thẻ '{c.name}'?"):
            pm.forget(c)
            cards.remove(c)
            save_cards(cards)
            state["selected"] = cards[0].id if cards else None
            refresh_list(force=True)
            refresh_detail()
            if state["selected"]:
                show_log(state["selected"])
            else:
                log_text.config(state="normal")
                log_text.delete("1.0", "end")
                log_text.config(state="disabled")

    def do_clear_log():
        c = selected_card()
        if c:
            pm.get(c).log.clear()
            show_log(c.id)

    def do_copy_log():
        c = selected_card()
        if c:
            root.clipboard_clear()
            root.clipboard_append("\n".join(pm.get(c).log))
            root.update()
            messagebox.showinfo("Đã sao chép", "Log đã vào clipboard.")

    def do_export():
        path = filedialog.asksaveasfilename(
            parent=root, defaultextension=".json",
            filetypes=[("JSON", "*.json")], initialfile="servers.json")
        if path:
            try:
                export_cards(path, cards)
                messagebox.showinfo("Đã xuất", path)
            except Exception as e:
                messagebox.showerror("Xuất lỗi", str(e))

    def do_import():
        path = filedialog.askopenfilename(
            parent=root, filetypes=[("JSON", "*.json")])
        if not path:
            return
        try:
            added, skipped = import_cards(path, cards)
            if added:
                save_cards(cards)
            refresh_list(force=True)
            refresh_detail()
            msg = f"Thêm {added} thẻ mới."
            if skipped:
                msg += f" Bỏ qua {skipped} mục trùng tên hoặc không hợp lệ."
            messagebox.showinfo("Đã nhập", msg)
        except Exception as e:
            messagebox.showerror("Nhập lỗi", str(e))

    def edit_dialog(card):
        is_new = card is None
        dlg = tk.Toplevel(root)
        dlg.title("Thêm server" if is_new else f"Sửa: {card.name}")
        dlg.configure(bg=C["panel"])
        dlg.geometry("580x640")
        dlg.transient(root)
        dlg.grab_set()
        fields = [
            ("Tên server *", "name", "vd: API Backend"),
            ("Thư mục làm việc *", "cwd",
             "vd: ~/projects/my-app"),
            ("Lệnh chạy *", "command",
             "vd: npm run dev  hoặc  python3 server.py"),
            ("Cổng (để trống nếu không rõ)", "port", "vd: 3000"),
            ("URL mở trình duyệt", "url", "vd: http://localhost:3000"),
            ("Lệnh tắt riêng (nếu có)", "stop_command",
             "vd: docker compose down  hoặc  bash stop.sh"),
            ("Biến môi trường (mỗi dòng KEY=VALUE)", "env",
             "vd: PORT=3000"),
        ]
        entries = {}
        auto_filled = {k: False for k in
                       ("name", "command", "port", "url")}
        for i, (label, key, hint) in enumerate(fields):
            tk.Label(dlg, text=label, bg=C["panel"], fg=C["text"],
                     font=(FONT, 11, "bold")).pack(
                         anchor="w", padx=20, pady=(12 if i == 0 else 8, 2))
            row = tk.Frame(dlg, bg=C["panel"])
            row.pack(fill="x", padx=20)
            e = tk.Entry(row, bg=C["log_bg"], fg=C["text"],
                         insertbackground=C["text"], font=(MONO, 11),
                         relief="flat", highlightbackground=C["border"],
                         highlightthickness=1)
            e.pack(side="left", fill="x", expand=True, ipady=6)
            if card:
                v = getattr(card, key)
                e.insert(0, "" if v in (0, "") else str(v))
            entries[key] = e
            if key in auto_filled:
                e.bind("<KeyRelease>",
                       lambda ev, k=key: auto_filled.__setitem__(k, False))
            if key == "cwd":
                def pick(entry=e):
                    start_dir = os.path.expanduser(entry.get().strip() or "~")
                    if not os.path.isdir(start_dir):
                        start_dir = str(Path.home())
                    chosen = filedialog.askdirectory(
                        parent=dlg, initialdir=start_dir,
                        title="Chọn thư mục làm việc")
                    if chosen:  # bấm Hủy thì giữ nguyên đường dẫn cũ
                        entry.delete(0, "end")
                        entry.insert(0, chosen)
                        cmd, port, url = guess_command(chosen)
                        guesses = {"command": cmd,
                                   "port": str(port) if port else "",
                                   "url": url}
                        for k, val in guesses.items():
                            ent = entries[k]
                            if auto_filled[k] or not ent.get().strip():
                                ent.delete(0, "end")
                                if val:
                                    ent.insert(0, val)
                                    auto_filled[k] = True
                                else:
                                    auto_filled[k] = False
                        if auto_filled["name"] or not entries["name"].get().strip():
                            entries["name"].delete(0, "end")
                            entries["name"].insert(
                                0, Path(chosen).name or "Server")
                            auto_filled["name"] = True
                btn(row, "Chọn…", pick, C["card"], fg=C["text"],
                    size=10).pack(side="left", padx=(8, 0))
            tk.Label(dlg, text=hint, bg=C["panel"], fg=C["muted"],
                     font=(FONT, 9)).pack(anchor="w", padx=20)

        auto_var = tk.BooleanVar(value=bool(card.auto_restart) if card else False)
        tk.Checkbutton(dlg, text="Tự bật lại khi server crash (tối đa 5 lần)",
                       variable=auto_var, bg=C["panel"], fg=C["text"],
                       selectcolor=C["log_bg"],
                       activebackground=C["panel"],
                       activeforeground=C["text"],
                       font=(FONT, 11)).pack(anchor="w", padx=20, pady=(12, 0))
        err_lbl = tk.Label(dlg, text="", bg=C["panel"], fg=C["red"],
                           font=(FONT, 10, "bold"))
        err_lbl.pack(anchor="w", padx=20, pady=(8, 0))

        def save():
            vals = {k: e.get().strip() for k, e in entries.items()}
            clean, problems = validate_card_form(vals, cards, card)
            if problems:
                err_lbl.config(text="⚠ " + "; ".join(problems))
                return
            if is_new:
                new = ServerCard(
                    port=clean["port"],
                    auto_restart=auto_var.get(),
                    **{k: clean[k] for k in clean if k != "port"})
                cards.append(new)
                state["selected"] = new.id
            else:
                for k, v in clean.items():
                    if k != "port":
                        setattr(card, k, v)
                card.port = clean["port"]
                card.auto_restart = auto_var.get()
                state["selected"] = card.id
            save_cards(cards)
            dlg.destroy()
            refresh_list()
            refresh_detail()
            show_log(state["selected"])

        row = tk.Frame(dlg, bg=C["panel"])
        row.pack(fill="x", padx=20, pady=16)
        btn(row, "💾 Lưu", save, C["accent"], size=12).pack(side="right")
        btn(row, "Hủy", dlg.destroy, C["card"], fg=C["text"]).pack(
            side="right", padx=8)
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)

    last_status = {}
    tick = {"n": 0}

    def poll():
        try:
            while True:
                cid, line = pm.events.get_nowait()
                if cid == state["selected"]:
                    log_text.config(state="normal")
                    append_line(line)
                    lines = int(log_text.index("end-1c").split(".")[0])
                    if lines > MAX_LOG_LINES:
                        log_text.delete("1.0", f"{lines - MAX_LOG_LINES}.0")
                    log_text.config(state="disabled")
                    log_text.see("end")
                    pm.ack_errors(cid)
        except queue.Empty:
            pass
        ui.drain()
        if state["closed"]:
            return
        changed = False
        statuses = {}
        for c in cards:
            st = pm.status(c)
            statuses[c.id] = st
            if last_status.get(c.id) != st:
                last_status[c.id] = st
                changed = True
        tick["n"] += 1
        refresh_list(statuses=statuses)
        if changed or tick["n"] % 20 == 0:
            refresh_detail(statuses=statuses)
        root.after(250, poll)

    def on_close():
        if state["closing"]:
            return
        if pm.any_running(cards):
            ans = messagebox.askyesnocancel(
                "Server đang chạy",
                "Có server đang chạy.\n\n"
                "Yes = tắt hết rồi đóng app\n"
                "No = đóng app, để server chạy nền "
                "(mở lại app sẽ nhận lại được)\n"
                "Cancel = không đóng nữa")
            if ans is None:
                return
            if ans:
                state["closing"] = True
                root.title("Server 1 Chạm — đang tắt server…")

                def finish_close():
                    state["closed"] = True
                    root.destroy()

                def work():
                    try:
                        pm.stop_all(cards)
                    finally:
                        ui.post(finish_close)

                threading.Thread(target=work, daemon=True).start()
                return
        state["closed"] = True
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    refresh_list(force=True)
    refresh_detail()
    if state["selected"]:
        show_log(state["selected"])
    root.after(250, poll)
    if last_load_warning:
        root.after(300, lambda: messagebox.showwarning(
            "Cấu hình", last_load_warning))
    root.mainloop()


def run_selftest():
    import tempfile
    global CONFIG_DIR, CONFIG_FILE, STATE_FILE
    old = (CONFIG_DIR, CONFIG_FILE, STATE_FILE)
    with tempfile.TemporaryDirectory(prefix="server-1-cham-selftest-") as td:
        CONFIG_DIR = Path(td)
        CONFIG_FILE = CONFIG_DIR / "servers.json"
        STATE_FILE = CONFIG_DIR / "state.json"
        try:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            pm = ProcessManager()
            c = ServerCard(
                name="test", cwd="/tmp",
                command=f"python3 -m http.server {port} --bind 127.0.0.1",
                port=port)
            if pm.start(c) is not None:
                raise RuntimeError("start thất bại")
            for _ in range(50):
                if port_in_use(port):
                    break
                time.sleep(0.1)
            if not (port_in_use(port) and pm.status(c) == "running"):
                raise RuntimeError("server không chạy")
            pm.stop(c)
            time.sleep(0.3)
            if port_in_use(port):
                raise RuntimeError("tắt xong cổng vẫn còn nghe")
            if pm.status(c) != "stopped":
                raise RuntimeError(
                    f"tắt có chủ đích mà báo {pm.status(c)}")
            print("SELFTEST OK")
        finally:
            CONFIG_DIR, CONFIG_FILE, STATE_FILE = old


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        run_selftest()
    else:
        build_gui()
