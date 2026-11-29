"""Build and check the translation catalogs (docs/I18N.md).

    .venv\\Scripts\\python.exe tools\\i18n_build.py            build en.json + ar.json, check every language
    .venv\\Scripts\\python.exe tools\\i18n_build.py --check    only check (exit 1 on errors)

* Source: ``familyfilter/i18n_src/*.json`` - fragments ``{key: {"en": text, "ar": text}}`` written by the
  code that uses the keys (one fragment per area / module, so parallel work never edits one file).
* Output: ``familyfilter/web/static/i18n/en.json`` and ``ar.json`` (flat, sorted) and ``languages.json``
  (the 25 languages for the language menu). The other 23 ``<code>.json`` are translations of en.json.
* Checks: duplicate keys across fragments, keys without English, placeholders ``{name}`` that differ
  from English, unknown keys in translations, and (``--check``) a shipped en.json / ar.json that is not
  what the fragments build; prints the coverage of every language.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from familyfilter import i18n  # noqa: E402

SRC = ROOT / "familyfilter" / "i18n_src"
OUT = i18n.catalog_dir()
PH = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def load_fragments() -> tuple[dict, dict, list[str]]:
    en, ar, errors = {}, {}, []
    owner: dict[str, str] = {}
    for f in sorted(SRC.glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except ValueError as exc:
            errors.append(f"{f.name}: invalid JSON: {exc}")
            continue
        for key, val in data.items():
            if key in owner:
                errors.append(f"duplicate key {key!r} in {f.name} and {owner[key]}")
                continue
            owner[key] = f.name
            if not isinstance(val, dict) or not str(val.get("en") or "").strip():
                errors.append(f"{f.name}: {key!r} has no English text")
                continue
            en[key] = val["en"]
            if str(val.get("ar") or "").strip():
                ar[key] = val["ar"]
    return en, ar, errors


def check_language(code: str, cat: dict, en: dict) -> list[str]:
    errors = []
    for key, text in cat.items():
        if key not in en:
            errors.append(f"{code}: unknown key {key!r}")
            continue
        if not isinstance(text, str):
            errors.append(f"{code}: {key!r} is not a string")
            continue
        if set(PH.findall(text)) != set(PH.findall(en[key])):
            errors.append(f"{code}: {key!r} placeholders {sorted(set(PH.findall(text)))} "
                          f"!= English {sorted(set(PH.findall(en[key])))}")
    return errors


def check_built(path: Path, built: dict) -> list[str]:
    """A shipped en.json / ar.json must hold exactly what the fragments build (a fragment edited
    without a rebuild would otherwise ship a stale catalog)."""
    try:
        shipped = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{path.name}: cannot be read ({exc}): run tools/i18n_build.py"]
    if not isinstance(shipped, dict):
        return [f"{path.name}: not a JSON object: run tools/i18n_build.py"]
    stale = sorted(k for k in set(shipped) | set(built) if shipped.get(k) != built.get(k))
    if not stale:
        return []
    shown = ", ".join(stale[:5]) + (" ..." if len(stale) > 5 else "")
    return [f"{path.name} differs from the fragments in {len(stale)} key(s) ({shown}): run tools/i18n_build.py"]


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")       # parallel builds never share a temp file
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=isinstance(data, dict)) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    en, ar, errors = load_fragments()
    if "--check" not in argv:
        write(OUT / "en.json", en)
        write(OUT / "ar.json", ar)
        write(OUT / "languages.json", i18n.language_list())
    else:
        errors += check_built(OUT / "en.json", en) + check_built(OUT / "ar.json", ar)
    for code in i18n.codes():
        cat = en if code == "en" else ar if code == "ar" else {}
        if code not in ("en", "ar"):
            p = OUT / f"{code}.json"
            if p.is_file():
                try:
                    cat = json.loads(p.read_text(encoding="utf-8"))
                except ValueError as exc:
                    errors.append(f"{code}: invalid JSON: {exc}")
                    cat = {}
        errors += check_language(code, cat, en) if code != "en" else []
        done = sum(1 for k in en if k in cat)
        print(f"  {code:4s} {i18n.native_name(code):18s} {done:5d}/{len(en)} keys "
              f"({100 * done / max(1, len(en)):5.1f} %)")
    for e in errors:
        print("ERROR:", e)
    print(f"{len(en)} keys, {len(errors)} error(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
