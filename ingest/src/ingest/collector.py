"""O collector: subscreve o gateway OPC UA e põe cada alteração no spool, sem perder nem repetir."""
import asyncio
import json
import logging
from datetime import datetime, timezone

from asyncua import Client, ua
from asyncua.common.subscription import OverflowPolicy

from .envelope import Event, to_us
from .spool import Spool

log = logging.getLogger("ingest.collector")
NAMESPACE_URI = "urn:industrial-lake:ot"
SOURCE = "ot-gateway"


def encode_value(value) -> str | None:
    """O valor tal como veio, em JSON. Os instantes viajam como texto ISO 8601."""
    if value is None:
        return None
    if isinstance(value, datetime):
        value = value.astimezone(timezone.utc).isoformat()
    return json.dumps(value)


def to_event(node_id: str, data_value: ua.DataValue, ingest_us: int, source: str = SOURCE) -> Event:
    status = data_value.StatusCode.value
    bad = data_value.StatusCode.is_bad()
    raw = None if bad or data_value.Value is None else encode_value(data_value.Value.Value)
    return Event.build(source, node_id, raw, status, to_us(data_value.SourceTimestamp),
                       to_us(data_value.ServerTimestamp), ingest_us)


class _Handler:
    """Chamado pelo asyncua a cada alteração. Só põe a amostra na fila do collector; quem a escreve é o flusher."""

    def __init__(self, queue: "_Queue", source: str, clock):
        self.queue, self.source, self.clock = queue, source, clock

    def datachange_notification(self, node, val, data):
        self.queue.put(to_event(node.nodeid.to_string(), data.monitored_item.Value, to_us(self.clock()), self.source))


# Teto da fila em memória: ~3 h de amostras (~12 por segundo, ~0,8 KB cada: ~110 MB, dentro dos 256 MiB do contentor).
# Auditoria de 2026-11-17: sem teto, um Postgres em baixo ~5 h levava a um OOM e perdia-se TUDO o que estava na fila.
MAX_WAITING = 150_000


