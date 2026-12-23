import decky
import asyncio
import hashlib
import json
import os
import pwd
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

MAX_OUTPUT_CHARS = 4000
DEFAULT_TIMEOUT = 20
INSTALL_TIMEOUT = 300


def _read_tail(handle) -> str:
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - MAX_OUTPUT_CHARS))
    return handle.read().decode("utf-8", "replace")


def _run(cmd: List[str], *, cwd=None, env=None, timeout=DEFAULT_TIMEOUT):
    """Run a command without ever blocking on inherited pipes or a stuck child.

    stdout/stderr go to temp files instead of pipes: a grandchild that keeps a
    pipe open makes the parent wait for EOF forever, even after the timeout has
    killed the shell it started. The whole process group is killed on timeout,
    so nothing outlives the request.
    """
    out_f = tempfile.TemporaryFile()
    err_f = tempfile.TemporaryFile()
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
            )
        except OSError as e:
            return 127, "", str(e)
        timed_out = False
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                rc = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                rc = -9
        out = _read_tail(out_f)
        err = _read_tail(err_f)
        if timed_out:
            err = (err + "\n[timed out after %ds; killed]" % timeout).strip()
            rc = 124 if rc == 0 else rc
        return rc, out, err
    finally:
        out_f.close()
        err_f.close()


def _service_owner() -> Tuple[str, int, int, str]:
    """(user, uid, gid, home) of the account that owns the desktop session.

    Decky plugins run as root. `systemctl --user` and the unit file's `%h` refer
    to the login user's session, so the service has to be installed for that
    user, not for root.
    """
    uid = os.geteuid()
    if uid != 0:
        try:
            return _checked_owner(pwd.getpwuid(uid))
        except KeyError:
            return "root", 0, 0, "/root"
    candidates = (
        os.environ.get("SUDO_USER"),
        os.environ.get("DECKY_USER"),
        getattr(decky, "USER", None),
        "deck",
    )
    for name in candidates:
        if not name or name == "root":
            continue
        try:
            return _checked_owner(pwd.getpwnam(name))
        except KeyError:
            continue
    return _checked_owner(pwd.getpwuid(0))


