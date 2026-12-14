"""Panel gene list: a plain-text config file that is easy to extend."""

import re
from pathlib import Path

PANEL_PATH = Path(__file__).with_name("panel_genes.txt")
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9_.-]*")


def parse_panel(text):
    """Symbols in file order: '#' comments and blank lines ignored, duplicates dropped."""
    genes = []
    for number, line in enumerate(text.splitlines(), 1):
        symbol = line.split("#", 1)[0].strip().upper()
        if not symbol:
            continue
        if not SYMBOL.fullmatch(symbol):
            raise ValueError(f"Invalid panel gene on line {number}: {line!r}")
        if symbol not in genes:
            genes.append(symbol)
    if not genes:
        raise ValueError("Panel gene list is empty")
    return genes


def load_panel(path=PANEL_PATH):
    return parse_panel(Path(path).read_text())
