"""Releases do gold contra um lakeFS em memória: tag + manifest, o LATEST_STABLE, o rollback e o rastreio até ao bronze
(DoD da Fase 6). O comportamento dos hooks no lakeFS real prova-se em test_gates_hook_gold.py."""
import copy
import hashlib
import json
from datetime import datetime, timezone

import pytest

from fixture_gold import SATURDAY, SUNDAY
from gold import release as rel
from gold.run import run_day

UTC = timezone.utc
T1, T2, T3 = (datetime(2026, 11, d, 2, 40, tzinfo=UTC) for d in (2, 3, 4))


def _tag_hook(lake):
    """O mesmo que o hook release_pre_create_tag confere: manifest na tag, G3 sem fail, checksums certos."""
    def check(name, commit):
        m = json.loads(lake.read(commit, rel.manifest_path(name)))
        assert m["release"] == name
        att = json.loads(lake.read(commit, f"_gates/g3/dt={m['covers']['day']}.json"))
        assert att["status"] in ("pass", "warn")       # a mesma whitelist fail-closed do hook Lua
        assert {p: t["checksum"] for p, t in m["tables"].items()} == att["files"]
    return check


@pytest.fixture(scope="module")
def two_days(gold_lake):
    lake = copy.deepcopy(gold_lake[0])
    run_day(lake, SATURDAY)
    run_day(lake, SUNDAY)
    return lake


@pytest.fixture
def lake(two_days):
    lake = copy.deepcopy(two_days)
    lake.tag_hook = _tag_hook(lake)
    return lake


def _reprocess(lake, day):
    """Simula um reprocessamento do dia: um ficheiro gold muda e a atestação G3 acompanha (como um run_day novo)."""
    committed = lake.branches["main"]["committed"]
    path = f"gold/dim_asset/dt={day}/data.parquet"
    gate = f"_gates/g3/dt={day}.json"
    import io
    import pyarrow as pa
    import pyarrow.parquet as pq
    table = pq.read_table(io.BytesIO(committed[path]))
    buf = io.BytesIO()
    pq.write_table(table.append_column("reprocessed", pa.array([True] * table.num_rows)), buf)
    committed[path] = buf.getvalue()
    att = json.loads(committed[gate])
    att["files"][path] = hashlib.md5(committed[path]).hexdigest()
    committed[gate] = json.dumps(att).encode()


def test_three_releases_the_pointer_follows_and_a_reprocess_is_a_patch(lake):
    """DoD: ≥3 releases. Sábado e domingo são 1.0.0; reprocessar domingo dá 1.0.1. O ponteiro segue a mais recente."""
    sat = rel.release_day(lake, SATURDAY, now=T1)
    sun = rel.release_day(lake, SUNDAY, now=T2)
    _reprocess(lake, SUNDAY)
    patch = rel.release_day(lake, SUNDAY, now=T3)
    assert [sat.tag, sun.tag, patch.tag] == ["gold-v1.0.0_202611020240", "gold-v1.0.0_202611030240", "gold-v1.0.1_202611040240"]
    assert all(r.created and r.pointer_moved and r.g3 == "pass" for r in (sat, sun, patch))
    assert [t for t, _ in rel.releases(lake)] == [sat.tag, sun.tag, patch.tag]
    assert rel.current(lake) == patch.tag
    # cada tag aponta para um commit que tem o seu manifest; e esse commit não muda (a tag é imutável)
    for r in (sat, sun, patch):
        assert rel.read_manifest(lake, r.tag)["release"] == r.tag and dict(lake.tags())[r.tag] == r.commit


def test_the_manifest_has_what_the_plan_asks(lake):
    r = rel.release_day(lake, SUNDAY, now=T2)
    m = rel.read_manifest(lake, r.tag)
    assert m["covers"] == {"day": SUNDAY.isoformat(), "from": f"{SUNDAY}T00:00:00Z", "to": "2026-11-02T00:00:00Z"}
    assert set(m["tables"]) == {p for p in lake.list("main", "gold/") if f"dt={SUNDAY}" in p}
    assert all(t["rows"] > 0 and t["checksum"] for t in m["tables"].values())
    assert m["gates"]["g3"] == "pass" and m["gates"]["g2"] and m["code"]["dag"] == "gold_daily"
    assert m["inputs"]["silver_commit"] and m["schema_version"] == "1.0.0"


