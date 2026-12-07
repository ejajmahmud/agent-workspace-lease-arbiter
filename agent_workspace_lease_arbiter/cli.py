"""CLI for Agent Workspace Lease Arbiter."""
import argparse
import json
from typing import List, Optional
from .core import LeaseArbiter, LeaseMode, LeaseRequest, ResourceTarget


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Simulate advisory glob/symbol lease arbitration for agent swarms")
    parser.add_argument("--ops", help="Path to JSON file of lease operations")
    args = parser.parse_args(argv)

    arbiter = LeaseArbiter(initial_time_s=0.0, default_ttl_s=60.0)
    events = []

    if args.ops:
        with open(args.ops, "r", encoding="utf-8") as fh:
            ops = json.load(fh)
        for item in ops:
            op = item["op"]
            if op == "acquire":
                reqs = [
                    LeaseRequest(
                        target=ResourceTarget(
                            path=t["path"],
                            start_line=t.get("start_line"),
                            end_line=t.get("end_line"),
                            symbol=t.get("symbol"),
                        ),
                        mode=LeaseMode(t.get("mode", "WRITE")),
                    )
                    for t in item["targets"]
                ]
                dec = arbiter.acquire_batch(item["agent_id"], reqs, ttl_s=item.get("ttl_s"))
                events.append(dec.to_dict())
            elif op == "advance":
                reaped = arbiter.advance_clock(float(item["delta_s"]))
                events.append({"op": "advance", "reaped": reaped, "nowS": arbiter.now_s})
            elif op == "release_agent":
                count = arbiter.release_agent(item["agent_id"])
                events.append({"op": "release_agent", "agentId": item["agent_id"], "released": count})
    else:
        d1 = arbiter.acquire("coder-a", ResourceTarget("src/auth.py", start_line=1, end_line=40), LeaseMode.WRITE)
        d2 = arbiter.acquire("coder-b", ResourceTarget("src/auth.py", start_line=60, end_line=90), LeaseMode.WRITE)
        d3 = arbiter.acquire("coder-c", ResourceTarget("src/*.py"), LeaseMode.WRITE)
        events = [d1.to_dict(), d2.to_dict(), d3.to_dict()]

    out = {
        "nowS": arbiter.now_s,
        "activeLeases": [l.to_dict() for l in arbiter.active_leases()],
        "events": events,
    }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
