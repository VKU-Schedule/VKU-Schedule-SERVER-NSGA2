"""So sánh 2 backend của ScheduleParser (transformers vs llama.cpp GGUF) trên bộ câu gold.

Mỗi backend chạy trong một process riêng (đo RAM lớn nhất cho đúng), cùng code parser của server, trên CPU:
    python -m research.text_model.compare_backends --gold PATH/gold_v2.json [--limit N] [--threads 4]
gold_v2.json: kaggle_dataset/gold_v2/ của repo VKU-Schedule-TRAIN-MODEL (private, không chép vào đây).
Cần: torch + transformers (backend transformers) và llama-cpp-python (backend llama_cpp), ngoài requirements-dev.
In ra bảng Markdown: câu ra giống hệt từng ký tự, ok sau repair(), khớp gold (set-exact), giây/câu, RAM.
"""
import argparse
import json
import platform
import resource
import subprocess
import sys
import tempfile
import time

DEFAULTS = {
    "transformers": "conanWinner/vku-schedule-qwen3-0.6b",
    "llama_cpp": "conanWinner/vku-schedule-qwen3-0.6b-GGUF",
}


def _canon(doc):
    """So khớp không xét thứ tự constraints / unsupported (strict set-exact của evaluate_gold.py)."""
    if not isinstance(doc, dict):
        return None
    return (doc.get("version"),
            sorted(json.dumps(c, ensure_ascii=False, sort_keys=True) for c in doc.get("constraints") or []),
            sorted(doc.get("unsupported") or []))


def _peak_rss_mb():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / 2**20 if platform.system() == "Darwin" else rss / 2**10  # macOS: byte, Linux: KB


def run_one(args):
    if args.backend == "transformers" and args.threads:
        import torch
        torch.set_num_threads(args.threads)
    from app.text.llm.parser import ScheduleParser

    started = time.monotonic()
    parser = ScheduleParser(args.model, backend=args.backend, device="cpu", n_threads=args.threads).load()
    load_s = time.monotonic() - started
    gold = json.load(open(args.gold, encoding="utf-8"))[: args.limit]
    rows = []
    for item in gold:
        result = parser.parse(item["text"])
        rows.append({"id": item["id"], "split": item.get("split"), "raw": result["raw"], "ok": result["ok"],
                     "gold": _canon(result["doc"]) == _canon(item["json"]), "seconds": result["seconds"]})
    json.dump({"backend": args.backend, "model": parser.model_id, "file": parser.model_file,
               "threads": parser.n_threads, "load_s": load_s, "peak_rss_mb": _peak_rss_mb(), "rows": rows},
              open(args.out, "w", encoding="utf-8"), ensure_ascii=False)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gold", required=True)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--threads", type=int)
    ap.add_argument("--transformers-model", default=DEFAULTS["transformers"])
    ap.add_argument("--gguf-model", default=DEFAULTS["llama_cpp"])
    ap.add_argument("--save", help="ghi kết quả từng câu của cả 2 backend (JSON)")
    ap.add_argument("--backend", help=argparse.SUPPRESS)
    ap.add_argument("--model", help=argparse.SUPPRESS)
    ap.add_argument("--out", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.backend:
        return run_one(args)

    runs = {}
    for backend, model in (("transformers", args.transformers_model), ("llama_cpp", args.gguf_model)):
        with tempfile.NamedTemporaryFile(suffix=".json") as tmp:
            cmd = [sys.executable, "-m", "research.text_model.compare_backends", "--gold", args.gold,
                   "--backend", backend, "--model", model, "--out", tmp.name]
            cmd += ["--limit", str(args.limit)] if args.limit else []
            cmd += ["--threads", str(args.threads)] if args.threads else []
            print(f"... {backend}: {model}", file=sys.stderr, flush=True)
            subprocess.run(cmd, check=True)
            runs[backend] = json.load(open(tmp.name, encoding="utf-8"))
    if args.save:
        json.dump(runs, open(args.save, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    tf, gg = runs["transformers"]["rows"], runs["llama_cpp"]["rows"]
    n = len(tf)
    same = sum(a["raw"] == b["raw"] for a, b in zip(tf, gg))
    print(f"\nCPU: {platform.machine()} {platform.processor() or ''}, {n} câu gold, threads={runs['llama_cpp']['threads']}\n")
    print("| | transformers (fp16 → fp32 CPU) | llama.cpp (GGUF Q8_0) |")
    print("|---|---:|---:|")
    for label, key in (("ok sau repair()", "ok"), ("khớp gold (set-exact)", "gold")):
        print(f"| {label} | {sum(r[key] for r in tf)}/{n} | {sum(r[key] for r in gg)}/{n} |")
    for split in sorted({r["split"] for r in tf if r["split"]}):
        a = [r for r in tf if r["split"] == split]
        b = [r for r in gg if r["split"] == split]
        print(f"| khớp gold, {split} | {sum(r['gold'] for r in a)}/{len(a)} | {sum(r['gold'] for r in b)}/{len(b)} |")
    mean = lambda rows: sum(r["seconds"] for r in rows) / len(rows)  # noqa: E731
    print(f"| giây/câu (trung bình) | {mean(tf):.2f} | {mean(gg):.2f} |")
    print(f"| giây/câu (lớn nhất) | {max(r['seconds'] for r in tf):.2f} | {max(r['seconds'] for r in gg):.2f} |")
    print(f"| nạp model (s) | {runs['transformers']['load_s']:.1f} | {runs['llama_cpp']['load_s']:.1f} |")
    print(f"| RAM lớn nhất (MB) | {runs['transformers']['peak_rss_mb']:.0f} | {runs['llama_cpp']['peak_rss_mb']:.0f} |")
    print(f"\nRaw giống hệt từng ký tự: {same}/{n}")
    for a, b in zip(tf, gg):
        if a["raw"] != b["raw"]:
            print(f"- {a['id']}: ok {a['ok']}→{b['ok']}, gold {a['gold']}→{b['gold']}")


if __name__ == "__main__":
    main()
