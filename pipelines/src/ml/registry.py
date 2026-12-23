"""O modelo aprovado vive no lakeFS da produção (ADR-027, passo 8, I3), versionado como o resto do lake.

  ml/models/<tarefa>/<versão>/model.joblib   o(s) modelo(s): {ativo: estimador} e o que a inferência precisa
  ml/models/<tarefa>/<versão>/card.json      o "cartão": tag e commit dos dados, código, semente, limiares,
                                              features, resultados do holdout, run do MLflow
  ml/models/<tarefa>/APPROVED                a versão aprovada (texto): é ESTE o ponteiro que a inferência segue

Publicar uma versão e aprová-la são dois passos (e dois commits), como uma release e o `LATEST_STABLE`: treinar não põe
um modelo em produção; aprovar é uma decisão (um humano corre `python -m ml.registry approve T1 v1`). Voltar atrás é
aprovar a versão anterior.

O `joblib` é um pickle: carregar um pickle corre código. Por isso o card guarda o sha256 do modelo (`model_sha256`) e o
checksum que o lakeFS lhe deu (`model_checksum`); `load` recusa um modelo cujos bytes não batem com o sha256, e o hook
`quality/hooks/ml_pre_merge.lua` recusa no merge um modelo ou um APPROVED que não batam com o card. Protege contra
enganos e escritas por fora do registo; não contra quem tenha a chave de administrador do lakeFS (ADR-008).
"""
import hashlib
import io
import json
import os
import sys
from datetime import datetime, timezone

ROOT = "ml/models"


def _paths(task: str, version: str) -> tuple[str, str]:
    return f"{ROOT}/{task}/{version}/model.joblib", f"{ROOT}/{task}/{version}/card.json"


def versions(lake, task: str, ref: str = "main") -> list[str]:
    found = {p.split("/")[3] for p in lake.list(ref, f"{ROOT}/{task}/") if p.endswith("/card.json")}
    return sorted(found, key=lambda v: int(v.lstrip("v")))


def publish(lake, task: str, payload: dict, card: dict) -> str:
    """Grava uma versão nova (v1, v2, …) num branch e junta-a ao main. Não a aprova."""
    import joblib
    version = f"v{len(versions(lake, task)) + 1}"
    model_path, card_path = _paths(task, version)
    buf = io.BytesIO()
    joblib.dump(payload, buf, compress=3)
    data = buf.getvalue()
    card = {**card, "task": task, "version": version, "published_at": datetime.now(timezone.utc).isoformat(),
            "model_sha256": hashlib.sha256(data).hexdigest()}
    branch = f"ml-model-{task.lower()}-{version}"
    lake.ensure_branch(branch, "main")
    lake.upload(branch, model_path, data)
    card["model_checksum"] = lake.checksum(branch, model_path)     # o que o hook do lakeFS confere no merge
    lake.upload(branch, card_path, json.dumps(card, ensure_ascii=False, indent=1, default=str).encode())
    lake.commit(branch, f"ml: modelo {task} {version}", {"ml_task": task, "ml_version": version,
                                                          "data_ref": str(card.get("data_ref")),
                                                          "code_commit": str(card.get("code_commit"))})
    lake.merge(branch, "main", f"ml: modelo {task} {version}")
    lake.delete_branch(branch)
    return version


def approve(lake, task: str, version: str) -> None:
    """Muda o ponteiro APPROVED (um commit). A versão tem de existir."""
    if version not in versions(lake, task):
        raise ValueError(f"{task} {version} não existe em {ROOT}/{task}/")
    branch = f"ml-approve-{task.lower()}-{version}"
    lake.ensure_branch(branch, "main")
    lake.upload(branch, f"{ROOT}/{task}/APPROVED", f"{version}\n".encode())
    lake.commit(branch, f"ml: aprovar {task} {version}", {"ml_task": task, "ml_approved": version})
    lake.merge(branch, "main", f"ml: aprovar {task} {version}")
    lake.delete_branch(branch)


