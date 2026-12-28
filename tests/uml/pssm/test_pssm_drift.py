import os
from pathlib import Path

import pytest

from .convert import convert

CASES_DIR = Path(__file__).parent / "cases"
REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_RELATIVE_PATHS = (
    Path("specs/pssm/PSSM_TestSuite.xmi"),
    Path("PSSM_TestSuite.xmi"),
)


def _is_readable_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _main_checkout_root(repo_root: Path) -> "Path | None":
    dot_git = repo_root / ".git"
    if not _is_readable_file(dot_git):
        return None
    try:
        content = dot_git.read_text().strip()
    except OSError:
        return None
    prefix = "gitdir:"
    if not content.startswith(prefix):
        return None
    gitdir = Path(content[len(prefix) :].strip())
    if not gitdir.is_absolute():
        gitdir = (repo_root / gitdir).resolve()
    commondir_file = gitdir / "commondir"
    if _is_readable_file(commondir_file):
        try:
            commondir = (gitdir / commondir_file.read_text().strip()).resolve()
        except OSError:
            return None
        return commondir.parent
    if gitdir.parent.name == "worktrees":
        return gitdir.parents[2]
    return None


def _candidate_xmi_paths(repo_root: Path = REPO_ROOT) -> "list[Path]":
    roots = [repo_root]
    main_root = _main_checkout_root(repo_root)
    if main_root is not None and main_root != repo_root:
        roots.append(main_root)
    return [root / rel for root in roots for rel in _DEFAULT_RELATIVE_PATHS]


def _xmi_path(repo_root: Path = REPO_ROOT) -> Path:
    value = os.environ.get("PSSM_XMI", "")
    if value:
        path = Path(value)
        if _is_readable_file(path):
            return path
        pytest.skip(
            "PSSM_XMI does not point to the PSSM test suite XMI; see tests/uml/pssm/README.md"
        )
    for candidate in _candidate_xmi_paths(repo_root):
        if _is_readable_file(candidate):
            return candidate
    pytest.skip(
        "PSSM test suite XMI not found (set PSSM_XMI or place it at "
        "specs/pssm/PSSM_TestSuite.xmi); see tests/uml/pssm/README.md"
    )


def _yaml_files(root: Path) -> "dict[str, bytes]":
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.glob("*/*.yaml"))}


def test_committed_cases_equal_the_converter_output(tmp_path):
    convert(_xmi_path(), tmp_path)

    generated = _yaml_files(tmp_path)
    committed = _yaml_files(CASES_DIR)

    assert sorted(generated) == sorted(committed)
    stale = [name for name in generated if generated[name] != committed[name]]
    assert not stale, f"regenerate the cases, these differ: {stale}"


def test_xmi_path_prefers_env_var(tmp_path, monkeypatch):
    env_xmi = tmp_path / "env.xmi"
    env_xmi.write_text("<xmi/>")
    local_xmi = tmp_path / "specs/pssm/PSSM_TestSuite.xmi"
    local_xmi.parent.mkdir(parents=True)
    local_xmi.write_text("<xmi/>")
    monkeypatch.setenv("PSSM_XMI", str(env_xmi))

    assert _xmi_path(tmp_path) == env_xmi


def test_xmi_path_skips_when_env_var_is_missing_file(tmp_path, monkeypatch):
    local_xmi = tmp_path / "specs/pssm/PSSM_TestSuite.xmi"
    local_xmi.parent.mkdir(parents=True)
    local_xmi.write_text("<xmi/>")
    monkeypatch.setenv("PSSM_XMI", str(tmp_path / "missing.xmi"))

    with pytest.raises(pytest.skip.Exception):
        _xmi_path(tmp_path)


def test_xmi_path_finds_local_specs_in_repo_and_worktree(tmp_path, monkeypatch):
    monkeypatch.delenv("PSSM_XMI", raising=False)
    main_repo = tmp_path / "main"
    xmi = main_repo / "specs/pssm/PSSM_TestSuite.xmi"
    xmi.parent.mkdir(parents=True)
    xmi.write_text("<xmi/>")

    assert _xmi_path(main_repo) == xmi

    gitdir = main_repo / ".git/worktrees/feature"
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..\n")
    worktree = tmp_path / "feature"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {gitdir}\n")

    assert _xmi_path(worktree) == xmi


def test_xmi_path_skips_when_not_found(tmp_path, monkeypatch):
    monkeypatch.delenv("PSSM_XMI", raising=False)

    with pytest.raises(pytest.skip.Exception):
        _xmi_path(tmp_path)
