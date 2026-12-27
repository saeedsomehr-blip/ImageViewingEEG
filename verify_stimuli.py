"""Check the local stimulus set before running the task."""
import csv
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    with (ROOT / "analysis/aoi_image_crosswalk.csv").open(encoding="utf-8-sig", newline="") as stream:
        expected = {row["task_image"]: row["sha256"] for row in csv.DictReader(stream)}
    actual = {p.relative_to(ROOT).as_posix() for section in ("S01", "S02", "S03")
              for p in (ROOT / section).glob("*") if p.is_file()}
    errors = sorted(actual.symmetric_difference(expected))
    for name in sorted(actual.intersection(expected)):
        if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != expected[name]:
            errors.append(name)
    if errors:
        raise SystemExit("Missing, unexpected or modified files\n" + "\n".join(errors))
    print(f"Verified {len(expected)} stimulus files.")


if __name__ == "__main__":
    main()
