"""Translate Apple's Intel libraries with the adapted Rosetta. Pectin's adapt.py does the work."""
from pathlib import Path
import shutil

import adapt

here = Path(__file__).resolve().parent
target = here / "translations"
if target.exists():
    raise SystemExit("Der Ordner translations ist schon da. Zum Wiederholen vorher löschen")
print("Übersetze die Intel-Bibliotheken. Das kann auf dem Pi lange dauern.", flush=True)
adapt.translate(here / "dyld", Path("/"), here / "usr", target)
shutil.copy(here / "translator.sha256", target)
print(f"Fertig. Den Ordner {target} nach data/ auf dem Builder kopieren.")
