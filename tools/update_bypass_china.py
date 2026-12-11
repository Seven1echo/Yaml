#!/usr/bin/env python3
"""Generate and verify the Bypass China ruleset using only the standard library."""

import argparse
from decimal import Decimal
import ipaddress
import json
from pathlib import Path
import re
import sys


CIDR = re.compile(r"[0-9A-Fa-f:.]+/(?:0|[1-9][0-9]{0,2})")
ITEM = re.compile(r"( *)- +(.+)")
FAMILIES = (4, 6)


def read_networks(path, *, payload=False):
    """Parse one CIDR per line, or a YAML payload block of CIDR scalars."""
    networks = set()
    found_header = False
    list_indent = None
    for lineno, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = re.split(r"(?<!\S)#", raw, maxsplit=1)[0].rstrip()
        if not line:
            continue
        try:
            if payload:
                if not found_header:
                    if line != "payload:":
                        raise ValueError("expected a top-level 'payload:' block")
                    found_header = True
                    continue
                match = ITEM.fullmatch(line)
                if not match:
                    raise ValueError("expected one CIDR list item in payload")
                indent = len(match[1])
                if list_indent is not None and indent != list_indent:
                    raise ValueError("inconsistent payload list indentation")
                list_indent = indent
                value = match[2]
                if value[0] in "\"'" and len(value) > 1 and value[-1] == value[0]:
                    value = value[1:-1]
            else:
                value = line.strip()
            if not CIDR.fullmatch(value):
                raise ValueError(f"invalid CIDR: {value[:120]!r}")
            network = ipaddress.ip_network(value, strict=True)
            if network.prefixlen == 0:
                raise ValueError(f"refusing a default route: {network}")
        except ValueError as exc:
            raise ValueError(f"{path}:{lineno}: {exc}") from None
        networks.add(network)
    if not networks:
        raise ValueError(f"{path}: no CIDRs found")
    return networks


def collapse(networks):
    merged = {
        family: list(ipaddress.collapse_addresses(n for n in networks if n.version == family))
        for family in FAMILIES
    }
    for family, ranges in merged.items():
        if not ranges:
            raise ValueError(f"missing all IPv{family} CIDRs")
        if any(n.prefixlen == 0 for n in ranges):
            raise ValueError(f"aggregation produced an IPv{family} default route")
    return merged


def coverage(ranges):
    return sum(network.num_addresses for network in ranges)


def generate(args):
    if args.min_cidrs < 1 or not 0 < args.max_change <= 100:
        raise ValueError("minimum CIDRs must be positive and max change must be in (0, 100]")
    combined = set()
    report = ["### Bypass China rule validation", "", "| Source | Unique CIDRs | IPv4 | IPv6 |",
              "| --- | ---: | ---: | ---: |"]
    for label, path, payload in (("MetaCubeX", args.yaml_source, True),
                                 ("Clang CN", args.text_source, False)):
        networks = read_networks(path, payload=payload)
        counts = [sum(n.version == family for n in networks) for family in FAMILIES]
        if len(networks) < args.min_cidrs or not all(counts):
            raise ValueError(f"{label}: {len(networks)} unique CIDRs (IPv4={counts[0]}, "
                             f"IPv6={counts[1]}); expected at least {args.min_cidrs} and both families")
        combined.update(networks)
        report.append(f"| {label} | {len(networks):,} | {counts[0]:,} | {counts[1]:,} |")

    merged = collapse(combined)
    previous = (collapse(read_networks(args.baseline, payload=True))
                if args.baseline.exists() else None)
    report += ["", "| Family | Aggregated CIDRs | Old addresses | New addresses | Change |",
               "| --- | ---: | ---: | ---: | ---: |"]
    violations = []
    for family, ranges in merged.items():
        new = coverage(ranges)
        old = coverage(previous[family]) if previous is not None else None
        change = (Decimal(new - old) * 100 / old) if old is not None else None
        old_text = f"{old:,}" if old is not None else "—"
        delta_text = f"{change:+.2f}%" if change is not None else "—"
        report.append(f"| IPv{family} | {len(ranges):,} | {old_text} | {new:,} | {delta_text} |")
        if old is not None and abs(new - old) * 100 > args.max_change * old:
            violations.append(f"IPv{family} {delta_text}")
    if previous is None:
        report += ["", "No previous YAML: first run has no coverage baseline."]
    if violations:
        report += ["", f"**Publication blocked**: coverage exceeded ±{args.max_change}% "
                        f"({', '.join(violations)})."]
    summary = "\n".join(report) + "\n"
    print(summary, end="")
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as output:
            output.write(summary + "\n")
    if violations:
        raise ValueError("abnormal coverage change; review both upstream rulesets before publishing")
    content = "payload:\n" + "".join(f"  - {net}\n" for ranges in merged.values() for net in ranges)
    args.output.write_text(content, encoding="utf-8", newline="\n")


def select_asset(data):
    if not isinstance(data, dict) or data.get("draft") is not False or data.get("prerelease") is not False:
        raise ValueError("expected a published stable Mihomo release")
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError(f"unexpected Mihomo release tag: {tag!r}")
    name = f"mihomo-linux-amd64-v1-{tag}.gz"
    assets = data.get("assets")
    matches = [entry for entry in assets if isinstance(entry, dict) and entry.get("name") == name] \
        if isinstance(assets, list) else []
    if len(matches) != 1:
        raise ValueError(f"expected exactly one official asset named {name}; found {len(matches)}")
    asset = matches[0]
    url = asset.get("browser_download_url")
    if url != f"https://github.com/MetaCubeX/mihomo/releases/download/{tag}/{name}":
        raise ValueError(f"unexpected download URL for {name}")
    digest = asset.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9A-Fa-f]{64}", digest):
        raise ValueError(f"release has no usable SHA-256 digest for {name}; refusing to run it")
    return tag, url, digest[7:].lower()


def verify_roundtrip(args):
    expect = collapse(read_networks(args.yaml, payload=True))
    actual = collapse(read_networks(args.dump))
    if expect != actual:
        raise ValueError("MRS round-trip CIDR coverage does not match the generated YAML")
    print("MRS round-trip verified: IPv4 and IPv6 CIDR coverage matches YAML")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gen = commands.add_parser("generate")
    for path in ("yaml-source", "text-source", "baseline", "output"):
        gen.add_argument(f"--{path}", type=Path, required=True)
    gen.add_argument("--summary", type=Path)
    gen.add_argument("--min-cidrs", type=int, default=1000)
    gen.add_argument("--max-change", type=int, default=25)
    asset = commands.add_parser("mihomo-asset")
    asset.add_argument("release", type=Path)
    verify = commands.add_parser("verify-roundtrip")
    verify.add_argument("yaml", type=Path)
    verify.add_argument("dump", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "generate":
            generate(args)
        elif args.command == "mihomo-asset":
            print(*select_asset(json.loads(args.release.read_text(encoding="utf-8"))), sep="\n")
        else:
            verify_roundtrip(args)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