def test_releasing_the_same_gold_again_creates_nothing(lake):
    first = rel.release_day(lake, SUNDAY, now=T2)
    again = rel.release_day(lake, SUNDAY, now=T3)
    assert not again.created and again.tag == first.tag and len(rel.releases(lake)) == 1


def test_rollback_points_back_without_copying_data_and_is_fast(lake):
    sat = rel.release_day(lake, SATURDAY, now=T1)
    sun = rel.release_day(lake, SUNDAY, now=T2)
    gold_before = {p: lake.checksum("main", p) for p in lake.list("main", "gold/")}
    before, after, seconds = rel.rollback(lake)
    assert (before, after) == (sun.tag, sat.tag) and rel.current(lake) == sat.tag
    assert seconds < 60                                            # DoD: < 1 min (aqui, em memória, milissegundos)
    assert {p: lake.checksum("main", p) for p in lake.list("main", "gold/")} == gold_before    # nenhum dado mexeu
    rel.rollback(lake, to=sun.tag)                                 # e volta-se para a frente da mesma forma
    assert rel.current(lake) == sun.tag
    with pytest.raises(rel.ReleaseError):
        rel.point(lake, "gold-v9.9.9_209901010000")                # uma release que não existe


def test_repeating_an_old_day_never_moves_the_pointer_back(lake):
    rel.release_day(lake, SATURDAY, now=T1)
    sun = rel.release_day(lake, SUNDAY, now=T2)
    _reprocess(lake, SATURDAY)
    patch = rel.release_day(lake, SATURDAY, now=T3)               # um PATCH de sábado, depois do domingo
    assert patch.created and not patch.pointer_moved and rel.current(lake) == sun.tag


def test_a_warning_creates_the_release_but_does_not_move_the_pointer(lake):
    rel.release_day(lake, SATURDAY, now=T1)
    gate = f"_gates/g3/dt={SUNDAY}.json"
    att = json.loads(lake.branches["main"]["committed"][gate])
    att["status"] = "warn"
    lake.branches["main"]["committed"][gate] = json.dumps(att).encode()
    sun = rel.release_day(lake, SUNDAY, now=T2)
    assert sun.created and sun.g3 == "warn" and not sun.pointer_moved
    rel.point(lake, sun.tag, reason="aviso aceite")                # quem decide pode avançá-lo à mão
    assert rel.current(lake) == sun.tag


def test_a_failed_g3_has_no_release(lake):
    gate = f"_gates/g3/dt={SUNDAY}.json"
    att = json.loads(lake.branches["main"]["committed"][gate])
    att["status"] = "fail"
    lake.branches["main"]["committed"][gate] = json.dumps(att).encode()
    with pytest.raises(rel.ReleaseError, match="G3 falhou"):
        rel.release_day(lake, SUNDAY, now=T2)
    assert rel.releases(lake) == []


def test_from_a_release_to_the_bronze_commits(lake):
    """DoD: a partir do manifest reconstrói-se que commits de bronze originaram a release."""
    r = rel.release_day(lake, SUNDAY, now=T2)
    t = rel.trace(lake, r.tag)
    assert t["day"] == SUNDAY.isoformat() and t["silver_commit"]
    assert t["bronze_commits"] and all(c and not c.startswith("desconhecido") for c in t["bronze_commits"])
    for path, bronze in t["hours"].items():                        # cada hora: o commit de bronze que a silver leu
        g2 = json.loads(lake.read("main", path.replace("silver/", "_gates/g2/").replace("/data.parquet", ".json")))
        assert g2["bronze_commit"] == bronze


def test_a_gold_v_tag_that_is_not_a_release_is_ignored(lake):
    """A `gold-v0.1.0` do spike da Fase 0 (no cluster local, sem manifest) não pode fazer rebentar as releases,
    a retenção da silver nem o serving, que leem o manifest de cada release."""
    from gold.retention import released_days
    lake.tag_refs["gold-v0.1.0"] = lake.resolve("main")          # como ficou do spike: sem manifest, sem carimbo
    sat = rel.release_day(lake, SATURDAY, now=T1)
    assert [t for t, _ in rel.releases(lake)] == [sat.tag]
    assert released_days(lake) == {SATURDAY.isoformat()}
    with pytest.raises(rel.ReleaseError):
        rel.point(lake, "gold-v0.1.0")                             # nem se pode apontar para ela


