"""Launch the installed Codex Desktop with a separate profile for Claude."""
import getpass
import os
from pathlib import Path
import subprocess
import sys
import tomllib
import warnings

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))  # The .cmd starts Python in isolated mode.
from gateway import CATALOG, KEY_VAR, SAMPLE, URL_VAR, GatewayError, endpoint, fetch, supported, validate_key

STATE = ROOT / ".local"


def app_alias():
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = (
        "$ErrorActionPreference='Stop';"
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
        "$p=Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1;"
        "if ($null -eq $p) {exit 1}; $p.InstallLocation; $p.PackageFamilyName"
    )
    result = subprocess.run(
        [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, encoding="utf-8", errors="replace", timeout=30,
        env={k: v for k, v in os.environ.items() if k.upper() != KEY_VAR},
    )
    lines = result.stdout.strip().splitlines()
    if result.returncode or len(lines) != 2 or not lines[1].lower().startswith("openai.codex_"):
        raise GatewayError("The OpenAI.Codex MSIX package was not found.")
    exe = (Path(lines[0]) / "app/ChatGPT.exe").resolve(strict=True)
    apps = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WindowsApps"
    alias = apps / lines[1] / "chatgpt-desktop.exe"
    if (not exe.is_relative_to(Path(os.environ["ProgramFiles"]) / "WindowsApps")
            or alias.parent.parent != apps or not alias.exists()):
        raise GatewayError("Check the installed Codex package and the chatgpt-desktop.exe execution alias.")
    return alias


def protects_gateway_key(policy):
    """Require an explicit exclusion in the local profile, including after manual edits."""
    if not isinstance(policy, dict):
        return False
    # Codex applies explicit assignments after exclusions. Windows names ignore case.
    assignments = policy.get("set", {})
    if not isinstance(assignments, dict) or any(name.upper() == KEY_VAR for name in assignments):
        return False
    if "filters" in policy:
        filters = policy["filters"]
        if not isinstance(filters, dict) or "exclude" in policy or "include_only" in policy:
            return False
        matches = [action for name, action in filters.items() if name.upper() == KEY_VAR]
        return matches == ["exclude"]
    excluded = policy.get("exclude")
    return (isinstance(excluded, list) and all(isinstance(name, str) for name in excluded)
            and KEY_VAR in excluded)


def config(state, base):
    base = endpoint(base)
    path = state / "profile/config.toml"
    if not path.exists():
        template = (ROOT / "config.example.toml").read_text(encoding="utf-8")
        with path.open("x", encoding="utf-8", newline="\n") as out:
            out.write(template.replace(SAMPLE, base))
    if path.resolve() != path:
        raise GatewayError("Unexpected profile location.")
    cfg = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    if not protects_gateway_key(cfg.get("shell_environment_policy")):
        raise GatewayError("Check shell_environment_policy in desktop/.local/profile/config.toml. "
                           f"Exclude {KEY_VAR} and do not assign it via set.")
    expected = dict(name="VPS Model Bridge", base_url=base, env_key=KEY_VAR, wire_api="responses",
                    requires_openai_auth=False, supports_websockets=False, model_catalog_url=base + CATALOG)
    if (cfg.get("model_provider") != "vps-bridge"
            or cfg.get("model_providers", {}).get("vps-bridge") != expected
            or cfg.get("web_search") != "disabled" or "model_catalog_json" in cfg
            or cfg.get("cli_auth_credentials_store") != "file"):
        raise GatewayError("Gateway or profile settings changed. Check desktop/.local/profile/config.toml.")
    return cfg


def environment(state, base, key):
    profile, runtime = state / "profile", state / "runtime"
    for folder in (state, profile, state / "user-data", state / "work", runtime,
                   runtime / "temp", runtime / "local", runtime / "roaming"):
        if folder.resolve() != folder:
            raise GatewayError("Unexpected profile location.")
        folder.mkdir(exist_ok=True)
    cfg = config(state, base)
    catalog = fetch(base, key, CATALOG)
    if not supported(catalog, cfg.get("model"), cfg.get("model_reasoning_effort")):
        raise GatewayError("Model or effort unavailable. Check the catalog and desktop/.local/profile/config.toml.")

    keep = (
        "SystemRoot WINDIR ComSpec SystemDrive PATHEXT PROCESSOR_ARCHITECTURE PROCESSOR_IDENTIFIER "
        "NUMBER_OF_PROCESSORS PATH USERNAME COMPUTERNAME USERPROFILE HOMEDRIVE HOMEPATH "
        "ProgramFiles ProgramFiles(x86) ProgramW6432 ProgramData CommonProgramFiles "
        "CommonProgramFiles(x86) CommonProgramW6432 ALLUSERSPROFILE PUBLIC SESSIONNAME "
        "USERDOMAIN OS LOGONSERVER JAVA_HOME"
    )
    allowed = set(keep.upper().split())
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env[KEY_VAR] = key
    env.update(CODEX_HOME=str(profile), CODEX_SQLITE_HOME=str(profile),
               CODEX_ELECTRON_USER_DATA_PATH=str(state / "user-data"),
               APPDATA=str(runtime / "roaming"), LOCALAPPDATA=str(runtime / "local"),
               TMP=str(runtime / "temp"), TEMP=str(runtime / "temp"), TMPDIR=str(runtime / "temp"))
    return env


def start_meter(pid, child_env, base):
    if (STATE / "limits.off").exists():
        return
    keep = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "USERPROFILE", "USERNAME", "HOMEDRIVE", "HOMEPATH",
            "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "PROGRAMW6432", "PROGRAMDATA", "COMSPEC", KEY_VAR}
    env = {k: v for k, v in child_env.items() if k.upper() in keep}
    env[URL_VAR] = base
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    try:
        subprocess.Popen([str(pythonw), "-I", "-B", str(ROOT / "limits.py"), str(pid)], cwd=ROOT,
                         env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    except OSError:
        print("Claude quota meter could not start.", file=sys.stderr)


def can_prompt():
    """Only ask for a secret on an interactive input stream."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if sys.platform != "win32":
            return True
        # NUL also passes isatty() on Windows. Check for a console input buffer.
        # getpass falls back to echoed input if sys.stdin was replaced.
        if sys.stdin is not sys.__stdin__:
            return False
        import ctypes
        import msvcrt
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
        count = ctypes.c_ulong()
        return bool(ctypes.windll.kernel32.GetNumberOfConsoleInputEvents(handle, ctypes.byref(count)))
    except (OSError, ValueError):
        return False


def start():
    base = endpoint(os.environ.get(URL_VAR))
    key = os.environ.pop(KEY_VAR, "")
    if not key and can_prompt():
        try:
            # Keep the destination and prompt together and refuse echoed input.
            with warnings.catch_warnings(action="error", category=getpass.GetPassWarning):
                key = getpass.getpass(f"Claude gateway: {base}{os.linesep}Gateway key: ")
        except (getpass.GetPassWarning, EOFError, OSError):
            raise GatewayError(f"Hidden key input unavailable. Set {KEY_VAR} or use an interactive console.") from None
    else:
        print("Claude gateway:", base, flush=True)
    key = validate_key(key)
    alias = app_alias()
    env = environment(STATE, base, key)
    child = subprocess.Popen([str(alias), "--user-data-dir=" + str(STATE / "user-data")],
                             cwd=STATE / "work", env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             close_fds=True, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    start_meter(child.pid, env, base)
    print("Codex Desktop / VPS Model Bridge, PID", child.pid)


if __name__ == "__main__":
    try:
        start()
    except GatewayError as err:
        sys.exit(str(err))
    except Exception as err:
        sys.exit("Profile launch failed: " + type(err).__name__)
