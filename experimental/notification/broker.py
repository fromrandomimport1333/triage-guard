"""Start/stop a private Mosquitto broker (TLS only) and a cuttable TCP proxy.

Backends ($TRIAGE_BROKER):
  docker  (default on Linux/macOS when docker and the eclipse-mosquitto:2 image are present) -
          container "triage-guard-mqtt-<port>", host network, runs as your uid, certs mounted
          read-only.
  native  mosquitto as a normal user process: $TRIAGE_MOSQUITTO, else `mosquitto` on PATH, else
          the usual install path (/usr/sbin/mosquitto; on Windows
          "C:/Program Files/mosquitto/mosquitto.exe" from mosquitto.org). Default on Windows
          when mosquitto is found (Docker Desktop has no Linux-style host network).
          On Ubuntu the AppArmor profile of /usr/sbin/mosquitto only lets it read
          /etc/mosquitto, so a config under $HOME is refused ("Unable to open config file");
          use docker there.
The docker daemon must see $TRIAGE_STATE_DIR and $TRIAGE_CERT_DIR, so keep them under
$HOME (not in a private /tmp namespace). The rendered config uses forward slashes in every
path, which mosquitto accepts on Windows too.

    python3 broker.py              # render config and run mosquitto in the foreground
    python3 broker.py --print      # only print the rendered config path

The config template is mosquitto.conf next to this file; the rendered copy and
the ACL go to $TRIAGE_STATE_DIR. Certificates come from $TRIAGE_CERT_DIR.
"""
from __future__ import annotations

import argparse
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

from config import HERE, cert_dir, ensure_outside_repo, mqtt_port, state_dir


DOCKER_IMAGE = os.environ.get("TRIAGE_BROKER_IMAGE", "eclipse-mosquitto:2")
WINDOWS = os.name == "nt"


