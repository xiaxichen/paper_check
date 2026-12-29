"""Exercise the Mac release gates with synthetic files and no external commands."""
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/release/package.py"
BUILD = "42"
SERVICE = "1.0.0-rc.2"
ARCHES = {"arm64", "x86_64"}


@pytest.fixture
def package(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("mac_release", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = tmp_path
    module.run = Mock(side_effect=AssertionError("unexpected external command"))
    module.build_one = Mock(side_effect=AssertionError("unexpected native build"))
    return module


def report(arch, inputs, service=SERVICE):
    name = f"Papercheck-{service}-{BUILD}-macos-{arch}"
    manifest = {
        "name": name, "version": service.partition("-")[0], "build": BUILD,
        "architecture": arch, "sourceSHA256": dict(inputs), "native": {},
        "runtime": {"architecture": arch, "service": service, "python": "3.12.12"},
    }
    return manifest, name + ".zip", "a" * 64


@pytest.mark.parametrize("field,value", [
    ("architecture", "arm64"), ("runtime.architecture", "arm64"),
    ("version", "1.0.1"), ("build", "43"), ("runtime.python", "3.12.11"),
    ("sourceSHA256", {"main.py": "b" * 64}),
])
def test_reject_inconsistent_intel_manifest(package, field, value):
    inputs = {"main.py": "a" * 64}
    reports = {arch: report(arch, inputs) for arch in ARCHES}
    intel = reports["x86_64"][0]
    section, _, key = field.rpartition(".")
    container = intel[section] if section else intel
    container[key] = value
    with pytest.raises(SystemExit):
        package.validate_pair(reports, inputs, BUILD)


def test_reject_arm_only_and_different_release_candidates(package):
    reports = {"arm64": report("arm64", {})}
    with pytest.raises(SystemExit):
        package.validate_pair(reports, {}, BUILD)
    # The Intel ZIP name matches its own service, but the two RC numbers differ.
    reports["x86_64"] = report("x86_64", {}, "1.0.0-rc.3")
    with pytest.raises(SystemExit):
        package.validate_pair(reports, {}, BUILD)


@pytest.mark.parametrize("command,expected", [
    ("LC_VERSION_MIN_MACOSX\n version 10.15", "10.15"),
    ("LC_BUILD_VERSION\n platform MACOS\n minos 13.0", "13.0"),
    ("LC_BUILD_VERSION\n platform 1\n minos 13.1", None),
    ("LC_BUILD_VERSION\n platform 2\n minos 12.0", None),
    ("LC_UUID", None),
])
def test_intel_deployment_target(package, command, expected):
    binary = package.ROOT / "Papercheck"
    package.run = Mock(return_value=f"Load command 0\n cmd {command}\n")
    if expected is None:
        with pytest.raises(SystemExit):
            package.macho(binary, "x86_64")
    else:
        assert package.macho(binary, "x86_64")["minOS"] == expected
    package.run.assert_called_once_with("otool", "-arch", "x86_64", "-l", binary)


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "wrong-sha256"])
def test_offline_inputs_require_intact_intel_runtime(package, tmp_path, missing):
    for name, pin in package.LOCK["artifacts"].items():
        assert Path(name).name == name
        (tmp_path / name).write_bytes(b"good")
        pin.update(size=4, sha256=sha256(b"good").hexdigest())
    intel = package.LOCK["architectures"]["x86_64"]["pythonArchive"]
    assert package.prepare_inputs(tmp_path)[intel] == tmp_path / intel
    if missing:
        (tmp_path / intel).unlink()
    else:
        (tmp_path / intel).write_bytes(b"oops")  # Same size, different digest.
    with pytest.raises(SystemExit) as error:
        package.prepare_inputs(tmp_path)
    assert intel in str(error.value)
    package.run.assert_not_called()


def test_existing_release_is_preserved(package, tmp_path):
    target = tmp_path / "release"
    target.mkdir()
    previous = target / "release.json"
    previous.write_bytes(b"previous")
    with pytest.raises(SystemExit):
        package.publish_pair({}, BUILD, target)
    package.build_one.assert_not_called()
    assert list(target.iterdir()) == [previous]
    assert previous.read_bytes() == b"previous"


@pytest.mark.parametrize("scenario,error,message", [
    ("second-fails", RuntimeError, "second build failed"),
    ("bad-zip-hash", SystemExit, "归档摘要"),
    ("wrong-zip-name", SystemExit, "归档摘要"),
    ("empty-checksum", SystemExit, "归档摘要"),
    ("different-rc", SystemExit, "不一致"),
    ("source-changed", SystemExit, "源码"),
    ("complete", None, None),
])
def test_publish_only_a_complete_pair(package, tmp_path, scenario, error, message):
    target = tmp_path / "release"
    attempts = []
    verified = []
    source = tmp_path / "main.py"
    source.write_bytes(b"initial")
    package.sources = lambda: [source]

    def build(out, arch, assets, build, inputs, source_base):
        assert not target.exists()
        attempts.append(arch)
        second = len(attempts) == 2
        if second and scenario == "second-fails":
            raise RuntimeError("second build failed")
        service = "1.0.0-rc.3" if second and scenario == "different-rc" else SERVICE
        manifest, filename, _ = report(arch, inputs, service)
        (out / package.APP).mkdir()
        path = out / "manifest.json"
        path.write_text(json.dumps(manifest))
        package.archive(out / filename, manifest["name"], [path], 1700000000)
        checksum = sha256((out / filename).read_bytes()).hexdigest()
        sidecar = out / (filename + ".sha256")
        sidecar.write_text(f"{checksum}  {filename}\n")
        if second and scenario == "bad-zip-hash":
            with (out / filename).open("ab") as archive:
                archive.write(b"changed")
        if second and scenario == "wrong-zip-name":
            sidecar.write_text(f"{checksum}  another.zip\n")
        if second and scenario == "empty-checksum":
            sidecar.write_text("")
        if second and scenario == "source-changed":
            source.write_bytes(b"new")
        return manifest

    def work_directory(**kwargs):
        if kwargs.get("dir") == "/private/tmp":
            kwargs["dir"] = tmp_path
        return tempfile.TemporaryDirectory(**kwargs)

    def verify(command, *args):
        assert command == "codesign" and {"--verify", "--deep", "--strict"} <= set(args)
        app = args[-1]
        assert app.is_dir() and app.name == package.APP and not target.exists()
        verified.append(app.parent.name)

    package.tempfile = SimpleNamespace(TemporaryDirectory=work_directory)
    package.build_one = build
    package.run = verify
    if error is not None:
        with pytest.raises(error, match=message):
            package.publish_pair({}, BUILD, target)
        assert len(attempts) == 2 and set(attempts) == ARCHES
        assert list(tmp_path.iterdir()) == [source]
        return

    package.publish_pair({}, BUILD, target)
    assert set(verified) == ARCHES
    assert set(tmp_path.iterdir()) == {source, target}
    index = json.loads((target / "release.json").read_text())
    assert index["service"] == SERVICE and index["build"] == BUILD
    assert set(index["architectures"]) == ARCHES
    sums = []
    for arch, entry in index["architectures"].items():
        assert entry["package"] == f"{arch}/{report(arch, {})[1]}"
        assert (target / entry["application"]).is_dir()
        assert json.loads((target / entry["manifest"]).read_text())["architecture"] == arch
        checksum = sha256((target / entry["package"]).read_bytes()).hexdigest()
        assert checksum == entry["sha256"]
        sums.append(f"{checksum}  {entry['package']}")
    assert sorted((target / "SHA256SUMS").read_text().splitlines()) == sorted(sums)
