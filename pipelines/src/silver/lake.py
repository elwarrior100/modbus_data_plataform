"""As operações no lakeFS de que o pipeline precisa. Cada uma trata o "já está feito" como sucesso."""
import json
import os
import warnings
from datetime import datetime, timezone

import lakefs
from lakefs.exceptions import BadRequestException, NotFoundException

warnings.filterwarnings("ignore", category=lakefs.LakeFSDeprecationWarning)

# "Não existe" (um objeto, um ref): o SDK do lakeFS levanta NotFoundException (ObjectNotFoundException é uma subclasse);
# o lakeFS em memória dos testes (tests/fake_lake.py) levanta KeyError. Qualquer outro erro (rede, 401, 500) NÃO é
# "não existe" e tem de rebentar, em vez de ser tratado como "ainda não há" (M10).
MISSING = (NotFoundException, KeyError)


def _nothing_to_do(error: BadRequestException) -> bool:
    """O "nada para commitar/juntar" do lakeFS é um 400 sem código próprio: o SDK não tem uma exceção para ele, por isso
    a única forma de o distinguir de outro 400 é a mensagem. Só se olha para ela num BadRequestException (M10)."""
    text = str(error).lower()
    return "no changes" in text or "nothing to" in text


def fresh_branch(lake, name: str, source: str, *, gate_path: str, now: datetime | None = None) -> str | None:
    """Cria `name` a partir do commit ATUAL de `source`, mesmo que já exista um branch com esse nome (I1).

    Um branch de trabalho que ficou de uma corrida anterior tem a base antiga: juntá-lo agora era um merge a 3 vias sobre
    uma base velha, avaliado com os `_lakefs_actions/` (hooks) que lá estavam. Por isso nunca se reutiliza:
    - se o gate desse branch falhou (`gate_path` diz "fail"), é a prova do "não": guarda-se com outro nome,
      `autopsy-<name>-<AAAAMMDDTHHMMSSZ>` (o lakeFS não renomeia: cria-se o novo a partir da ponta do antigo e apaga-se
      o antigo; só o que estava commitado passa, e o gate falhado está commitado). O nome usa `-` e não `/` porque o
      lakeFS só aceita letras, dígitos, `_` e `-` num branch;
    - se não (a corrida morreu a meio), o que lá está é trabalho por acabar que a corrida refaz do zero: apaga-se.
    Devolve o nome do branch de autópsia, ou None se não havia nada a guardar."""
    autopsy = None
    if name in lake.branch_names():
        try:
            failed = json.loads(lake.read(name, gate_path)).get("status") == "fail"
        except MISSING:                      # a corrida morreu antes do gate: não há prova a guardar
            failed = False
        if failed:
            stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            autopsy, n = f"autopsy-{name}-{stamp}", 1
            existing = set(lake.branch_names())
            while autopsy in existing:       # duas autópsias no mesmo segundo (só em testes, na prática)
                n += 1
                autopsy = f"autopsy-{name}-{stamp}-{n}"
            lake.ensure_branch(autopsy, name)
        lake.delete_branch(name)
    lake.ensure_branch(name, source)
    return autopsy


