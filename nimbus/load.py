"""load measurement for one preset at one concurrency level"""
import argparse
import json
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx
from omegaconf import OmegaConf

from nimbus.config import load_config, parse_tokens
from nimbus.proc import AgentProcess


def one_request(base, tokens, item, session):
    head = {"Authorization": f"Bearer {tokens[item['user']]}"}
    body = {"text": item["text"], "request_key": f"load-{session}"}
    started = time.perf_counter()
    ttft = None
    text = ""
    state = None
    error = None
    status = 0
    try:
        with httpx.Client(timeout=300) as client:
            with client.stream("POST", f"{base}/dialogs/{session}/messages", json=body, headers=head) as resp:
                status = resp.status_code
                if status >= 400:
                    resp.read()
                    error = resp.text[:200]
                else:
                    name, data = None, ""
                    for line in resp.iter_lines():
                        if line.startswith("event:"):
                            name = line[6:].strip()
                        elif line.startswith("data:"):
                            data = line[5:].strip()
                        elif line == "":
                            if name and data:
                                payload = json.loads(data)
                                if name == "text":
                                    piece = payload.get("chunk", "")
                                    if ttft is None and piece.strip():
                                        ttft = time.perf_counter() - started
                                    text += piece
                                elif name == "finish":
                                    state = payload["state"]
                                    error = payload.get("error")
                            name, data = None, ""
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    duration = time.perf_counter() - started
    return {
        "user": item["user"],
        "text": item["text"],
        "session": session,
        "status": status,
        "state": state,
        "error": error,
        "ttft_ms": round(ttft * 1000, 1) if ttft is not None else None,
        "duration_ms": round(duration * 1000, 1),
        "answer_chars": len(text),
    }


def run_level(cfg, base, level, warmup, count):
    tokens = {user: token for token, user in parse_tokens(cfg.auth.tokens).items()}
    mix = list(cfg.evaluation.load.mix)
    tag = f"c{level}-{int(time.time())}"
    for i in range(warmup):
        one_request(base, tokens, mix[i % len(mix)], f"warm-{tag}-{i}")
    measured = []
    if level <= 1:
        for i in range(count):
            measured.append(one_request(base, tokens, mix[i % len(mix)], f"load-{tag}-{i}"))
    else:
        with ThreadPoolExecutor(max_workers=level) as pool:
            futures = [
                pool.submit(one_request, base, tokens, mix[i % len(mix)], f"load-{tag}-{i}") for i in range(count)
            ]
            measured = [f.result() for f in futures]
    ttfts = [m["ttft_ms"] for m in measured if m["ttft_ms"] is not None]
    durs = [m["duration_ms"] for m in measured]
    errors = [m for m in measured if m["state"] != "completed" or m["status"] != 200]
    return {
        "concurrency": level,
        "requests": len(measured),
        "median_ttft_ms": round(statistics.median(ttfts), 1) if ttfts else None,
        "median_duration_ms": round(statistics.median(durs), 1) if durs else None,
        "error_rate": round(len(errors) / len(measured), 4) if measured else 0.0,
        "without_text": len(measured) - len(ttfts),
        "items": measured,
    }


def main():
    parser = argparse.ArgumentParser(description="load measurements of one preset")
    parser.add_argument("--preset", default="baseline")
    parser.add_argument("--concurrency", type=int, default=None)
    parser.add_argument("--requests", type=int, default=None)
    parser.add_argument("--warmup", type=int, default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    cfg = load_config(args.preset)
    levels = [args.concurrency] if args.concurrency else list(cfg.evaluation.load.concurrency_levels)
    warmup = args.warmup if args.warmup is not None else int(cfg.evaluation.load.warmup)
    count = args.requests if args.requests is not None else int(cfg.evaluation.load.requests)
    version = {
        "preset": cfg.preset_name,
        "model": cfg.model.llm.model,
        "embedding": cfg.model.embedding.model,
        "mix": OmegaConf.to_container(cfg.evaluation.load.mix, resolve=True),
        "warmup": warmup,
        "started": datetime.now(timezone.utc).isoformat(),
    }
    server = AgentProcess(cfg.preset_name)
    base = server.start()
    results = []
    try:
        for level in levels:
            level_result = run_level(cfg, base, level, warmup, count)
            results.append(level_result)
            print(
                f"concurrency={level} requests={level_result['requests']} "
                f"median_ttft={level_result['median_ttft_ms']} median_duration={level_result['median_duration_ms']} "
                f"errors={level_result['error_rate']}",
                flush=True,
            )
    finally:
        server.stop()
    version["levels"] = results
    version["finished"] = datetime.now(timezone.utc).isoformat()
    name = args.out or Path(cfg.paths.results_dir) / f"load_{cfg.preset_name}_{int(time.time())}.json"
    out = Path(name)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(version, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print("saved:", out)


if __name__ == "__main__":
    main()
