"""Releases do gold: tag imutável + manifest + ponteiro `LATEST_STABLE` + rollback (ADR-019, D7 e D9).

Em simples:
- uma **release** é uma tag do lakeFS (`gold-v1.0.0_AAAAMMDDHHmm`) sobre um commit do `main` que leva consigo o seu
  **manifest** (`_releases/<tag>/manifest.json`): o que está no gold desse dia, de que silver e de que bronze veio, que
  código o fez e o que os gates disseram. A tag não se move nem se apaga (hooks release_pre_create_tag/_delete_tag);
- o **`LATEST_STABLE`** (`_releases/LATEST_STABLE`) é um ficheiro pequeno no `main` com o nome de UMA release: é o que
  os consumidores (Fase 7) leem para saber qual usar. Muda por merge, e o hook release_pointer_pre_merge só aceita uma
  release que existe e cujo G3 não falhou. Só avança sozinho com G3 `pass`; com `warn` a release existe, mas o ponteiro
  só avança se alguém o decidir (`point`);
- um **rollback** é escrever no ponteiro o nome da release anterior: um merge de um ficheiro, sem copiar dados. O
  rollback **congela** o ponteiro (`"frozen": true` no `LATEST_STABLE`): a release diária continua a criar releases,
  mas não o move, até alguém o descongelar (`point --unfreeze`). Sem isto, o gold_daily do dia seguinte desfazia o
  rollback sozinho (I5).

Ordem de uma release (porque o manifest não pode conter o ID do commit onde está, e a tag tem de apontar para um commit
que já tem o manifest):  branch → manifest → commit → merge (= commit C) → tag em C → (G3 pass) ponteiro → merge.
C é o commit que o próprio merge devolve, não o que o `main` tiver a seguir (M6). Se a corrida morrer entre o merge e a
tag, o manifest fica no `main` sem tag; a repetição encontra-o e cria a tag com ESSE nome, em vez de outra release (I6).

Versões (PLAN §7): MAJOR.MINOR vêm de SCHEMA_VERSION (mudam com o esquema do gold); PATCH conta as releases anteriores
do MESMO dia (um reprocessamento é um PATCH). O carimbo `_AAAAMMDDHHmm` (UTC) torna cada nome único. Uma release
diária de dados novos não muda a versão, só o carimbo (`gold-v1.0.0_202611240240`, `gold-v1.0.0_202611250240`).
**`_` e não `+`** (o PLAN dizia `+`, como o SemVer): o lakeFS aceita `+` numa tag, mas o cliente Lua dos hooks não o
escapa no endereço e o `get_object` pela tag dá 400 (medido a 2026-11-23); um consumidor por S3 arriscava o mesmo.

Uso:  python -m gold.release release 2026-11-23   |   current   |   list   |   rollback [--to TAG]
      python -m gold.release point TAG [--freeze | --unfreeze]   |   point --unfreeze   (descongela onde está)
      python -m gold.release trace TAG            (do manifest até aos commits de bronze; o DoD da Fase 6)
"""
import io
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone

import pyarrow.parquet as pq

from silver.lake import MISSING

from .build import GOLD_VERSION

log = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"               # MAJOR.MINOR do esquema do gold (MAJOR = quebra; MINOR = tabela/coluna nova)
PREFIX = "gold-v"
POINTER = "_releases/LATEST_STABLE"
# só isto é uma release: uma tag `gold-v…` fora deste formato (a `gold-v0.1.0` do spike da Fase 0, no cluster local,
# sem manifest) é ignorada, em vez de fazer rebentar quem lê os manifests de todas as releases
RELEASE_TAG = re.compile(r"^gold-v\d+\.\d+\.\d+_\d{12}$")
UTC = timezone.utc


class ReleaseError(RuntimeError):
    """Não há release: o dia não tem gold atestado, ou o G3 falhou."""


@dataclass
class ReleaseResult:
    tag: str
    commit: str
    created: bool                    # False = a release deste gold já existia (repetir não cria outra)
    pointer_moved: bool
    g3: str
    pointer_frozen: bool = False     # True = o ponteiro devia avançar, mas está congelado por um rollback (I5)


def manifest_path(tag: str) -> str:
    return f"_releases/{tag}/manifest.json"


def tag_name(version: str, when: datetime) -> str:
    return f"{PREFIX}{version}_{when.astimezone(UTC):%Y%m%d%H%M}"


