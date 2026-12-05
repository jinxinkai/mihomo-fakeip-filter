#!/usr/bin/env python3
"""mihomo fake-ip-filter 构建脚本：拉上游 -> 归一化 -> 按后缀覆盖去重 -> 出成品 + diff 报告.

用法:
    python3 scripts/build.py [--include-crosscheck] [--no-fetch] [--check-only]
    --include-crosscheck  把 sources.yaml 里 tier=crosscheck 的来源也并入成品
                          （默认只进报告，不进成品）
    --no-fetch            不联网，用 snapshots/ 里上次拉到的原始文件重建
    --check-only          只拉取并校验，不写成品（CI 可用）

归一化规则（和 clash-ai 的 covers() 同一思路：按有效覆盖比较，不按字面）:
  suffix  `+.example.com`  : 匹配 example.com 及全部子域
  exact   `example.com`    : 只匹配自身
  wildcard `time.*.com` / `stun.*.*` / `*` : 含 * 的模式，原样保留，只做字符串去重
  转换:
    v2fly `full:x` -> exact x；`domain:x` / 裸条目 -> suffix x；
          `include:y` 递归拉取同目录下的 y 文件；`keyword:`/`regexp:` 无法用
          domain 列表表达，记入 unexpressible，不进成品
    plain `*.x` -> suffix x（在 fake-ip-filter 里与 +.x 等价，按宽口径归一）
          `+.x` -> suffix x；裸条目 -> exact x
    classical `DOMAIN,x` -> exact；`DOMAIN-SUFFIX,x` -> suffix；
          `DOMAIN-KEYWORD` / `DOMAIN-REGEX` -> unexpressible
  去重（按覆盖，不按字面）:
    exact 被任一 suffix 覆盖 -> 丢；suffix 被更宽的 suffix 覆盖 -> 丢；
    如 +.example.com 在，则 example.com、+.sub.example.com 都丢。
  校验: 非法域名（空格、连续 ..、首尾 -/.、含 _ 以外的非法字符等）记入
  data_error，不进成品，不静默丢弃。
  另出 fakeip-filter.mrs：有 mihomo 二进制时（`MIHOMO_BIN` 环境变量或 PATH
  里的 `mihomo`）跑 `mihomo convert-ruleset domain text` 编译；没有就跳过，
  只出 .list/.yaml。转换失败会删掉可能过期的 .mrs，不发 stale 文件。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "sources.yaml"
SNAP_DIR = ROOT / "snapshots"
REPORT_DIR = ROOT / "reports"
MANUAL_FILE = ROOT / "overlays" / "manual.list"
EXCLUDE_FILE = ROOT / "overlays" / "exclude.list"

UA = {"User-Agent": "mihomo-fakeip-filter-builder/1.0 (+https://github.com/jinxinkai/mihomo-fakeip-filter)"}
TIMEOUT = 30
_NO_FETCH = False  # main() 里由 --no-fetch 设置；include 文件也要走快照

DOMAIN_RE = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)(\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*$")
WILDCARD_RE = re.compile(r"^[A-Za-z0-9_.*-]+$")


def log(msg):
    print(f"[build] {msg}", flush=True)


def fetch(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status} for {url}")
        return r.read()


def parse_sources_yaml():
    """只解析本仓库 sources.yaml 的最小子集（id/tier/url/format/note），不引 PyYAML."""
    text = SOURCES_FILE.read_text(encoding="utf-8")
    sources, cur = [], None
    in_rejected = False
    for line in text.splitlines():
        if line.startswith("rejected:"):
            in_rejected = True
        if in_rejected:
            continue
        m = re.match(r"\s+- id: (\S+)", line)
        if m:
            cur = {"id": m.group(1)}
            sources.append(cur)
            continue
        if cur is not None:
            m = re.match(r"\s+(tier|url|format|note):\s*(.*)", line)
            if m:
                cur[m.group(1)] = m.group(2).strip()
    return sources


def strip_inline_comment(line):
    # v2fly: "full:example.com @cn # 注释" / "example.com # 注释"
    if " #" in line:
        line = line.split(" #", 1)[0]
    return line.strip()


def strip_attr(line):
    # v2fly 属性: "example.com @cn" / "full:x @!cn" -> 去掉 " @..." 部分
    # 注意 _msDCS 这类域名本身不含空格和 @，安全
    m = re.match(r"^(\S+)\s+@\S+.*$", line)
    return m.group(1) if m else line


def clean_domain(d):
    return d.strip().lower().rstrip(".")


def valid_domain(d):
    return bool(d) and len(d) <= 253 and bool(DOMAIN_RE.match(d))


def valid_wildcard(p):
    return bool(p) and "*" in p and bool(WILDCARD_RE.match(p)) and ".." not in p


class Accum:
    def __init__(self):
        self.suffix = {}   # domain -> set(source ids)
        self.exact = {}
        self.wildcard = {}
        self.unexpressible = []  # (source, raw, reason)
        self.data_error = []     # (source, raw, reason)

    def add_suffix(self, src, d):
        d = clean_domain(d)
        if not valid_domain(d):
            self.data_error.append((src, d, "invalid domain"))
            return
        self.suffix.setdefault(d, set()).add(src)

    def add_exact(self, src, d):
        d = clean_domain(d)
        if not valid_domain(d):
            self.data_error.append((src, d, "invalid domain"))
            return
        self.exact.setdefault(d, set()).add(src)

    def add_wildcard(self, src, p):
        p = p.strip().lower()
        if not valid_wildcard(p):
            self.data_error.append((src, p, "invalid wildcard"))
            return
        self.wildcard.setdefault(p, set()).add(src)

    def add_plain_token(self, src, token, bare_is_suffix=False):
        token = token.strip()
        if not token:
            return
        if token == "*":
            self.add_wildcard(src, token)
            return
        if token.startswith("+."):
            # "+.stun.*.*" -> 通配，不是后缀；"+.example.com" -> 后缀
            rest = token[2:]
            if "*" in rest:
                self.add_wildcard(src, rest)
            else:
                self.add_suffix(src, rest)
            return
        if "*" in token:
            # "*.*.xboxlive.com" / "stun.*.*"：先剥掉前导 *.，剩下的若已无 *
            # 则归一为后缀（覆盖面只宽不窄），否则原样当通配保留
            stripped = token
            while stripped.startswith("*."):
                stripped = stripped[2:]
            if "*" not in stripped:
                self.add_suffix(src, stripped)
            else:
                self.add_wildcard(src, stripped)
            return
        if bare_is_suffix:
            self.add_suffix(src, token)
        else:
            self.add_exact(src, token)


def parse_v2fly(acc, src, text, base_url, depth=0, seen=None):
    if depth > 3:
        acc.data_error.append((src, "", "include recursion too deep"))
        return
    seen = seen or set()
    for raw in text.splitlines():
        line = strip_attr(strip_inline_comment(raw))
        if not line or line.startswith("#"):
            continue
        if line.startswith("include:"):
            inc = line[len("include:"):].strip()
            if inc in seen:
                continue
            seen.add(inc)
            inc_url = base_url.rsplit("/", 1)[0] + "/" + inc
            inc_snap = SNAP_DIR / f"{src}-include-{inc}.txt"
            try:
                if _NO_FETCH:
                    sub = inc_snap.read_text(encoding="utf-8")
                    log(f"  {src}: include {inc} 用本地快照")
                else:
                    sub = fetch(inc_url).decode("utf-8", "ignore")
                    inc_snap.write_text(sub, encoding="utf-8")
                    log(f"  {src}: include {inc} ({len(sub.splitlines())} 行)")
                parse_v2fly(acc, src, sub, inc_url, depth + 1, seen)
            except Exception as e:
                acc.data_error.append((src, inc, f"include fetch failed: {e}"))
            continue
        if line.startswith("full:"):
            acc.add_exact(src, line[len("full:"):])
        elif line.startswith("domain:"):
            acc.add_suffix(src, line[len("domain:"):])
        elif line.startswith(("keyword:", "regexp:", "regex:")):
            acc.unexpressible.append((src, line, "keyword/regexp 无法用 domain 列表表达"))
        else:
            acc.add_plain_token(src, line, bare_is_suffix=True)


def parse_plain(acc, src, text):
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # classical 混入 plain 文件时也认（DustinWin/QuixoticHeart 个别行）
        if line.startswith(("DOMAIN-SUFFIX,", "DOMAIN,", "DOMAIN-KEYWORD,", "DOMAIN-REGEX,",
                            "IP-CIDR,", "IP-CIDR6,", "IP-ASN,")):
            parse_classical_line(acc, src, line)
            continue
        acc.add_plain_token(src, line)


def parse_classical_line(acc, src, line):
    parts = [p.strip() for p in line.split(",")]
    if len(parts) < 2 or not parts[1]:
        acc.data_error.append((src, line, "classical 行缺域名"))
        return
    kind, domain = parts[0].upper(), parts[1]
    if kind in ("IP-CIDR", "IP-CIDR6", "IP-ASN", "SRC-IP-CIDR", "SRC-IP-CIDR6",
                "DST-PORT", "SRC-PORT", "PROCESS-NAME"):
        # IP/端口/进程规则与 DNS 的 fake-ip-filter 无关，不是数据错误，只是不表达
        acc.unexpressible.append((src, line, f"{kind} 是 IP/端口规则，fake-ip-filter 只收域名"))
        return
    if kind == "DOMAIN":
        if "*" in domain:
            acc.add_wildcard(src, domain)
        else:
            acc.add_exact(src, domain)
    elif kind == "DOMAIN-SUFFIX":
        acc.add_suffix(src, domain)
    else:
        acc.unexpressible.append((src, line, f"{kind} 无法用 domain 列表表达"))


def parse_classical(acc, src, text):
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("payload:"):
            continue
        if line.startswith("- "):
            line = line[2:].strip()
            if "," in line and line.split(",", 1)[0].upper() in (
                    "DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD", "DOMAIN-REGEX",
                    "IP-CIDR", "IP-CIDR6", "IP-ASN", "SRC-IP-CIDR", "DST-PORT"):
                parse_classical_line(acc, src, line)
            else:
                acc.add_plain_token(src, line)
            continue
        if line.startswith(("DOMAIN", "IP-CIDR", "IP-ASN", "SRC-IP")):
            parse_classical_line(acc, src, line)
            continue
        # MetaCubeX yaml payload 里的 "- +.example.com" 已在上面处理；
        # 其余 "- xxx" 当 plain
        acc.add_plain_token(src, line)


def parse_yaml_payload(acc, src, text):
    # MetaCubeX 式 payload（目前未启用，仅作备用解析）
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("- "):
            acc.add_plain_token(src, line[2:].strip())


PARSERS = {"v2fly": parse_v2fly, "plain": parse_plain, "classical": parse_classical}


def is_covered_by_suffix(domain, suffixes):
    """domain 是否被任一 suffix 覆盖（自身相等也算覆盖）"""
    for s in suffixes:
        if domain == s or domain.endswith("." + s):
            return s
    return None


def dedup(acc):
    # 1) suffix 内部：丢掉被更宽 suffix 覆盖的
    suffixes = sorted(acc.suffix)
    kept_suffix = {}
    for s in suffixes:
        cover = is_covered_by_suffix(s, [x for x in suffixes if x != s])
        if cover:
            continue
        kept_suffix[s] = acc.suffix[s]
    # 2) exact 被 suffix 覆盖 -> 丢
    kept_exact = {d: v for d, v in acc.exact.items()
                  if not is_covered_by_suffix(d, kept_suffix)}
    # 3) wildcard 只做字符串去重；若其字面去掉 * 后能被 suffix 覆盖也不自动丢，
    #    因为通配语义（如 time.*.com）不等价于后缀，宁可多留
    return kept_suffix, kept_exact, acc.wildcard


def apply_overlays(suffix, exact, wildcard, acc):
    excluded = set()
    if EXCLUDE_FILE.exists():
        for raw in EXCLUDE_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#"):
                excluded.add(clean_domain(line.lstrip("+.")))
    removed = []
    for d in list(suffix):
        if d in excluded or is_covered_by_suffix(d, excluded):
            removed.append(d)
            del suffix[d]
    for d in list(exact):
        if d in excluded or is_covered_by_suffix(d, excluded):
            removed.append(d)
            del exact[d]
    if MANUAL_FILE.exists():
        macc = Accum()
        parse_plain(macc, "manual", MANUAL_FILE.read_text(encoding="utf-8"))
        for d, v in macc.suffix.items():
            suffix.setdefault(d, set()).add("manual")
        for d, v in macc.exact.items():
            if not is_covered_by_suffix(d, suffix):
                exact.setdefault(d, set()).add("manual")
        for p, v in macc.wildcard.items():
            wildcard.setdefault(p, set()).add("manual")
    return removed


def render_list(suffix, exact, wildcard, meta):
    out = []
    out.append(f"# mihomo fake-ip-filter — merged, generated {meta['generated_at']}")
    out.append(f"# sources: {meta['sources_joined']}")
    out.append(f"# counts: suffix={len(suffix)} exact={len(exact)} wildcard={len(wildcard)} total={len(suffix)+len(exact)+len(wildcard)}")
    out.append("# usage: rule-provider behavior: domain, format: text; 或直接粘进 dns.fake-ip-filter")
    out.append("# suffix 段: +.domain 形式；exact 段: 裸域名只匹配自身；wildcard 段: 含 * 的模式原样保留")
    out.append("")
    out.append("# --- suffix ---")
    out += [f"+.{d}" for d in sorted(suffix)]
    out.append("")
    out.append("# --- exact ---")
    out += [d for d in sorted(exact)]
    out.append("")
    out.append("# --- wildcard ---")
    out += [p for p in sorted(wildcard)]
    out.append("")
    return "\n".join(out)


def render_classical(suffix, exact, wildcard, meta):
    out = []
    out.append(f"# generated {meta['generated_at']} — payload for behavior: classical")
    out.append(f"# counts: suffix={len(suffix)} exact={len(exact)} wildcard={len(wildcard)}")
    out.append("payload:")
    for d in sorted(suffix):
        out.append(f"  - DOMAIN-SUFFIX,{d}")
    for d in sorted(exact):
        out.append(f"  - DOMAIN,{d}")
    for p in sorted(wildcard):
        out.append(f"  - DOMAIN,{p}")
    return "\n".join(out) + "\n"


def find_mihomo():
    # MIHOMO_BIN 优先，其次 PATH 里的 mihomo
    p = os.environ.get("MIHOMO_BIN")
    if p and Path(p).exists():
        return p
    return shutil.which("mihomo")


def build_mrs():
    """把 fakeip-filter.list 编译成 fakeip-filter.mrs（二进制规则集）。

    找不到 mihomo 二进制时跳过（本地无二进制的构建仍出 .list/.yaml）。
    转换失败则删掉可能过期的 .mrs，避免发 stale 文件，返回 False。
    convert-ruleset 是确定性的：同一输入每次产出同一字节（已实测两次 sha256 一致）。
    """
    mihomo = find_mihomo()
    mrs_path = ROOT / "fakeip-filter.mrs"
    if not mihomo:
        log("mrs: 跳过（找不到 mihomo 二进制；设 MIHOMO_BIN 或把它放进 PATH）")
        return True
    try:
        r = subprocess.run(
            [mihomo, "convert-ruleset", "domain", "text",
             str(ROOT / "fakeip-filter.list"), str(mrs_path)],
            capture_output=True, text=True, timeout=120)
    except Exception as e:
        log(f"mrs: 转换异常: {e}")
        if mrs_path.exists():
            mrs_path.unlink()
        return False
    if r.returncode != 0:
        log(f"mrs: 转换失败: {(r.stderr or r.stdout).strip()}")
        if mrs_path.exists():
            mrs_path.unlink()
        return False
    h = hashlib.sha256(mrs_path.read_bytes()).hexdigest()[:12]
    log(f"mrs: 已写 fakeip-filter.mrs ({mrs_path.stat().st_size} 字节，sha256 {h})")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--include-crosscheck", action="store_true")
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()

    global _NO_FETCH
    _NO_FETCH = args.no_fetch

    sources = parse_sources_yaml()
    enabled = [s for s in sources
               if s.get("tier") in ("core", "merged")
               or (args.include_crosscheck and s.get("tier") == "crosscheck")]
    crosscheck_only = [s for s in sources
                       if s.get("tier") == "crosscheck" and not args.include_crosscheck]

    acc = Accum()
    per_source = {}
    SNAP_DIR.mkdir(exist_ok=True)
    REPORT_DIR.mkdir(exist_ok=True)

    for src in enabled + crosscheck_only:
        sid, url, fmt = src["id"], src["url"], src.get("format", "plain")
        snap = SNAP_DIR / f"{sid}.txt"
        try:
            if args.no_fetch:
                text = snap.read_text(encoding="utf-8")
                log(f"{sid}: 用本地快照 ({snap})")
            else:
                raw = fetch(url)
                snap.write_bytes(raw)
                text = raw.decode("utf-8", "ignore")
                log(f"{sid}: 拉到 {len(text.splitlines())} 行 <- {url}")
        except Exception as e:
            if src.get("tier") == "crosscheck":
                log(f"{sid}: 拉取失败（crosscheck，仅警告）: {e}")
                per_source[sid] = {"status": "fetch_failed", "error": str(e)}
                continue
            log(f"{sid}: 拉取失败，构建中止: {e}")
            return 1
        before = (len(acc.suffix), len(acc.exact), len(acc.wildcard))
        if fmt == "v2fly":
            parse_v2fly(acc, sid, text, url)
        elif fmt == "classical":
            parse_classical(acc, sid, text)
        else:
            parse_plain(acc, sid, text)
        after = (len(acc.suffix), len(acc.exact), len(acc.wildcard))
        per_source[sid] = {
            "status": "ok", "tier": src.get("tier"), "url": url,
            "raw_lines": len(text.splitlines()),
            "parsed_suffix": after[0] - before[0],
            "sha256": hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:12],
            "in_output": src in enabled,
        }

    # crosscheck 默认不进成品：上面已把它也 parse 进 acc，需要把它独有的贡献剔掉
    # 做法：重算——若未启用 crosscheck，只保留 enabled 来源的贡献
    if crosscheck_only:
        cross_ids = {s["id"] for s in crosscheck_only}
        acc.suffix = {d: v for d, v in acc.suffix.items() if v - cross_ids}
        acc.exact = {d: v for d, v in acc.exact.items() if v - cross_ids}
        acc.wildcard = {p: v for p, v in acc.wildcard.items() if v - cross_ids}
        # 报告里记一笔 crosscheck 独有条目数（用于人工判断要不要手动加）
        # （此处不展开逐条，diff 报告里以来源计数体现）

    suffix, exact, wildcard = dedup(acc)
    removed_by_exclude = apply_overlays(suffix, exact, wildcard, acc)
    # overlays/manual 加入后可能又产生覆盖，再去重一次
    suffix, exact, wildcard = dedup(
        type("A", (), {"suffix": suffix, "exact": exact, "wildcard": wildcard})())

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta = {
        "generated_at": now,
        "sources_joined": ",".join(s["id"] for s in enabled),
    }
    new_list = render_list(suffix, exact, wildcard, meta)
    new_classical = render_classical(suffix, exact, wildcard, meta)

    # diff vs 上次成品
    old_path = ROOT / "fakeip-filter.list"
    old_set = set()
    if old_path.exists():
        for line in old_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                old_set.add(line)
    new_set = {l for l in new_list.splitlines() if l and not l.startswith("#")}
    added, removed = sorted(new_set - old_set), sorted(old_set - new_set)

    report = {
        "generated_at": now,
        "counts": {"suffix": len(suffix), "exact": len(exact),
                   "wildcard": len(wildcard), "total": len(new_set)},
        "per_source": per_source,
        "added": added, "removed": removed,
        "unexpressible": [{"source": s, "raw": r, "reason": w}
                          for s, r, w in acc.unexpressible[:200]],
        "unexpressible_total": len(acc.unexpressible),
        "data_error": [{"source": s, "raw": r, "reason": w}
                       for s, r, w in acc.data_error[:200]],
        "data_error_total": len(acc.data_error),
        "removed_by_exclude": removed_by_exclude,
    }
    (REPORT_DIR / "latest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    md = [f"# fake-ip-filter 构建报告 — {now}", "",
          f"成品：suffix {len(suffix)} / exact {len(exact)} / wildcard {len(wildcard)} / 合计 {len(new_set)}",
          f"新增 {len(added)} 条，删除 {len(removed)} 条（相对上次成品）",
          f"无法表达（keyword/regexp）：{len(acc.unexpressible)} 条；数据错误：{len(acc.data_error)} 条",
          "", "## 来源", ""]
    for sid, info in per_source.items():
        md.append(f"- {sid} ({info.get('tier')}): {info.get('status')}，"
                  f"原始 {info.get('raw_lines')} 行，进成品：{info.get('in_output')}")
    if added:
        md += ["", "## 新增", ""] + [f"- `{a}`" for a in added]
    if removed:
        md += ["", "## 删除", ""] + [f"- `{r}`" for r in removed]
    if acc.data_error:
        md += ["", "## 数据错误（未进成品）", ""] + [
            f"- {s}: `{r}` — {w}" for s, r, w in acc.data_error[:50]]
    (REPORT_DIR / "latest.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    log(f"成品: suffix={len(suffix)} exact={len(exact)} wildcard={len(wildcard)} total={len(new_set)}")
    log(f"diff: +{len(added)} -{len(removed)}  unexpressible={len(acc.unexpressible)} data_error={len(acc.data_error)}")
    if acc.data_error:
        log(f"注意：{len(acc.data_error)} 条数据错误未进成品，见 reports/latest.md")
    if args.check_only:
        log("check-only：不写成品")
        return 0
    (ROOT / "fakeip-filter.list").write_text(new_list, encoding="utf-8")
    (ROOT / "fakeip-filter-classical.yaml").write_text(new_classical, encoding="utf-8")
    (ROOT / "state.json").write_text(
        json.dumps({"generated_at": now, "counts": report["counts"],
                    "per_source": per_source}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    log("已写 fakeip-filter.list / fakeip-filter-classical.yaml / state.json / reports/latest.*")
    if not build_mrs():
        log("mrs: 转换失败，构建继续（.list/.yaml 正常）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
