"""command line client of the agent"""
import argparse
import json
import os
import sys
import uuid

import httpx


def token_for(args):
    if getattr(args, "token", None):
        return args.token
    if os.environ.get("NIMBUS_TOKEN"):
        return os.environ["NIMBUS_TOKEN"]
    pairs = {}
    for item in os.environ.get("NIMBUS_TOKENS", "").split(","):
        if "=" in item:
            user, token = item.split("=", 1)
            pairs[user.strip()] = token.strip()
    user = getattr(args, "user", None) or os.environ.get("NIMBUS_USER", "alice")
    if user not in pairs:
        sys.exit(f"no token for user {user}, set NIMBUS_TOKEN or NIMBUS_TOKENS")
    return pairs[user]


def base_url():
    return os.environ.get("AGENT_URL", "http://127.0.0.1:8000").rstrip("/")


def headers(args, extra=None):
    head = {"Authorization": f"Bearer {token_for(args)}"}
    if extra:
        head.update(extra)
    return head


def show(resp):
    try:
        print(json.dumps(resp.json(), ensure_ascii=False, indent=2))
    except ValueError:
        print(resp.text)
    if resp.status_code >= 400:
        sys.exit(1)


def cmd_chat(args):
    key = args.key or f"cli-{uuid.uuid4().hex[:10]}"
    body = {"text": args.text, "request_key": key}
    state = None
    with httpx.Client(timeout=None) as client:
        with client.stream(
            "POST", f"{base_url()}/dialogs/{args.session}/messages", json=body, headers=headers(args)
        ) as resp:
            if resp.status_code >= 400:
                resp.read()
                show(resp)
                return
            event, data = None, ""
            for line in resp.iter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data = line[5:].strip()
                elif line == "":
                    if event and data:
                        payload = json.loads(data)
                        state = handle(event, payload) or state
                    event, data = None, ""
    if state and state != "completed":
        sys.exit(1)


def handle(event, payload):
    if event == "text":
        sys.stdout.write(payload.get("chunk", ""))
        sys.stdout.flush()
        return None
    if event == "proposal":
        print(f"\n[proposal] {payload['proposal_id']} {payload['service_id']} {payload['priority']}: {payload['subject']}")
        print("[proposal] text:", payload["description"])
        return None
    if event == "tool":
        print(f"\n[tool] {payload['name']} ok={payload['ok']}", flush=True)
        return None
    if event == "sources":
        print(f"\n[sources] {', '.join(c['citation'] for c in payload['citations'])}")
        return None
    if event == "finish":
        print(f"\n[finish] state={payload['state']} ttft_ms={payload['ttft_ms']} duration_ms={payload['duration_ms']}")
        if payload.get("error"):
            print(f"[finish] error={payload['error']}")
        return payload["state"]
    return None


def cmd_remember(args):
    with httpx.Client(timeout=30) as client:
        show(client.post(f"{base_url()}/memory", json={"key": args.key, "value": args.value}, headers=headers(args)))


def cmd_forget(args):
    with httpx.Client(timeout=30) as client:
        show(client.delete(f"{base_url()}/memory/{args.key}", headers=headers(args)))


def cmd_memory(args):
    with httpx.Client(timeout=30) as client:
        url = f"{base_url()}/memory/{args.key}" if args.key else f"{base_url()}/memory"
        show(client.get(url, headers=headers(args)))


def cmd_confirm(args):
    with httpx.Client(timeout=60) as client:
        show(
            client.post(
                f"{base_url()}/dialogs/{args.session}/proposals/{args.proposal_id}/confirm",
                json={"idempotency_key": args.key},
                headers=headers(args),
            )
        )


def cmd_request(args):
    with httpx.Client(timeout=30) as client:
        url = f"{base_url()}/requests/{args.request_id}"
        if args.trace:
            url += "/trace"
        show(client.get(url, headers=headers(args)))


def cmd_proposals(args):
    with httpx.Client(timeout=30) as client:
        show(client.get(f"{base_url()}/dialogs/{args.session}/proposals", headers=headers(args)))


def cmd_health(args):
    with httpx.Client(timeout=30) as client:
        show(client.get(f"{base_url()}/health"))


def cmd_metrics(args):
    with httpx.Client(timeout=30) as client:
        show(client.get(f"{base_url()}/metrics", headers=headers(args)))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="nimbus.client")
    parser.add_argument("--user", default=None)
    parser.add_argument("--token", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    chat = sub.add_parser("chat", help="send a message and read the sse stream")
    chat.add_argument("session")
    chat.add_argument("text")
    chat.add_argument("--key", default=None)
    chat.set_defaults(func=cmd_chat)

    rem = sub.add_parser("remember", help="save or update one fact")
    rem.add_argument("key")
    rem.add_argument("value")
    rem.set_defaults(func=cmd_remember)

    forg = sub.add_parser("forget", help="delete one fact")
    forg.add_argument("key")
    forg.set_defaults(func=cmd_forget)

    mem = sub.add_parser("memory", help="show saved facts")
    mem.add_argument("key", nargs="?", default=None)
    mem.set_defaults(func=cmd_memory)

    conf = sub.add_parser("confirm", help="confirm one proposal with a write key")
    conf.add_argument("session")
    conf.add_argument("proposal_id")
    conf.add_argument("--key", required=True)
    conf.set_defaults(func=cmd_confirm)

    req = sub.add_parser("request", help="state or trace of one request")
    req.add_argument("request_id")
    req.add_argument("--trace", action="store_true")
    req.set_defaults(func=cmd_request)

    prop = sub.add_parser("proposals", help="proposals of one dialog")
    prop.add_argument("session")
    prop.set_defaults(func=cmd_proposals)

    hl = sub.add_parser("health")
    hl.set_defaults(func=cmd_health)

    mt = sub.add_parser("metrics")
    mt.set_defaults(func=cmd_metrics)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
