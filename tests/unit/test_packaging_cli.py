from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path


def test_editable_install_appbuilder_command_runs_outside_repo(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    venv_dir = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
    python = venv_dir / "bin" / "python"
    appbuilder = venv_dir / "bin" / "appbuilder"

    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "-e",
            str(repo_root),
        ],
        check=True,
        cwd=tmp_path,
    )

    site_packages = subprocess.check_output(
        [str(python), "-c", "import site; print(site.getsitepackages()[0])"],
        text=True,
    ).strip()
    editable_pths = sorted(Path(site_packages).glob("__editable__.appbuilder-*.pth"))
    assert editable_pths
    if sys.platform == "darwin" and shutil.which("chflags"):
        for pth in editable_pths:
            subprocess.run(["chflags", "hidden", str(pth)], check=True)

    result = subprocess.run(
        [str(appbuilder), "--help"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stderr
    assert "Generate contract-preserving replacement applications" in result.stdout

    metadata = subprocess.run(
        [str(python), "-c", (
            "from importlib.metadata import distribution; "
            "d=distribution('appbuilder'); "
            "assert d.metadata['Requires-Python'] == '>=3.11'; "
            "assert d.metadata['License-Expression'] == 'Apache-2.0'; "
            "assert set(d.metadata.get_all('License-File')) == {'LICENSE', 'NOTICE'}; "
            "assert not any('Proprietary' in c for c in d.metadata.get_all('Classifier', [])); "
            "assert 'Programming Language :: Python :: 3.10' not in d.metadata.get_all('Classifier', []); "
            "requires=d.requires or []; "
            "assert any(r.startswith('fastmcp==3.4.10') and 'extra' in r and 'server' in r for r in requires); "
            "assert not any(r.lower().startswith('jinja2') for r in requires); "
            "files={str(p).split('/')[-1] for p in d.files}; "
            "assert {'LICENSE', 'NOTICE'} <= files"
        )],
        cwd=tmp_path, text=True, capture_output=True,
    )
    assert metadata.returncode == 0, metadata.stderr


def test_built_wheel_records_distribution_version(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    source_copy = tmp_path / "source"
    source_copy.mkdir()
    shutil.copytree(repo_root / "appbuilder", source_copy / "appbuilder")
    shutil.copytree(repo_root / "packaging", source_copy / "packaging")
    for filename in ("pyproject.toml", "LICENSE", "NOTICE"):
        shutil.copy2(repo_root / filename, source_copy / filename)
    wheel_dir = tmp_path / "wheels"
    project = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))

    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--wheel-dir",
            str(wheel_dir),
            str(source_copy),
        ],
        check=True,
        cwd=tmp_path,
        text=True,
        capture_output=True,
    )

    wheels = list(wheel_dir.glob("appbuilder-*.whl"))
    assert len(wheels) == 1
    extracted = tmp_path / "wheel-extracted"
    with zipfile.ZipFile(wheels[0]) as wheel:
        wheel.extractall(extracted)
    (extracted / "pyproject.toml").write_text(
        '[project]\nname = "host-project"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["PYTHONPATH"] = str(extracted)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from appbuilder.generation.schema_baseline import _engine_version; "
                "print(_engine_version())"
            ),
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == project["project"]["version"]

    stale_version = project["project"]["version"]
    switched_version = f"{stale_version}.post1"
    source_pyproject = source_copy / "pyproject.toml"
    source_pyproject.write_text(
        source_pyproject.read_text(encoding="utf-8").replace(
            f'version = "{stale_version}"',
            f'version = "{switched_version}"',
            1,
        ),
        encoding="utf-8",
    )
    assert (source_copy / "appbuilder.egg-info").is_dir()

    source_env = os.environ.copy()
    source_env["PYTHONPATH"] = str(source_copy)
    source_result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from appbuilder.generation.schema_baseline import _engine_version; "
                "print(_engine_version())"
            ),
        ],
        cwd=tmp_path,
        env=source_env,
        text=True,
        capture_output=True,
    )

    assert source_result.returncode == 0, source_result.stderr
    assert source_result.stdout.strip() == switched_version
