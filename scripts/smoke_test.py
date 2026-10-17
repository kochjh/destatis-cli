"""Offline smoke test for an installed wheel, run with its Python using -I."""

import json
import os
from importlib.metadata import distribution
from pathlib import Path
import subprocess
import sys
import tempfile

import destatis_cli


def main() -> None:
    installed = Path(destatis_cli.__file__).resolve()
    if not installed.is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError(f"Package loaded outside the wheel environment: {installed}")
    package = distribution("destatis-cli")
    origin = json.loads(package.read_text("direct_url.json") or "{}")
    if not origin.get("url", "").endswith(".whl"):
        raise RuntimeError("Smoke test requires an installation from a wheel")

    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("GENESIS_") and key not in ("PYTHONPATH", "PYTHONHOME")
    }
    env["NO_COLOR"] = "1"
    with tempfile.TemporaryDirectory(prefix="destatis-smoke-") as directory:
        def run(command: str, *args: str) -> str:
            executable = Path(sys.executable).parent / command
            result = subprocess.run(
                [str(executable), *args], cwd=directory, env=env,
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode:
                raise RuntimeError(
                    f"{command} {' '.join(args)} exited with {result.returncode}\n"
                    f"stdout: {result.stdout}\nstderr: {result.stderr}"
                )
            return result.stdout

        for command in ("destatis", "destatis-cli"):
            if run(command, "version").strip() != package.version:
                raise RuntimeError(f"{command}: version differs from package metadata")
            run(command, "--help")
            for name in (
                "fetch", "join", "deflate", "index", "catalog", "find",
                "tables", "metadata", "version",
            ):
                run(command, name, "--help")

        catalog = json.loads(run("destatis", "catalog"))
        if not catalog["topics"] or catalog["total_tables"] <= 0:
            raise RuntimeError("Installed package contains an empty catalog")
        selected = json.loads(run("destatis", "catalog", "--search", "12411-0001"))
        if not any(table["code"] == "12411-0001" for table in selected["tables"]):
            raise RuntimeError("Installed catalog cannot find a known table")

    print(f"Wheel smoke test passed: {package.version}, {catalog['total_tables']} catalog tables")


if __name__ == "__main__":
    main()
