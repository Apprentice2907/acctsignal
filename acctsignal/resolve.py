"""IP -> company resolution over a sorted CIDR table (binary search, O(log n)).

Misattribution guard: traffic from hosting / VPN ranges is never attributed to a
company, because a cloud egress IP says nothing about who the visitor works for.
"""

from __future__ import annotations

import bisect
import csv
import ipaddress
from dataclasses import dataclass
from pathlib import Path

from .config import DATA_DIR


@dataclass(frozen=True)
class Resolution:
    ip: str
    kind: str                     # company | hosting | isp | unknown | invalid
    company_name: str | None
    company_domain: str | None
    asn: int | None
    confidence: float
    reason: str


@dataclass(frozen=True)
class _Range:
    start: int
    end: int
    kind: str
    company_name: str
    company_domain: str
    asn: int
    prefixlen: int


class IpResolver:
    def __init__(self, ranges_csv: Path = DATA_DIR / "ip_ranges.csv"):
        rows: list[_Range] = []
        with open(ranges_csv, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                net = ipaddress.ip_network(r["cidr"], strict=True)
                rows.append(_Range(
                    start=int(net.network_address),
                    end=int(net.broadcast_address),
                    kind=r["kind"],
                    company_name=r["company_name"],
                    company_domain=r["company_domain"],
                    asn=int(r["asn"]),
                    prefixlen=net.prefixlen,
                ))
        rows.sort(key=lambda x: x.start)
        self._check_no_overlap(rows)
        self._ranges = rows
        self._starts = [r.start for r in rows]

    def ranges_for(self, domain: str) -> list[dict]:
        """Registered ranges for a company domain (for the domain audit)."""
        return [{"cidr": str(ipaddress.ip_network((r.start, r.prefixlen))), "asn": r.asn,
                 "company_name": r.company_name}
                for r in self._ranges if r.company_domain == domain]

    @staticmethod
    def _check_no_overlap(rows: list[_Range]) -> None:
        for a, b in zip(rows, rows[1:], strict=False):
            if b.start <= a.end:
                raise ValueError(f"overlapping ranges: {a} / {b}")

    def resolve(self, ip: str) -> Resolution:
        try:
            addr = int(ipaddress.ip_address(ip))
        except ValueError:
            return Resolution(ip, "invalid", None, None, None, 0.0, "not a valid IP")

        i = bisect.bisect_right(self._starts, addr) - 1
        if i < 0 or addr > self._ranges[i].end:
            return Resolution(ip, "unknown", None, None, None, 0.0, "no matching range")

        r = self._ranges[i]
        if r.kind == "company":
            # Narrower prefixes are more likely to be the company's own block.
            conf = 0.95 if r.prefixlen >= 24 else 0.8
            return Resolution(ip, "company", r.company_name, r.company_domain, r.asn, conf,
                              f"inside {r.company_name} block (AS{r.asn})")
        if r.kind == "hosting":
            return Resolution(ip, "hosting", None, None, r.asn, 0.0,
                              f"hosting/VPN range {r.company_name} (AS{r.asn}); not attributed")
        return Resolution(ip, r.kind, None, None, r.asn, 0.0,
                          f"{r.company_name} (AS{r.asn}); consumer traffic, not attributed")