class Lake:
    def __init__(self, endpoint: str, access_key: str, secret_key: str, repository: str):
        self.client = lakefs.Client(host=endpoint, username=access_key, password=secret_key)
        self.repo = lakefs.Repository(repository, client=self.client)

    @classmethod
    def from_env(cls) -> "Lake":
        return cls(os.environ["LAKEFS_ENDPOINT"], os.environ["LAKEFS_ACCESS_KEY_ID"],
                   os.environ["LAKEFS_SECRET_ACCESS_KEY"], os.environ.get("LAKEFS_REPOSITORY", "industrial-lake"))

    def ensure_branch(self, name: str, source: str = "main") -> None:
        self.repo.branch(name).create(source_reference=source, exist_ok=True)

    def resolve(self, ref: str) -> str:
        """O ID do commit para onde `ref` (branch, tag ou commit) aponta agora. Um branch avança; um ID de commit não:
        ler tudo de um ID fixo garante que se lê uma só versão do lake, e o ID fica como prova (ADR-019, D8)."""
        return self.repo.ref(ref).get_commit().id

    def list(self, ref: str, prefix: str) -> list[str]:
        return sorted(o.path for o in self.repo.ref(ref).objects(prefix=prefix))

    def checksums(self, ref: str, prefix: str) -> "dict[str, str]":
        """Caminho → checksum de cada objeto abaixo de `prefix`, numa só listagem (sem ler nem fazer stat a cada um)."""
        return {o.path: o.checksum for o in self.repo.ref(ref).objects(prefix=prefix)}

    def branch_names(self) -> "list[str]":
        return sorted(b.id for b in self.repo.branches())

    def partitions(self, ref: str, prefix: str) -> "list[str]":
        """Os "diretórios" logo abaixo de `prefix` (ex.: bronze/dt=2026-11-14/), sem listar os ficheiros."""
        return sorted(o.path for o in self.repo.ref(ref).objects(prefix=prefix, delimiter="/")
                      if o.path.endswith("/"))

    def delete(self, branch: str, paths: "list[str]") -> None:
        """Apaga (no branch, por commitar) estes objetos, aos 1000 de cada vez (o limite da API)."""
        b = self.repo.branch(branch)
        for i in range(0, len(paths), 1000):
            b.delete_objects(paths[i:i + 1000])

    def read(self, ref: str, path: str) -> bytes:
        return self.repo.ref(ref).object(path).reader(mode="rb").read()

    def upload(self, branch: str, path: str, data: bytes) -> None:
        self.repo.branch(branch).object(path).upload(data=data, mode="wb")

    def checksum(self, ref: str, path: str) -> str:
        """O checksum que o lakeFS guarda para o objeto (é o que os hooks do G2 e do G3 comparam). `ref` pode ser um
        branch ou um ID de commit (o gold lê os checksums da silver do commit fixo que leu)."""
        return self.repo.ref(ref).object(path).stat().checksum

    def commit(self, branch: str, message: str, metadata: dict[str, str]) -> bool:
        """False se não havia nada para commitar (já estava feito)."""
        try:
            self.repo.branch(branch).commit(message=message, metadata=metadata)
            return True
        except BadRequestException as error:
            if _nothing_to_do(error):
                return False
            raise

    def merge(self, branch: str, into: str, message: str) -> bool:
        """False se não havia nada para juntar (já estava feito)."""
        return self.merge_commit(branch, into, message) is not None

    def merge_commit(self, branch: str, into: str, message: str) -> str | None:
        """Como `merge`, mas devolve o ID do commit de merge (None se não havia nada para juntar). Quem precisa do commit
        exato que o merge criou (a tag de uma release, I6/M6) usa isto: `resolve(into)` depois do merge pode já ser
        outro commit, se alguém juntou outra coisa entretanto."""
        try:
            return self.repo.branch(branch).merge_into(self.repo.branch(into), message=message)
        except BadRequestException as error:
            if _nothing_to_do(error):
                return None
            raise

    def delete_branch(self, name: str) -> None:
        self.repo.branch(name).delete()

    def create_tag(self, name: str, ref: str) -> None:
        """Cria a tag `name` no commit de `ref`. Se já existir no mesmo commit, é como se a tivesse criado agora
        (idempotente); noutro commit, é um erro (uma tag não se move). O hook pre-create-tag pode recusar (412)."""
        commit = self.resolve(ref)
        existing = {t.id: t.get_commit().id for t in self.repo.tags()}
        if name in existing:
            if existing[name] != commit:
                raise ValueError(f"a tag {name} já existe noutro commit ({existing[name][:12]})")
            return
        self.repo.tag(name).create(commit)

    def tags(self, prefix: str = "") -> "list[tuple[str, str]]":
        """(nome, commit) das tags que começam por `prefix`, por nome."""
        return sorted((t.id, t.get_commit().id) for t in self.repo.tags() if t.id.startswith(prefix))

    def branch_infos(self) -> "list[tuple[str, str, float]]":
        """(nome, commit da ponta, data do commit em segundos) de cada branch."""
        out = []
        for b in self.repo.branches():
            commit = b.get_commit()
            out.append((b.id, commit.id, float(commit.creation_date)))
        return out

    def commits_since(self, ref: str, since: float, limit: int = 5000):
        """Os commits de `ref` (incluindo os dos branches juntados) criados depois de `since`, do mais novo para trás.
        Para a auditoria (silver/audit.py): id, data, metadados, pais e mensagem."""
        for c in self.repo.ref(ref).log(max_amount=limit):
            if float(c.creation_date) < since:
                continue                        # o log vem por data, mas os commits de branches podem vir intercalados
            yield {"id": c.id, "created": float(c.creation_date), "metadata": dict(c.metadata or {}),
                   "parents": list(c.parents or []), "message": c.message}

    def changed_paths(self, parent: str, commit: str) -> "list[tuple[str, str]]":
        """(tipo, caminho) do que mudou de `parent` para `commit` (added/removed/changed)."""
        return [(d.type, d.path) for d in self.repo.ref(parent).diff(other_ref=commit)]

    def history_ids(self, ref: str = "main", limit: int = 20000) -> set[str]:
        """Os commits que fazem parte da história de `ref` (inclui os dos branches já juntados)."""
        return {c.id for c in self.repo.ref(ref).log(max_amount=limit)}
