#!/usr/bin/env python3
"""EasyCat: bootstrap EasyTier through an ephemeral Tailcat tunnel.

The program intentionally uses only Python's standard library plus the system
OpenSSH client.  Remote targets in this first release are Linux machines.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import queue
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import urllib.error
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO


REPO = "tailscale/tailcat"
API = f"https://api.github.com/repos/{REPO}/releases"
TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_-])(tc[A-Za-z0-9_-]{30,})(?![A-Za-z0-9_-])")
SUPPORTED = ("linux-amd64", "linux-arm64", "linux-armv7", "windows-amd64", "windows-arm64")

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


class LifelineError(RuntimeError):
    def __init__(self, code: str, message: str, hint: str = "", detail: str = ""):
        super().__init__(message)
        self.code, self.message, self.hint, self.detail = code, message, hint, detail

    def render(self) -> str:
        lines = [f"[{self.code}] {self.message}"]
        if self.hint:
            lines.append(f"建议：{self.hint}")
        if self.detail:
            lines.append(f"详情：{self.detail.strip()[-1200:]}")
        return "\n".join(lines)


def validation_error(message: str) -> LifelineError:
    """Compatibility helper for validation errors kept concise at call sites."""
    return LifelineError("E900", message, "运行 `easycat doctor` 检查环境，或查看 --help 与中文说明。")


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr, flush=True)


def default_cache() -> Path:
    root = os.environ.get("LOCALAPPDATA") if os.name == "nt" else os.environ.get("XDG_CACHE_HOME")
    if not root:
        root = str(Path.home() / ".cache")
    return Path(root) / "easycat" / "tailcat"


def http_json(url: str) -> object:
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "easycat/0.2"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise LifelineError("E101", "无法读取 Tailcat 发布信息", "检查版本号或稍后重试；也可以用 --version 固定已知版本。", f"HTTP {exc.code}: {url}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise LifelineError("E102", "无法连接 GitHub", "检查本机网络、DNS、代理或防火墙；目标服务器不需要访问 GitHub。", str(exc)) from exc


def release(version: str) -> dict:
    url = f"{API}/latest" if version == "latest" else f"{API}/tags/{version if version.startswith('v') else 'v' + version}"
    data = http_json(url)
    if not isinstance(data, dict) or "tag_name" not in data:
        raise LifelineError("E103", "GitHub 返回了无法识别的发布信息", "稍后重试或固定 Tailcat 版本。")
    return data


def asset_map(rel: dict) -> dict[str, dict]:
    return {a["name"]: a for a in rel.get("assets", []) if isinstance(a, dict) and "name" in a}


def download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "easycat/0.2"})
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with urllib.request.urlopen(req, timeout=60) as src, tmp.open("wb") as out:
            shutil.copyfileobj(src, out)
        tmp.replace(dest)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        tmp.unlink(missing_ok=True)
        raise LifelineError("E104", f"下载失败：{dest.name}", "检查本机网络和缓存目录权限后重试。", str(exc)) from exc


def parse_checksums(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", line)
        if match:
            result[match.group(2)] = match.group(1).lower()
    return result


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def asset_name(tag: str, target: str) -> str:
    version = tag.removeprefix("v")
    os_name, arch = target.split("-", 1)
    suffix = "zip" if os_name == "windows" else "tar.gz"
    return f"tailcat_{version}_{os_name}_{arch}.{suffix}"


def extract_binary(archive: Path, target_dir: Path, windows: bool) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    wanted = "tailcat.exe" if windows else "tailcat"
    if windows:
        with zipfile.ZipFile(archive) as zf:
            members = [x for x in zf.namelist() if Path(x).name == wanted]
            if not members:
                raise validation_error(f"{archive.name} contains no {wanted}")
            with zf.open(members[0]) as src, (target_dir / wanted).open("wb") as dst:
                shutil.copyfileobj(src, dst)
    else:
        with tarfile.open(archive, "r:gz") as tf:
            members = [x for x in tf.getmembers() if Path(x.name).name == wanted and x.isfile()]
            if not members:
                raise validation_error(f"{archive.name} contains no {wanted}")
            src = tf.extractfile(members[0])
            if src is None:
                raise validation_error(f"cannot extract {wanted}")
            with src, (target_dir / wanted).open("wb") as dst:
                shutil.copyfileobj(src, dst)
        (target_dir / wanted).chmod(0o755)
    return target_dir / wanted


def prefetch(cache: Path, version: str, targets: list[str]) -> dict[str, str]:
    rel = release(version)
    tag = rel["tag_name"]
    assets = asset_map(rel)
    checks_asset = assets.get("checksums.txt")
    if not checks_asset:
        raise validation_error(f"release {tag} has no checksums.txt")
    checks_file = cache / tag / "checksums.txt"
    if not checks_file.exists():
        download(checks_asset["browser_download_url"], checks_file)
    checks = parse_checksums(checks_file.read_text(encoding="utf-8"))
    installed: dict[str, str] = {}
    for target in targets:
        if target not in SUPPORTED:
            raise validation_error(f"unsupported target {target}")
        name = asset_name(tag, target)
        info = assets.get(name)
        if not info:
            raise validation_error(f"release {tag} has no asset {name}")
        expected = checks.get(name)
        if not expected:
            raise validation_error(f"official checksum for {name} is missing")
        archive = cache / tag / "downloads" / name
        if not archive.exists() or sha256(archive) != expected:
            eprint(f"downloading {name}")
            download(info["browser_download_url"], archive)
        if sha256(archive) != expected:
            archive.unlink(missing_ok=True)
            raise validation_error(f"SHA-256 verification failed for {name}")
        binary_dir = cache / tag / target
        binary = binary_dir / ("tailcat.exe" if target.startswith("windows-") else "tailcat")
        if not binary.exists():
            extract_binary(archive, binary_dir, target.startswith("windows-"))
        installed[target] = str(binary)
    (cache / "active.json").write_text(json.dumps({"version": tag, "binaries": installed}, indent=2), encoding="utf-8")
    return installed


def ssh_base(args: argparse.Namespace) -> list[str]:
    cmd = [args.ssh]
    if args.port:
        cmd += ["-p", str(args.port)]
    if args.identity:
        cmd += ["-i", args.identity]
    cmd += ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={args.connect_timeout}"]
    return cmd


def scp_base(args: argparse.Namespace) -> list[str]:
    cmd = [args.scp]
    if args.port:
        cmd += ["-P", str(args.port)]
    if args.identity:
        cmd += ["-i", args.identity]
    cmd += ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={args.connect_timeout}"]
    return cmd


def run_checked(cmd: list[str], *, capture: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, check=True, text=True, capture_output=capture)
    except FileNotFoundError as exc:
        raise LifelineError("E201", f"找不到命令：{cmd[0]}", "安装 Windows OpenSSH Client，或用 --ssh/--scp 指定程序路径。", str(exc)) from exc
    except subprocess.CalledProcessError as exc:
        detail = "\n".join(x for x in ((exc.stderr or "").strip(), (exc.stdout or "").strip()) if x)
        low = detail.lower()
        if "permission denied" in low:
            raise LifelineError("E202", "SSH 身份验证失败", "确认用户名、私钥及目标 authorized_keys；程序默认 BatchMode，不会弹出密码框。", detail) from exc
        if "host key verification failed" in low:
            raise LifelineError("E203", "SSH 主机指纹验证失败", "先手动执行一次 ssh 并核对、接受目标主机指纹。", detail) from exc
        if any(x in low for x in ("timed out", "no route to host", "connection refused", "could not resolve hostname")):
            raise LifelineError("E204", "SSH 目标不可达", "检查地址、端口、DNS、防火墙，以及当前是否确实存在首次 SSH 路径。", detail) from exc
        raise LifelineError("E205", f"外部命令执行失败（退出码 {exc.returncode}）", "查看详情并手动执行同一 SSH/SCP 操作定位。", detail or " ".join(cmd)) from exc


def remote_probe(args: argparse.Namespace) -> dict[str, str]:
    script = "printf '%s\\n' \"$(uname -s)\" \"$(uname -m)\" \"$HOME\""
    result = run_checked(ssh_base(args) + [args.host, script])
    lines = result.stdout.splitlines()
    if len(lines) < 3 or lines[0].lower() != "linux":
        raise validation_error("the MVP currently supports Linux SSH targets only")
    arch_map = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64", "armv7l": "armv7", "armv7": "armv7"}
    arch = arch_map.get(lines[1].lower())
    if not arch:
        raise validation_error(f"unsupported remote architecture: {lines[1]}")
    return {"os": "linux", "arch": arch, "target": f"linux-{arch}", "home": lines[2]}


def active_manifest(cache: Path) -> dict:
    path = cache / "active.json"
    if not path.exists():
        raise validation_error(f"cache is empty; run prefetch first ({path})")
    return json.loads(path.read_text(encoding="utf-8"))


def deploy(args: argparse.Namespace, probe: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    probe = probe or remote_probe(args)
    manifest = active_manifest(args.cache)
    local = manifest.get("binaries", {}).get(probe["target"])
    if not local or not Path(local).exists():
        raise validation_error(f"{probe['target']} is not cached; run prefetch --target {probe['target']}")
    remote_dir = f"{probe['home']}/.cache/easycat/{manifest['version']}"
    remote_bin = f"{remote_dir}/tailcat"
    run_checked(ssh_base(args) + [args.host, f"mkdir -p '{remote_dir}' && chmod 700 '{remote_dir}'"])
    run_checked(scp_base(args) + [local, f"{args.host}:{remote_bin}"])
    run_checked(ssh_base(args) + [args.host, f"chmod 700 '{remote_bin}' && '{remote_bin}' --version"])
    return remote_bin, probe


def local_target() -> str:
    os_name = "windows" if os.name == "nt" else "linux"
    machine = platform.machine().lower()
    arch_map = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64", "armv7l": "armv7"}
    arch = arch_map.get(machine)
    if not arch or f"{os_name}-{arch}" not in SUPPORTED:
        raise validation_error(f"unsupported local platform: {os_name}/{machine}")
    return f"{os_name}-{arch}"


class RemoteTailcat:
    def __init__(self, args: argparse.Namespace, remote_bin: str):
        # v0.1-v0.3 release CLI syntax. Tailcat explicitly does not promise
        # CLI stability, so this is kept in one compatibility boundary.
        command = f"exec '{remote_bin}' --serve={int(args.remote_port)}"
        self.proc = subprocess.Popen(ssh_base(args) + [args.host, command], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.lines: queue.Queue[str] = queue.Queue()
        self.recent: list[str] = []
        for stream in (self.proc.stdout, self.proc.stderr):
            assert stream is not None
            threading.Thread(target=self._read, args=(stream,), daemon=True).start()

    def _read(self, stream: BinaryIO) -> None:
        for raw in iter(stream.readline, b""):
            line = raw.decode(errors="replace").rstrip()
            eprint(f"[remote-tailcat] {line}")
            self.recent = (self.recent + [line])[-20:]
            self.lines.put(line)

    def wait_token(self, timeout: float) -> str:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise LifelineError("E401", f"远端 Tailcat 异常退出（{self.proc.returncode}）", "确认上传的架构正确、远端允许执行，并检查 DERP 出站网络。", "\n".join(self.recent))
            try:
                line = self.lines.get(timeout=min(0.5, end - time.monotonic()))
            except queue.Empty:
                continue
            match = TOKEN_RE.search(line)
            if match:
                return match.group(1)
        raise LifelineError("E402", "等待远端 Tailcat 地址超时", "检查目标能否出站访问 Tailcat DERP；可提高 --token-timeout。", "\n".join(self.recent))

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class LocalBridge:
    def __init__(self, binary: str, token: str, listen_host: str, listen_port: int, remote_port: int):
        self.binary, self.token, self.remote_port = binary, token, remote_port
        self.stop = threading.Event()
        self.children: set[subprocess.Popen] = set()
        self.children_lock = threading.Lock()
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.server.bind((listen_host, listen_port))
        except OSError as exc:
            self.server.close()
            raise LifelineError("E301", f"无法监听 {listen_host}:{listen_port}", "端口可能已被占用；关闭旧实例或用 --local-port 更换端口。", str(exc)) from exc
        self.server.listen()
        self.server.settimeout(0.5)
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        proc = subprocess.Popen([self.binary, self.token, str(self.remote_port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with self.children_lock:
            self.children.add(proc)

        def socket_to_process() -> None:
            try:
                assert proc.stdin is not None
                while data := conn.recv(65536):
                    proc.stdin.write(data)
                    proc.stdin.flush()
            except (OSError, BrokenPipeError):
                pass
            finally:
                if proc.stdin:
                    proc.stdin.close()

        threading.Thread(target=socket_to_process, daemon=True).start()
        try:
            assert proc.stdout is not None
            while data := proc.stdout.read(65536):
                conn.sendall(data)
        except OSError:
            pass
        finally:
            conn.close()
            if proc.poll() is None:
                proc.terminate()
            with self.children_lock:
                self.children.discard(proc)

    def close(self) -> None:
        self.stop.set()
        self.server.close()
        with self.children_lock:
            children = list(self.children)
        for proc in children:
            if proc.poll() is None:
                proc.terminate()
        self.thread.join(timeout=2)


def command_ok(command: str) -> bool:
    return subprocess.run(command, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def doctor(args: argparse.Namespace) -> int:
    checks: list[tuple[str, bool, str]] = []
    checks.append(("Python", sys.version_info >= (3, 9), platform.python_version()))
    checks.append(("ssh", shutil.which(args.ssh) is not None, shutil.which(args.ssh) or "未找到"))
    checks.append(("scp", shutil.which(args.scp) is not None, shutil.which(args.scp) or "未找到"))
    manifest_path = args.cache / "active.json"
    checks.append(("Tailcat 缓存", manifest_path.exists(), str(manifest_path)))
    if manifest_path.exists():
        try:
            manifest = active_manifest(args.cache)
            target = local_target()
            binary = manifest.get("binaries", {}).get(target, "")
            checks.append((f"本机 Tailcat ({target})", bool(binary and Path(binary).exists()), binary or "未缓存"))
        except (LifelineError, OSError, ValueError) as exc:
            checks.append(("缓存清单", False, str(exc)))
    failed = False
    for name, ok, detail in checks:
        print(f"[{'OK' if ok else 'FAIL'}] {name}: {detail}")
        failed |= not ok
    if failed:
        print("\n修复建议：先运行 `easycat prefetch`；SSH/SCP 缺失时安装 OpenSSH Client。")
        return 1
    print("\n本机基础环境正常。目标连通性请运行 probe --host user@server。")
    return 0


def bootstrap(args: argparse.Namespace) -> int:
    probe = remote_probe(args)
    remote_bin, _ = deploy(args, probe)
    manifest = active_manifest(args.cache)
    local_bin = manifest["binaries"].get(local_target())
    if not local_bin or not Path(local_bin).exists():
        raise validation_error(f"local binary {local_target()} is not cached")
    remote = RemoteTailcat(args, remote_bin)
    bridge: LocalBridge | None = None
    easytier: subprocess.Popen | None = None
    try:
        token = remote.wait_token(args.token_timeout)
        print(f"Tailcat token: {token}")
        bridge = LocalBridge(local_bin, token, args.listen_host, args.local_port, args.remote_port)
        peer_url = f"tcp://{args.listen_host}:{args.local_port}"
        print(f"EasyTier bootstrap peer: {peer_url}")
        if args.easytier_command:
            command = args.easytier_command.replace("{peer}", peer_url)
            easytier = subprocess.Popen(command, shell=True)
        if not args.verify_command:
            print("Bridge is running. Press Ctrl+C after EasyTier has an independent peer.")
            while True:
                time.sleep(1)
        # A peer table cannot prove independence: a logical EasyTier path may
        # still be relayed through the Tailcat-backed peer. First wait until a
        # user-supplied end-to-end health check works, then actually withdraw
        # the local Tailcat transport and repeat that check.
        deadline = time.monotonic() + args.wait
        while time.monotonic() < deadline:
            if command_ok(args.verify_command):
                break
            time.sleep(args.check_interval)
        else:
            raise validation_error("EasyTier health check did not become ready before timeout")
        print(f"EasyTier is reachable; allowing {args.settle:g}s for path discovery")
        time.sleep(args.settle)
        bridge.close()
        bridge = None
        print("Local Tailcat transport withdrawn; verifying an independent path")
        time.sleep(args.detach_grace)
        consecutive = 0
        for _ in range(args.confirmations):
            if command_ok(args.verify_command):
                consecutive += 1
                print(f"Detached health check passed ({consecutive}/{args.confirmations})")
                time.sleep(args.check_interval)
            else:
                break
        if consecutive >= args.confirmations:
            print("Bootstrap succeeded; stopping the remote Tailcat end.")
            return 0
        bridge = LocalBridge(local_bin, token, args.listen_host, args.local_port, args.remote_port)
        eprint("Independent path verification failed; the Tailcat bridge was restored.")
        eprint("Press Ctrl+C to stop it, or leave this process running as a fallback.")
        while True:
            time.sleep(1)
    finally:
        if bridge:
            bridge.close()
        remote.close()
        if easytier and args.stop_easytier_on_exit and easytier.poll() is None:
            easytier.terminate()


def add_ssh_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--host", required=True, help="OpenSSH target, e.g. user@example.com")
    parser.add_argument("--port", type=int, help="SSH port")
    parser.add_argument("--identity", help="SSH private key")
    parser.add_argument("--ssh", default="ssh", help="ssh executable")
    parser.add_argument("--scp", default="scp", help="scp executable")
    parser.add_argument("--connect-timeout", type=int, default=10)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="easycat", description="EasyCat — combine Tailcat and EasyTier for safe, temporary network bootstrapping")
    root.add_argument("--cache", type=Path, default=default_cache())
    sub = root.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prefetch", help="download and verify Tailcat release binaries")
    p.add_argument("--version", default="latest", help="latest or a release such as v0.2.0")
    p.add_argument("--target", action="append", choices=SUPPORTED, help="repeatable; defaults to all")
    p = sub.add_parser("inventory", help="show cached binaries")
    p = sub.add_parser("doctor", help="check local dependencies, cache and Tailcat binary")
    p.add_argument("--ssh", default="ssh")
    p.add_argument("--scp", default="scp")
    p = sub.add_parser("probe", help="detect a remote SSH target")
    add_ssh_options(p)
    p = sub.add_parser("deploy", help="upload the cached binary matching the SSH target")
    add_ssh_options(p)
    p = sub.add_parser("bootstrap", help="start remote Tailcat and a local EasyTier bootstrap bridge")
    add_ssh_options(p)
    p.add_argument("--listen-host", default="127.0.0.1")
    p.add_argument("--local-port", type=int, default=11110)
    p.add_argument("--remote-port", type=int, default=11010)
    p.add_argument("--token-timeout", type=float, default=30)
    p.add_argument("--easytier-command", help="optional start command; use {peer} as placeholder")
    p.add_argument("--verify-command", help="end-to-end command that exits 0 when a known EasyTier destination is reachable")
    p.add_argument("--wait", type=float, default=120)
    p.add_argument("--settle", type=float, default=30, help="path-discovery time after initial reachability")
    p.add_argument("--detach-grace", type=float, default=5, help="delay after withdrawing local Tailcat before verification")
    p.add_argument("--check-interval", type=float, default=3)
    p.add_argument("--confirmations", type=int, default=3)
    p.add_argument("--stop-easytier-on-exit", action="store_true")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    args.cache = args.cache.expanduser().resolve()
    try:
        if args.command == "prefetch":
            print(json.dumps(prefetch(args.cache, args.version, args.target or list(SUPPORTED)), indent=2))
        elif args.command == "inventory":
            print(json.dumps(active_manifest(args.cache), indent=2))
        elif args.command == "doctor":
            return doctor(args)
        elif args.command == "probe":
            print(json.dumps(remote_probe(args), indent=2))
        elif args.command == "deploy":
            path, info = deploy(args)
            print(json.dumps({"remote_binary": path, **info}, indent=2))
        elif args.command == "bootstrap":
            return bootstrap(args)
        return 0
    except KeyboardInterrupt:
        eprint("interrupted; Tailcat bridge stopped")
        return 130
    except LifelineError as exc:
        eprint(exc.render())
        return 1
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        eprint(LifelineError("E999", "发生未预期的本地错误", "保留完整命令和错误详情后反馈；敏感 token 请先脱敏。", repr(exc)).render())
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
