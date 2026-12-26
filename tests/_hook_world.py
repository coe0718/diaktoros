#!/usr/bin/env python3
"""A GitHub that keeps a repository's webhooks, for tests (the ``DIAKTOROS_GH_STUB`` protocol).

Its world is the JSON file named by ``HOOK_WORLD``: ``hooks`` (as GitHub lists them),
``deliveries`` (per hook id), ``ping`` (the status a ping is answered with; ``null`` for one
nobody sees arrive), ``refuse`` (logins whose every hook request is answered 404) and ``calls``
(each request it took, as ``[method, path, login]``).
"""
import json
import os
import re
import sys


def main() -> None:
    path, body = sys.argv[1], json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    method, login = os.environ.get("GH_METHOD", "GET"), os.environ.get("GH_LOGIN", "")
    file = os.environ["HOOK_WORLD"]
    with open(file) as handle:
        world = json.load(handle)
    found = re.search(r"/hooks(?:/(\d+))?(/pings|/deliveries)?", path)
    answer = {}
    if found:
        world["calls"].append([method, path.split("?")[0], login])
        number, what = found.group(1) and int(found.group(1)), found.group(2)
        hooks = world["hooks"]
        if login in world["refuse"] or method in world.get("fail", []):
            answer = {"__gh_stub_response__": {"status": 404, "headers": {}, "body": {"message": "Not Found"}}}
        elif number is None and method == "POST":
            answer = {"id": max([hook["id"] for hook in hooks] + [100]) + 1, "active": True, **body}
            hooks.append(answer)
        elif number is None:
            answer = hooks
        elif what == "/pings":
            if world["ping"] is not None:
                world["deliveries"].setdefault(str(number), []).append(
                    {"id": len(world["calls"]), "event": "ping", "status_code": world["ping"],
                     "delivered_at": f"2026-12-26T00:00:{len(world['calls']):02d}Z"})
        elif what == "/deliveries":
            answer = world["deliveries"].get(str(number), [])
        elif method == "DELETE":
            world["hooks"] = [hook for hook in hooks if hook["id"] != number]
        else:
            hook = next(hook for hook in hooks if hook["id"] == number)
            if method == "PATCH":
                hook.update({key: value for key, value in body.items() if key != "config"})
                hook["config"] = {**hook["config"], **body.get("config", {})}
            answer = hook
    with open(file, "w") as handle:
        json.dump(world, handle)
    print(json.dumps(answer))


main()
