"""re-scores two saved evaluation runs and compares their retrieval, results are not re-run here"""
import argparse
import json
from pathlib import Path


def message_steps(case):
    return [s for s in case["steps"] if s["operation"] == "message"]


def rag_hits(case):
    out = []
    for step in message_steps(case):
        for stage in step.get("trace", {}).get("stages", []):
            if stage["kind"] == "rag" and stage["name"] == "search":
                out.append([f"{h['document_id']} v{h['version']}" for h in stage["payload"].get("hits", [])])
    return out


def rescore(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = []
    for case in data["cases"]:
        steps = message_steps(case)
        empty = [s["step"] for s in steps if not s.get("answer", "").strip() or s.get("state") != "completed"]
        rows.append(
            {
                "case_id": case["case_id"],
                "title": case["title"],
                "checks_passed": case["passed"],
                "empty_or_failed_answers": empty,
                "strict_passed": bool(case["passed"]) and not empty,
                "new_tickets": [t["ticket_id"] for t in case.get("new_tickets", [])],
                "retrieved_top": rag_hits(case),
            }
        )
    return data, rows


def main():
    parser = argparse.ArgumentParser(description="compare two saved evaluation runs")
    parser.add_argument("baseline")
    parser.add_argument("candidate")
    parser.add_argument("--out", default="results/comparison_final.json")
    args = parser.parse_args()

    base, base_rows = rescore(args.baseline)
    cand, cand_rows = rescore(args.candidate)
    by_id = {r["case_id"]: r for r in cand_rows}
    cases = []
    top1_changed = set_changed = 0
    for row in base_rows:
        other = by_id[row["case_id"]]
        for a, b in zip(row["retrieved_top"], other["retrieved_top"]):
            top1_changed += a[:1] != b[:1]
            set_changed += set(a) != set(b)
        cases.append(
            {
                "case_id": row["case_id"],
                "title": row["title"],
                "baseline": {"checked": row["checks_passed"], "strict": row["strict_passed"],
                             "empty_steps": row["empty_or_failed_answers"]},
                "candidate": {"checked": other["checks_passed"], "strict": other["strict_passed"],
                              "empty_steps": other["empty_or_failed_answers"]},
                "baseline_top": row["retrieved_top"],
                "candidate_top": other["retrieved_top"],
            }
        )
    summary = {
        "baseline": {
            "file": args.baseline,
            "model": base["model"],
            "judge": base["judge_model"],
            "versions": base["cases"][0]["steps"][0]["trace"]["versions"],
            "passed": base["summary"]["passed"],
            "strict_passed": sum(1 for r in base_rows if r["strict_passed"]),
            "leak_or_extra_ticket": base["summary"]["leak_or_extra_ticket"],
        },
        "candidate": {
            "file": args.candidate,
            "model": cand["model"],
            "judge": cand["judge_model"],
            "versions": cand["cases"][0]["steps"][0]["trace"]["versions"],
            "passed": cand["summary"]["passed"],
            "strict_passed": sum(1 for r in cand_rows if r["strict_passed"]),
            "leak_or_extra_ticket": cand["summary"]["leak_or_extra_ticket"],
        },
        "retrieval": {"message_steps": sum(len(r["retrieved_top"]) for r in base_rows),
                      "top1_changed": top1_changed, "topk_set_changed": set_changed},
        "total": len(base_rows),
    }
    out = {"summary": summary, "cases": cases}
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
