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


def test_a_legacy_card_without_the_hash_loads_with_a_warning(capsys):
    lake, version = published()
    path = f"ml/models/T1/{version}/card.json"
    card = json.loads(lake.read("main", path))
    card.pop("model_sha256")
    lake.upload("main", path, json.dumps(card).encode())
    assert registry.load(lake, "T1")[0] == {"modelo": [1, 2, 3]}
    assert "sem model_sha256" in capsys.readouterr().err
