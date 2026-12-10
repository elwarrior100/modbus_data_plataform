"""O índice dos ADRs (docs/adr/README.md) e os ficheiros não podem divergir (avaliação de 10-12, I3): cada ADR tem a
sua linha, cada linha aponta para um ficheiro que existe, e um ADR que o índice dá como decidido não pode dizer no seu
próprio cabeçalho que ainda está só "proposto"."""
import re
from pathlib import Path

ADR = Path(__file__).resolve().parents[2] / "docs" / "adr"
ROW = re.compile(r"^\| \[(\d{3})\]\(([^)]+)\) \| (.+?) \| (.+?) \|$")


def _index() -> dict[str, tuple[str, str]]:
    rows = {}
    for line in (ADR / "README.md").read_text().splitlines():
        m = ROW.match(line)
        if m:
            rows[m.group(1)] = (m.group(2), m.group(4))
    return rows


def _header_state(path: Path) -> str | None:
    m = re.search(r"^\*\*Estado:\*\*\s*(.+)$", path.read_text(), re.MULTILINE)
    return m.group(1).strip() if m else None


def test_every_adr_file_has_a_row_and_every_row_a_file():
    files = {p.name[:3]: p.name for p in ADR.glob("[0-9][0-9][0-9]-*.md")}
    index = _index()
    assert set(files) == set(index), f"só no disco: {set(files) - set(index)}; só no índice: {set(index) - set(files)}"
    for number, (link, _) in index.items():
        assert link == files[number], f"ADR-{number}: o índice aponta para {link}"


def test_a_decided_adr_does_not_say_proposed_in_its_own_header():
    for number, (link, state) in _index().items():
        final = state.split("→")[-1].strip().lower()
        header = _header_state(ADR / link)
        if header is None or "proposto" in final:
            continue
        assert not header.lower().startswith("proposto"), (
            f"ADR-{number}: o índice diz '{state}', o cabeçalho diz '{header[:60]}…'")
