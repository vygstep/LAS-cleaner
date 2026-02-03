import argparse
from pathlib import Path
import json
import sys
import csv


ENCODINGS = ["utf-8", "cp1251", "latin-1"]


def ensure_utf8_stdout() -> None:
    try:
        if sys.stdout and sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
            sys.stdout.reconfigure(encoding="utf-8")
        if sys.stderr and sys.stderr.encoding and sys.stderr.encoding.lower() != "utf-8":
            sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def iter_files(path: Path, recursive: bool) -> list[Path]:
    if path.is_file():
        return [path]
    if path.is_dir():
        if recursive:
            files = [p for p in path.rglob("*") if p.is_file() and p.suffix.lower() == ".las"]
        else:
            files = [p for p in path.iterdir() if p.is_file() and p.suffix.lower() == ".las"]
        return sorted(files)
    return []


def extract_curve_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    in_curve = False
    collected: list[str] = []
    for line in lines:
        if line.lstrip().startswith("~"):
            hdr = " ".join(line.strip().upper().split())
            if hdr.startswith("~CURVE"):
                in_curve = True
            else:
                if in_curve:
                    break
                in_curve = False
            continue
        if in_curve:
            collected.append(line)
    return "\n".join(collected)


def parse_curve_headers(text: str) -> list[str]:
    curve_text = extract_curve_text(text)
    headers: list[str] = []
    for ln in curve_text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        left = s.split(":", 1)[0].rstrip()
        if left:
            name = left.strip()
            if "." in name:
                name = name.split(".", 1)[0].strip()
            headers.append(name.rstrip(".").strip())
    return headers


def replace_ascii_section(text: str, new_ascii_lines: list[str]) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    out: list[str] = []
    in_ascii = False
    inserted = False
    for line in lines:
        if line.lstrip().startswith("~"):
            hdr = " ".join(line.strip().upper().split())
            if hdr.startswith("~ASCII") or hdr.startswith("~A"):
                if in_ascii and not inserted:
                    out.extend(new_ascii_lines)
                    inserted = True
                in_ascii = True
                out.append(line)
            else:
                if in_ascii and not inserted:
                    out.extend(new_ascii_lines)
                    inserted = True
                in_ascii = False
                out.append(line)
            continue
        if in_ascii:
            continue
        out.append(line)
    if in_ascii and not inserted:
        out.extend(new_ascii_lines)
    return "\n".join(out)


def count_cyrillic(s: str) -> int:
    return sum(1 for ch in s if ("А" <= ch <= "я") or ch in ("ё", "Ё"))


def detect_encoding(path: Path) -> str:
    raw = path.read_bytes()
    best = None
    for enc in ENCODINGS:
        text = raw.decode(enc, errors="replace")
        sample = extract_curve_text(text) or text[:1000]
        rep = text.count("\ufffd")
        cyr = count_cyrillic(sample)
        score = cyr * 10 - rep * 100
        cand = (score, -rep, enc)
        if best is None or cand > best:
            best = cand
    return best[2] if best else ENCODINGS[0]


