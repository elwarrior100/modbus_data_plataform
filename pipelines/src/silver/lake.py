"""As operações no lakeFS de que o pipeline precisa. Cada uma trata o "já está feito" como sucesso."""
import os
import warnings

import lakefs
from lakefs.exceptions import BadRequestException

warnings.filterwarnings("ignore", category=lakefs.LakeFSDeprecationWarning)


def _nothing_to_do(error: Exception) -> bool:
    text = str(error).lower()
    return "no changes" in text or "nothing to" in text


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
        try:
            self.repo.branch(branch).merge_into(self.repo.branch(into), message=message)
            return True
        except BadRequestException as error:
            if _nothing_to_do(error):
                return False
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

    def history_ids(self, ref: str = "main", limit: int = 20000) -> set[str]:
        """Os commits que fazem parte da história de `ref` (inclui os dos branches já juntados)."""
        return {c.id for c in self.repo.ref(ref).log(max_amount=limit)}