def find_mosquitto() -> str | None:
    """Path of the mosquitto executable, or None."""
    exe = os.environ.get("TRIAGE_MOSQUITTO")
    if exe:
        return exe if os.path.isfile(exe) else shutil.which(exe)
    found = shutil.which("mosquitto")
    if found:
        return found
    if WINDOWS:
        roots = [os.environ.get(v) for v in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")]
        candidates = [os.path.join(r, "mosquitto", "mosquitto.exe") for r in roots if r]
    else:
        candidates = ["/usr/sbin/mosquitto", "/usr/local/sbin/mosquitto", "/opt/homebrew/sbin/mosquitto"]
    return next((c for c in candidates if os.path.isfile(c)), None)


def default_backend() -> str:
    b = os.environ.get("TRIAGE_BROKER")
    if b:
        return b
    if WINDOWS and find_mosquitto():
        return "native"
    if shutil.which("docker"):
        r = subprocess.run(["docker", "image", "inspect", DOCKER_IMAGE], capture_output=True)
        if r.returncode == 0:
            return "docker"
    return "native"


def backend_available(backend: str | None = None) -> bool:
    backend = backend or default_backend()
    if backend == "docker":
        return shutil.which("docker") is not None and subprocess.run(
            ["docker", "image", "inspect", DOCKER_IMAGE], capture_output=True).returncode == 0
    return find_mosquitto() is not None


def conf_path(path: str) -> str:
    """Path as written into mosquitto.conf: forward slashes (fine for mosquitto on Windows too)."""
    return path.replace("\\", "/") if WINDOWS else path


def render_config(port: int, certs: str, out_dir: str, docker: bool = False) -> str:
    ensure_outside_repo(certs)
    os.makedirs(out_dir, exist_ok=True)
    acl = os.path.join(out_dir, f"acl-{port}.conf")
    shutil.copyfile(os.path.join(HERE, "acl.conf"), acl)
    with open(os.path.join(HERE, "mosquitto.conf"), encoding="utf-8") as f:
        text = f.read()
    text = (text.replace("@PORT@", str(port)).replace("@CERT_DIR@", "/certs" if docker else conf_path(certs))
            .replace("@STATE_DIR@", conf_path(out_dir))
            .replace("@ACL_FILE@", f"/config/acl-{port}.conf" if docker else conf_path(acl)))
    path = os.path.join(out_dir, f"mosquitto-{port}.conf")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def wait_port(host: str, port: int, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def _reuse_addr(s: socket.socket) -> None:
    """POSIX: SO_REUSEADDR (ignore TIME_WAIT). Windows: SO_REUSEADDR would let two sockets bind
    the same port, so ask for exclusive use instead (TIME_WAIT does not block binds there)."""
    if WINDOWS:
        s.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
    else:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    """True if nothing listens there (TIME_WAIT leftovers do not count, like SO_REUSEADDR servers)."""
    with socket.socket() as s:
        _reuse_addr(s)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _docker_exists(name: str) -> bool:
    r = subprocess.run(["docker", "ps", "-aq", "--filter", f"name=^{name}$"], capture_output=True, text=True)
    return bool(r.stdout.strip())


def _docker_terminate(name: str, timeout: float = 8.0) -> None:
    """Stop the container. On recent Ubuntu, AppArmor can make `docker stop/rm -f` fail with
    "could not kill container: permission denied", so ask mosquitto (PID 1) to exit from
    inside the container instead; --rm then removes it. `docker rm -f` stays as a fallback."""
    if not _docker_exists(name):
        return
    subprocess.run(["docker", "unpause", name], capture_output=True)
    subprocess.run(["docker", "exec", name, "kill", "-TERM", "1"], capture_output=True)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not _docker_exists(name):
            return
        time.sleep(0.1)
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def _suspend(pid: int, suspend: bool) -> None:
    if not WINDOWS:
        os.kill(pid, signal.SIGSTOP if suspend else signal.SIGCONT)
        return
    import ctypes
    from ctypes import wintypes
    kernel32, ntdll = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("ntdll")
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    handle = kernel32.OpenProcess(0x0800, False, pid)          # PROCESS_SUSPEND_RESUME
    if not handle:
        raise OSError(ctypes.get_last_error(), f"OpenProcess({pid}) failed")
    try:
        fn = ntdll.NtSuspendProcess if suspend else ntdll.NtResumeProcess
        fn.argtypes = (wintypes.HANDLE,)
        status = fn(handle)
        if status != 0:
            raise OSError(f"{fn.__name__} failed: NTSTATUS {status & 0xFFFFFFFF:#x}")
    finally:
        kernel32.CloseHandle(handle)


class Broker:
    """A mosquitto broker. stop()/start() simulate an outage and a restart; pause()/resume() a frozen link."""

    def __init__(self, port: int | None = None, certs: str | None = None, out_dir: str | None = None,
                 log_path: str | None = None, mosquitto: str | None = None, backend: str | None = None):
        self.port = port or mqtt_port()
        self.certs = os.path.realpath(certs or cert_dir())
        self.out_dir = os.path.realpath(out_dir or state_dir())
        self.backend = backend or default_backend()
        self.log_path = log_path or os.path.join(self.out_dir, f"mosquitto-{self.port}.log")
        self.exe = mosquitto or find_mosquitto() or "mosquitto"
        self.conf = render_config(self.port, self.certs, self.out_dir, docker=self.backend == "docker")
        self.acl = os.path.join(self.out_dir, f"acl-{self.port}.conf")
        self.container = f"triage-guard-mqtt-{self.port}"
        self.proc: subprocess.Popen | None = None
        self._docker_up = False

    def start(self, timeout: float = 8.0) -> "Broker":
        if not port_free(self.port):
            raise RuntimeError(f"port {self.port} is already in use; set TRIAGE_MQTT_PORT to another port")
        if self.backend == "docker":
            _docker_terminate(self.container)
            user = [] if WINDOWS else ["--user", f"{os.getuid()}:{os.getgid()}"]
            cmd = ["docker", "run", "-d", "--rm", "--name", self.container, "--network", "host",
                   *user,
                   "-v", f"{self.out_dir}:/config:ro",
                   "-v", f"{self.certs}:/certs:ro",
                   DOCKER_IMAGE, "mosquitto", "-c", f"/config/{os.path.basename(self.conf)}"]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"docker run failed: {r.stderr.strip()}")
            self._docker_up = True
            if not wait_port("127.0.0.1", self.port, timeout):
                self.stop()
                raise RuntimeError(f"mosquitto container did not open port {self.port}; see {self.log_path}")
            return self
        logf = open(self.log_path, "ab")
        # Own process group / session: Ctrl-C in our console does not kill the broker behind our back.
        group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS
                 else {"start_new_session": True})
        self.proc = subprocess.Popen([self.exe, "-c", self.conf], stdout=logf, stderr=subprocess.STDOUT,
                                     **group)
        logf.close()
        if not wait_port("127.0.0.1", self.port, timeout):
            self.stop()
            raise RuntimeError(f"mosquitto did not open port {self.port}; see {self.log_path}")
        return self

    def stop(self) -> None:
        if self.backend == "docker":
            if self._docker_up:
                logs = subprocess.run(["docker", "logs", self.container], capture_output=True)
                with open(self.log_path, "ab") as f:
                    f.write(logs.stdout + logs.stderr)
                _docker_terminate(self.container)
                self._docker_up = False
            return
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)
        self.proc = None

    def pause(self) -> None:
        """SIGSTOP (Windows: NtSuspendProcess): the broker freezes; TCP stays open but nothing
        answers (like a dead link)."""
        if self.backend == "docker":
            subprocess.run(["docker", "pause", self.container], capture_output=True, check=True)
        elif self.proc:
            _suspend(self.proc.pid, True)

    def resume(self) -> None:
        if self.backend == "docker":
            subprocess.run(["docker", "unpause", self.container], capture_output=True, check=True)
        elif self.proc:
            _suspend(self.proc.pid, False)

    @property
    def running(self) -> bool:
        if self.backend == "docker":
            if not self._docker_up:
                return False
            r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", self.container],
                               capture_output=True, text=True)
            return r.stdout.strip() == "true"
        return self.proc is not None and self.proc.poll() is None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


