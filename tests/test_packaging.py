import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PackagingBuildTest(unittest.TestCase):
    def test_wheel_build_discards_stale_build_lib(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            source.mkdir()
            for name in (
                "pyproject.toml",
                "setup.py",
                "README.md",
                "LICENSE",
                "THIRD_PARTY_NOTICES.md",
            ):
                shutil.copy2(ROOT / name, source / name)
            shutil.copytree(ROOT / "licenses", source / "licenses")
            shutil.copytree(
                ROOT / "src",
                source / "src",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )

            stale = source / "build" / "lib" / "memweave" / "stale_probe.py"
            stale.parent.mkdir(parents=True)
            stale.write_text("STALE = True\n", encoding="utf-8")
            wheels = Path(temporary) / "wheels"
            wheels.mkdir()

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "wheel",
                    "--no-deps",
                    "--wheel-dir",
                    str(wheels),
                    ".",
                ],
                cwd=source,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            wheel = next(wheels.glob("memweave_mcp-*.whl"))
            with zipfile.ZipFile(wheel) as archive:
                names = set(archive.namelist())
                self.assertNotIn("memweave/stale_probe.py", names)
                self.assertFalse(any(name.startswith("basic_memory/") for name in names))
                self.assertIn("memweave/static/index.html", names)
                self.assertIn("memweave/skills/memweave-continuity/SKILL.md", names)
                metadata_name = next(
                    name for name in names if name.endswith(".dist-info/METADATA")
                )
                metadata = archive.read(metadata_name).decode("utf-8")
            self.assertFalse(stale.exists())
            runtime_requires = [
                line[len("Requires-Dist: "):]
                for line in metadata.splitlines()
                if line.startswith("Requires-Dist: ") and "; extra ==" not in line
            ]
            self.assertFalse(
                any(req.split("==")[0].split(">=")[0].strip().lower() in {"mcp", "pydantic"} for req in runtime_requires),
                runtime_requires,
            )
            required_names = {req.split("==")[0].split(">=")[0].strip().lower() for req in runtime_requires}
            self.assertTrue({"filelock", "pathspec", "tomlkit"}.issubset(required_names), runtime_requires)

    def test_runtime_probe_and_server_do_not_require_mcp_or_pydantic(self):
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import memweave.cli, memweave.server, memweave.probe, memweave.demo; "
                "heavy = [m for m in ('mcp', 'pydantic') if m in sys.modules]; "
                "print('HEAVY=' + ','.join(heavy))",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(completed.stdout.strip(), "HEAVY=")


if __name__ == "__main__":
    unittest.main()
