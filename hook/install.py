"""Opt-in installer. Importing this module never accesses user settings."""

import argparse
import copy
import json
import os
import shlex
import sys
import tempfile
from datetime import datetime
from pathlib import Path

GUARD = Path(__file__).resolve().with_name("guard.py")
EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUseFailure", "PostToolUse", "Stop")
ARGS = ["-I", "-B", str(GUARD)]
LEGACY_COMMAND = shlex.join([Path(sys.executable).as_posix(), "-I", "-B", GUARD.as_posix()])



def hook_command(python, guard):
    argv = [Path(python).as_posix(), "-I", "-B", Path(guard).as_posix(), "--installed-hook"]
    return f'if {shlex.join(argv)}; then exit 0; elif [ "$?" -eq 42 ]; then exit 2; fi; exit 0'


COMMAND = hook_command(sys.executable, GUARD)


def merge(settings, uninstall=False):
    if not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict):
        raise ValueError("invalid settings")
    result = copy.deepcopy(settings)
    hooks = result.get("hooks", {})
    for event in EVENTS:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError("invalid hook groups")
        kept = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise ValueError("invalid hook group")
            handlers = group["hooks"]
            other = [item for item in handlers if not (
                isinstance(item, dict) and item.get("type") == "command"
                and (item.get("command") in (COMMAND, LEGACY_COMMAND) or item.get("args") == ARGS)
            )]
            if other or not handlers:
                kept.append({**group, "hooks": other})
        if not uninstall:
            kept.append({"hooks": [{"type": "command", "command": COMMAND, "shell": "bash",
                                    "timeout": 4, "onFailure": "continue"}]})
        if kept or not groups:
            if kept or event in hooks:
                hooks[event] = kept
        else:
            del hooks[event]
    if hooks:
        result["hooks"] = hooks
    elif settings.get("hooks"):
        result.pop("hooks")
    return result


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate keys")
    return result


def update_file(path, uninstall=False):
    before = path.read_bytes() if path.exists() else None
    original = {} if before is None else json.loads(before.decode("utf-8-sig"), object_pairs_hook=unique_keys)
    changed = merge(original, uninstall)
    if changed == original:
        return False
    data = (json.dumps(changed, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    if before is not None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        with path.with_name(f"{path.name}.{stamp}.bak").open("xb") as backup:
            backup.write(before)
            backup.flush()
            os.fsync(backup.fileno())
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        pending = Path(output.name)
        output.write(data)
    try:
        if (path.read_bytes() if path.exists() else None) != before:
            raise RuntimeError("settings changed")
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()
    try:
        if not args.uninstall and not GUARD.is_file():
            raise FileNotFoundError
        base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        changed = update_file(base / "settings.json", args.uninstall)
    except Exception as exc:
        print(f"Settings update failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    print("Hooks updated." if changed else "No change.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
