"""Gerador do histórico do ML (ADR-027, D1, passo 3): ~180 dias de fábrica simulada (120 até à v2), com avarias e degradações
conhecidas, passados pelo MESMO código da produção (bronze → silver + G2 → gold + G3 → releases), e guardados num
repositório lakeFS à parte, `ml-history`.

Porquê assim (ADR-027, D1): a produção quase não tem avarias; esperar por ~20 eventos reais levava meses. Aqui o
simulador tem os cenários agendados a horas aleatórias (semente fixa), e a "verdade" de cada um fica escrita
(`ml/truth/scenarios.json`): é dela que saem as etiquetas do T1 (avaria por `drift`), do T4 (`wear`), do T5
(`sensor_bias`, `noise_burst`) e do T3 (`spike`, `sensor_stuck`).

Como corre (só no Mac, contra o lakeFS LOCAL; nunca na Oracle):
- um dia de cada vez: o simulador avança 24 h, a imitação do gateway (tests/fixture_bronze.Gateway) faz o bronze, e
  um lake em memória (tests/fake_lake.FakeLake, com o `resolve` mais rápido) corre `silver.run.run_hour` hora a hora,
  `gold.run.run_day` e `gold.release.release_day` do dia anterior, exatamente como as DAGs;
- no fim de cada dia, o que mudou no lake em memória (menos o bronze, que se refaz com a semente) vai para o lakeFS num
  branch, com commit e merge para o `main`, e as releases novas viram tags no commit do `main` real;
- o que já foi enviado e já não é preciso sai da memória (180 dias de silver não cabem nela).
- no fim: a verdade e um manifest (semente, commit do código, contagens, resultado dos gates) e a tag `ml-history-v3`,
  a tag de onde o treino lê (ADR-027 §4: retreinar a partir da tag tem de dar as mesmas métricas).

Limitação conhecida: as provas (atestações e manifests) citam IDs de commit do lake em memória, não do lakeFS real. A
proveniência deste histórico é a semente + o commit do código (no manifest), não a cadeia de commits.

Uso (a partir de pipelines/):
  uv run python tools/ml_history.py --days 3 --dry-run          # só em memória: contagens e gates
  LAKEFS_ENDPOINT=… LAKEFS_ACCESS_KEY_ID=… LAKEFS_SECRET_ACCESS_KEY=… \\
  uv run python tools/ml_history.py                            # para o repositório ml-history
  uv run python tools/ml_history.py --holdout                  # o de validação (ml-holdout), só para o número final
"""
import argparse
import hashlib
import json
import logging
import os
import random
import subprocess
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "tests"), str(HERE.parent / "src")]
# nada de efeitos fora do lakeFS: o catálogo, o dashboard de qualidade e a cópia do BI leem estas variáveis
for _var in ("SERVING_DATABASE_URL", "OPENMETADATA_URL", "OPENMETADATA_TOKEN"):
    os.environ.pop(_var, None)

from fake_lake import FakeLake                                      # noqa: E402
from fixture_bronze import Gateway, bronze_files                    # noqa: E402
from gold import release as rel                                     # noqa: E402
from gold.run import run_day                                        # noqa: E402
from ot_simulator.clock import FakeClock                            # noqa: E402
from ot_simulator.model import Plant                                # noqa: E402
from ot_simulator.plan import load_plan                             # noqa: E402
from ot_simulator.spec import DEVICES                               # noqa: E402
from silver.run import GateFailed, run_hour                         # noqa: E402
from silver.transform import SilverError                            # noqa: E402

UTC = timezone.utc
log = logging.getLogger("ml_history")

