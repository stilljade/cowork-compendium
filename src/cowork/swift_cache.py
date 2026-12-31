from __future__ import annotations

import hashlib
import hmac
import json
import os
import platform
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .config import ROOT
from .verification import _encode, _read, _save


def private_dir(path):
    path = Path(path).absolute()
    if path.is_symlink() or path.resolve().is_relative_to(ROOT):
        raise ValueError("unsafe cache location")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe cache permissions")
    return path.resolve()


def store():
    return private_dir(os.getenv("COWORK_VERIFICATION_DIR") or Path.home() / ".cowork-verification-v1")


def atomic(path, data, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def compiler():
    for folder in os.get_exec_path():
        path = shutil.which("swiftc", path=folder)
        if path and not (Path(path).resolve().parent / ".cowork-shim").exists():
            return os.path.abspath(path)
    return None


def stats(path=None):
    result = dict(hits=0, misses=0, modes={})
    if path and path.exists():
        for line in path.read_text().splitlines():
            mode, outcome = line.split()
            result[outcome] += 1
            result["modes"].setdefault(mode, dict(hits=0, misses=0))[outcome] += 1
    return result


@contextmanager
def proxy():
    counts = stats()
    real = None if os.getenv("COWORK_NO_SWIFT_CACHE") == "1" else compiler()
    if not real:
        yield counts
        return
    try:
        cache = private_dir(os.getenv("COWORK_SWIFT_CACHE_DIR") or store() / "swift-cache")
    except (OSError, ValueError):
        yield counts
        return
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / ".cowork-shim").touch()
        script = folder / "swiftc"
        log = folder / "events"
        code = f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r}); from cowork.swift_cache import invoke; sys.exit(invoke(sys.argv[1:], default_real={real!r}))"
        cmd = shlex.join([sys.executable, "-I", "-B", "-c", code])
        script.write_text('#!/bin/sh\nexec ' + cmd + ' "$@"\n')
        script.chmod(0o700)
        updates = dict(PATH=tmp + os.pathsep + os.environ.get("PATH", ""), COWORK_REAL_SWIFTC=real,
                       COWORK_SWIFT_CACHE_DIR=str(cache), COWORK_SWIFT_STATS=str(log))
        old = {k: os.getenv(k) for k in updates}
        os.environ.update(updates)
        try:
            yield counts
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            counts.update(stats(log))


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _probe(*args):
    output = subprocess.check_output(args, stderr=subprocess.PIPE).decode().strip()
    if not output:
        raise ValueError("empty toolchain identity")
    return output


def cache_key(real, args):
    normalized = []
    sources = []
    out = None
    it = iter(args)
    for arg in it:
        if arg in ("-module-cache-path", "-o"):
            value = next(it)
            if arg == "-o":
                if out or value == "-":
                    return None
                out = Path(value)
            else:
                directory = Path(value)
                if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
                    return None
            normalized.append(arg)
        elif arg in ("-swift-version", "-framework"):
            normalized.extend((arg, next(it)))
        elif arg in ("-typecheck", "-O", "-parse-as-library", "-warnings-as-errors"):
            normalized.append(arg)
        elif arg.endswith(".swift") and not arg.startswith("-"):
            sources.append(_digest(Path(arg).read_bytes()))
            normalized.append(str(Path(arg).resolve()))
        else:
            return None
    if not sources:
        return None
    if "-typecheck" in args and out is None and "-O" not in args:
        mode = "typecheck"
    elif "-O" in args and out and "-typecheck" not in args:
        mode = "release_o"
    else:
        return None
    test = ROOT / "tests/test_pill.py"
    sdk = [_probe("xcrun", opt) for opt in ("--show-sdk-path", "--show-sdk-version")] if shutil.which("xcrun") else []
    key = [mode, sources, _digest(test.read_bytes()) if test.exists() else None,
           os.path.realpath(real), _probe(real, "--version"), sdk, os.getenv("SDKROOT"),
           platform.machine(), normalized]
    return mode, _digest(_encode(key)), out


def _secret(cache):
    path = cache / "cache.key"
    if not path.exists():
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            temp = Path(tmp) / "key"
            _save(temp, secrets.token_bytes(32))
            try:
                os.link(temp, path)
            except FileExistsError:
                pass
    key = _read(path)
    if len(key) != 32:
        raise ValueError("invalid cache key")
    return key


def _mac(secret, key, digest):
    return hmac.digest(secret, _encode([key, digest]), "sha256").hex()


def invoke(args, *, default_real=None):
    real = os.getenv("COWORK_REAL_SWIFTC") or default_real or compiler()
    if not real:
        return 127
    if not os.getenv("COWORK_SWIFT_CACHE_DIR"):
        return subprocess.call([real, *args])
    try:
        entry = None if os.getenv("COWORK_NO_SWIFT_CACHE") == "1" else cache_key(real, args)
        if not entry:
            return subprocess.call([real, *args])
        mode, key, out = entry
        cache = private_dir(os.environ["COWORK_SWIFT_CACHE_DIR"])
        secret = _secret(cache)
    except (StopIteration, OSError, ValueError, subprocess.SubprocessError):
        return subprocess.call([real, *args])
    binary = cache / (key + ".bin")
    record = cache / (key + ".json")
    try:
        data = json.loads(_read(record))
        blob = _read(binary) if out else b""
        digest = _digest(blob)
        if data["output_digest"] != digest or not hmac.compare_digest(data["hmac"], _mac(secret, key, digest)):
            raise ValueError("invalid cache entry")
        if out:
            atomic(out, blob, 0o700)
        hit = True
    except (ValueError, KeyError, TypeError, OSError):
        hit = False
    try:
        with open(os.environ["COWORK_SWIFT_STATS"], "a") as f:
            print(mode, "hits" if hit else "misses", file=f)
    except (KeyError, OSError):
        pass
    if hit:
        return 0
    proc = subprocess.run([real, *args], capture_output=True)
    sys.stdout.buffer.write(proc.stdout)
    sys.stderr.buffer.write(proc.stderr)
    if not proc.returncode and not proc.stderr.strip() and not proc.stdout:
        try:
            if out and (out.is_symlink() or not out.is_file()):
                return 0
            blob = out.read_bytes() if out else b""
            if out:
                atomic(binary, blob)
            digest = _digest(blob)
            atomic(record, _encode(dict(output_digest=digest, hmac=_mac(secret, key, digest))))
        except OSError:
            pass
    return proc.returncode