def _when(tag: str) -> str:
    """O carimbo de uma tag (para ordenar as releases por quando foram feitas)."""
    return tag.rsplit("_", 1)[1] if "_" in tag else ""


def releases(lake) -> list[tuple[str, str]]:
    """(tag, commit) de todas as releases, da mais antiga à mais recente (só as tags no formato de uma release)."""
    return sorted((t for t in lake.tags(PREFIX) if RELEASE_TAG.match(t[0])), key=lambda t: (_when(t[0]), t[0]))


def read_manifest(lake, tag: str) -> dict:
    return json.loads(lake.read(tag, manifest_path(tag)))


def pointer(lake, ref: str = "main") -> dict | None:
    """O conteúdo do `LATEST_STABLE` (None se ainda não houver). Um ficheiro que não existe é None; qualquer outro erro
    do lakeFS (rede, 401, 500) rebenta, em vez de passar por "não há ponteiro" (M10)."""
    try:
        raw = lake.read(ref, POINTER)
    except MISSING:
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def current(lake, ref: str = "main") -> str | None:
    """A release para onde o `LATEST_STABLE` aponta agora (None se ainda não houver)."""
    return (pointer(lake, ref) or {}).get("release")


def frozen(lake, ref: str = "main") -> bool:
    """O ponteiro está congelado (por um rollback)? Enquanto estiver, a release diária não o move (I5)."""
    return bool((pointer(lake, ref) or {}).get("frozen", False))


def _code() -> dict:
    image = os.environ.get("MODBUS_PIPELINES_IMAGE", "")
    return {"git_commit": image.split("@")[0].rsplit(":", 1)[-1] if ":" in image else "desconhecido (fora do Airflow)",
            "image": image or "desconhecida", "dag": "gold_daily", "gold_version": GOLD_VERSION}