class _Queue:
    """Amostras ainda não gravadas. Se o spool falhar (rede, reinício do Postgres), ficam aqui em memória
    e tenta-se outra vez; só saem da fila depois de gravadas. Com a fila cheia, as amostras NOVAS são descartadas
    (contadas e avisadas no log): perde-se o fim da falha, não o que já estava guardado. O G2 vê o buraco."""

    def __init__(self, spool: Spool, retry_s: float = 1.0, max_waiting: int = MAX_WAITING):
        self.spool, self.retry_s, self.max_waiting = spool, retry_s, max_waiting
        self._items: list[Event] = []
        self._wake = asyncio.Event()
        self.dropped = 0

    def put(self, event: Event) -> None:
        if len(self._items) >= self.max_waiting:
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 10_000 == 0:
                log.error("fila cheia (%d amostras à espera do spool): %d amostras novas descartadas até agora",
                          len(self._items), self.dropped)
            return
        self._items.append(event)
        self._wake.set()

    @property
    def waiting(self) -> int:
        return len(self._items)

    async def flush_forever(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            batch = list(self._items)
            try:
                await asyncio.to_thread(self.spool.add, batch)          # fora do ciclo de eventos: pode bloquear na rede
                del self._items[:len(batch)]                             # só agora é que saem da fila
            except Exception as error:
                log.warning("spool indisponível (%s): %d amostras ficam em memória; nova tentativa em %.0fs",
                            type(error).__name__, len(self._items), self.retry_s)
                await asyncio.sleep(self.retry_s)
                self._wake.set()


# Os sinais publicados só quando mudam (o enum `state`, o `alarm` e o `Connected`): o último valor pode ter horas ou dias.
# Uma hora sem nenhuma amostra deles fica sem estado conhecido no gold ("sem dados" o tempo todo) se a hora que trazia a
# mudança não chegou à silver: foi o que aconteceu depois de uma paragem longa (17-12): a primeira hora, incompleta, foi
# recusada pelo G2 e levou com ela a única amostra do estado; as horas seguintes ficaram "sem dados" e o ML sem previsões.
FLAG_SUFFIXES = (".state", ".alarm", ".Connected")


def snapshot_event(node_id: str, data_value: ua.DataValue, now: datetime, source: str = SOURCE) -> Event:
    """Uma leitura do valor EM VIGOR, com o instante em que foi lida: "às 10:05:00 o estado era RUN" é uma observação
    verdadeira. Não se usa o SourceTimestamp da leitura: esse é o da última mudança (horas atrás) e a amostra cairia numa
    hora antiga do bronze, já fechada. As mudanças contam-se pelas transições (gold: lag), por isso repetir o mesmo valor
    não cria avarias nem alarmes."""
    value = ua.DataValue(data_value.Value, data_value.StatusCode, now, now)
    return to_event(node_id, value, to_us(now), source)


class Collector:
    def __init__(self, url: str, spool: Spool, *, source: str = SOURCE, period_ms: float = 500,
                 heartbeat_s: float = 2.0, backoff_max_s: float = 30.0, clock=None, snapshot_s: float | None = None):
        self.url, self.spool, self.source = url, spool, source
        # snapshot_s: de quanto em quanto tempo (alinhado ao relógio: :00, :05, ...) se lê e grava o valor em vigor dos
        # sinais de FLAG_SUFFIXES. Assim cada hora começa com o estado conhecido. None: desligado (os testes antigos).
        self.snapshot_s = snapshot_s
        self.period_ms, self.heartbeat_s, self.backoff_max_s = period_ms, heartbeat_s, backoff_max_s
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.connected = asyncio.Event()
        self.sessions = 0
        self.queue = _Queue(spool)

    async def run(self) -> None:
        """Liga-se, subscreve e vigia a ligação. Se cair, espera cada vez mais tempo (1 s, 2 s, 4 s...
        até ao máximo) e volta a tentar, para sempre."""
        flusher = asyncio.create_task(self.queue.flush_forever())
        delay = 1.0
        try:
            while True:
                try:
                    await self._session()
                    delay = 1.0
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    log.warning("sessão OPC UA terminou (%s: %s); nova tentativa em %.0fs", type(error).__name__, error, delay)
                self.connected.clear()
                await asyncio.sleep(delay)
                delay = min(delay * 2, self.backoff_max_s)
        finally:
            flusher.cancel()

    async def _session(self) -> None:
        client = Client(self.url, timeout=5)
        async with client:
            ns = await client.get_namespace_index(NAMESPACE_URI)
            plant = await client.nodes.objects.get_child(f"{ns}:Plant")
            variables = []
            for asset in await plant.get_children():
                variables += await asset.get_children(nodeclassmask=ua.NodeClass.Variable)
            subscription = await client.create_subscription(
                self.period_ms, _Handler(self.queue, self.source, self.clock), queue_maxsize=100_000, overflow=OverflowPolicy.DISCONNECT)
            await subscription.subscribe_data_change(variables, queuesize=50, sampling_interval=0)
            self.sessions += 1
            self.connected.set()
            log.info("ligado a %s: %d variáveis subscritas", self.url, len(variables))
            state = client.get_node(ua.NodeId(ua.ObjectIds.Server_ServerStatus_State))
            flags = [v for v in variables if v.nodeid.to_string().endswith(FLAG_SUFFIXES)]
            next_snapshot = self._now_s() if self.snapshot_s else None      # um logo ao ligar, depois alinhados
            while True:                      # batimento: se o servidor desaparecer, isto falha e reconectamos
                if next_snapshot is not None and self._now_s() >= next_snapshot:
                    await self._snapshot(client, flags)
                    next_snapshot = (self._now_s() // self.snapshot_s + 1) * self.snapshot_s
                await asyncio.sleep(self.heartbeat_s)
                await state.read_value()

    def _now_s(self) -> float:
        return self.clock().timestamp()

    async def _snapshot(self, client, flags) -> None:
        if not flags:
            return
        values = await client.read_attributes(flags, ua.AttributeIds.Value)
        now = self.clock()
        for node, value in zip(flags, values):
            self.queue.put(snapshot_event(node.nodeid.to_string(), value, now, self.source))
