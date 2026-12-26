from __future__ import annotations

from synapse.replication import export_bundle, import_bundle, verify_bundle


def test_replica_bundle_exports_hash_manifest_and_excludes_secrets(tmp_path):
    root = tmp_path / "workspace"
    (root / ".synapse").mkdir(parents=True)
    (root / ".synapse" / "memory_vault.json").write_text('{"entries": []}', encoding="utf-8")
    (root / ".synapse" / "provider_secret.env").write_text("SECRET=do-not-copy", encoding="utf-8")
    destination = tmp_path / "replica.zip"

    manifest = export_bundle(destination, root=root)
    assert destination.is_file()
    assert manifest["secrets_excluded"] is True
    verification = verify_bundle(destination)
    assert verification["valid"] is True
    assert all("secret" not in item["path"].lower() for item in verification["manifest"]["files"])

    target = tmp_path / "restored"
    result = import_bundle(destination, root=target)
    assert result["valid"] is True
    assert (target / ".synapse" / "memory_vault.json").is_file()
    assert not (target / ".synapse" / "provider_secret.env").exists()


def _malicious_bundle(path, rel: str):
    import hashlib
    import json
    import zipfile

    content = b"evil"
    manifest = {
        "schema_version": "1.0",
        "files": [
            {
                "path": rel,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        ],
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr(rel, content)
    return path


def test_import_bundle_rejects_paths_that_escape_on_windows(tmp_path):
    import pytest

    from synapse.replication import ReplicaBundleError

    root = tmp_path / "workspace"
    root.mkdir()
    for name, rel in enumerate(
        [
            "C:/evil.txt",
            "C:\\evil.txt",
            "\\\\server\\share\\evil.txt",
            "../evil.txt",
            "/absolute.txt",
            "a//b.txt",
        ]
    ):
        bundle = _malicious_bundle(tmp_path / f"bad-{name}.zip", rel)
        with pytest.raises(ReplicaBundleError):
            verify_bundle(bundle)
        with pytest.raises(ReplicaBundleError):
            import_bundle(bundle, root=root)
        assert not (tmp_path / "evil.txt").exists()
        assert list(root.iterdir()) == []


def test_verify_bundle_rejects_tampered_hash_and_oversized_size(tmp_path):
    import json
    import zipfile

    import pytest

    from synapse.replication import ReplicaBundleError

    bundle = _malicious_bundle(tmp_path / "tampered.zip", "safe.txt")
    tampered = tmp_path / "tampered2.zip"
    with zipfile.ZipFile(bundle) as source, zipfile.ZipFile(tampered, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "manifest.json":
                manifest = json.loads(data)
                manifest["files"][0]["size"] = 999
                data = json.dumps(manifest).encode()
            target.writestr(info.filename, data)
    with pytest.raises(ReplicaBundleError, match="size mismatch"):
        verify_bundle(tampered)

    with zipfile.ZipFile(bundle) as source, zipfile.ZipFile(tampered, "w") as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "safe.txt":
                data = b"evel"
            target.writestr(info.filename, data)
    with pytest.raises(ReplicaBundleError, match="hash mismatch"):
        verify_bundle(tampered)