# --- I5: o rollback congela o ponteiro ---------------------------------------------------------------------------------

def _pointer(lake):
    return json.loads(lake.read("main", rel.POINTER))


def test_a_rollback_freezes_the_pointer_until_someone_unfreezes_it(lake, caplog):
    """I5: depois de um rollback, a release diária seguinte cria a release mas NÃO mexe no ponteiro (o rollback não se
    desfaz sozinho), e diz porquê. Só `point --unfreeze` devolve o avanço automático."""
    sat = rel.release_day(lake, SATURDAY, now=T1)
    sun = rel.release_day(lake, SUNDAY, now=T2)
    rel.rollback(lake)
    assert rel.current(lake) == sat.tag and rel.frozen(lake) and _pointer(lake)["frozen"] is True
    assert isinstance(_pointer(lake)["release"], str) and _pointer(lake)["release"].startswith("gold-v")   # o que o hook lê

    again = rel.release_day(lake, SUNDAY, now=T3)                  # o gold_daily repete domingo: release já existe
    assert not again.pointer_moved and again.pointer_frozen and rel.current(lake) == sat.tag
    _reprocess(lake, SUNDAY)
    with caplog.at_level("WARNING", logger="gold.release"):
        patch = rel.release_day(lake, SUNDAY, now=T3)              # uma release nova (PATCH): criada, ponteiro parado
    assert patch.created and not patch.pointer_moved and patch.pointer_frozen and rel.current(lake) == sat.tag
    assert "congelado" in caplog.text and "--unfreeze" in caplog.text

    rel.point(lake, sun.tag, reason="à mão")                       # um point manual mantém o congelamento
    assert rel.current(lake) == sun.tag and rel.frozen(lake)
    rel.unfreeze(lake)                                             # = python -m gold.release point --unfreeze
    assert rel.current(lake) == sun.tag and not rel.frozen(lake) and "frozen" not in _pointer(lake)
    after = rel.release_day(lake, SUNDAY, now=T3)                  # e o avanço automático volta
    assert after.tag == patch.tag and after.pointer_moved and not after.pointer_frozen and rel.current(lake) == patch.tag


def test_an_old_pointer_without_the_field_is_not_frozen(lake):
    sat = rel.release_day(lake, SATURDAY, now=T1)
    lake.branches["main"]["committed"][rel.POINTER] = json.dumps({"release": sat.tag}).encode()   # formato antigo
    assert not rel.frozen(lake) and rel.current(lake) == sat.tag
    assert rel.release_day(lake, SUNDAY, now=T2).pointer_moved


# --- I6 / M6: release atómica e idempotente ---------------------------------------------------------------------------

def test_a_failed_tag_is_retried_with_the_same_manifest_not_a_new_release(lake):
    """I6: o merge do manifest correu e a tag falhou (o retry do Airflow repete a release). A repetição encontra o
    manifest sem tag do mesmo dia e do mesmo gold e cria a tag com ESSE nome: nenhum manifest órfão, uma só release."""
    check, calls = lake.tag_hook, []

    def flaky(name, commit):
        calls.append(name)
        if len(calls) == 1:
            raise RuntimeError("lakeFS 503 a criar a tag")
        check(name, commit)
    lake.tag_hook = flaky
    with pytest.raises(RuntimeError):
        rel.release_day(lake, SUNDAY, now=T2)
    assert rel.releases(lake) == [] and lake.list("main", "_releases/gold-v")      # o manifest ficou sem tag
    retry = rel.release_day(lake, SUNDAY, now=T3)                                  # outro carimbo, de propósito
    assert retry.created and retry.tag == calls[0] == "gold-v1.0.0_202611030240"
    assert [t for t, _ in rel.releases(lake)] == [retry.tag]
    assert lake.list("main", "_releases/gold-v") == [rel.manifest_path(retry.tag)]  # nenhum manifest órfão
    assert retry.pointer_moved and rel.current(lake) == retry.tag
    assert rel.read_manifest(lake, retry.tag)["release"] == retry.tag


