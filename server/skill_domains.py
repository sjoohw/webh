"""Domain-first skill routing: guess which Domain (HSPICE / TEG / TCAD) a request is about, then keep
only skills of that Domain plus 공통 (common) before the usual keyword ranking.

Domain values and their spelling rules live in server.db (SKILL_DOMAINS, disabled_domains, normalize_domain).
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from server.db import DEFAULT_SKILL_DOMAIN, SKILL_DOMAINS, disabled_domains, normalize_domain

DOMAIN_LABELS: Dict[str, str] = {"hspice": "HSPICE", "teg": "TEG", "tcad": "TCAD", "common": "공통"}

# Keywords that point at one Domain. Latin words match as whole tokens; Korean words match as substrings.
# Words used by several Domains (Id-Vg, Vth, corner, device...) are left out on purpose.
_DOMAIN_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "hspice": (
        "hspice", "spice", "netlist", "넷리스트", ".sp", ".lis", ".mt0", ".measure", ".option", ".lib",
        "transient", "트랜지언트", "monte carlo", "몬테카를로", "inverter delay", "spicex",
    ),
    "teg": (
        "teg", "gds", "oas", "oasis", "layout", "레이아웃", "klayout", "pcell", "dut", "pad", "padset",
        "패드", "drc", "lvs", "도형", "polygon",
    ),
    "tcad": (
        "tcad", "sentaurus", "sdevice", "sprocess", "sde", "swb", "mesh", "메쉬", "메시",
        "doping", "도핑", "소자 시뮬", "공정 시뮬", "band diagram", "밴드 다이어그램", "impact ionization",
    ),
}


def _keyword_pattern(kw: str) -> "re.Pattern[str]":
    if re.search(r"[가-힣]", kw):
        return re.compile(re.escape(kw))
    # Whole-token match so "pad" does not hit "padding" and ".sp" does not hit ".spec"
    return re.compile(r"(?<![0-9a-z_])" + re.escape(kw) + r"(?![0-9a-z_])")


_DOMAIN_PATTERNS: Dict[str, List[Tuple[str, "re.Pattern[str]"]]] = {
    dom: [(kw, _keyword_pattern(kw)) for kw in kws] for dom, kws in _DOMAIN_KEYWORDS.items()
}


def detect_query_domains(text: str) -> Tuple[List[str], Dict[str, List[str]]]:
    """Return (Domains the text points at, strongest first; matched keywords per Domain).

    An empty list means no clear signal: callers then keep every Domain (today's behavior).
    """
    low = str(text or "").lower()
    if not low.strip():
        return [], {}
    hits: Dict[str, List[str]] = {}
    for dom, pats in _DOMAIN_PATTERNS.items():
        found = [kw for kw, pat in pats if pat.search(low)]
        if found:
            hits[dom] = found
    order = sorted(hits, key=lambda d: (-len(hits[d]), SKILL_DOMAINS.index(d)))
    return order, hits


def domain_allowed(skill_domain: Optional[str], detected: Sequence[str]) -> bool:
    """A skill passes when nothing was detected, its Domain is unknown (empty: e.g. local skills sent
    by an agent that does not read `domain:`), it is 공통, or its Domain was detected."""
    if normalize_domain(skill_domain) in disabled_domains():
        return False
    if not detected or not str(skill_domain or "").strip():
        return True
    dom = normalize_domain(skill_domain)
    return dom == "common" or dom in detected


def server_skill_domain(skill: Mapping[str, Any]) -> str:
    """Domain of a server-provided skill: its frontmatter `domain`, else Default folder -> 공통,
    Tech folders -> HSPICE (the Tech folders hold process-node HSPICE know-how)."""
    raw = str(skill.get("domain") or "").strip()
    if raw:
        return normalize_domain(raw)
    cat = str(skill.get("category") or "Default").strip().lower()
    return "common" if cat in ("", "default") else DEFAULT_SKILL_DOMAIN


def split_by_domain(
    items: Iterable[Any], detected: Sequence[str], domain_of
) -> Tuple[List[Any], int]:
    """Keep items allowed for ``detected``; return (kept, number left out)."""
    kept: List[Any] = []
    dropped = 0
    for it in items:
        if domain_allowed(domain_of(it), detected):
            kept.append(it)
        else:
            dropped += 1
    return kept, dropped


def describe_detection(detected: Sequence[str], hits: Mapping[str, Sequence[str]]) -> str:
    parts = []
    for d in detected:
        kws = ", ".join(list(hits.get(d) or [])[:4])
        parts.append(f"{DOMAIN_LABELS.get(d, d)}({kws})" if kws else DOMAIN_LABELS.get(d, d))
    return " · ".join(parts)


def allowed_domains(detected: Sequence[str]) -> Optional[List[str]]:
    """Intersect detected domains with enabled modules; never drop common."""
    disabled = disabled_domains()
    if not detected and not disabled:
        return None
    return [d for d in dict.fromkeys([*(detected or SKILL_DOMAINS), "common"]) if d not in disabled]
