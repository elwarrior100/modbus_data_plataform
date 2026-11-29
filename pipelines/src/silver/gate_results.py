"""Os resultados dos gates G2 e G3 no PostgreSQL do BI (ADR-023, opção Q1), para o dashboard de qualidade do Grafana.

Em simples:
- a fonte da verdade continua a ser a **atestação** que o gate escreve no lakeFS (`_gates/g2/…json`, `_gates/g3/…json`),
  a mesma que os hooks conferem. Aqui fica uma cópia em tabelas, para o Grafana fazer SQL simples;
- `quality.gate_runs`: uma linha por (gate, partição) com o resultado da **última avaliação**; `merged` diz se essa
  avaliação chegou ao `main` (`ref` = o commit) ou ficou num branch por juntar (`ref` = o nome do branch, para a
  autópsia). `quality.gate_findings`: uma linha por regra que avisou ou bloqueou, com o detalhe;
- `record` é chamado pela corrida (silver de hora a hora, gold diário) **depois** do merge, ou antes de levantar o
  `fail`. É idempotente: repetir a mesma partição substitui as linhas dela numa só transação;
- `sync` reconcilia com o lakeFS (todos os dias, na tarefa `serve` do gold_daily): carrega as atestações do `main` que
  faltem ou tenham mudado (compara o checksum do lakeFS, sem ler os ficheiros iguais) e as dos branches por juntar.
  Corrige assim uma escrita perdida (melhor esforço) e um restauro de um dump antigo da base `serving`.

Limite: um `fail` cujo branch já foi apagado pela limpeza (`prune_branches`) e que nunca chegou a ser gravado aqui
não se recupera: só o `main` e os branches que existem são lidos.
"""
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone

import psycopg

log = logging.getLogger(__name__)

SCHEMA = "quality"
PREFIXES = {"G2": "_gates/g2/", "G3": "_gates/g3/"}
_G2_BRANCH = re.compile(r"^silver-(\d{4}-\d{2}-\d{2})-(\d{2})$")
_G3_BRANCH = re.compile(r"^gold-(\d{4}-\d{2}-\d{2})$")


def gate_path(gate: str, partition: str) -> str:
    if gate == "G2":
        day, hour = partition.split("T")
        return f"_gates/g2/dt={day}/hour={hour}.json"
    return f"_gates/g3/dt={partition}.json"


def _start(gate: str, partition: str) -> datetime:
    """O instante em que a partição começa (UTC): a hora do G2, o dia do G3. Serve para o filtro de tempo do Grafana."""
    fmt = "%Y-%m-%dT%H" if gate == "G2" else "%Y-%m-%d"
    return datetime.strptime(partition, fmt).replace(tzinfo=timezone.utc)


