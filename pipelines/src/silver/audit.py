"""Auditoria diária do `main` do lakeFS (ADR-030, opção A: deteção em vez de identidades).

Todos os componentes usam a mesma chave de administrador, por isso os hooks não conseguem saber QUEM escreveu. Mas
cada escrita legítima deixa uma marca: o commit do pipeline traz metadados próprios (`gold_version`, `release`,
`ml_task`, `gates_installer`, ...). Esta auditoria lê os commits das últimas horas e confere, para cada caminho mudado,
se o commit tinha a marca de quem pode mexer ali. Não impede nada (sem identidades não é possível): **vê-se no dia
seguinte**, com o commit, o caminho e a hora como prova.

Só os commits normais (um pai) contam: um merge não traz mudanças suas, traz as do commit do branch, que também
aparece no histórico do `main` e é esse que se confere.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# (prefixo do caminho, chave de metadados que o commit tem de ter, quem escreve ali). A primeira regra que casa ganha.
RULES: list[tuple[str, str, str]] = [
    ("_lakefs_actions/", "gates_installer", "quality/install_hooks.py"),
    ("_releases/LATEST_STABLE", "release", "gold.release (point/rollback)"),
    ("_releases/", "release", "gold.release (release diária)"),
    ("ml/models/", "ml_task", "ml.registry (publicar/aprovar/selar)"),
    ("ml/", "ml_predictions", "ml.live"),
    ("gold/", "gold_version", "gold.run"),
    ("silver/", "bronze_files", "silver.run (ou a retenção da silver)"),
]
# a retenção apaga silver e bronze com commits próprios (mensagem "retenção: ..."), marcados com estas chaves
RETENTION_KEYS = ("retention",)


@dataclass
class Finding:
    commit: str
    when: float
    path: str
    change: str
    expected: str
    message: str

    def line(self) -> str:
        return (f"{self.commit[:12]} {self.change} {self.path}: sem a marca de {self.expected} "
                f"(mensagem: {self.message!r})")


@dataclass
class Report:
    commits: int = 0
    findings: list[Finding] = field(default_factory=list)
    hooks_reinstalled: list[str] = field(default_factory=list)   # o bypass usado: legítimo ao instalar, mas mostra-se


def _expected(path: str) -> tuple[str, str] | None:
    for prefix, key, who in RULES:
        if path.startswith(prefix):
            return key, who
    return None


def audit(lake, since: float, ref: str = "main") -> Report:
    """Confere os commits de `ref` criados depois de `since` (segundos epoch)."""
    report = Report()
    for c in lake.commits_since(ref, since):
        if len(c["parents"]) != 1:
            continue
        report.commits += 1
        meta = c["metadata"]
        if meta.get("gates_installer") == "true":
            report.hooks_reinstalled.append(c["id"])
        retention = c["message"].startswith("retenção") or any(k in meta for k in RETENTION_KEYS)
        for change, path in lake.changed_paths(c["parents"][0], c["id"]):
            rule = _expected(path)
            if rule is None:
                continue                          # bronze e o resto: o writer, sem regra própria (ADR-030 §4)
            key, who = rule
            if key in meta:
                continue
            if retention and change == "removed" and path.startswith(("silver/", "bronze/")):
                continue
            if path.startswith("_gates/"):
                continue
            report.findings.append(Finding(c["id"], c["created"], path, change, who, c["message"]))
    return report


def record(report: Report, dsn: str, since_hours: float, schema: str = "quality") -> None:
    """Uma linha por auditoria em `quality.lake_audit` (Postgres do BI), ANTES de a tarefa falhar: o pipeline-freshness
    da plataforma lê a última e publica `lake_audit_findings` e `lake_audit_age_hours`, com um alarme por email cada
    (uma escrita sem dono; ou a auditoria parou de correr). A tabela é criada pelo bootstrap da plataforma, com a
    leitura dada ao ops_monitor; aqui só se garante que existe (ambientes sem bootstrap, testes)."""
    import json

    import psycopg
    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute(f"""CREATE TABLE IF NOT EXISTS {schema}.lake_audit (
            audited_at TIMESTAMPTZ NOT NULL DEFAULT now(), since_hours DOUBLE PRECISION NOT NULL,
            commits INTEGER NOT NULL, findings INTEGER NOT NULL, hooks_reinstalled INTEGER NOT NULL, detail JSONB NOT NULL)""")
        db.execute(f"INSERT INTO {schema}.lake_audit (since_hours, commits, findings, hooks_reinstalled, detail) "
                   "VALUES (%s, %s, %s, %s, %s)",
                   (since_hours, report.commits, len(report.findings), len(report.hooks_reinstalled),
                    json.dumps({"findings": [f.line() for f in report.findings][:50],
                                "hooks_reinstalled": report.hooks_reinstalled})))
