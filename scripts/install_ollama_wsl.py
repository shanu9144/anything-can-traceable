"""Install the already-downloaded Ollama Linux archive into the current WSL user's home."""
import os
import shutil
import subprocess
from pathlib import Path

import zstandard

archive = Path("/tmp/ollama-linux-amd64.tar.zst")
base = Path.home() / ".local" / "lib" / "ollama"
bin_dir = Path.home() / ".local" / "bin"
if not archive.is_file():
    raise SystemExit(f"missing completed archive: {archive}")
base.mkdir(parents=True, exist_ok=True)
bin_dir.mkdir(parents=True, exist_ok=True)
with archive.open("rb") as source, subprocess.Popen(
    ["tar", "-xf", "-", "-C", str(base)], stdin=subprocess.PIPE
) as tar:
    assert tar.stdin is not None
    with zstandard.ZstdDecompressor().stream_reader(source) as reader:
        shutil.copyfileobj(reader, tar.stdin)
    tar.stdin.close()
    if tar.wait() != 0:
        raise SystemExit("tar extraction failed")
for candidate in (base / "bin" / "ollama", base / "ollama"):
    if candidate.is_file() and os.access(candidate, os.X_OK):
        link = bin_dir / "ollama"
        link.unlink(missing_ok=True)
        link.symlink_to(candidate)
        print(subprocess.check_output([str(link), "--version"], text=True).strip())
        break
else:
    raise SystemExit("Ollama executable not found after extraction")