def build_manifest(lake, commit: str, day: date, tag: str) -> dict:
    """O manifest de um dia a partir do que já está no commit: a atestação G3 (ficheiros, checksums e de onde veio
    a silver) e as contagens de linhas de cada tabela (lidas dos próprios ficheiros, pequenos)."""
    att = json.loads(lake.read(commit, f"_gates/g3/dt={day.isoformat()}.json"))
    tables = {}
    for path, checksum in sorted(att["files"].items()):
        rows = pq.ParquetFile(io.BytesIO(lake.read(commit, path))).metadata.num_rows
        tables[path] = {"rows": rows, "checksum": checksum}
    inputs = att.get("inputs", {})
    g2 = {path: part.get("g2", "desconhecido") for path, part in inputs.get("silver_partitions", {}).items()}
    return {
        "release": tag, "schema_version": tag[len(PREFIX):].rsplit("_", 1)[0],
        "covers": {"day": day.isoformat(), "from": f"{day.isoformat()}T00:00:00Z", "to": f"{date.fromordinal(day.toordinal() + 1).isoformat()}T00:00:00Z"},
        "tables": tables,
        "code": _code(),
        "gates": {"g3": att["status"], "g3_summary": att.get("summary", ""), "g2": g2},
        "inputs": inputs,            # silver_commit e, por hora, o checksum, o G2 e o bronze_commit (ADR-019, D8)
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _same_gold(manifest: dict, att: dict) -> bool:
    return {p: t["checksum"] for p, t in manifest.get("tables", {}).items()} == att["files"]


def _merge_one_file(lake, target: str, branch: str, path: str, data: bytes, message: str, metadata: dict,
                    check=None) -> str:
    """Escreve um ficheiro num branch novo, faz commit e merge para o destino; devolve o commit que o merge criou (M6).
    `resolve(target)` depois do merge podia já ser outro commit (o writer do bronze junta de 15 em 15 min) e a tag
    ficava num commit que não é o da release. O lakeFS em memória dos testes não devolve o commit (`merge` dá um
    bool): aí, e se não havia nada para juntar (o ficheiro já estava igual no destino), lê-se o destino.

    `check(branch)`: corre logo depois de criar o branch, antes de escrever; se levantar, nada se junta. Lê o estado
    de que o branch partiu, que é a base do merge: se o mesmo ficheiro mudar no destino entretanto, o merge do lakeFS
    dá conflito em vez de o pisar. Juntos, fazem um compare-and-set (o ponteiro, M4 da avaliação de 10-12)."""
    lake.ensure_branch(branch, target)
    merged = None
    try:
        if check is not None:
            check(branch)
        lake.upload(branch, path, data)
        lake.commit(branch, message, metadata)
        merge_commit = getattr(lake, "merge_commit", None)
        if merge_commit is not None:
            merged = merge_commit(branch, target, message)
        else:
            lake.merge(branch, target, message)
    finally:
        lake.delete_branch(branch)
    return merged or lake.resolve(target)


class PointerChanged(ReleaseError):
    """O `LATEST_STABLE` já não é o que quem chamou viu (um rollback ou um `point` entrou pelo meio): não se escreve."""


def point(lake, tag: str, *, target: str = "main", reason: str = "", freeze: bool | None = None,
          expect: dict | None = None) -> float:
    """Aponta o `LATEST_STABLE` para `tag`. Devolve os segundos que levou (o rollback do DoD tem de ser < 1 min).
    O hook release_pointer_pre_merge recusa uma release que não existe ou cujo G3 falhou.

    `freeze`: True congela o ponteiro (o rollback), False descongela, None mantém o estado que tinha. O campo `frozen`
    é extra: o hook só lê `release`, e um ponteiro antigo sem o campo é um ponteiro não congelado.

    `expect` ({"release": …, "frozen": …}): só escreve se o ponteiro ainda for este (compare-and-set). A release diária
    usa-o: sem isto, um rollback entre a leitura do `frozen` e a escrita era desfeito, e a release nova ficava no
    ponteiro e congelada (M4 da avaliação de 10-12). Levanta `PointerChanged` se mudou."""
    started = time.monotonic()
    if tag not in dict(releases(lake)):
        raise ReleaseError(f"a release {tag} não existe")
    was = pointer(lake, target) or {}
    is_frozen = bool(was.get("frozen", False)) if freeze is None else freeze
    if was.get("release") == tag and bool(was.get("frozen", False)) == is_frozen:
        return time.monotonic() - started
    content = {"release": tag, "set_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "reason": reason}
    if is_frozen:
        content["frozen"] = True
    body = json.dumps(content, ensure_ascii=False, sort_keys=True).encode()

    def unchanged(branch: str) -> None:
        if expect is None:
            return
        now = pointer(lake, branch) or {}
        seen = {"release": now.get("release"), "frozen": bool(now.get("frozen", False))}
        if seen != {"release": expect.get("release"), "frozen": bool(expect.get("frozen", False))}:
            raise PointerChanged(f"o LATEST_STABLE mudou entretanto ({expect} -> {seen}): não se escreve {tag}")

    _merge_one_file(lake, target, f"pointer-{int(time.time() * 1000)}", POINTER, body,
                    f"LATEST_STABLE -> {tag}{' (congelado)' if is_frozen else ''}",
                    {"release": tag, "reason": reason or "-", "frozen": str(is_frozen).lower()}, check=unchanged)
    seconds = time.monotonic() - started       # o rollback mede-se até aqui: o catálogo é à parte e melhor esforço
    from .openmetadata import publish_release
    publish_release(tag, dict(lake.tags(PREFIX))[tag])      # a propriedade `release` das tabelas no OpenMetadata
    from .serving import publish_pointer
    publish_pointer(tag)                       # a cópia do ponteiro no Postgres do BI (ADR-022, S1); o sync diário corrige
    return seconds


def release_day(lake, day: date, *, target: str = "main", now: datetime | None = None,
                move_pointer: bool = True) -> ReleaseResult:
    """A release do gold de `day`. Idempotente: se já existe uma release com exatamente este gold, devolve-a; se há um
    manifest deste gold sem tag (uma corrida que morreu entre o merge e a tag), cria a tag com esse nome (I6)."""
    commit = lake.resolve(target)
    try:
        att = json.loads(lake.read(commit, f"_gates/g3/dt={day.isoformat()}.json"))
    except MISSING as error:
        raise ReleaseError(f"{day}: não há gold atestado pelo G3 no {target}") from error
    if att.get("status") == "fail":
        raise ReleaseError(f"{day}: o G3 falhou ({att.get('summary', '')}); não há release")
    for tag, tag_commit in reversed(releases(lake)):     # este gold já tem release? (repetir o dia)
        m = read_manifest(lake, tag)
        if m.get("covers", {}).get("day") == day.isoformat() and _same_gold(m, att):
            # a release existe; o ponteiro só se mexe se devia (pass, ainda não aponta para ela, não recua, não congelado)
            moved, held = _advance(lake, target, tag, day, att["status"], move_pointer)
            return ReleaseResult(tag, tag_commit, False, moved, att["status"], held)
    orphan = _untagged_manifest(lake, commit, day, att)
    if orphan is not None:
        # a corrida anterior juntou o manifest ao main e morreu antes da tag: a release é ESSA (o mesmo nome), não outra.
        # A tag vai para o commit lido no início (tem o manifest; o commit exato do merge perdeu-se com a corrida).
        tag, tagged = orphan, commit
        log.warning("release %s: o manifest já estava no %s sem tag (corrida anterior interrompida); cria-se só a tag",
                    tag, target)
    else:
        patch = sum(1 for t, _ in releases(lake) if read_manifest(lake, t).get("covers", {}).get("day") == day.isoformat())
        tag = tag_name(f"{SCHEMA_VERSION}.{patch}", now or datetime.now(UTC))
        manifest = build_manifest(lake, commit, day, tag)
        tagged = _merge_one_file(lake, target, f"release-{day.isoformat()}-{int(time.time() * 1000)}", manifest_path(tag),
                                 json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=1).encode(),
                                 f"release {tag}", {"release": tag, "day": day.isoformat(), "g3": att["status"]})
    lake.create_tag(tag, tagged)                 # o hook release_pre_create_tag confere manifest, G3 e checksums
    moved, held = _advance(lake, target, tag, day, att["status"], move_pointer)
    return ReleaseResult(tag, tagged, True, moved, att["status"], held)


def _untagged_manifest(lake, commit: str, day: date, att: dict) -> str | None:
    """O nome de uma release cujo manifest está em `commit` mas que não tem tag, para este dia e exatamente este gold
    (os mesmos ficheiros e checksums que o G3 atestou). A mais recente, se houver várias."""
    tagged = {t for t, _ in lake.tags(PREFIX)}
    found = []
    for path in lake.list(commit, "_releases/"):
        parts = path.split("/")
        if len(parts) != 3 or parts[2] != "manifest.json":
            continue
        tag = parts[1]
        if not RELEASE_TAG.match(tag) or tag in tagged:
            continue
        m = json.loads(lake.read(commit, path))
        if m.get("release") == tag and m.get("covers", {}).get("day") == day.isoformat() and _same_gold(m, att):
            found.append(tag)
    return max(found, key=lambda t: (_when(t), t)) if found else None


def _advance(lake, target: str, tag: str, day: date, g3: str, move_pointer: bool) -> tuple[bool, bool]:
    """Avança o ponteiro para `tag` se deve. (moveu, ficou retido pelo congelamento)."""
    if not move_pointer or g3 != "pass" or current(lake, target) == tag or _newer_pointer(lake, target, tag):
        return False, False
    p = pointer(lake, target) or {}
    if p.get("frozen", False):
        log.warning("LATEST_STABLE congelado em %s (%s, %s): a release %s existe, mas o ponteiro NÃO avança. "
                    "Para retomar: python -m gold.release point --unfreeze  (ou point %s --unfreeze)",
                    p.get("release"), p.get("reason", "-"), p.get("set_at", "-"), tag, tag)
        return False, True
    try:   # só avança se o ponteiro ainda for o que se acabou de ler (um rollback pode entrar pelo meio: M4)
        point(lake, tag, target=target, reason=f"release diária de {day}", freeze=False,
              expect={"release": p.get("release"), "frozen": False})
    except PointerChanged as error:
        log.warning("%s; a release %s existe, o ponteiro fica como alguém o deixou", error, tag)
        return False, True
    return True, False


def _newer_pointer(lake, target: str, tag: str) -> bool:
    """O ponteiro já está numa release de um dia MAIS RECENTE? (repetir um dia antigo não pode recuar o ponteiro).
    Se não se consegue saber (um manifest ilegível, um erro do lakeFS), responde True: na dúvida o ponteiro NÃO se
    mexe (mover por engano é pior do que ficar um dia atrás; `point` resolve à mão)."""
    cur = current(lake, target)
    if cur is None or cur == tag:
        return False
    try:
        return read_manifest(lake, cur)["covers"]["day"] > read_manifest(lake, tag)["covers"]["day"]
    except Exception:                            # noqa: BLE001 — qualquer erro aqui vale "não mexer"
        log.exception("não consegui comparar a release %s com a do ponteiro (%s): o LATEST_STABLE não se mexe", tag, cur)
        return True


def rollback(lake, *, to: str | None = None, target: str = "main") -> tuple[str, str, float]:
    """Volta o `LATEST_STABLE` para `to`, ou para a release anterior à atual com G3 `pass`. (de, para, segundos)."""
    cur = current(lake, target)
    if to is None:
        tags = [t for t, _ in releases(lake)]
        if cur not in tags:
            raise ReleaseError("o LATEST_STABLE não aponta para nenhuma release: não há de onde voltar")
        older = [t for t in tags[:tags.index(cur)] if read_manifest(lake, t)["gates"]["g3"] == "pass"]
        if not older:
            raise ReleaseError(f"não há nenhuma release aprovada anterior a {cur}")
        to = older[-1]
    seconds = point(lake, to, target=target, reason=f"rollback de {cur}", freeze=True)   # congela (I5)
    return cur, to, seconds


def unfreeze(lake, tag: str | None = None, *, target: str = "main", reason: str = "descongelado") -> float:
    """Descongela o `LATEST_STABLE` (fica na release onde está, ou passa para `tag`). A release diária seguinte volta
    a avançá-lo sozinha."""
    tag = tag or current(lake, target)
    if tag is None:
        raise ReleaseError("o LATEST_STABLE ainda não aponta para nenhuma release")
    return point(lake, tag, target=target, reason=reason, freeze=False)


def trace(lake, tag: str) -> dict:
    """Do manifest até ao bronze: o commit da silver e, por hora, o commit de bronze que a originou (DoD da Fase 6)."""
    m = read_manifest(lake, tag)
    parts = m.get("inputs", {}).get("silver_partitions", {})
    return {"release": tag, "day": m["covers"]["day"], "silver_commit": m.get("inputs", {}).get("silver_commit"),
            "bronze_commits": sorted({p["bronze_commit"] for p in parts.values()}),
            "hours": {path: p["bronze_commit"] for path, p in sorted(parts.items())}}


if __name__ == "__main__":
    import argparse

    from silver.lake import Lake

    parser = argparse.ArgumentParser(prog="python -m gold.release", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("release", help="cria a release do gold de um dia (AAAA-MM-DD)")
    r.add_argument("day", type=date.fromisoformat)
    r.add_argument("--no-pointer", action="store_true", help="não mover o LATEST_STABLE")
    sub.add_parser("current", help="a release do LATEST_STABLE")
    sub.add_parser("list", help="todas as releases")
    rb = sub.add_parser("rollback", help="volta o LATEST_STABLE para a release anterior aprovada (ou --to)")
    rb.add_argument("--to")
    pt = sub.add_parser("point", help="aponta o LATEST_STABLE para uma release (ex.: aceitar uma com G3 warn); "
                                      "mantém o congelamento, salvo --freeze/--unfreeze")
    pt.add_argument("tag", nargs="?", help="a release (omitir só com --unfreeze: descongela onde está)")
    pt.add_argument("--reason")
    fz = pt.add_mutually_exclusive_group()
    fz.add_argument("--freeze", action="store_true", help="congela: a release diária deixa de mover o ponteiro")
    fz.add_argument("--unfreeze", action="store_true", help="descongela: a release diária volta a mover o ponteiro")
    tr = sub.add_parser("trace", help="do manifest de uma release até aos commits de bronze")
    tr.add_argument("tag")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    lake = Lake.from_env()
    if args.cmd == "release":
        print(release_day(lake, args.day, move_pointer=not args.no_pointer))
    elif args.cmd == "current":
        print(current(lake), "(congelado)" if frozen(lake) else "")
    elif args.cmd == "list":
        cur = current(lake)
        for tag, commit in releases(lake):
            m = read_manifest(lake, tag)
            print(f"{'*' if tag == cur else ' '} {tag}  dia {m['covers']['day']}  G3 {m['gates']['g3']}  commit {commit[:12]}")
    elif args.cmd == "rollback":
        before, after, seconds = rollback(lake, to=args.to)
        print(f"LATEST_STABLE: {before} -> {after} em {seconds:.2f} s")
    elif args.cmd == "point":
        if args.tag is None and not args.unfreeze:
            parser.error("point precisa de TAG (ou de --unfreeze, para descongelar onde está)")
        if args.unfreeze:
            seconds = unfreeze(lake, args.tag, reason=args.reason or "descongelado")
        else:
            seconds = point(lake, args.tag, reason=args.reason or "decisão manual", freeze=True if args.freeze else None)
        print(f"LATEST_STABLE -> {current(lake)}{' (congelado)' if frozen(lake) else ''} em {seconds:.2f} s")
    elif args.cmd == "trace":
        print(json.dumps(trace(lake, args.tag), indent=1, ensure_ascii=False))