def _checksum(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


class GateResults:
    def __init__(self, dsn: str, *, schema: str = SCHEMA):
        self.dsn, self.s = dsn, schema
        with self._db() as db:
            db.execute(f"""
                CREATE SCHEMA IF NOT EXISTS {self.s};
                CREATE TABLE IF NOT EXISTS {self.s}.gate_runs (
                    gate TEXT NOT NULL, partition TEXT NOT NULL, partition_start TIMESTAMPTZ NOT NULL,
                    status TEXT NOT NULL, merged BOOLEAN NOT NULL, ref TEXT NOT NULL, rows BIGINT,
                    summary TEXT, path TEXT NOT NULL, checksum TEXT, recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (gate, partition));
                CREATE INDEX IF NOT EXISTS gate_runs_start ON {self.s}.gate_runs (partition_start);
                CREATE TABLE IF NOT EXISTS {self.s}.gate_findings (
                    gate TEXT NOT NULL, partition TEXT NOT NULL, n INTEGER NOT NULL, rule TEXT NOT NULL,
                    asset TEXT NOT NULL DEFAULT '', severity TEXT NOT NULL, value DOUBLE PRECISION,
                    threshold DOUBLE PRECISION, detail TEXT,
                    PRIMARY KEY (gate, partition, rule, asset, n),
                    FOREIGN KEY (gate, partition) REFERENCES {self.s}.gate_runs ON DELETE CASCADE);
            """)

    def _db(self):
        return psycopg.connect(self.dsn, autocommit=True, connect_timeout=10)

    def record(self, attestation: bytes, *, merged: bool, ref: str, checksum: str | None = None) -> None:
        """Grava a avaliação de uma partição (substitui a anterior). `attestation`: os bytes do `_gates/…json`."""
        doc = json.loads(attestation)
        gate, partition = doc["gate"], doc["partition"]
        rules = doc.get("rules", [])
        with self._db() as db, db.transaction():
            db.execute(f"""
                INSERT INTO {self.s}.gate_runs (gate, partition, partition_start, status, merged, ref, rows, summary,
                                                 path, checksum, recorded_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (gate, partition) DO UPDATE SET status = EXCLUDED.status, merged = EXCLUDED.merged,
                    ref = EXCLUDED.ref, rows = EXCLUDED.rows, summary = EXCLUDED.summary, path = EXCLUDED.path,
                    checksum = EXCLUDED.checksum, recorded_at = now()""",
                (gate, partition, _start(gate, partition), doc["status"], merged, ref, doc.get("rows"),
                 doc.get("summary"), gate_path(gate, partition), checksum or _checksum(attestation)))
            db.execute(f"DELETE FROM {self.s}.gate_findings WHERE gate = %s AND partition = %s", (gate, partition))
            with db.cursor() as cur:
                cur.executemany(f"INSERT INTO {self.s}.gate_findings VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                [(gate, partition, i, r["id"], r.get("asset") or "", r["severity"], r.get("value"),
                                  r.get("threshold"), r.get("detail")) for i, r in enumerate(rules)])

    def runs(self) -> dict[tuple[str, str], tuple[bool, str | None]]:
        """(gate, partição) → (merged, checksum)."""
        with self._db() as db:
            return {(g, p): (m, c) for g, p, m, c in
                    db.execute(f"SELECT gate, partition, merged, checksum FROM {self.s}.gate_runs")}

    def sync(self, lake, ref: str = "main") -> dict:
        """Põe as tabelas iguais ao lakeFS. Idempotente. Devolve quantas partições carregou (do main e dos branches)."""
        have = self.runs()
        commit = lake.resolve(ref)
        loaded = {"main": 0, "branches": 0}
        on_main = set()
        for gate, prefix in PREFIXES.items():
            for path, checksum in lake.checksums(commit, prefix).items():
                if not path.endswith(".json"):
                    continue
                key = (gate, _partition_of(gate, path))          # a partição sai do caminho, sem ler o ficheiro
                on_main.add(key)
                merged, known = have.get(key, (None, None))
                if merged is False:
                    continue              # a última avaliação falhou e ficou num branch: é mais recente que o main
                if merged and known == checksum:
                    continue              # igual: nada a fazer
                self.record(lake.read(commit, path), merged=True, ref=commit, checksum=checksum)
                loaded["main"] += 1
        # os branches por juntar (um G2/G3 que falhou e ficou para a autópsia), se ainda não estão gravados
        for name in lake.branch_names():
            m2, m3 = _G2_BRANCH.match(name), _G3_BRANCH.match(name)
            if not (m2 or m3):
                continue
            gate, partition = ("G2", f"{m2[1]}T{m2[2]}") if m2 else ("G3", m3[1])
            if (gate, partition) in have or (gate, partition) in on_main:
                continue
            try:
                data = lake.read(name, gate_path(gate, partition))
            except Exception:             # noqa: BLE001 — o branch não chegou ao gate (falhou antes): nada a gravar
                continue
            self.record(data, merged=False, ref=name)
            loaded["branches"] += 1
        return loaded


def _partition_of(gate: str, path: str) -> str:
    if gate == "G2":                              # _gates/g2/dt=2026-11-24/hour=21.json
        m = re.search(r"dt=(\d{4}-\d{2}-\d{2})/hour=(\d{2})\.json$", path)
        return f"{m[1]}T{m[2]}"
    return re.search(r"dt=(\d{4}-\d{2}-\d{2})\.json$", path)[1]


def from_env() -> GateResults | None:
    dsn = os.environ.get("SERVING_DATABASE_URL")
    return GateResults(dsn) if dsn else None


def publish(lake, branch: str, path: str, *, merged: bool, ref: str) -> None:
    """Chamado pela corrida, em melhor esforço: nunca falha a hora nem o dia (o `sync` diário corrige o que falhar)."""
    try:
        results = from_env()
        if results is None:
            return
        data = lake.read(branch if not merged else ref, path)
        results.record(data, merged=merged, ref=ref, checksum=lake.checksum(branch if not merged else ref, path))
    except Exception as error:                    # noqa: BLE001 — a qualidade no BI nunca pode parar o pipeline
        log.warning("qualidade: não gravei %s no Postgres (%s); o sync diário corrige", path, error)
