"""The results of every model that finished, as one table: summary.py RESULTS_FOLDER"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETUPS = (("dense", "dense"), ("french", "+ BM25 French"), ("english", "+ BM25 English"))


def main():
    found = {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in Path(sys.argv[1]).rglob("*.json")}
    models = [entry["model"] for entry in json.loads((HERE / "models.json").read_text(encoding="utf-8"))]
    rows, missing = [], []
    for model in models:
        results = found.get(model.replace("/", "__"))
        if results is None:
            missing.append(model)
            continue
        for key, label in SETUPS:
            record = results[key]
            rows.append((record["means"], model, label, record["gate"]["passes"]))
    buckets = list(rows[0][0]) if rows else []
    rows.sort(key=lambda row: -row[0]["all"])
    print(f"## recall@10, {len(models) - len(missing)} models of {len(models)}\n")
    if rows:
        print("| Model | Setup | " + " | ".join(buckets) + " | Gate |")
        print("|---|---|" + "---:|" * len(buckets) + "---|")
    for means, model, label, passes in rows:
        print(f"| {model} | {label} | " + " | ".join(f"{means[b]:.3f}" for b in buckets) + f" | {'yes' if passes else 'no'} |")
    if missing:
        print("\nNo result: " + ", ".join(missing))


if __name__ == "__main__":
    main()