def test_an_untagged_manifest_of_another_gold_is_not_reused(lake):
    rel.release_day(lake, SUNDAY, now=T2)
    lake.tag_refs.clear()                                         # como se a tag de T2 nunca tivesse sido criada
    _reprocess(lake, SUNDAY)                                      # e o gold de domingo mudou entretanto
    r = rel.release_day(lake, SUNDAY, now=T3)
    assert r.created and r.tag == "gold-v1.0.0_202611040240"      # outro gold: outra release


def test_the_tag_goes_on_the_commit_the_merge_created_not_on_a_later_main(lake):
    """M6: entre o merge do manifest e a tag, outro processo junta outra coisa ao main. A tag fica no commit do merge
    (o que o lakeFS devolve), e não no main de depois."""
    merged = {}

    def merge_commit(branch, into, message):
        lake.merge(branch, into, message)
        commit = lake.resolve(into)
        if branch.startswith("release-"):
            merged["commit"] = commit
            lake.branches[into]["committed"]["outra/coisa.txt"] = b"o writer juntou um lote"   # o main avança logo
        return commit
    lake.merge_commit = merge_commit
    r = rel.release_day(lake, SUNDAY, now=T2)
    assert r.commit == merged["commit"] == dict(lake.tags())[r.tag] != lake.resolve("main")
    assert "outra/coisa.txt" not in lake.snapshots[r.commit]


def test_when_the_pointer_cannot_be_compared_it_does_not_move(lake):
    """_newer_pointer: em erro (aqui, uma release que não existe) a resposta é "não mexer", nunca "pode avançar"."""
    sat = rel.release_day(lake, SATURDAY, now=T1)
    assert rel.current(lake) == sat.tag
    assert rel._newer_pointer(lake, "main", "gold-v1.0.0_209901010000") is True


def test_current_is_none_only_when_the_pointer_does_not_exist():
    """M10: o 404 decide-se pela exceção (NotFoundException), não pelo texto; outro erro do lakeFS rebenta."""
    from lakefs.exceptions import NotFoundException, ServerException

    class Raising:
        def __init__(self, error):
            self.error = error

        def read(self, ref, path):
            raise self.error
    assert rel.current(Raising(NotFoundException(404, "Not Found"))) is None
    with pytest.raises(ServerException):
        rel.current(Raising(ServerException(500, "not found in cache, 404 upstream")))   # o texto já não engana


# --- M4 (avaliação de 10-12): o ponteiro avança por compare-and-set -----------------------------------------------------

def test_a_rollback_in_the_middle_of_the_daily_release_wins(lake, caplog):
    """A release diária lê o ponteiro (não congelado) e, antes de o escrever, entra um rollback. Antes, a release nova
    ficava no ponteiro e congelada (o rollback desfeito). Agora o ponteiro fica onde o rollback o deixou."""
    sat = rel.release_day(lake, SATURDAY, now=T1)
    original = lake.ensure_branch
    armed = [True]

    def rollback_first(name, source="main"):
        if armed[0] and name.startswith("pointer-"):
            armed[0] = False
            rel.point(lake, sat.tag, reason="rollback concorrente", freeze=True)   # o que um rollback escreve
        return original(name, source)

    lake.ensure_branch = rollback_first
    with caplog.at_level("WARNING", logger="gold.release"):
        sun = rel.release_day(lake, SUNDAY, now=T2)
    assert sun.created and not sun.pointer_moved and sun.pointer_frozen
    assert rel.current(lake) == sat.tag and rel.frozen(lake)
    assert "mudou entretanto" in caplog.text


def test_point_with_a_stale_expectation_writes_nothing(lake):
    sat = rel.release_day(lake, SATURDAY, now=T1)
    sun = rel.release_day(lake, SUNDAY, now=T2)
    with pytest.raises(rel.PointerChanged):
        rel.point(lake, sat.tag, expect={"release": sat.tag, "frozen": False})   # o ponteiro está em domingo
    assert rel.current(lake) == sun.tag and not rel.frozen(lake)
    assert not [b for b in lake.branch_names() if b.startswith("pointer-")]      # o branch de trabalho não fica