def seal(lake, task: str) -> list[str]:
    """Sela as versões publicadas antes de 09-12 (cards sem `model_sha256`): calcula o sha256 dos bytes que estão no
    lakeFS e o checksum do lakeFS, e reescreve o card num branch (um commit, um merge; o hook ml_pre_merge confere que o
    checksum bate). Devolve as versões seladas. Confia nos bytes de agora (é a 1.ª vez que se registam): correr o quanto
    antes — por omissão um card sem sha256 não carrega (só com a escape hatch temporária ML_ALLOW_UNSEALED=1).
    Idempotente: uma versão já selada não muda."""
    todo = []
    for version in versions(lake, task):
        model_path, card_path = _paths(task, version)
        card = json.loads(lake.read("main", card_path))
        if not card.get("model_sha256") or not card.get("model_checksum"):
            todo.append((version, model_path, card_path, card))
    if not todo:
        return []
    branch = f"ml-seal-{task.lower()}-{int(datetime.now(timezone.utc).timestamp())}"
    lake.ensure_branch(branch, "main")
    try:
        for version, model_path, card_path, card in todo:
            card = {**card, "model_sha256": hashlib.sha256(lake.read(branch, model_path)).hexdigest(),
                    "model_checksum": lake.checksum(branch, model_path),
                    "sealed_at": datetime.now(timezone.utc).isoformat()}
            lake.upload(branch, card_path, json.dumps(card, ensure_ascii=False, indent=1, default=str).encode())
        sealed = [v for v, *_ in todo]
        lake.commit(branch, f"ml: selar {task} {', '.join(sealed)}", {"ml_task": task, "ml_sealed": ",".join(sealed)})
        lake.merge(branch, "main", f"ml: selar {task} {', '.join(sealed)}")
    finally:
        lake.delete_branch(branch)
    return sealed


def approved(lake, task: str, ref: str = "main") -> str | None:
    from silver.lake import MISSING
    try:
        return lake.read(ref, f"{ROOT}/{task}/APPROVED").decode().strip() or None
    except MISSING:                                        # ainda não há aprovação: a inferência não corre
        return None                                        # (qualquer outro erro do lakeFS rebenta: não é "sem modelo")


def load(lake, task: str, ref: str = "main") -> tuple[dict, dict] | None:
    """(payload, card) da versão aprovada, ou None se não houver nenhuma aprovada."""
    import joblib
    version = approved(lake, task, ref)
    if version is None:
        return None
    model_path, card_path = _paths(task, version)
    card = json.loads(lake.read(ref, card_path))
    import sklearn
    if card.get("sklearn") and card["sklearn"] != sklearn.__version__:
        # um modelo guardado noutra versão do scikit-learn pode carregar e dar números diferentes, sem erro
        raise RuntimeError(f"{task} {version} foi treinado com scikit-learn {card['sklearn']}; aqui há {sklearn.__version__}")
    data = lake.read(ref, model_path)
    expected = card.get("model_sha256")
    if expected is None:
        # Seguro por omissão: um modelo sem sha256 não se carrega (joblib/pickle pode executar código).
        # Modelos publicados antes de 09-12 não têm o sha256: selar com `python -m ml.registry seal`.
        # Escape hatch explícita e temporária para migração: ML_ALLOW_UNSEALED=1 (nunca em produção).
        if os.environ.get("ML_ALLOW_UNSEALED") == "1":
            print(f"AVISO: {task} {version} sem model_sha256 — ML_ALLOW_UNSEALED=1 permite carregar; "
                  "selar com `python -m ml.registry seal` e remover a variável", file=sys.stderr)
        else:
            raise RuntimeError(f"{task} {version} sem model_sha256 no card: não se carrega um pickle não verificado. "
                               "Selar primeiro (python -m ml.registry seal); para migração temporária, ML_ALLOW_UNSEALED=1")
    elif hashlib.sha256(data).hexdigest() != expected:
        raise RuntimeError(f"{task} {version}: o model.joblib não é o que o card descreve (sha256 diferente); "
                           "não se carrega")
    return joblib.load(io.BytesIO(data)), card


if __name__ == "__main__":
    from silver.lake import MISSING, Lake
    cmd, *rest = sys.argv[1:]
    lake = Lake.from_env()
    if cmd == "approve":
        approve(lake, rest[0], rest[1])
        print(f"{rest[0]}: aprovada {rest[1]}")
    elif cmd == "seal":
        for task in rest or ("T1", "T2"):          # as tarefas que a inferência carrega (ml/live.py)
            print(task, "seladas:", seal(lake, task) or "nenhuma (já estavam)")
    elif cmd == "list":
        for task in rest or ("T1", "T2"):
            print(task, versions(lake, task), "aprovada:", approved(lake, task))
    else:
        raise SystemExit("uso: python -m ml.registry approve <tarefa> <versão> | list [tarefas] | seal [tarefas]")
