"""the processync command line.

    processync pair --server <url>   pair this machine to a SoulSync server
    processync run                   run the worker (after pairing)
    processync status                what this worker is and where it stands
    processync pause [--hours N] [--indefinite]
    processync resume

pairing gives the worker an identity at the server; it does not switch
the worker on. the server admin toggles it on (Settings → Workers), and
until then `run` heartbeats slowly and claims nothing.
"""

from __future__ import annotations

import argparse
import logging
import platform
import socket
import sys
import time
from typing import Optional

from processync import config as config_mod
from processync.awake import KeepAwake
from processync.client import ClientError, ServerClient
from processync.governor import LocalGovernor
from processync.identity import load_identity, load_or_create_identity
from processync.runner import Runner, WorkerState


def _platform_name() -> str:
    return f"{platform.system()} {platform.release()} {platform.machine()}".strip()


def pair(server_url: str, *, poll_seconds: float = 3.0,
         out=print) -> int:
    """the pairing flow, shared by the CLI and the tests. returns a
    process exit code."""
    home = config_mod.config_home()
    identity = load_or_create_identity(home)
    cfg = config_mod.load_config(home)
    client = ServerClient(server_url, identity)
    try:
        claim = client.open_claim(hostname=socket.gethostname(), platform=_platform_name())
    except ClientError as exc:
        out(f"pairing couldn't start: {exc}")
        return 1
    claim_id = str(claim["claim_id"])
    cfg.set("server_url", server_url.rstrip("/"))
    cfg.set("claim_id", claim_id)
    cfg.set("paired", False)
    cfg.save()
    out(f"pairing code: {claim.get('short_code')}")
    out(f"worker fingerprint: {identity.fingerprint}")
    out("enter the code on the server (Settings → Workers) to approve this machine.")
    deadline = time.monotonic() + float(claim.get("expires_in") or 600)
    while time.monotonic() < deadline:
        time.sleep(poll_seconds)
        try:
            answer = client.poll_claim(claim_id)
        except ClientError as exc:
            out(f"checking the claim failed: {exc}")
            return 1
        status = str(answer.get("status") or "")
        if status == "approved":
            cfg.set("paired", True)
            cfg.save()
            out("paired. this worker is off until it's toggled on at the server.")
            return 0
        if status in ("denied", "expired"):
            out(f"pairing {status}.")
            return 1
    out("pairing expired before it was approved.")
    return 1


def _cmd_pair(args: argparse.Namespace) -> int:
    server = args.server or config_mod.load_config().server_url
    if not server:
        print("a server is required: processync pair --server <url>", file=sys.stderr)
        return 2
    return pair(server)


def _cmd_run(args: argparse.Namespace) -> int:
    home = config_mod.config_home()
    cfg = config_mod.load_config(home)
    if not cfg.server_url or not cfg.get("paired"):
        print("this worker isn't paired yet: processync pair --server <url>", file=sys.stderr)
        return 2
    identity = load_or_create_identity(home)
    client = ServerClient(cfg.server_url, identity)
    governor = LocalGovernor(home, cfg.values)
    state = WorkerState()
    if not args.no_status_page:
        from processync import statuspage
        statuspage.serve(home, state, identity, cfg.server_url, int(cfg.get("status_port")))
    runner = Runner(client, governor, cfg.values, state, KeepAwake(bool(cfg.get("keep_awake"))))
    print(f"processync running — worker {identity.fingerprint} for {cfg.server_url}")
    try:
        runner.run_forever()
    except KeyboardInterrupt:
        runner.stop()
    finally:
        runner.awake.let_go()
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    home = config_mod.config_home()
    cfg = config_mod.load_config(home)
    identity = load_identity(home)  # status is a look, not a first run
    print(f"config dir:   {home}")
    print(f"fingerprint:  {identity.fingerprint if identity else '(none yet — pair first)'}")
    print(f"lookup id:    {identity.lookup_id if identity else '(none yet)'}")
    print(f"server:       {cfg.server_url or '(not paired)'}")
    print(f"paired:       {bool(cfg.get('paired'))}")
    pause = config_mod.read_pause(home)
    if pause is None:
        print("paused:       no")
    elif pause.get("mode") == "indefinite":
        print("paused:       yes, until resumed")
    else:
        print(f"paused:       yes, until {time.strftime('%Y-%m-%d %H:%M', time.localtime(float(pause['until'])))}")
    return 0


def _cmd_pause(args: argparse.Namespace) -> int:
    home = config_mod.config_home()
    state = config_mod.set_pause(home, hours=args.hours, indefinite=args.indefinite)
    if state["mode"] == "indefinite":
        print("paused until resumed (processync resume).")
    else:
        print(f"paused until {time.strftime('%Y-%m-%d %H:%M', time.localtime(float(state['until'])))}.")
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    config_mod.clear_pause(config_mod.config_home())
    print("resumed.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="processync",
                                     description="a companion worker for SoulSync")
    parser.add_argument("--verbose", action="store_true", help="log at debug level")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("pair", help="pair this machine to a SoulSync server")
    p.add_argument("--server", help="the server's base URL (or $PROCESSYNC_SERVER)")
    p.set_defaults(fn=_cmd_pair)

    p = sub.add_parser("run", help="run the worker")
    p.add_argument("--no-status-page", action="store_true",
                   help="don't serve the local status page")
    p.set_defaults(fn=_cmd_run)

    p = sub.add_parser("status", help="show this worker's identity and pairing state")
    p.set_defaults(fn=_cmd_status)

    p = sub.add_parser("pause", help="pause the worker on this machine")
    p.add_argument("--hours", type=float, default=1.0, help="pause for this many hours (default 1)")
    p.add_argument("--indefinite", action="store_true", help="pause until resumed")
    p.set_defaults(fn=_cmd_pause)

    p = sub.add_parser("resume", help="clear a pause")
    p.set_defaults(fn=_cmd_resume)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(message)s")
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
