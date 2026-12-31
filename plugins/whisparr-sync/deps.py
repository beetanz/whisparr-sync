"""Install missing Python packages into the plugin folder.

Stash Docker images ship different sets of packages, and anything installed
into the image is lost when the container is recreated. The plugin folder is
on a volume, so packages installed there survive both. Standard library only:
this runs before any third-party import.
"""
import importlib
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
# requirements.txt name -> module it provides
MODULES = {"pydantic": "pydantic", "requests": "requests", "stashapp-tools": "stashapi"}


def _log(level: str, message: str) -> None:
    # Stash reads the log level from this prefix on stderr.
    print(f"\x01{level}\x02{message}", file=sys.stderr, flush=True)


def _missing(requirements: Path) -> list:
    """Requirement lines whose module cannot be imported."""
    missing = []
    for line in requirements.read_text().splitlines():
        name = re.match(r"[A-Za-z0-9_.-]*", line.strip()).group()
        if name in MODULES and importlib.util.find_spec(MODULES[name]) is None:
            missing.append(line.strip())
    return missing


def ensure_dependencies(plugin_dir: Path = PLUGIN_DIR) -> None:
    """Make the plugin's requirements importable, installing any that are not.

    Exits with a message naming the packages if they cannot be installed.
    """
    # Compiled packages only work with the Python and libc they were built for.
    abi = sysconfig.get_config_var("SOABI") or sys.implementation.cache_tag
    target = plugin_dir / ".deps" / abi
    if target.is_dir():
        sys.path.insert(0, str(target))

    missing = _missing(plugin_dir / "requirements.txt")
    if not missing:
        return

    _log("i", f"Installing missing Python packages into {target}: {', '.join(missing)}")
    staging = None
    try:
        target.parent.mkdir(exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=target.parent))
        # A rebuild must also keep what an earlier install already provided.
        if target.is_dir():
            shutil.copytree(target, staging, dirs_exist_ok=True)
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "--upgrade",
             "--disable-pip-version-check", "--target", str(staging), *missing],
            check=True, capture_output=True, text=True, timeout=300,
        )
        # mkdtemp makes it owner-only; Stash may run as another user later.
        staging.chmod(0o755)
        # Swap in only a finished install; hooks can run at the same time.
        shutil.rmtree(target, ignore_errors=True)
        try:
            os.rename(staging, target)
        except OSError:
            if not target.is_dir():  # otherwise another run got there first
                raise
    except (OSError, subprocess.SubprocessError) as err:
        detail = getattr(err, "stderr", None) or str(err)
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace")
        for line in detail.strip().splitlines()[-5:]:
            _log("e", line)
        command = [sys.executable, "-m", "pip", "install",
                   "--break-system-packages", *missing]
        _log("e", f"Could not install {', '.join(missing)} into {target.parent}. "
                  "Check that the user Stash runs as can write there, or install "
                  "as root (Docker: docker exec -u 0 <container> ...): "
                  f"{shlex.join(command)}")
        sys.exit(1)
    finally:
        if staging:
            shutil.rmtree(staging, ignore_errors=True)

    if str(target) not in sys.path:
        sys.path.insert(0, str(target))
    importlib.invalidate_caches()