def load_mapping(path: Path) -> dict[str, list[tuple[list[str], object]]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    specs: dict[str, list[tuple[list[str], object]]] = {}
    for key, pairs in data.items():
        col = str(key).strip()
        entries: list[tuple[list[str], object]] = []
        for pair in pairs:
            if not isinstance(pair, list) or len(pair) != 2:
                continue
            phrase = str(pair[0]).strip()
            if not phrase:
                continue
            tokens = [t.lower() for t in phrase.split() if t]
            if not tokens:
                continue
            entries.append((tokens, pair[1]))
        entries.sort(key=lambda x: -len(x[0]))
        specs[col] = entries
    return specs


def is_number(tok: str) -> bool:
    try:
        float(tok)
        return True
    except Exception:
        return False


class DataMapError(Exception):
    def __init__(self, message: str, line_no: int | None, line_text: str | None):
        super().__init__(message)
        self.line_no = line_no
        self.line_text = line_text


def parse_ascii_rows(
    text: str,
    headers: list[str],
    map_specs: dict[str, list[tuple[list[str], object]]],
    code_log: set[tuple[str, str, str, str]],
    well: str,
) -> list[list[object]]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    in_ascii = False
    rows: list[list[object]] = []
    for idx, line in enumerate(lines, start=1):
        if line.lstrip().startswith("~"):
            hdr = " ".join(line.strip().upper().split())
            if hdr.startswith("~ASCII") or hdr.startswith("~A"):
                in_ascii = True
            else:
                if in_ascii:
                    break
                in_ascii = False
            continue
        if not in_ascii:
            continue
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        pos = 0
        row: list[object] = []
        for col in headers:
            if pos >= len(parts):
                raise DataMapError("Not enough columns", idx, line)
            tok = parts[pos]
            if is_number(tok):
                row.append(tok)
                pos += 1
                continue
            spec = map_specs.get(col)
            if not spec:
                raise DataMapError(f"Non-numeric value in '{col}': {tok}", idx, line)
            matched = False
            for phrase_tokens, code in spec:
                n = len(phrase_tokens)
                if pos + n <= len(parts):
                    seq = [t.lower() for t in parts[pos : pos + n]]
                    if seq == phrase_tokens:
                        row.append(code)
                        orig = " ".join(parts[pos : pos + n])
                        code_log.add((well, col, orig, str(code)))
                        pos += n
                        matched = True
                        break
            if not matched:
                raise DataMapError(f"Unmapped value in '{col}': {tok}", idx, line)
        if pos < len(parts):
            raise DataMapError("Extra tokens in data line", idx, line)
        rows.append(row)
    if not rows:
        raise DataMapError("No data rows found in ~ASCII", None, None)
    return rows


def process_file(
    path: Path,
    out_dir: Path,
    map_specs: dict[str, list[tuple[list[str], object]]],
    coded_set: set[tuple[str, str, str, str]],
) -> None:
    enc = detect_encoding(path)
    text = path.read_text(encoding=enc, errors="replace")
    headers = parse_curve_headers(text)
    if not headers:
        raise DataMapError("No ~CURVE headers found", None, None)
    well = path.stem
    rows = parse_ascii_rows(text, headers, map_specs, coded_set, well)
    new_ascii = [" ".join(str(v) for v in row) for row in rows]
    new_text = replace_ascii_section(text, new_ascii)
    out_path = out_dir / f"{path.stem}.las"
    out_path.write_text(new_text, encoding="utf-8")
    print(f"OK: {path.name} -> {out_path.name} (in={enc}, out=utf-8, rows={len(rows)}, cols={len(headers)})")


def write_summary(out_dir: Path, coded_set: set[tuple[str, str, str, str]]) -> None:
    out_path = out_dir / "coded_data.csv"
    with out_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["well", "curve_name", "value", "code"])
        for well, curve, value, code in sorted(coded_set):
            w.writerow([well, curve, value, code])


def main() -> int:
    ensure_utf8_stdout()
    ap = argparse.ArgumentParser()
    ap.add_argument("path", nargs="?", default="input", help="LAS file or directory (default: input)")
    ap.add_argument("--recursive", action="store_true", help="Search subfolders")
    ap.add_argument("--out", default="output", help="Output directory (default: output)")
    ap.add_argument("--map", default="mapping/non_numeric_to_code.json", help="JSON mapping file")
    args = ap.parse_args()

    path = Path(args.path)
    files = iter_files(path, args.recursive)
    if not files:
        print(f"No LAS files found at: {path}", file=sys.stderr)
        return 1

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    map_path = Path(args.map)
    if not map_path.exists():
        print(f"Mapping file not found: {map_path}", file=sys.stderr)
        return 1
    map_specs = load_mapping(map_path)

    summary_path = out_dir / "coded_data.csv"
    if summary_path.exists():
        summary_path.unlink()

    coded_set: set[tuple[str, str, str, str]] = set()
    for p in files:
        try:
            process_file(p, out_dir, map_specs, coded_set)
        except DataMapError as e:
            line_info = f" line={e.line_no}" if e.line_no else " line=unknown"
            print(f"ERROR: {p.name}:{line_info}: {e}", file=sys.stderr)
            enc = detect_encoding(p)
            text = p.read_text(encoding=enc, errors="replace")
            headers = parse_curve_headers(text)
            if headers:
                print("HEADERS:", file=sys.stderr)
                for h in headers:
                    print(f"- {h}", file=sys.stderr)
            if e.line_text:
                print("BAD_LINE:", file=sys.stderr)
                print(e.line_text, file=sys.stderr)
            write_summary(out_dir, coded_set)
            return 1
        except Exception as e:
            print(f"ERROR: {p.name}: {e}", file=sys.stderr)
            write_summary(out_dir, coded_set)
            return 1

    write_summary(out_dir, coded_set)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