def _checked_owner(entry) -> Tuple[str, int, int, str]:
    """Validate a passwd entry before its home directory is used as a base path."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", entry.pw_name or ""):
        raise ValueError("unexpected user name: %r" % (entry.pw_name,))
    home = os.path.realpath(entry.pw_dir)
    if not os.path.isabs(home) or home == os.sep:
        raise ValueError("unexpected home directory: %r" % (entry.pw_dir,))
    return entry.pw_name, entry.pw_uid, entry.pw_gid, home


def _confine(base: str, path: str) -> str:
    """Return the realpath of `path` if it is inside `base`, else raise.

    Paths here are built from the desktop user's home directory; pinning them
    to that base means a mangled user/home value cannot point the plugin at an
    arbitrary location.
    """
    base_real = os.path.realpath(base)
    target_real = os.path.realpath(path)
    if not target_real.startswith(base_real + os.sep):
        raise ValueError("refusing to use %s: not inside %s" % (target_real, base_real))
    return target_real


def _owner_env(user: str, uid: int, home: str) -> Dict[str, str]:
    return {
        "HOME": home,
        "USER": user,
        "LOGNAME": user,
        "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "XDG_RUNTIME_DIR": "/run/user/%d" % uid,
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/%d/bus" % uid,
    }


class MotionServicePlugin:
    def __init__(self):
        self._owner, self._uid, self._gid, self._home = _service_owner()
        self._env = _owner_env(self._owner, self._uid, self._home)
        raw_service_path = os.path.join(self._home, "sdmotion")
        if os.path.islink(raw_service_path):
            # A symlinked ~/sdmotion could point anywhere, e.g. at $HOME, and
            # uninstall would then delete through it.
            raise ValueError("refusing to use %s: it is a symlink" % raw_service_path)
        self.service_path = _confine(self._home, raw_service_path)
        self.binary_path = os.path.join(self.service_path, "sdmotion")
        self.unit_dir = _confine(self._home, os.path.join(self._home, ".config", "systemd", "user"))
        self.unit_path = os.path.join(self.unit_dir, "sdmotion.service")
        self._mutation_lock = threading.Lock()
        self._monitor_lock = threading.Lock()
        self.motion_data_thread = None
        self.motion_data_stop = None
        self.motion_data_running = False
        self.latest_motion_data = {}
        self.motion_history = []
        self.motion_alerts = []
        self.cues_enabled = False
        self.sensitivity_level = 2  # 1=Low, 2=Medium, 3=High
        self.cue_types = ["visual", "haptic"]  # visual, haptic, audio

        # Motion sickness detection parameters
        self.motion_thresholds = {
            1: {"gyro": 50, "accel": 1.5, "time_window": 3},    # Low sensitivity
            2: {"gyro": 30, "accel": 1.3, "time_window": 2},    # Medium sensitivity
            3: {"gyro": 20, "accel": 1.1, "time_window": 1.5}   # High sensitivity
        }

    # --- running commands as the desktop user --------------------------------

    def _run_as_owner(self, cmd: List[str], *, cwd=None, timeout=DEFAULT_TIMEOUT):
        """Run a command in the desktop user's session (with its user bus)."""
        if os.geteuid() == 0 and self._owner != "root":
            runner = shutil.which("runuser")
            if runner is None:
                return 127, "", "runuser not found; cannot run as user %s" % self._owner
            wrapped = [
                runner, "-u", self._owner, "--", "/usr/bin/env",
                *["%s=%s" % (k, v) for k, v in self._env.items()],
                *cmd,
            ]
            return _run(wrapped, cwd=cwd, timeout=timeout)
        return _run(cmd, cwd=cwd, env=self._env, timeout=timeout)

    def _systemctl(self, *args, timeout=DEFAULT_TIMEOUT):
        return self._run_as_owner(["systemctl", "--user", *args], timeout=timeout)

    def _run_exclusive(self, fn, label: str) -> Dict[str, Any]:
        """Run a state-changing step under the mutation lock.

        Called inside the worker thread, so a cancelled await cannot release the
        lock while the work keeps running. install, uninstall, start and stop
        share it; status polling stays unlocked.
        """
        if not self._mutation_lock.acquire(blocking=False):
            return {"status": "error", "message": "%s already in progress" % label}
        try:
            return fn()
        finally:
            self._mutation_lock.release()

    def _chown_entry(self, path: str):
        """Hand one entry back to the desktop user without following symlinks."""
        if os.geteuid() != 0 or self._uid == 0:
            return
        try:
            os.chown(path, self._uid, self._gid, follow_symlinks=False)
        except OSError as e:
            decky.logger.warning(f"chown failed for {path}: {e}")

    def _chown_tree(self, path: str):
        """Hand the installed service directory back to the desktop user.

        Symlinks are never followed: chowning through one would change the
        owner of whatever it points at, not of the link.
        """
        if os.geteuid() != 0 or self._uid == 0:
            return
        root_dir = _confine(self._home, path)
        self._chown_entry(root_dir)
        for root, dirs, files in os.walk(root_dir, followlinks=False):
            for name in [*dirs, *files]:
                full = os.path.join(root, name)
                if os.path.islink(full):
                    continue
                self._chown_entry(full)

    def _udp_port_probe(self) -> bool:
        """Best effort: UDP has no handshake, so this only proves we could send."""
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(1)
            sock.sendto(b"test", ("127.0.0.1", 27760))
            sock.close()
            return True
        except OSError:
            return False

    def _get_bin_dir(self) -> Path:
        """Get the bin directory path with detailed logging"""
        plugin_dir = Path(decky.DECKY_PLUGIN_DIR)
        decky.logger.info(f"Plugin directory: {plugin_dir}")
        
        # Check for bin directory (decky store installation)
        bin_dir = plugin_dir / "bin"
        decky.logger.info(f"Checking bin directory: {bin_dir}")
        decky.logger.info(f"Bin directory exists: {bin_dir.exists()}")
        
        if bin_dir.exists():
            # List contents for debugging
            try:
                contents = list(bin_dir.iterdir())
                decky.logger.info(f"Bin directory contents: {[str(f.name) for f in contents]}")
            except Exception as e:
                decky.logger.error(f"Error listing bin contents: {e}")
            return bin_dir
            
        # Check defaults/bin (development)
        defaults_bin = plugin_dir / "defaults" / "bin"
        decky.logger.info(f"Checking defaults/bin directory: {defaults_bin}")
        decky.logger.info(f"Defaults/bin directory exists: {defaults_bin.exists()}")
        
        if defaults_bin.exists():
            try:
                contents = list(defaults_bin.iterdir())
                decky.logger.info(f"Defaults/bin directory contents: {[str(f.name) for f in contents]}")
            except Exception as e:
                decky.logger.error(f"Error listing defaults/bin contents: {e}")
            return defaults_bin
        
        # Fallback to bin (even if it doesn't exist, for error reporting)
        decky.logger.warning(f"Neither {bin_dir} nor {defaults_bin} exists, defaulting to {bin_dir}")
        return bin_dir

    async def _main(self):
        """Plugin initialization"""
        bin_dir = self._get_bin_dir()
        decky.logger.info(f"Motion Service plugin loaded. Bin directory: {bin_dir}")

    async def _unload(self):
        """Plugin cleanup"""
        # Wait for an install/start/stop that is already running (the blocking
        # acquire happens in a worker thread), then clean up while holding the
        # lock so no new mutation starts during shutdown.
        await asyncio.to_thread(self._mutation_lock.acquire)
        try:
            await asyncio.to_thread(self._stop_sync)
        except Exception as e:
            decky.logger.error(f"Unload cleanup error: {e}")
        finally:
            self._mutation_lock.release()
        decky.logger.info("Motion Service plugin unloaded")

    ZIP_NAMES = (
        "steamdeck_motion_service.zip",
        "SteamDeckMotionSetup.zip",
        "steamdeck-motion-service.zip",
    )

    def _find_zip(self, bin_dir: Path) -> Optional[Path]:
        for name in self.ZIP_NAMES:
            candidate = bin_dir / name
            if candidate.exists():
                return candidate
        if bin_dir.exists():
            for candidate in sorted(bin_dir.glob("*.zip")):
                return candidate
        return None

    def _download_remote_binary(self, bin_dir: Path) -> Optional[Dict[str, Any]]:
        """Fetch the binary the plugin declares in package.json when bin/ is empty.

        A zip or git install has no bin/ directory (decky only fills it in for
        store installs), which made every manual install fail with "binary not
        found". Returns an error result, or None when the download worked.
        """
        manifest = Path(decky.DECKY_PLUGIN_DIR) / "package.json"
        if not manifest.exists():
            return None
        try:
            entry = json.loads(manifest.read_text()).get("remote_binary") or []
            entry = entry[0]
            url, name, digest = entry["url"], entry["name"], entry.get("sha256hash", "")
        except Exception as e:
            decky.logger.warning(f"No usable remote_binary in package.json: {e}")
            return None
        if not digest:
            return {"status": "error", "message": "remote_binary in package.json has no sha256hash; refusing to download"}
        try:
            bin_dir.mkdir(parents=True, exist_ok=True)
            decky.logger.info(f"Downloading {url}")
            with urllib.request.urlopen(url, timeout=60) as resp:
                payload = resp.read(64 * 1024 * 1024)
            actual = hashlib.sha256(payload).hexdigest()
            if actual != digest.lower():
                return {
                    "status": "error",
                    "message": f"Downloaded {name} failed its checksum (expected {digest}, got {actual})",
                }
            target = bin_dir / name
            tmp = bin_dir / (".%s.part" % name)
            try:
                with open(tmp, "wb") as handle:
                    handle.write(payload)
                os.replace(tmp, target)  # only publish a complete archive
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            decky.logger.info(f"Downloaded {name} ({len(payload)} bytes, sha256 OK)")
            return None
        except Exception as e:
            decky.logger.error(f"Downloading the motion service binary failed: {e}")
            return {"status": "error", "message": f"Could not download the motion service binary: {e}"}

    @staticmethod
    def _extract_zip(archive: zipfile.ZipFile, destination: Path) -> None:
        """Extract only entries that stay inside destination.

        Guards against zip-slip (absolute paths, `..`) and symlink entries, so a
        crafted archive cannot write outside the staging directory.
        """
        dest = os.path.realpath(destination)
        for info in archive.infolist():
            name = Path(info.filename)
            if name.is_absolute() or ".." in name.parts:
                raise ValueError(f"refusing to extract unsafe path: {info.filename}")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"refusing to extract symlink: {info.filename}")
            if info.is_dir():
                target = os.path.realpath(os.path.join(dest, info.filename))
                if target == dest:
                    continue  # the archive's own "./" entry
                os.makedirs(_confine(dest, target), exist_ok=True)
                continue
            target = _confine(dest, os.path.join(dest, info.filename))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)

    @staticmethod
    def _find_payload(staging: Path) -> Optional[Path]:
        for root, _dirs, files in os.walk(staging):
            if "sdmotion" in files and "sdmotion.service" in files:
                return Path(root)
        return None

    def _make_dirs(self, directory: str) -> None:
        """mkdir -p, handing any directory we had to create back to the user."""
        missing = []
        probe = directory
        while probe and not os.path.isdir(probe):
            missing.append(probe)
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        os.makedirs(directory, exist_ok=True)
        for created in reversed(missing):
            self._chown_entry(created)

    def _put_file(self, src: Path, dst: str, mode: int = 0o755) -> None:
        """Install `src` at `dst` without following symlinks or trusts.

        The destination is re-checked at write time, then the temp file is
        created and renamed relative to a directory handle opened with
        O_NOFOLLOW, so swapping a parent directory for a symlink between
        initialisation and install cannot redirect the write.
        """
        # resolve the parent (it must stay inside the home), keep the leaf as a
        # plain directory entry so replacing it swaps a symlink instead of
        # following it
        directory = _confine(self._home, os.path.dirname(dst))
        name = os.path.basename(dst)
        self._make_dirs(directory)
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        tmp_name = ".sdmotion-%d.tmp" % os.getpid()
        try:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
            with os.fdopen(fd, "wb") as out, open(src, "rb") as handle:
                shutil.copyfileobj(handle, out)
                os.fchmod(out.fileno(), mode)
            # replaces the directory entry itself, so an existing symlink is
            # swapped out rather than written through
            os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        finally:
            os.close(dir_fd)

    def _install_payload(self, payload: Path) -> Dict[str, Any]:
        """Install the extracted payload for the desktop user."""
        # 0. validate the payload before disturbing a working installation: the
        #    unit has to start the binary we are about to install
        unit_src = payload / "sdmotion.service"
        expected_exec = "%h/" + os.path.relpath(self.binary_path, self._home)
        exec_starts = [
            line.split("=", 1)[1].strip()
            for line in unit_src.read_text().splitlines()
            if line.strip().startswith("ExecStart=")
        ]
        if expected_exec not in exec_starts:
            message = (
                "%s starts %s, expected %s; refusing to install"
                % (unit_src.name, exec_starts or "nothing", expected_exec)
            )
            decky.logger.error(message)
            return {"status": "error", "message": message}

        # 1. binary + helper scripts. A running service keeps its executable
        #    busy (ETXTBSY), so stop it first; a missing unit on a first install
        #    is fine, any other failure is not.
        rc, out, err = self._systemctl("stop", "sdmotion.service", timeout=30)
        if rc != 0 and not (rc == 5 or "not loaded" in err.lower()):
            return self._failed("systemctl --user stop sdmotion.service", rc, out, err)
        os.makedirs(self.service_path, exist_ok=True)
        self._put_file(payload / "sdmotion", self.binary_path, 0o755)
        for src in sorted(payload.glob("*.sh")):
            if src.name == "install.sh":
                continue
            self._put_file(src, os.path.join(self.service_path, src.name), 0o755)

        # 2. systemd user unit (install.sh's `systemctl --user` and `$HOME/Desktop`
        #    steps assumed a login shell, so do it here instead); already
        #    validated in step 0
        self._put_file(unit_src, self.unit_path, 0o644)

        # 3. optional desktop shortcut, only when the desktop directory exists
        shortcut = payload / "uninstall-sdmotion.desktop"
        desktop = Path(_confine(self._home, os.path.join(self._home, "Desktop")))
        if shortcut.exists() and desktop.is_dir():
            self._put_file(shortcut, os.path.join(str(desktop), shortcut.name), 0o755)

        self._chown_tree(self.service_path)
        self._chown_entry(self.unit_path)

        # 4. register and start the user service
        steps = []
        rc, out, err = self._systemctl("daemon-reload", timeout=30)
        if rc != 0:
            return self._failed("systemctl --user daemon-reload", rc, out, err)
        steps.append("daemon-reload")

        rc, out, err = self._systemctl("enable", "--now", "sdmotion.service", timeout=60)
        if rc != 0:
            return self._failed("systemctl --user enable --now sdmotion.service", rc, out, err)
        steps.append("enable --now")

        enabled_rc, enabled_out, _ = self._systemctl("is-enabled", "sdmotion.service", timeout=10)
        active_rc, active_out, _ = self._systemctl("is-active", "sdmotion.service", timeout=10)
        active = active_out.strip() == "active" and active_rc == 0
        enabled = enabled_out.strip() in ("enabled", "enabled-runtime", "static", "indirect") or enabled_rc == 0

        message = "Motion service installed for %s" % self._owner
        if not active:
            message += " (installed, but the service is not running yet: %s)" % (active_out.strip() or "unknown")
        elif not enabled:
            message += " (running, but not enabled at boot)"
        decky.logger.info(message)
        return {
            "status": "success",
            "message": message,
            "output": "\n".join(steps),
            "installed": True,
            "running": active,
            "enabled": enabled,
        }

    def _failed(self, what: str, rc: int, out: str, err: str) -> Dict[str, Any]:
        detail = (err or out).strip()
        message = f"{what} failed (exit {rc})" + (f": {detail}" if detail else "")
        decky.logger.error(message)
        return {"status": "error", "message": message, "output": detail}

    def _install_sync(self) -> Dict[str, Any]:
        decky.logger.info(
            f"Installing motion service for {self._owner} (uid {self._uid}, home {self._home})"
        )
        bin_dir = self._get_bin_dir()
        zip_path = self._find_zip(bin_dir)
        if zip_path is None:
            decky.logger.info(f"No zip bundled in {bin_dir}; trying the declared remote binary")
            failure = self._download_remote_binary(bin_dir)
            if failure is not None:
                return failure
            zip_path = self._find_zip(bin_dir)
        if zip_path is None:
            checked = ", ".join(self.ZIP_NAMES)
            message = (
                f"Motion service binary not found in {bin_dir} "
                f"(looked for {checked} and any *.zip). Install the plugin from the Decky "
                "store, or drop SteamDeckMotionSetup.zip into that directory and retry."
            )
            decky.logger.error(message)
            return {"status": "error", "message": message}

        decky.logger.info(f"Installing from {zip_path} ({zip_path.stat().st_size} bytes)")
        # Stage the archive elsewhere: a bad zip must not leave a half-extracted
        # tree where the binary is expected.
        with tempfile.TemporaryDirectory(prefix="sdmotion-install-") as staging:
            try:
                with zipfile.ZipFile(zip_path) as archive:
                    self._extract_zip(archive, Path(staging))
            except (zipfile.BadZipFile, ValueError) as e:
                message = f"Refusing to use {zip_path}: {e}"
                decky.logger.error(message)
                return {"status": "error", "message": message}
            payload = self._find_payload(Path(staging))
            if payload is None:
                listing = sorted(
                    str(p.relative_to(staging)) for p in Path(staging).rglob("*") if p.is_file()
                )
                message = (
                    "Extracted archive does not contain sdmotion and sdmotion.service. "
                    f"Files: {listing[:20]}"
                )
                decky.logger.error(message)
                return {"status": "error", "message": message}
            decky.logger.info(f"Payload directory: {payload}")
            return self._install_payload(payload)

    async def install_motion_service(self) -> Dict[str, Any]:
        """Install the motion service without blocking the plugin's event loop.

        Decky runs every plugin on one asyncio loop. The old code ran the install
        (up to a 120 s `subprocess.run`) inline, which froze the whole panel:
        the button stayed on "Installing Dependencies..." and the status poll
        never answered again.
        """
        try:
            return await asyncio.to_thread(self._run_exclusive, self._install_sync, "Installation")
        except Exception as e:
            import traceback

            decky.logger.error(f"Installation error: {e}")
            decky.logger.error(f"Full traceback: {traceback.format_exc()}")
            return {"status": "error", "message": f"Installation error: {e}"}

    def _status_sync(self) -> Dict[str, Any]:
        if not os.path.exists(self.binary_path):
            return {
                "status": "not_installed",
                "installed": False,
                "running": False,
                "message": "Motion service not installed",
            }
        rc, out, err = self._systemctl("is-active", "sdmotion.service", timeout=10)
        state = out.strip() or err.strip() or "unknown"
        running = rc == 0 and out.strip() == "active"
        return {
            "status": "success",
            "installed": True,
            "running": running,
            "state": state,
            "udp_available": self._udp_port_probe(),
            "message": "Service running" if running else f"Service {state}",
        }

    async def check_service_status(self) -> Dict[str, Any]:
        """Check if the motion service is installed and running"""
        try:
            return await asyncio.to_thread(self._status_sync)
        except Exception as e:
            decky.logger.error(f"Status check error: {str(e)}")
            return {"status": "error", "installed": False, "running": False, "message": str(e)}

    def _start_sync(self) -> Dict[str, Any]:
        if not os.path.exists(self.binary_path):
            return {"status": "error", "message": "Motion service not installed"}
        rc, out, err = self._systemctl("start", "sdmotion.service", timeout=30)
        if rc != 0:
            return self._failed("systemctl --user start sdmotion.service", rc, out, err)
        time.sleep(1)
        rc, out, _ = self._systemctl("is-active", "sdmotion.service", timeout=10)
        if rc != 0 or out.strip() != "active":
            return {"status": "error", "message": f"Service did not stay up: {out.strip() or 'unknown'}"}
        decky.logger.info("Motion service started")
        return {"status": "success", "message": "Motion service started"}

    async def start_motion_service(self) -> Dict[str, Any]:
        """Start the motion service"""
        try:
            return await asyncio.to_thread(self._run_exclusive, self._start_sync, "Service start")
        except Exception as e:
            decky.logger.error(f"Start service error: {str(e)}")
            return {"status": "error", "message": str(e)}

    def _stop_monitor(self, timeout: float = 3.0):
        """Signal the monitor thread to exit and wait for it."""
        with self._monitor_lock:
            stop = self.motion_data_stop
            thread = self.motion_data_thread
            if stop is not None:
                stop.set()
        # Wait outside the lock: the monitor can sit in recvfrom for its full
        # socket timeout, and start/stop must not block on that while holding
        # the lock.
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
            if thread.is_alive():
                decky.logger.warning("Motion monitor thread did not stop in time")
        with self._monitor_lock:
            # clear the state only if it still belongs to this monitor
            if self.motion_data_thread is thread and self.motion_data_stop is stop:
                self.motion_data_thread = None
                self.motion_data_stop = None
                self.motion_data_running = False

    def _stop_sync(self, allow_missing: bool = False) -> Dict[str, Any]:
        self._stop_monitor()
        rc, out, err = self._systemctl("stop", "sdmotion.service", timeout=30)
        if rc != 0 and not (allow_missing and (rc == 5 or "not loaded" in err.lower())):
            return self._failed("systemctl --user stop sdmotion.service", rc, out, err)
        decky.logger.info("Motion service stopped")
        return {"status": "success", "message": "Motion service stopped"}

    async def stop_motion_service(self) -> Dict[str, Any]:
        """Stop the motion service"""
        try:
            return await asyncio.to_thread(self._run_exclusive, self._stop_sync, "Service stop")
        except Exception as e:
            decky.logger.error(f"Stop service error: {str(e)}")
            return {"status": "error", "message": str(e)}

    def _uninstall_sync(self) -> Dict[str, Any]:
        problems: List[str] = []
        stop_result = self._stop_sync(allow_missing=True)
        if stop_result.get("status") != "success":
            problems.append(stop_result.get("message", "stopping the service failed"))

        rc, out, err = self._systemctl("disable", "sdmotion.service", timeout=30)
        if rc != 0 and not (rc == 5 or "not loaded" in err.lower()):
            problems.append("disable failed: %s" % ((err or out).strip() or "exit %d" % rc))

        # Belt and braces: never remove the home directory or anything that
        # resolves outside the expected service directory.
        home_real = os.path.realpath(self._home)
        service_real = os.path.realpath(self.service_path)
        if service_real == home_real or not service_real.startswith(home_real + os.sep):
            problems.append("refusing to remove %s" % self.service_path)
        elif os.path.islink(self.service_path):
            try:
                os.unlink(self.service_path)
            except OSError as e:
                problems.append("%s: %s" % (self.service_path, e))
        elif os.path.exists(self.service_path):
            try:
                shutil.rmtree(self.service_path)
            except OSError as e:
                problems.append("%s: %s" % (self.service_path, e))
            else:
                if os.path.exists(self.service_path):
                    problems.append("%s still exists" % self.service_path)

        if os.path.exists(self.unit_path):
            try:
                os.remove(self.unit_path)
            except OSError as e:
                problems.append("%s: %s" % (self.unit_path, e))

        rc, out, err = self._systemctl("daemon-reload", timeout=30)
        if rc != 0:
            problems.append("daemon-reload failed: %s" % ((err or out).strip() or "exit %d" % rc))

        if problems:
            message = "Motion service uninstalled with problems: " + "; ".join(problems)
            decky.logger.error(message)
            return {"status": "error", "message": message}
        decky.logger.info("Motion service uninstalled")
        return {"status": "success", "message": "Motion service uninstalled"}

    async def uninstall_motion_service(self) -> Dict[str, Any]:
        """Uninstall the motion service"""
        try:
            return await asyncio.to_thread(self._run_exclusive, self._uninstall_sync, "Uninstall")
        except Exception as e:
            decky.logger.error(f"Uninstall error: {str(e)}")
            return {"status": "error", "message": str(e)}

    def _monitor_motion_data(self, stop_event: threading.Event):
        """Background thread to monitor motion data and detect motion sickness patterns"""
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(('', 0))  # Bind to any available port
            sock.settimeout(2.0)
            
            # Register with motion service
            sock.sendto(b"register", ('127.0.0.1', 27760))
            
            decky.logger.info(f"Motion monitoring started on port {sock.getsockname()[1]}")
            
            while not stop_event.is_set():
                try:
                    data, addr = sock.recvfrom(1024)
                    motion_data = json.loads(data.decode('utf-8'))
                    
                    # Update latest data
                    self.latest_motion_data = motion_data
                    
                    # Add to history (keep last 100 samples)
                    self.motion_history.append(motion_data)
                    if len(self.motion_history) > 100:
                        self.motion_history.pop(0)
                    
                    # Analyze for motion sickness if cues are enabled
                    if self.cues_enabled:
                        self._analyze_motion_for_sickness(motion_data)
                        
                except socket.timeout:
                    # Re-register periodically
                    sock.sendto(b"register", ('127.0.0.1', 27760))
                    continue
                except json.JSONDecodeError:
                    continue
                except Exception as e:
                    decky.logger.error(f"Motion data error: {str(e)}")
                    break
                    
        except Exception as e:
            decky.logger.error(f"Motion monitoring error: {str(e)}")
        finally:
            if sock:
                sock.close()
            decky.logger.info("Motion monitoring stopped")

    def _analyze_motion_for_sickness(self, motion_data: Dict[str, Any]):
        """Analyze motion data for patterns that may cause motion sickness"""
        try:
            threshold = self.motion_thresholds[self.sensitivity_level]
            
            # Extract motion values
            gyro_magnitude = motion_data.get('magnitude', {}).get('gyro', 0)
            accel_magnitude = motion_data.get('magnitude', {}).get('accel', 0)
            timestamp = motion_data.get('timestamp', 0) / 1_000_000  # Convert to seconds
            
            # Check for sudden motion changes
            motion_event = {
                'timestamp': timestamp,
                'gyro': gyro_magnitude,
                'accel': accel_magnitude,
                'level': 'none'
            }
            
            # Determine motion intensity
            if gyro_magnitude > threshold['gyro'] * 2 or accel_magnitude > threshold['accel'] * 1.5:
                motion_event['level'] = 'severe'
            elif gyro_magnitude > threshold['gyro'] or accel_magnitude > threshold['accel']:
                motion_event['level'] = 'moderate'
            elif gyro_magnitude > threshold['gyro'] * 0.5 or accel_magnitude > threshold['accel'] * 0.7:
                motion_event['level'] = 'mild'
            
            # Only process significant motion events
            if motion_event['level'] != 'none':
                self._trigger_motion_cue(motion_event)
                
        except Exception as e:
            decky.logger.error(f"Motion analysis error: {str(e)}")

    def _trigger_motion_cue(self, motion_event: Dict[str, Any]):
        """Trigger motion cues based on detected motion patterns"""
        try:
            current_time = time.time()
            
            # Avoid spamming cues (minimum 1 second between cues)
            if hasattr(self, '_last_cue_time') and current_time - self._last_cue_time < 1.0:
                return
            
            self._last_cue_time = current_time
            
            # Create cue alert
            alert = {
                'timestamp': current_time,
                'level': motion_event['level'],
                'gyro': motion_event['gyro'],
                'accel': motion_event['accel'],
                'cue_types': self.cue_types.copy()
            }
            
            # Add to alerts list (keep last 10)
            self.motion_alerts.append(alert)
            if len(self.motion_alerts) > 10:
                self.motion_alerts.pop(0)
            
            decky.logger.info(f"Motion cue triggered: {motion_event['level']} intensity")
            
            # Trigger haptic feedback if enabled
            if "haptic" in self.cue_types:
                self._trigger_haptic_feedback(motion_event['level'])
                
        except Exception as e:
            decky.logger.error(f"Motion cue error: {str(e)}")

    def _trigger_haptic_feedback(self, level: str):
        """Trigger Steam Deck haptic feedback"""
        try:
            # Use Steam Controller haptic feedback
            # Intensity based on motion level
            intensity_map = {
                'mild': 1000,
                'moderate': 2000,
                'severe': 3000
            }
            
            intensity = intensity_map.get(level, 1000)
            
            # Trigger haptic feedback via Steam API if available
            # This is a placeholder - actual implementation would use Steam API
            decky.logger.info(f"Haptic feedback triggered with intensity {intensity}")
            
        except Exception as e:
            decky.logger.error(f"Haptic feedback error: {str(e)}")

    async def start_motion_monitoring(self) -> Dict[str, Any]:
        """Start monitoring motion data for cues"""
        try:
            with self._monitor_lock:
                if self.motion_data_thread is not None and self.motion_data_thread.is_alive():
                    return {"status": "success", "message": "Motion monitoring already running"}

                stop = threading.Event()
                thread = threading.Thread(target=self._monitor_motion_data, args=(stop,), daemon=True)
                self.motion_data_stop = stop
                self.motion_data_thread = thread
                self.motion_data_running = True
                thread.start()
            
            decky.logger.info("Motion monitoring started")
            return {"status": "success", "message": "Motion monitoring started"}
            
        except Exception as e:
            decky.logger.error(f"Start monitoring error: {str(e)}")
            return {"status": "error", "message": str(e)}

    async def stop_motion_monitoring(self) -> Dict[str, Any]:
        """Stop monitoring motion data"""
        try:
            await asyncio.to_thread(self._stop_monitor)
            
            decky.logger.info("Motion monitoring stopped")
            return {"status": "success", "message": "Motion monitoring stopped"}
            
        except Exception as e:
            decky.logger.error(f"Stop monitoring error: {str(e)}")
            return {"status": "error", "message": str(e)}

    async def get_motion_data(self) -> Dict[str, Any]:
        """Get latest motion data and alerts"""
        try:
            return {
                "status": "success",
                "latest_data": self.latest_motion_data,
                "monitoring": self.motion_data_running,
                "alerts": self.motion_alerts[-5:],  # Last 5 alerts
                "history_count": len(self.motion_history)
            }
        except Exception as e:
            decky.logger.error(f"Get motion data error: {str(e)}")
            return {"status": "error", "message": str(e)}

    async def set_motion_cues_enabled(self, enabled: bool) -> Dict[str, Any]:
        """Enable or disable motion cues"""
        try:
            self.cues_enabled = enabled
            decky.logger.info(f"Motion cues {'enabled' if enabled else 'disabled'}")
            return {"status": "success", "enabled": enabled}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def set_motion_sensitivity(self, level: int) -> Dict[str, Any]:
        """Set motion sensitivity level (1=Low, 2=Medium, 3=High)"""
        try:
            if level not in [1, 2, 3]:
                return {"status": "error", "message": "Invalid sensitivity level"}
            
            self.sensitivity_level = level
            sensitivity_names = {1: "Low", 2: "Medium", 3: "High"}
            decky.logger.info(f"Motion sensitivity set to {sensitivity_names[level]}")
            return {"status": "success", "level": level, "name": sensitivity_names[level]}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def set_cue_types(self, cue_types: list) -> Dict[str, Any]:
        """Set enabled cue types"""
        try:
            valid_types = ["visual", "haptic", "audio"]
            filtered_types = [t for t in cue_types if t in valid_types]
            
            self.cue_types = filtered_types
            decky.logger.info(f"Cue types set to: {filtered_types}")
            return {"status": "success", "cue_types": filtered_types}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def get_motion_settings(self) -> Dict[str, Any]:
        """Get current motion cue settings"""
        try:
            sensitivity_names = {1: "Low", 2: "Medium", 3: "High"}
            return {
                "status": "success",
                "cues_enabled": self.cues_enabled,
                "sensitivity_level": self.sensitivity_level,
                "sensitivity_name": sensitivity_names[self.sensitivity_level],
                "cue_types": self.cue_types,
                "thresholds": self.motion_thresholds[self.sensitivity_level]
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def get_debug_info(self) -> Dict[str, Any]:
        """Get debug information about plugin directories and files"""
        try:
            plugin_dir = Path(decky.DECKY_PLUGIN_DIR)
            bin_dir = self._get_bin_dir()
            
            debug_info = {
                "status": "success",
                "plugin_dir": str(plugin_dir),
                "plugin_dir_exists": plugin_dir.exists(),
                "bin_dir": str(bin_dir),
                "bin_dir_exists": bin_dir.exists(),
                "service_path": self.service_path,
                "service_path_exists": os.path.exists(self.service_path),
                "binary_path": self.binary_path,
                "binary_path_exists": os.path.exists(self.binary_path)
            }
            
            # List plugin directory contents
            if plugin_dir.exists():
                try:
                    debug_info["plugin_dir_contents"] = [str(f.name) for f in plugin_dir.iterdir()]
                except Exception as e:
                    debug_info["plugin_dir_contents"] = f"Error: {e}"
            
            # List bin directory contents
            if bin_dir.exists():
                try:
                    debug_info["bin_dir_contents"] = [str(f.name) for f in bin_dir.iterdir()]
                except Exception as e:
                    debug_info["bin_dir_contents"] = f"Error: {e}"
            
            # List service directory contents
            if os.path.exists(self.service_path):
                try:
                    debug_info["service_dir_contents"] = os.listdir(self.service_path)
                except Exception as e:
                    debug_info["service_dir_contents"] = f"Error: {e}"
            
            return debug_info
            
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def toggle_motion_cues(self) -> Dict[str, Any]:
        """Toggle motion cues on/off quickly"""
        try:
            self.cues_enabled = not self.cues_enabled
            status = "enabled" if self.cues_enabled else "disabled"
            decky.logger.info(f"Motion cues {status}")
            return {
                "status": "success", 
                "enabled": self.cues_enabled,
                "message": f"Motion cues {status}"
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def clear_motion_alerts(self) -> Dict[str, Any]:
        """Clear motion alerts history"""
        try:
            self.motion_alerts.clear()
            return {"status": "success", "message": "Motion alerts cleared"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def log_error(self, error: str) -> None:
        """Log frontend errors"""
        decky.logger.error(f"FRONTEND: {error}")

# Plugin instance
Plugin = MotionServicePlugin