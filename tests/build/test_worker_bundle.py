"""The private runtime must preserve the no-test/no-bytecode package boundary."""

import hashlib
import io
import sys
import zipfile

import pytest

from tests.support import PROJECT_ROOT, load_module


def builder():
	return load_module("worker_bundle_tests", PROJECT_ROOT / "scripts" / "build_worker_bundle.py")


def test_source_stdlib_excludes_tooling_and_bytecode(tmp_path):
	module = builder()
	source = tmp_path / "Lib"
	for name in (
		"encodings/__init__.py",
		"json/__init__.py",
		"test/test_json.py",
		"site-packages/foo.py",
		"__pycache__/foo.pyc",
		"json/tests/fixture.py",
		"json/foo_test.py",
		"fixtures/sample.py",
	):
		path = source / name
		path.parent.mkdir(parents=True, exist_ok=True)
		path.write_text("pass\n")
	destination = tmp_path / "python313.zip"
	module.build_stdlib_archive(source, destination)
	with zipfile.ZipFile(destination) as archive:
		assert set(archive.namelist()) == {"encodings/__init__.py", "json/__init__.py"}


def test_bundle_rejects_nested_bytecode(tmp_path):
	module = builder()
	with zipfile.ZipFile(tmp_path / "python313.zip", "w") as archive:
		archive.writestr("encodings/__init__.pyc", b"bytecode")
	with pytest.raises(ValueError, match="forbidden"):
		module.validate_bundle(tmp_path)


def test_incomplete_bundle_cannot_be_reused(tmp_path):
	module = builder()
	with pytest.raises(ValueError, match="missing"):
		module.validate_bundle(tmp_path)


def test_download_python_archive_is_atomic_on_checksum_mismatch(tmp_path, monkeypatch):
	module = builder()
	archive_path = tmp_path / "python.zip"
	monkeypatch.setattr(module.urllib.request, "urlopen", lambda *_a, **_kw: io.BytesIO(b"corrupt"))
	with pytest.raises(ValueError, match="checksum mismatch"):
		module.download_python_archive(archive_path, url="https://example.invalid/python.zip", expected_sha256="0" * 64)
	assert not archive_path.exists()
	assert list(tmp_path.glob("*.part")) == []


def test_download_python_archive_verifies_and_replaces(tmp_path, monkeypatch):
	module = builder()
	archive_path = tmp_path / "python.zip"
	payload = b"valid-zip-bytes"
	expected = hashlib.sha256(payload).hexdigest()
	monkeypatch.setattr(module.urllib.request, "urlopen", lambda *_a, **_kw: io.BytesIO(payload))
	module.download_python_archive(archive_path, url="https://example.invalid/python.zip", expected_sha256=expected)
	assert archive_path.read_bytes() == payload
	assert list(tmp_path.glob("*.part")) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DACL inheritance check")
def test_staging_dir_inherits_parent_acl_on_windows(tmp_path):
	import win32security

	module = builder()
	staging = module._create_staging_dir(tmp_path)
	try:
		descriptor = win32security.GetFileSecurity(str(staging), win32security.DACL_SECURITY_INFORMATION)
		control, _revision = descriptor.GetSecurityDescriptorControl()
		assert not (control & win32security.SE_DACL_PROTECTED)
	finally:
		staging.rmdir()
