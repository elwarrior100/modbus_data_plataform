"""O registo dos modelos (ADR-027): um modelo só carrega se os bytes forem os que o card descreve."""
import json

import pytest

from fake_lake import FakeLake
from ml import registry


def published():
    lake = FakeLake()
    lake.upload("main", "x", b"x")
    lake.commit("main", "init", {})
    version = registry.publish(lake, "T1", {"modelo": [1, 2, 3]}, {"sklearn": None})
    registry.approve(lake, "T1", version)
    return lake, version


def test_publish_records_the_model_hashes_and_load_checks_them():
    lake, version = published()
    card = json.loads(lake.read("main", f"ml/models/T1/{version}/card.json"))
    assert len(card["model_sha256"]) == 64 and card["model_checksum"] == lake.checksum("main", f"ml/models/T1/{version}/model.joblib")
    payload, _ = registry.load(lake, "T1")
    assert payload == {"modelo": [1, 2, 3]}


def test_a_model_swapped_after_publishing_does_not_load():
    lake, version = published()
    import io

    import joblib
    buf = io.BytesIO()
    joblib.dump({"modelo": "outro"}, buf)
    lake.upload("main", f"ml/models/T1/{version}/model.joblib", buf.getvalue())
    with pytest.raises(RuntimeError, match="sha256"):
        registry.load(lake, "T1")


def test_a_legacy_card_without_the_hash_does_not_load_by_default(capsys):
    """Seguro por omissão: um pickle sem sha256 não se carrega (pode executar código)."""
    lake, version = published()
    path = f"ml/models/T1/{version}/card.json"
    card = json.loads(lake.read("main", path))
    card.pop("model_sha256")
    lake.upload("main", path, json.dumps(card).encode())
    with pytest.raises(RuntimeError, match="sem model_sha256"):
        registry.load(lake, "T1")


def test_a_legacy_card_loads_only_with_the_explicit_migration_escape_hatch(monkeypatch, capsys):
    """ML_ALLOW_UNSEALED=1 é a escape hatch temporária para migração; nunca em produção."""
    lake, version = published()
    path = f"ml/models/T1/{version}/card.json"
    card = json.loads(lake.read("main", path))
    card.pop("model_sha256")
    lake.upload("main", path, json.dumps(card).encode())
    monkeypatch.setenv("ML_ALLOW_UNSEALED", "1")
    assert registry.load(lake, "T1")[0] == {"modelo": [1, 2, 3]}
    assert "ML_ALLOW_UNSEALED" in capsys.readouterr().err


def test_approved_only_hides_a_missing_file_not_other_lakefs_errors():
    from ml import registry

    class Broken:
        def read(self, ref, path):
            raise ConnectionError("lakeFS em baixo")

    class Empty:
        def read(self, ref, path):
            raise KeyError(path)

    assert registry.approved(Empty(), "t1") is None
    import pytest
    with pytest.raises(ConnectionError):
        registry.approved(Broken(), "t1")


def test_the_commit_comes_from_the_tag_even_with_a_digest(monkeypatch):
    from ml import tracking
    monkeypatch.setenv("MODBUS_PIPELINES_IMAGE", "ghcr.io/x/modbus-pipelines:abc123@sha256:" + "f" * 64)
    assert tracking.code_commit() == "abc123"


def _legacy(lake, version):
    """Um card como os publicados antes de 09-12: sem model_sha256 nem model_checksum."""
    path = f"ml/models/T1/{version}/card.json"
    card = json.loads(lake.read("main", path))
    card.pop("model_sha256"), card.pop("model_checksum")
    lake.upload("main", path, json.dumps(card).encode())
    lake.commit("main", "card antigo", {})


def test_seal_records_the_hashes_of_legacy_cards_once():
    lake, version = published()
    _legacy(lake, version)
    assert registry.seal(lake, "T1") == [version]
    card = json.loads(lake.read("main", f"ml/models/T1/{version}/card.json"))
    model = f"ml/models/T1/{version}/model.joblib"
    import hashlib
    assert card["model_sha256"] == hashlib.sha256(lake.read("main", model)).hexdigest()
    assert card["model_checksum"] == lake.checksum("main", model)                 # o que o hook ml_pre_merge confere
    assert registry.load(lake, "T1")[0] == {"modelo": [1, 2, 3]}
    assert registry.seal(lake, "T1") == []                                         # idempotente
    assert set(lake.branches) == {"main"}


def test_a_legacy_card_without_hash_or_checksum_does_not_load(monkeypatch):
    """Por omissão (sem ML_ALLOW_UNSEALED), um card legacy não carrega."""
    lake, version = published()
    _legacy(lake, version)
    monkeypatch.delenv("ML_ALLOW_UNSEALED", raising=False)
    with pytest.raises(RuntimeError, match="[Ss]elar"):
        registry.load(lake, "T1")
