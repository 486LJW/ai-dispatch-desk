"""Temporary scratch owned by a separate process, also cleaned on parent EOF."""

import json
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def scratch(prefix):
    root = Path(tempfile.gettempdir()).resolve()
    with subprocess.Popen([sys.executable, "-IB", str(Path(__file__).resolve()), prefix, str(root)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as owner:
        try:
            path = Path(json.loads(owner.stdout.readline()))
            if path.parent != root or not path.name.startswith(prefix):
                raise RuntimeError("Unexpected selftest directory")
            yield path
        finally:
            owner.stdin.close()
            if owner.wait(timeout=20):
                raise RuntimeError("Selftest scratch cleanup failed")


def check_cleanup(prefix):
    try:
        with scratch(prefix) as interrupted:
            (interrupted / "probe").touch()
            raise KeyboardInterrupt
    except KeyboardInterrupt:
        assert not interrupted.exists()
    probe = ("import os,sys;sys.path.insert(0,sys.argv[1]);from selftest_tmp import scratch;"
             "ctx=scratch(sys.argv[2]);path=ctx.__enter__();(path/'probe').touch();"
             "print(path.name,flush=True);os._exit(17)")
    result = subprocess.run([sys.executable, "-IB", "-c", probe, str(Path(__file__).resolve().parent), prefix],
                            capture_output=True, timeout=25)
    assert result.returncode == 17, result.stderr
    name = result.stdout.decode().strip()
    assert name.startswith(prefix)
    for attempt in range(100):
        if not (Path(tempfile.gettempdir()) / name).exists():
            return
        time.sleep(0.1)
    raise AssertionError(name)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    temp = tempfile.TemporaryDirectory(prefix=sys.argv[1], dir=sys.argv[2])
    try:
        print(json.dumps(temp.name), flush=True)
        sys.stdin.buffer.read()
    finally:
        for attempt in range(100):
            try:
                temp.cleanup()
                break
            except OSError:
                if attempt == 99:
                    raise
                time.sleep(0.1)
