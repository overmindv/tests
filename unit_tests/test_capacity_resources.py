import pytest

from scripts import capacity_resources


def test_snapshot_samples_only_containers_of_the_graded_project(monkeypatch):
    project = "ovm-graded-0123456789abcdef"
    gateway, worker, other = "a" * 64, "b" * 64, "c" * 64

    def command(*args):
        if args[0] == "ps":
            assert f"label=com.docker.compose.project={project}" in args
            return [f"{gateway}\tapi-gateway", f"{worker}\tsandbox"]
        assert args[0] == "stats"
        assert args[-2:] == (gateway, worker)
        return [
            f"{gateway}\t12.50%\t10.5MiB / 1GiB",
            f"{worker}\t--\t--",
            f"{other}\t99.90%\t9GiB / 10GiB",
        ]

    monkeypatch.setattr(capacity_resources, "_command", command)
    assert capacity_resources._snapshot(project) == [("api-gateway", 12.5, 11_010_048)]


def test_sample_resources_rejects_non_graded_project(tmp_path):
    path = tmp_path / "resources.json"
    with (
        pytest.raises(ValueError, match="isolated graded project"),
        capacity_resources.sample_resources("overmindv", path),
    ):
        pytest.fail("unexpected sampling on a shared project")
    assert not path.exists()
