"""I1 na silver e as peças do silver.lake que o suportam: um branch de trabalho de uma corrida anterior nunca se
reutiliza (fica para autópsia se o G2 falhou; apaga-se se a corrida morreu a meio); `merge_commit` devolve o commit
do merge; os erros "não existe" distinguem-se pelo tipo da exceção (M10)."""
import copy
import json
from datetime import datetime, timezone
from unittest import mock

import pytest
from lakefs.exceptions import BadRequestException, NotFoundException, ServerException

from fake_lake import FakeLake
from silver.lake import MISSING, Lake, fresh_branch
from silver.run import GateFailed, run_hour

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 10, 11, 12, tzinfo=UTC)


def test_a_rerun_after_a_failed_g2_uses_a_new_branch_from_the_current_main(gold_lake):
    """Uma hora recusada pelo G2 na fixture: o branch silver-D-H ficou para autópsia. O main avança (hooks novos);
    a repetição guarda o velho como autopsy-silver-D-H-<carimbo> e corre num branch novo com a base e os hooks atuais."""
    lake, blocked = copy.deepcopy(gold_lake[0]), gold_lake[2]
    assert blocked, "a fixture tem de ter pelo menos uma hora recusada pelo G2"
    hour = datetime.strptime(sorted(blocked)[0], "%Y-%m-%dT%H").replace(tzinfo=UTC)
    branch = f"silver-{hour:%Y-%m-%d}-{hour:%H}"
    gate = f"_gates/g2/dt={hour:%Y-%m-%d}/hour={hour:%H}.json"
    assert branch in lake.branches
    old_head = dict(lake.branches[branch]["committed"])

    lake.branches["main"]["committed"]["_lakefs_actions/g2_pre_merge.yaml"] = b"hooks: versao nova"
    seen = {}

    def spy(step):
        if step == "branch":
            seen.update(lake.branches[branch]["committed"])
    with pytest.raises(GateFailed):                          # os dados não mudaram: o G2 volta a recusar
        run_hour(lake, hour, hook=spy)

    assert seen == lake.branches["main"]["committed"]        # o branch novo nasceu do main atual…
    assert seen["_lakefs_actions/g2_pre_merge.yaml"] == b"hooks: versao nova"   # …com os hooks atuais
    autopsy = [b for b in lake.branches if b.startswith(f"autopsy-{branch}-")]
    assert len(autopsy) == 1 and lake.branches[autopsy[0]]["committed"] == old_head   # a prova antiga, intacta
    assert json.loads(lake.read(autopsy[0], gate))["status"] == "fail"


def test_fresh_branch_keeps_a_failed_gate_deletes_a_crash_and_creates_from_the_source():
    lake = FakeLake()
    lake.branches["main"]["committed"]["a"] = b"1"
    assert fresh_branch(lake, "work", "main", gate_path="g.json") is None          # não existia: só cria
    assert lake.branches["work"]["committed"] == {"a": b"1"}

    lake.branches["main"]["committed"]["a"] = b"2"                                 # o main avança
    assert fresh_branch(lake, "work", "main", gate_path="g.json", now=NOW) is None  # sem gate: era lixo de um crash
    assert lake.branches["work"]["committed"] == {"a": b"2"} and set(lake.branches) == {"main", "work"}

    lake.upload("work", "g.json", json.dumps({"status": "fail"}).encode())
    lake.commit("work", "gate", {})
    lake.branches["main"]["committed"]["a"] = b"3"
    name = fresh_branch(lake, "work", "main", gate_path="g.json", now=NOW)
    assert name == "autopsy-work-20261209T101112Z"                                 # só [\w-]: o lakeFS não aceita "/"
    assert lake.branches[name]["committed"]["g.json"] and lake.branches["work"]["committed"] == {"a": b"3"}

    lake.upload("work", "g.json", json.dumps({"status": "fail"}).encode())          # outra no mesmo segundo
    lake.commit("work", "gate", {})
    assert fresh_branch(lake, "work", "main", gate_path="g.json", now=NOW) == "autopsy-work-20261209T101112Z-2"

    lake.upload("work", "g.json", json.dumps({"status": "pass"}).encode())          # gate que passou: não é autópsia
    assert fresh_branch(lake, "work", "main", gate_path="g.json", now=NOW) is None


def _lake_with(repo) -> Lake:
    lake = object.__new__(Lake)
    lake.repo = repo
    return lake


def test_merge_commit_returns_the_commit_of_the_merge_and_merge_stays_a_bool():
    repo = mock.MagicMock()
    repo.branch.return_value.merge_into.return_value = "c0ffee"
    lake = _lake_with(repo)
    assert lake.merge_commit("b", "main", "m") == "c0ffee"
    assert lake.merge("b", "main", "m") is True
    repo.branch.return_value.merge_into.side_effect = BadRequestException(400, "Bad Request", '{"message": "no changes"}')
    assert lake.merge_commit("b", "main", "m") is None and lake.merge("b", "main", "m") is False
    repo.branch.return_value.merge_into.side_effect = BadRequestException(400, "Bad Request", '{"message": "conflict"}')
    with pytest.raises(BadRequestException):
        lake.merge("b", "main", "m")


def test_missing_is_only_not_found():
    """M10: só "não existe" conta como "ainda não há"; um 500 ou um erro de rede não."""
    assert issubclass(NotFoundException, MISSING) and issubclass(KeyError, MISSING)
    assert not issubclass(ServerException, MISSING) and not issubclass(ConnectionError, MISSING)
