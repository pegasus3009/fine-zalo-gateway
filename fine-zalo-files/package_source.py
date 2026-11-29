"""Build the source-only VPS update from an explicit allowlist, never sessions or dependencies."""
from pathlib import Path
import sys
import zipfile

root = Path(__file__).resolve().parent.parent
files = {
    "fine-zalo-files": ["AGENTS.md", ".gitignore", "README.md", "processor.py", "service.py", "Dockerfile", "gateway-files.mjs", "gateway-files.test.mjs", "test_processor.py", "test_service.py", "vitest.config.mjs", "package_source.py"],
    "fine-zalo-gateway": ["AGENTS.md", "README.md", "Dockerfile", "docker-compose.yml", "package.json", "src/server.js", "src/diagnose.mjs", "src/file-messages.mjs", "src/file-messages.test.mjs"],
}
target = Path(sys.argv[1])
with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
    for folder, entries in files.items():
        for name in entries:
            source = root / folder / name
            if not source.is_file(): raise RuntimeError("Missing allowed source file")
            archive.write(source, f"{folder}/{name}")
print(f"Packaged {sum(map(len, files.values()))} source files.")