START = datetime(2026, 1, 5, tzinfo=UTC)        # uma segunda-feira; os 180 dias apanham a mudança da hora de março
DAYS = 180                                      # v3: 180 (eram 120): mais avarias para aprender
SEED = 27                                       # o número do ADR
POLL_S = 30                                     # como o dia sintético dos testes do gold (o gateway real lê a 1 s)
TRIP_RATE_PER_DAY = 0.15                        # avarias súbitas, SEM precursores: o T1 não as deve prever
REPOSITORY = "ml-history"
TAG = "ml-history-v3"                           # v3: temperatura exterior, 180 dias, episódios afastados (passo 7)
# O histórico de VALIDAÇÃO (05-12): outra semente, outro repositório, e só se olha para ele no fim, para o número
# oficial dos modelos. O de desenvolvimento (semente 27) é onde se afina; afinar a ver o teste inflava os números.
HOLDOUT = {"seed": 28, "repository": "ml-holdout", "tag": "ml-holdout-v1"}
CLEAR_DAYS = 7                                  # dias livres antes e depois de um wear/sensor_bias no mesmo ativo
H, DAY = 3600.0, 86400.0

SPECS = {s.name: s for s in DEVICES}
DRIFT_ASSETS = ("PUMP-01", "MOTOR-01")          # o chiller não tem `drift_deltas`: a sua avaria não dá sinais antes
# os sinais que se podem descalibrar (sensor_bias): os medidos. A potência e as correntes ficam de fora: a potência é
# calculada (não há sensor), e a corrente é o que o wear também mexe (o T5 não as deve confundir; ver o modelo).
BIAS_SIGNALS = {"PUMP-01": ("outlet_pressure", "flow_rate", "bearing_temp", "inlet_pressure"),
                "MOTOR-01": ("speed_rpm", "torque", "winding_temp"),
                "CHILLER-01": ("inlet_temp", "outlet_temp", "chw_flow")}
# Teto da descalibração total, em fração do valor nominal. O ensaio de 04-12 mostrou porquê: +80 % no binário do motor
# deu um rendimento medido > 1, e o G3-03 bloqueou 9 dias (com razão). O motor tem rendimento 0,93: 5 % de erro no
# binário ou na velocidade já o põe perto de 1. Nos outros, 25 % ainda é físico (a bomba tem 0,65).
MAX_BIAS = {("MOTOR-01", "torque"): 0.05, ("MOTOR-01", "speed_rpm"): 0.05}
MAX_BIAS_DEFAULT = 0.25
NOISY_SIGNALS = {"PUMP-01": ("vibration_rms", "bearing_temp", "flow_rate"),
                 "MOTOR-01": ("vibration_rms", "winding_temp"),
                 "CHILLER-01": ("outlet_temp", "chw_flow")}


# --- 1. o agendamento: que cenários, onde e quando ------------------------------------------------------------------
def _busy(intervals: list[tuple[float, float]], start: float, end: float) -> bool:
    return any(start < e and s < end for s, e in intervals)


