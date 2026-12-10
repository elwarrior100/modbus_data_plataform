"""ADR-031: bronze que chega a uma hora H depois de a silver de H ter sido escrita. A `silver_hourly` refaz sozinha essas
horas (as últimas 48 h fechadas, até 3 por corrida), com o lakeFS em memória. Os ficheiros de bronze de cada hora da
fixture partem-se em dois: o 1.º chega a tempo, o 2.º chega "atrasado", depois da silver."""
import io
import json
from datetime import datetime, timedelta, timezone

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from fake_lake import FakeLake
from silver.late import find_late_hours, repair_late_hours
from silver.run import GateFailed, run_hour

UTC = timezone.utc
DAY = "2026-11-03"


def _hour(h: int) -> datetime:
    return datetime(2026, 11, 3, h, tzinfo=UTC)


def _silver(h: int) -> str:
    return f"silver/dt={DAY}/hour={h:02d}/data.parquet"


def _bytes(table: pa.Table) -> bytes:
    sink = io.BytesIO()
    pq.write_table(table, sink)
    return sink.getvalue()


@pytest.fixture
def halves(week):
    """hora → (bronze a tempo, bronze atrasado): cada ficheiro da fixture partido em dois, com nomes diferentes. O atrasado
    é a cauda (~0,5 % das linhas): uma falta pequena, que o G2 deixa passar (≥ 98 % dos minutos), é o caso perigoso."""
    out = {}
    for path, data in week[1].items():
        if f"dt={DAY}/" not in path:
            continue
        h = int(path.split("hour=")[1][:2])
        table = pq.read_table(io.BytesIO(data))
        half = table.num_rows - max(1, table.num_rows // 200)
        stem = path[:-len(".parquet")]
        out[h] = ({f"{stem}-a.parquet": _bytes(table.slice(0, half))},
                  {f"{stem}-b.parquet": _bytes(table.slice(half))})
    return out


def _lake_with_silver(halves, hours) -> FakeLake:
    """Um lake onde estas horas já têm silver feita só com a 1.ª metade do bronze."""
    lake = FakeLake()
    for h in hours:
        lake.load_bronze(halves[h][0])
        run_hour(lake, _hour(h))
    return lake


def _rows(lake, h) -> int:
    return pq.ParquetFile(io.BytesIO(lake.read("main", _silver(h)))).metadata.num_rows


def test_late_bronze_is_found_and_the_hour_is_redone_with_all_the_rows(halves):
    lake = _lake_with_silver(halves, [9])
    first = _rows(lake, 9)
    lake.load_bronze(halves[9][1])                               # chega depois da silver
    assert find_late_hours(lake, _hour(12)) == ([_hour(9)], [])

    report = repair_late_hours(lake, _hour(12))
    assert report.repaired == [f"{DAY}T09"] and report.pending == [] and report.refused == []
    total = sum(pq.ParquetFile(io.BytesIO(d)).metadata.num_rows for f in halves[9] for d in f.values())
    assert _rows(lake, 9) == total > first                      # a silver tem agora as duas metades
    meta = lake.commit_metadata[("silver-2026-11-03-09", "silver: 2026-11-03 hora 09")]
    assert meta["late_repair"] == "true"                         # a reparação fica marcada no commit
    assert set(lake.branches) == {"main"}

    # uma vez reparada, a hora deixa de estar atrasada: a corrida seguinte não faz nada e não cria commits
    commits = lake.commits["main"]
    again = repair_late_hours(lake, _hour(13))
    assert again.late == [] and again.repaired == [] and lake.commits["main"] == commits


def test_nothing_late_means_no_commit(halves):
    lake = _lake_with_silver(halves, [7, 8, 9])
    commits = lake.commits["main"]
    report = repair_late_hours(lake, _hour(12))
    assert report.as_dict() == {"late": [], "repaired": [], "pending": [], "refused": [], "already_refused": [],
                                "not_growth": [], "gold_stale": {}}
    assert lake.commits["main"] == commits


def test_at_most_three_hours_per_run_oldest_first_and_the_rest_next_run(halves):
    hours = [3, 4, 5, 6, 7]
    lake = _lake_with_silver(halves, hours)
    for h in hours:
        lake.load_bronze(halves[h][1])
    first = repair_late_hours(lake, _hour(12))
    assert first.repaired == [f"{DAY}T03", f"{DAY}T04", f"{DAY}T05"]   # as mais antigas: saem primeiro da janela
    assert first.pending == [f"{DAY}T06", f"{DAY}T07"]
    second = repair_late_hours(lake, _hour(13))
    assert second.repaired == [f"{DAY}T06", f"{DAY}T07"] and second.pending == []


def test_holes_hours_outside_the_window_and_the_current_hour_are_not_touched(halves):
    lake = _lake_with_silver(halves, [2, 9])
    lake.load_bronze(halves[2][1])                               # atrasada, mas fora da janela pedida
    lake.load_bronze(halves[9][1])                               # é a hora `before` (a que a 1.ª tarefa trata)
    lake.load_bronze(halves[5][0])                               # bronze sem silver: um buraco, não um atraso
    assert find_late_hours(lake, _hour(9), window=6) == ([], [])  # janela [03h, 08h]
    assert find_late_hours(lake, _hour(10), window=48) == ([_hour(2), _hour(9)], [])


def test_bronze_that_changed_without_only_growing_is_reported_not_repaired(halves):
    lake = _lake_with_silver(halves, [9])
    path = next(iter(halves[9][0]))
    lake.branches["main"]["committed"][path] = halves[9][1][next(iter(halves[9][1]))]   # o mesmo nome, outros bytes
    report = repair_late_hours(lake, _hour(12))
    assert report.not_growth == [f"{DAY}T09"] and report.repaired == [] and report.late == []


def test_a_g2_refusal_does_not_stop_the_other_hours_and_is_not_retried_with_the_same_bronze(halves):
    lake = _lake_with_silver(halves, [8, 9])
    for h in (8, 9):
        lake.load_bronze(halves[h][1])

    def refuse_eight(lake_, hour, **kw):
        if hour == _hour(8):                                    # como o run_hour: deixa o branch com o "fail" commitado
            dt, hh = f"{hour:%Y-%m-%d}", f"{hour:%H}"
            branch = f"silver-{dt}-{hh}"
            lake_.ensure_branch(branch, "main")
            lake_.upload(branch, f"_gates/g2/dt={dt}/hour={hh}.json",
                         json.dumps({"status": "fail", "bronze_commit": lake_.resolve("main")}).encode())
            lake_.commit(branch, "silver", {})
            raise GateFailed("G2 falhou")
        return run_hour(lake_, hour, **kw)

    report = repair_late_hours(lake, _hour(12), run=refuse_eight)
    assert report.refused == [f"{DAY}T08"] and report.repaired == [f"{DAY}T09"]

    # a corrida seguinte vê o "fail" com o mesmo bronze e não tenta outra vez (nem cria mais um branch de autópsia)
    again = repair_late_hours(lake, _hour(13), run=refuse_eight)
    assert again.already_refused == [f"{DAY}T08"] and again.refused == [] and again.repaired == []

    # mas se chegar ainda mais bronze a essa hora, volta a tentar-se
    extra = pq.read_table(io.BytesIO(next(iter(halves[8][1].values())))).slice(0, 1)
    lake.load_bronze({f"bronze/dt={DAY}/hour=08/zz-c.parquet": _bytes(extra)})
    third = repair_late_hours(lake, _hour(14), run=lambda *a, **k: None)
    assert third.repaired == [f"{DAY}T08"] and third.already_refused == []


def test_a_gold_day_built_from_the_old_silver_is_reported_and_left_alone(halves):
    lake = _lake_with_silver(halves, [9])
    old = lake.checksum("main", _silver(9))
    # o gold de 03-11 já foi feito (e publicado) com a silver antiga: a atestação G3 regista o checksum que leu
    g3 = {"status": "pass", "files": {"gold/x.parquet": "abc"},
          "inputs": {"silver_commit": "c0", "silver_partitions": {_silver(9): {"checksum": old, "g2": "pass"}}}}
    lake.branches["main"]["committed"][f"_gates/g3/dt={DAY}.json"] = json.dumps(g3).encode()
    gold_before = {p: d for p, d in lake.branches["main"]["committed"].items() if p.startswith(("gold/", "_gates/g3/", "_releases/"))}
    lake.load_bronze(halves[9][1])

    report = repair_late_hours(lake, _hour(12))
    assert report.repaired == [f"{DAY}T09"]
    assert report.gold_stale == {f"{DAY}T09": [DAY]}              # o aviso: este dia de gold leu a silver antiga
    meta = lake.commit_metadata[("silver-2026-11-03-09", "silver: 2026-11-03 hora 09")]
    assert meta["gold_days_from_old_silver"] == DAY
    after = {p: d for p, d in lake.branches["main"]["committed"].items() if p.startswith(("gold/", "_gates/g3/", "_releases/"))}
    assert after == gold_before                                  # o gold (e a release) não mudam


def test_an_attestation_without_bronze_commit_is_skipped(halves):
    lake = _lake_with_silver(halves, [9])
    gate = f"_gates/g2/dt={DAY}/hour=09.json"
    att = json.loads(lake.read("main", gate))
    del att["bronze_commit"]                                     # silver anterior ao T1 (ADR-019)
    lake.branches["main"]["committed"][gate] = json.dumps(att).encode()
    lake.load_bronze(halves[9][1])
    assert find_late_hours(lake, _hour(12)) == ([], [])
