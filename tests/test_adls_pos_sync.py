"""Unit tests for the ADLS -> raw volume sync (no Azure: a fake lake folder stands in for the SDK)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ingestion import adls_pos_sync as s  # noqa: E402


class FakeLake:
    """Same interface as AdlsFolder: list(folder) and download(path, dest)."""

    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.downloads = []

    def list(self, folder):
        return [s.RemoteFile(p, len(b)) for p, b in self.files.items() if p.startswith(folder)]

    def download(self, path, dest):
        self.downloads.append(path)
        dest.write_bytes(self.files[path])


def test_plan_copies_only_new_files_that_follow_the_contract():
    remote = [s.RemoteFile("pos/2026/12/06/TB_Daily_TLD_12-06-2026-m.csv", 10),
              s.RemoteFile("pos/2026/12/07/TB_Daily_TLD_12-07-2026-m.csv", 12),
              s.RemoteFile("pos/2026/12/07/other_report.csv", 5),
              s.RemoteFile("pos/2026/12/07/TB_Daily_TLD_12-07-2026-m.csv.tmp", 5)]
    plan = s.plan_sync(remote, {"TB_Daily_TLD_12-06-2026-m.csv": 10})
    assert [f.name for f in plan.to_copy] == ["TB_Daily_TLD_12-07-2026-m.csv"]
    assert [f.name for f in plan.already_present] == ["TB_Daily_TLD_12-06-2026-m.csv"]
    assert len(plan.ignored) == 2 and not plan.conflicts


def test_redelivered_file_with_another_size_is_a_conflict_not_an_overwrite():
    plan = s.plan_sync([s.RemoteFile("TB_Daily_TLD_12-06-2026-m.csv", 99)], {"TB_Daily_TLD_12-06-2026-m.csv": 10})
    assert not plan.to_copy and plan.conflicts[0][1] == 10


def test_same_name_in_two_folders_is_copied_once():
    remote = [s.RemoteFile("a/TB_Daily_TLD_12-07-2026-m.csv", 1), s.RemoteFile("b/TB_Daily_TLD_12-07-2026-m.csv", 1)]
    plan = s.plan_sync(remote, {})
    assert len(plan.to_copy) == 1 and len(plan.duplicates) == 1


def test_sync_lands_files_flat_and_leaves_no_partial_files(tmp_path):
    lake = FakeLake({"exports/2026/12/06/TB_Daily_TLD_12-06-2026-m.csv": b"a,b\n1,2\n",
                     "exports/2026/12/07/TB_Daily_TLD_12-07-2026-m.csv": b"a,b\n3,4\n",
                     "exports/readme.txt": b"ignore me"})
    target = tmp_path / "taco-bueno-raw"
    target.mkdir()
    (target / "TB_Daily_TLD_12-06-2026-m.csv").write_bytes(b"a,b\n1,2\n")       # already landed
    plan = s.sync(lake, "exports", target, log=lambda *_: None)
    assert lake.downloads == ["exports/2026/12/07/TB_Daily_TLD_12-07-2026-m.csv"]
    assert sorted(p.name for p in target.iterdir()) == ["TB_Daily_TLD_12-06-2026-m.csv", "TB_Daily_TLD_12-07-2026-m.csv"]
    assert (target / "TB_Daily_TLD_12-07-2026-m.csv").read_bytes() == b"a,b\n3,4\n"
    assert len(plan.to_copy) == 1
    # a second run is a no-op (idempotent)
    s.sync(lake, "exports", target, log=lambda *_: None)
    assert len(lake.downloads) == 1


def test_dry_run_and_max_files(tmp_path):
    lake = FakeLake({f"x/TB_Daily_TLD_12-0{d}-2026-m.csv": b"1" for d in range(1, 4)})
    s.sync(lake, "x", tmp_path, dry_run=True, log=lambda *_: None)
    assert not list(tmp_path.iterdir()) and not lake.downloads
    s.sync(lake, "x", tmp_path, max_files=2, log=lambda *_: None)
    assert len(list(tmp_path.iterdir())) == 2


def test_secrets_come_from_the_environment_on_a_laptop(monkeypatch):
    monkeypatch.setenv("ADLS_SAS_TOKEN", "?sv=2024&sig=abc")
    assert s.azure_credential("sas", s.secret_getter("unused")) == "sv=2024&sig=abc"


def test_main_explains_missing_configuration():
    with pytest.raises(SystemExit, match="adls_account"):
        s.main(["--account", "", "--container", "", "--target", "x"])