class CuttableProxy:
    """Plain TCP forwarder between a client and the broker. cut() drops every
    connection and refuses new ones (a network cut without iptables); restore() heals it.
    TLS stays end-to-end: the proxy only copies encrypted bytes."""

    def __init__(self, listen_port: int, target_port: int, target_host: str = "127.0.0.1"):
        self.listen_port, self.target = listen_port, (target_host, target_port)
        self._cut = threading.Event()
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._lock = threading.Lock()
        self._srv: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "CuttableProxy":
        self._srv = socket.socket()
        _reuse_addr(self._srv)
        self._srv.bind(("127.0.0.1", self.listen_port))
        self._srv.listen(16)
        self._srv.settimeout(0.2)
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()
        return self

    def _accept(self):
        while not self._stop.is_set():
            try:
                c, _ = self._srv.accept()
            except (socket.timeout, OSError):
                continue
            if self._cut.is_set():
                c.close()
                continue
            try:
                u = socket.create_connection(self.target, timeout=2)
            except OSError:
                c.close()
                continue
            for s in (c, u):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                self._conns += [c, u]
            threading.Thread(target=self._pipe, args=(c, u), daemon=True).start()

    def _pipe(self, a: socket.socket, b: socket.socket):
        try:
            while not self._cut.is_set() and not self._stop.is_set():
                r, _, _ = select.select([a, b], [], [], 0.2)
                for s in r:
                    data = s.recv(65536)
                    if not data:
                        raise OSError("closed")
                    (b if s is a else a).sendall(data)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try:
                    s.close()
                except OSError:
                    pass

    def cut(self) -> None:
        self._cut.set()
        with self._lock:
            for s in self._conns:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()
            self._conns.clear()

    def restore(self) -> None:
        self._cut.clear()

    def stop(self) -> None:
        self._stop.set()
        self.cut()
        if self._srv:
            self._srv.close()
        if self._thread:
            self._thread.join(2)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=mqtt_port())
    ap.add_argument("--print", action="store_true", help="only render and print the config path")
    args = ap.parse_args(argv)
    b = Broker(port=args.port)
    if args.print:
        print(b.conf)
        return 0
    b.start()
    who = f"container {b.container}" if b.backend == "docker" else f"pid {b.proc.pid}"
    print(f"mosquitto TLS on 127.0.0.1:{b.port} ({who}); config {b.conf}; log {b.log_path}", flush=True)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    while not stop.is_set() and b.running:
        stop.wait(1.0)
    b.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