def plan_scenarios(seed: int = SEED, days: int = DAYS) -> list[dict]:
    """Os cenários a injetar, em segundos desde o início: [{asset, kind, start_s, duration_s, params}].

    - drift (T1): nos ativos com precursores, um a cada 2–6 dias; rampa de 2–10 h até à falha, que dura 20–90 min;
      a rampa acelera no fim (`shape` 2–4: o desvio é progresso^shape), como um rolamento a degradar-se, e no início
      fica do tamanho dos sobressaltos benignos do modo variável (passo 2b);
    - wear (T4): ~1 por ativo a cada 60 dias; rampa de 14–35 dias, perde 6–15 % do rendimento, e é "reparado" 2–10
      dias depois do fim da rampa. Entre episódios o ativo está bom (são os períodos dos avisos falsos);
    - sensor_bias (T5): ~1 a cada 12 dias, num sinal ao acaso; 7–25 dias a 0,3–1,5 % do intervalo por dia, para
      cima ou para baixo, encurtado para o desvio final não passar de MAX_BIAS do nominal nem sair do intervalo válido
      (um KPI impossível ou um valor fora do intervalo fariam o G2/G3 recusar o dia, e o histórico ficava com buracos);
    - noise_burst longo (T5/T3): ~1 a cada 15 dias, 6–48 h, ruído ×3–8;
    - spike e sensor_stuck (T3), comms_gap: curtos e raros (o comms_gap até 10 min: com mais de 12 o G2-01, que
      pede 80 % dos minutos, recusa a hora).
    Num mesmo ativo, um wear e um sensor_bias nunca se sobrepõem (a verdade de cada um ficaria ambígua)."""
    rng = random.Random(seed)
    total = days * DAY
    out: list[dict] = []
    long_busy: dict[str, list[tuple[float, float]]] = {a: [] for a in SPECS}

    def add(asset, kind, start, duration, **params):
        out.append({"asset": asset, "kind": kind, "start_s": round(start, 1),
                    "duration_s": None if duration is None else round(duration, 1), "params": params})

    for asset in DRIFT_ASSETS:
        t = rng.uniform(1, 4) * DAY
        while t < total - DAY:
            ramp = rng.uniform(2, 10) * H
            add(asset, "drift", t, ramp, hold_s=round(rng.uniform(20, 90) * 60), shape=round(rng.uniform(2, 4), 2))
            t += ramp + rng.uniform(2, 6) * DAY

    for asset in SPECS:
        t = rng.uniform(3, 20) * DAY
        while t < total - 20 * DAY:
            ramp, hold = rng.uniform(14, 35) * DAY, rng.uniform(2, 10) * DAY
            ramp = min(ramp, total - t - DAY)
            add(asset, "wear", t, ramp, loss=round(rng.uniform(0.06, 0.15), 3), hold_s=round(hold))
            long_busy[asset].append((t, t + ramp + hold))
            t += ramp + hold + rng.uniform(20, 45) * DAY

    for _ in range(max(1, days // 12)):
        for _attempt in range(50):
            asset = rng.choice(sorted(BIAS_SIGNALS))
            signal = rng.choice(BIAS_SIGNALS[asset])
            sig = SPECS[asset].signal(signal)
            span = sig.eu_max - sig.eu_min
            rate = round(rng.uniform(0.3, 1.5) * rng.choice((-1, 1)), 3)   # arredondada já: a duração sai desta
            room = min((sig.eu_max - sig.nominal if rate > 0 else sig.nominal - sig.eu_min) - 0.05 * span,
                       MAX_BIAS.get((asset, signal), MAX_BIAS_DEFAULT) * abs(sig.nominal))
            duration = min(rng.uniform(7, 25), room / (abs(rate) / 100 * span)) * DAY
            start = rng.uniform(1, days - 1) * DAY
            duration = min(duration, total - start)
            # longe (CLEAR_DAYS) de outro episódio longo do ativo: entre episódios tem de haver dias normais, senão
            # não há "normal" para aprender (no v2 o chiller ficou com 15 dias normais em 119)
            if duration >= 3 * DAY and not _busy(long_busy[asset], start - CLEAR_DAYS * DAY, start + duration + CLEAR_DAYS * DAY):
                add(asset, "sensor_bias", start, duration, signal=signal, pct_per_day=rate)
                long_busy[asset].append((start, start + duration))
                break

    for _ in range(max(1, days // 15)):
        asset = rng.choice(sorted(NOISY_SIGNALS))
        add(asset, "noise_burst", rng.uniform(0, days - 2) * DAY, rng.uniform(6, 48) * H,
            signal=rng.choice(NOISY_SIGNALS[asset]), factor=round(rng.uniform(3, 8), 1))
    for _ in range(max(1, days // 4)):
        asset = rng.choice(sorted(NOISY_SIGNALS))
        add(asset, "spike", rng.uniform(0, days) * DAY, rng.choice((30.0, 60.0, 90.0)),
            signal=rng.choice(NOISY_SIGNALS[asset]))
    for _ in range(max(1, days // 10)):
        asset = rng.choice(sorted(NOISY_SIGNALS))
        add(asset, "sensor_stuck", rng.uniform(0, days) * DAY, rng.uniform(1, 6) * H,
            signal=rng.choice(NOISY_SIGNALS[asset]))
        add(rng.choice(sorted(SPECS)), "comms_gap", rng.uniform(0, days) * DAY, rng.uniform(1, 10) * 60)
    return sorted(out, key=lambda e: (e["start_s"], e["asset"], e["kind"]))


# --- 2. o lake em memória, com memória limitada ----------------------------------------------------------------------
class MemLake(FakeLake):
    """O FakeLake dos testes, com duas diferenças para aguentar 180 dias: o `resolve` não volta a calcular o MD5 de
    ficheiros que já viu (o original refaz o hash de todos os bytes a cada chamada), e `forget` tira da memória o que já
    foi enviado e já não é lido (bronze antigo, silver antiga, gold com mais de 8 dias)."""

    def __init__(self):
        super().__init__()
        self._md5: dict[str, tuple[bytes, bytes]] = {}

    def _digest(self, path: str, data: bytes) -> bytes:
        hit = self._md5.get(path)
        if hit is not None and hit[0] is data:
            return hit[1]
        digest = hashlib.md5(data).digest()
        self._md5[path] = (data, digest)
        return digest

    def resolve(self, ref):
        if ref in self.tag_refs:
            return self.tag_refs[ref]
        if ref in self.snapshots:
            return ref
        files = dict(self.branches[ref]["committed"])
        h = hashlib.sha256()
        for p in sorted(files):
            h.update(p.encode() + self._digest(p, files[p]))
        cid = h.hexdigest()[:16]
        self.snapshots[cid] = files
        return cid

    def forget(self, old) -> None:
        """Esquece os caminhos para os quais `old(path)` é verdade, e as fotografias que nenhuma tag usa."""
        for b in self.branches.values():
            for key in ("committed", "staged"):
                b[key] = {p: d for p, d in b[key].items() if not old(p)}
        tagged = set(self.tag_refs.values())
        self.snapshots = {cid: {p: d for p, d in snap.items() if not old(p)}
                          for cid, snap in self.snapshots.items() if cid in tagged}
        self._md5 = {p: v for p, v in self._md5.items() if not old(p)}


def _dated(path: str) -> date | None:
    """A data `dt=AAAA-MM-DD` de um caminho, se tiver."""
    i = path.find("dt=")
    return date.fromisoformat(path[i + 3:i + 13]) if i >= 0 else None


def older_than(cutoffs: dict[str, date]):
    """Função `old(path)`: verdade se o caminho começa por um dos prefixos e é de antes da sua data de corte."""
    def old(path: str) -> bool:
        for prefix, cutoff in cutoffs.items():
            if path.startswith(prefix):
                d = _dated(path)
                return d is not None and d < cutoff
        return False
    return old


# --- 3. o envio para o lakeFS ----------------------------------------------------------------------------------------
class Publisher:
    """Leva para o lakeFS real o que mudou no `main` em memória (sem o bronze), um commit por dia, e cria as tags das
    releases novas no commit do `main` real. Com `lake=None` (dry-run) só conta."""

    def __init__(self, lake):
        self.lake = lake
        self.sent: dict[str, bytes] = {}       # caminho → o objeto bytes enviado (comparação por identidade, sem hash)
        self.tags: set[str] = set(t for t, _ in lake.tags(rel.PREFIX)) if lake else set()
        self.files = self.commits = 0

    def push(self, mem: MemLake, label: str, metadata: dict) -> int:
        changed = {p: d for p, d in mem.branches["main"]["committed"].items()
                   if not p.startswith("bronze/") and self.sent.get(p) is not d}
        if changed and self.lake is not None:
            branch = f"gen-{label}"
            self.lake.ensure_branch(branch, "main")
            for path, data in sorted(changed.items()):
                self.lake.upload(branch, path, data)
            self.lake.commit(branch, f"ml-history: {label}", {k: str(v) for k, v in metadata.items()})
            self.lake.merge(branch, "main", f"ml-history: {label}")
            self.lake.delete_branch(branch)
            self.commits += 1
        self.sent.update(changed)
        self.files += len(changed)
        for tag, _ in rel.releases(mem):           # cada release em memória vira uma tag no main real (já com o dia)
            if tag not in self.tags:
                if self.lake is not None:
                    self.lake.create_tag(tag, "main")
                self.tags.add(tag)
        return len(changed)

    def forget(self, old) -> None:
        self.sent = {p: d for p, d in self.sent.items() if not old(p)}


def _git_commit() -> str:
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=HERE, capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "."], cwd=HERE.parent.parent, capture_output=True,
                               text=True, check=True).stdout.strip()
        return head + ("+alterações por commitar" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "desconhecido"


# --- 4. a corrida ----------------------------------------------------------------------------------------------------
def generate(days: int = DAYS, seed: int = SEED, *, start: datetime = START, lake=None, tag: str | None = TAG) -> dict:
    """Gera `days` dias a partir de `start` e devolve o manifest (contagens, gates, verdade). Com `lake` (um
    `silver.lake.Lake` do repositório ml-history) envia; sem ele, fica tudo em memória (dry-run, testes)."""
    started = time.monotonic()
    schedule = plan_scenarios(seed, days)
    clock = FakeClock(start_time=start.timestamp())
    plant = Plant(DEVICES, clock, seed=seed, plan=load_plan("builtin"), trip_rate_per_day=TRIP_RATE_PER_DAY,
                  variable=True)

    truth: list[dict] = []
    activate = plant.engine.activate

    def recording(asset, kind, duration=None, params=None, start_in=0.0):
        """Guarda cada cenário, também as avarias aleatórias que o próprio modelo lança, com as horas em UTC."""
        scn = activate(asset, kind, duration, params, start_in)
        begin = start + timedelta(seconds=scn.start)
        ramp_or_window = scn.duration or 0.0
        hold = float((scn.params or {}).get("hold_s", 0)) if kind in ("drift", "wear") else 0.0
        truth.append({"asset": asset, "kind": kind, "start": begin.isoformat(),
                      "end": (begin + timedelta(seconds=ramp_or_window + hold)).isoformat() if scn.duration else None,
                      # drift: a falha começa no fim da rampa (a hora que o T1 tem de prever); wear: o desgaste é total
                      "ramp_end": (begin + timedelta(seconds=ramp_or_window)).isoformat()
                      if kind in ("drift", "wear") else None,
                      "params": dict(scn.params or {})})
        return scn

    plant.engine.activate = recording
    for e in schedule:
        recording(e["asset"], e["kind"], e["duration_s"], e["params"], start_in=e["start_s"])

    gateway = Gateway(plant, clock)
    gateway.poll()
    mem, pub = MemLake(), Publisher(lake)
    g2, g3, g3_rules, blocked, release_tags = Counter(), Counter(), Counter(), [], []
    code = _git_commit()

    for d in range(days + 1):                    # +1: o gold do último dia precisa da silver até D+1 01h
        day = (start + timedelta(days=d)).date()
        seconds = DAY if d < days else 2 * H
        for _ in range(int(seconds // POLL_S)):
            clock.advance(POLL_S)
            plant.step()
            gateway.poll()
        mem.load_bronze(bronze_files(gateway.events))
        gateway.seen = {e.event_id for e in gateway.events[-2000:]}   # chega para o fim do bloco; poupa memória
        gateway.events = []
        for h in range(int(seconds // H)):
            hour = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=h)
            try:
                result = run_hour(mem, hour)
                if not result.skipped:
                    g2[result.g2_status] += 1
            except (GateFailed, SilverError) as error:
                g2["fail"] += 1
                blocked.append(f"silver {hour:%Y-%m-%dT%H}: {error}")
        if d >= 1:
            gday = day - timedelta(days=1)
            try:
                result = run_day(mem, gday)
                g3[result.g3_status or "vazio"] += 1
                if result.g3_status == "warn":           # que regras avisaram (ex.: "G3-06/PUMP-01")
                    summary = json.loads(mem.read("main", f"_gates/g3/dt={gday.isoformat()}.json")).get("summary", "")
                    g3_rules.update({part.split(" ")[0] for part in summary.split("; ") if part.startswith("G3-")})
                r = rel.release_day(mem, gday, now=datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=2, minutes=40))
                release_tags.append(r.tag)
            except (GateFailed, SilverError, rel.ReleaseError) as error:
                g3["fail"] += 1
                blocked.append(f"gold {gday}: {error}")
        sent = pub.push(mem, day.isoformat(), {"generator": "tools/ml_history.py", "seed": seed, "day": day.isoformat(),
                                               "code": code})
        # a silver fica 3 dias: se faltar o gold de um dia, o seguinte procura o estado inicial nela (build._look_back)
        old = older_than({"bronze/": day, "silver/": day - timedelta(days=3), "_gates/g2/": day - timedelta(days=1),
                          "gold/": day - timedelta(days=8)})
        mem.forget(old)
        pub.forget(old)
        log.info("%s: %d ficheiros enviados; G2 %s; G3 %s; %.0f s", day, sent, dict(g2), dict(g3),
                 time.monotonic() - started)

    kinds = Counter(t["kind"] for t in truth)
    manifest = {
        "generator": "tools/ml_history.py", "adr": "ADR-027 (D1, passo 3)", "code": code, "seed": seed,
        "start": start.isoformat(), "days": days, "poll_s": POLL_S, "trip_rate_per_day": TRIP_RATE_PER_DAY,
        "events": dict(sorted(kinds.items())),
        "drift_faults": sum(1 for t in truth if t["kind"] == "drift"),
        "random_trips": sum(1 for t in truth if t["kind"] == "trip" and t["params"].get("random")),
        "gates": {"g2": dict(g2), "g3": dict(g3), "g3_warn_rules": dict(g3_rules.most_common()), "blocked": blocked},
        "releases": len(release_tags), "first_release": release_tags[0] if release_tags else None,
        "last_release": release_tags[-1] if release_tags else None,
        "files_sent": pub.files, "commits": pub.commits,
        "seconds": round(time.monotonic() - started),
        "provenance_note": "atestações e manifests citam commits do lake em memória; a proveniência é semente + código",
    }
    truth_bytes = json.dumps(truth, ensure_ascii=False, indent=1).encode()
    manifest["truth_sha256"] = hashlib.sha256(truth_bytes).hexdigest()
    if lake is not None:
        branch = "gen-truth"
        lake.ensure_branch(branch, "main")
        lake.upload(branch, "ml/truth/scenarios.json", truth_bytes)
        lake.upload(branch, "ml/history.json", json.dumps(manifest, ensure_ascii=False, indent=1).encode())
        lake.commit(branch, "ml-history: verdade e manifest", {"seed": str(seed), "code": code})
        lake.merge(branch, "main", "ml-history: verdade e manifest")
        lake.delete_branch(branch)
        if tag:
            lake.create_tag(tag, "main")
            manifest["tag"] = tag
    manifest["truth"] = truth
    return manifest


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--days", type=int, default=DAYS)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--tag", default=None)
    ap.add_argument("--dry-run", action="store_true", help="só em memória: não envia nada para o lakeFS")
    ap.add_argument("--holdout", action="store_true", help="o histórico de validação (semente 28, repositório ml-holdout)")
    args = ap.parse_args()
    repository = REPOSITORY
    if args.holdout:        # o histórico de validação; --seed/--tag dão um novo (um holdout só se abre uma vez)
        args.seed, args.tag = args.seed or HOLDOUT["seed"], args.tag or HOLDOUT["tag"]
        repository = HOLDOUT["repository"]
    args.seed, args.tag = args.seed if args.seed is not None else SEED, args.tag or TAG
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    for noisy in ("silver", "gold", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    lake = None
    if not args.dry_run:
        from silver.lake import Lake
        os.environ.setdefault("LAKEFS_REPOSITORY", repository)
        if os.environ["LAKEFS_REPOSITORY"] != repository:
            raise SystemExit(f"recuso escrever fora de {repository} (LAKEFS_REPOSITORY={os.environ['LAKEFS_REPOSITORY']})")
        lake = Lake.from_env()
    manifest = generate(args.days, args.seed, lake=lake, tag=args.tag)
    manifest.pop("truth")
    print(json.dumps(manifest, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
