"""Check or update existing OpenCode plugins. Never edit a client configuration."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import prepare

# SHA-256 of the unmodified 1.0.5 bundle with LF and the public URL placeholder.
# Record the outgoing templates here before changing the bundled plugins.
PREVIOUS = {
    "claude-vps-windows.js": "3e01ebbc74570e403f7b34e88f706864e0a6039bf7d63b63c67a826a928572f8",
    "claude-vps-limits/index.js": "785b1505df2c15f7b713edfdf469fd4112a98ebcec39ffd535c4a169e3cf74a9",
    "claude-vps-limits/init.js": "72215e42cee2a06cffe944a66f0cd150e034f6651025afadc982db47661913f9",
    "claude-vps-limits/plugin.toml": "4765647b52e63308c59d05887adf4689095effaa147fe5f5fa183741f6a7c4e2",
}


def check_path(path, *, directory=False):
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Linked paths are not supported.")
        if directory or parent != path:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Expected a directory.")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1_000_000:
            raise ValueError("Expected a single regular plugin file.")


def inventory(plugins, url):
    """Validate all installed components before writing even the first file."""
    bundle = prepare.render(url)
    base = json.loads(bundle["claude-vps.jsonc"])["providers"]["claude-vps"]["settings"]["baseURL"]
    plugins = plugins.absolute()
    check_path(plugins, directory=True)
    installed = {}
    for name, digest in PREVIOUS.items():
        path = plugins / name
        component = plugins / Path(name).parts[0]
        try:
            component.lstat()
        except FileNotFoundError:
            continue  # Either plugin can be installed on its own.
        check_path(path)
        old = path.read_bytes()
        source = old.decode("utf-8-sig").replace("\r\n", "\n")
        target = bundle["plugins/" + name]
        if source == target:
            installed[name] = (old, old)
            continue
        if base in target:
            if source.count(base) != 1:
                raise ValueError(f"Check the gateway address in {name}.")
            source = source.replace(base, prepare.SAMPLE)
        if hashlib.sha256(source.encode()).hexdigest() != digest:
            raise ValueError(f"Unrecognized edits in {name}. Compare with a fresh bundle manually.")
        installed[name] = (old, target.encode())
    if not installed:
        raise ValueError("No installed plugins found. Use prepare.py for the initial installation.")
    return installed


def plan(plugins, url):
    return {name: pair for name, pair in inventory(plugins, url).items() if pair[0] != pair[1]}


def publish(source, target):
    """Install on the same volume without replacing a file another writer created."""
    if os.name == "nt":
        source.rename(target)  # On Windows rename fails if the destination exists.
    else:
        os.link(source, target)
        source.unlink()


def replace(path, before, after):
    """Check the displaced file itself, closing the read-then-overwrite race."""
    check_path(path)
    if not path.stat().st_mode & stat.S_IWUSR:
        raise PermissionError("Read-only plugin file.")
    stage = Path(tempfile.mkdtemp(prefix=".vps-update-", dir=path.parent))
    incoming, previous = stage / "incoming", stage / "previous"
    try:
        incoming.write_bytes(after)
        check_path(path)
        # Keep the original until the new file is in place. The application must be closed.
        path.rename(previous)
        check_path(previous)
        if previous.read_bytes() != before:
            raise ValueError("Plugin changed during update.")
        publish(incoming, path)
        previous.unlink()
    finally:
        if os.path.lexists(previous):
            try:
                publish(previous, path)
            except FileExistsError:
                # A concurrent save must never be replaced, even during recovery.
                check_path(previous)
                if previous.read_bytes() != before:
                    raise ValueError(f"Concurrent edits. Compare both versions. Preserved file: {previous}")
                previous.unlink()
        incoming.unlink(missing_ok=True)
        stage.rmdir()


def apply(plugins, url):
    plugins = plugins.absolute()
    check_path(plugins, directory=True)
    # Serialize writers even when they run from two different project copies.
    lock = plugins / ".vps-model-bridge-update.lock"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_TEMPORARY", 0)
    try:
        fd = os.open(lock, flags, 0o600)
    except FileExistsError:
        raise ValueError("Another update is in progress. Try again later.") from None
    try:
        return apply_locked(plugins, url)
    finally:
        os.close(fd)
        if not hasattr(os, "O_TEMPORARY"):
            lock.unlink()


def apply_locked(plugins, url):
    installed = inventory(plugins, url)
    changes = {name: pair for name, pair in installed.items() if pair[0] != pair[1]}
    if not changes:
        return None
    local = prepare.ROOT / ".local"
    local.mkdir(mode=0o700, exist_ok=True)
    check_path(local, directory=True)
    backup = Path(tempfile.mkdtemp(prefix="previous-", dir=local))
    for name, (old, _) in changes.items():
        dest = backup / name
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(old)
    attempted = []
    try:
        for name, (old, new) in changes.items():
            attempted.append(name)
            replace(plugins / name, old, new)
        for name, (_, expected) in installed.items():
            path = plugins / name
            check_path(path)
            if path.read_bytes() != expected:
                raise ValueError(f"Verification failed for {name}.")
    except (OSError, ValueError, KeyboardInterrupt) as error:
        failed = []
        for name in reversed(attempted):
            old, new = changes[name]
            path = plugins / name
            try:
                # An interrupt can land on either side of publication.
                check_path(path)
                current = path.read_bytes()
                if current == new:
                    replace(path, new, old)
                elif current != old:
                    failed.append(name)
            except (OSError, ValueError, KeyboardInterrupt):
                failed.append(name)
        if failed:
            raise ValueError(f"Check {', '.join(failed)} manually. Backup: {backup}. "
                             "Also check any .vps-update-* directories for preserved files.") from error
        raise ValueError(f"Update stopped. Previous files saved in {backup}.") from error
    return backup


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--plugins", type=Path, required=True, help="Existing OpenCode plugins directory")
    parser.add_argument("--url", default=os.environ.get(prepare.URL_VAR), help="HTTPS gateway base URL")
    parser.add_argument("--apply", action="store_true", help="Back up and replace outdated files")
    args = parser.parse_args()
    try:
        if args.apply:
            backup = apply(args.plugins, args.url)
            print(f"Updated. Backup: {backup}" if backup else "Already up to date.")
        else:
            changes = plan(args.plugins, args.url)
            for name in changes:
                print("Update available:", name)
            if changes:
                return 1
            print("Already up to date.")
    except (OSError, UnicodeError):
        parser.error("Cannot read or write a complete plugin bundle. Check files and permissions.")
    except (ValueError, prepare.GatewayError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    # Captured Windows output can otherwise use a legacy code page for paths.
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
