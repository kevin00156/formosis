#!/usr/bin/env python3
"""Formosis lint — 單一真相來源的格式檢查器。

設計原則:規則只寫一份,由三個入口共用,避免 bash/PowerShell/CI 三處抄寫漂移:
  • build.sh / build.ps1  編譯時呼叫(warn-only,不擋編譯)
  • .github/workflows/lint.yml  CI 用 --ci 跑全套(error 才 fail)
  • 開發者本機 / pre-commit  直接 lint.py <file>

用法:
  lint.py <file.md> [<file2.md> ...]   檢查指定檔案(build 整合用)
  lint.py --ci                          跑 CI 全套(SKILL frontmatter + 所有 skeleton/examples/marp)
  lint.py --strict                      警告也視為失敗

嚴重度:
  error  會破壞 PDF 或違反硬規範(缺錨點、缺字引用、缺圖、全形破折號、會被當 HTML 吃掉的 <…>、marp 缺 theme/超頁、SKILL 缺欄位)
  warn   品質提醒,不擋編譯(未引用的 bib 條目)

Exit code: 0 乾淨;1 有 error(或 --strict 下有任何 warn)。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

MAX_SLIDE_PAGES = 35

# pandoc-crossref 的交叉參照命名空間(@fig:x / @sec:x / @tbl:x ...),不是文獻 key,不可當引用檢查
CROSSREF_PREFIXES = {"fig", "tbl", "sec", "eq", "lst", "subfig"}

# --- 顏色(僅在 tty 輸出) ---
if sys.stderr.isatty():
    C_RED, C_YEL, C_GRN, C_NC = "\033[0;31m", "\033[0;33m", "\033[0;32m", "\033[0m"
else:
    C_RED = C_YEL = C_GRN = C_NC = ""


class Finding:
    __slots__ = ("severity", "file", "line", "msg")

    def __init__(self, severity: str, file: str, line: int, msg: str):
        self.severity = severity  # "error" | "warn"
        self.file = file
        self.line = line
        self.msg = msg


def err(file, line, msg):
    return Finding("error", str(file), line, msg)


def warn(file, line, msg):
    return Finding("warn", str(file), line, msg)


# ============================================================
# 共用解析
# ============================================================

def split_frontmatter(lines: list[str]) -> tuple[dict, int]:
    """回傳 (frontmatter dict, frontmatter 結束的行號 1-based)。

    無 frontmatter 時回傳 ({}, 0)。只做淺層 key: value 解析,夠用於 profile/marp/theme/bibliography。
    """
    if not lines or lines[0].strip() != "---":
        return {}, 0
    fm: dict[str, str] = {}
    for i, line in enumerate(lines[1:], start=2):
        if line.strip() == "---":
            return fm, i
        m = re.match(r"^([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.*)$", line)
        if m:
            fm[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return fm, 0  # 沒有收尾 --- 視為無 frontmatter


def iter_body(lines: list[str], fm_end: int):
    """逐行產生正文 (line_no, text),跳過 YAML frontmatter / code block / HTML 註解(含多行)。"""
    in_code = in_comment = False
    for i, line in enumerate(lines, start=1):
        if i <= fm_end:
            continue
        stripped = line.strip()
        if in_comment:  # 多行 <!-- … --> 註解(skeleton 常把選用附錄整段註解掉)
            in_comment = "-->" not in line
            continue
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if stripped.startswith("<!--"):
            in_comment = "-->" not in line
            continue
        yield i, line


_TEX_BEGIN = re.compile(r"^\s*\\begin\{([^}]+)\}")
_TEX_CMD = re.compile(r"\\[A-Za-z]+\*?")


def _strip_tex_inline(line: str, depth: int) -> tuple[str, int]:
    """去掉行內 LaTeX 指令與其所有 [..]/{..} 參數;depth 是跨行未閉合的 { 層數。"""
    out, i, n = [], 0, len(line)
    while i < n:
        if depth:  # 在 {..} 參數裡:只追蹤大括號,\{ \} 不算
            c = line[i]
            if c == "\\":
                i += 2
                continue
            depth += {"{": 1, "}": -1}.get(c, 0)
            i += 1
            if depth:
                continue
        else:
            m = _TEX_CMD.match(line, i)
            if not m:
                out.append(line[i])
                i += 1
                continue
            i = m.end()
        # 指令名或一個參數剛結束:緊接的 [..] 與 {..} 也是參數(\textcolor{red}{...})
        while i < n and line[i] == "[":
            j = line.find("]", i)
            i = n if j < 0 else j + 1
        if i < n and line[i] == "{":
            depth, i = 1, i + 1
    return "".join(out), depth


def iter_markdown_text(lines: list[str], fm_end: int):
    """iter_body 再去掉 Pandoc 視為 raw LaTeX 的部分(以 pandoc 3.7 實測):
    \\begin{env}…\\end{env} 整段是 RawBlock;行內 \\cmd[..]{..} 連同參數是 RawInline。
    這些地方的 @ 原樣輸出,不是引用(例:表格註解裡的「PLA @BBL A1」)。"""
    env, env_depth, depth = None, 0, 0
    for i, line in iter_body(lines, fm_end):
        if env is None and not depth:
            m = _TEX_BEGIN.match(line)
            if m:
                env, env_depth = m.group(1), 0
        if env is not None:
            env_depth += line.count(f"\\begin{{{env}}}") - line.count(f"\\end{{{env}}}")
            if env_depth <= 0:
                env = None
            continue
        text, depth = _strip_tex_inline(line, depth)
        yield i, text


# ============================================================
# 規則
# ============================================================

def check_em_dash(path: Path, lines: list[str], fm_end: int) -> list[Finding]:
    out = []
    for i, line in iter_body(lines, fm_end):
        if line.lstrip().startswith("%"):  # LaTeX 註解
            continue
        if "——" in line:
            out.append(err(path, i, "禁用全形破折號「——」"))
    return out


# Pandoc 認得的 HTML 標籤(以 pandoc 3.7 實測):名稱以字母開頭(中文也算字母),後接字母/數字/_/-;
# 屬性名同樣以字母開頭,可帶 =值。命中的 <…> 會變成 RawInline html,輸出 LaTeX 時整段丟棄。
# 中文標點(，：、。)、英文逗號、句點、括號都會讓它不成標籤,所以「<您的姓名，請替換>」能安全印出。
_ATTR_VAL = r"""(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?"""
_HTML_TAG = re.compile(
    r"</?[^\W\d_][\w-]*(?:[\s/]+[^\W\d_][\w:-]*" + _ATTR_VAL + r")*\s*/?>")
_NOT_HTML = re.compile(r"`[^`]*`|\$\$.*?\$\$|\$[^$]*\$")  # code span 與數學式裡的 < > 原樣保留
_YAML_COMMENT = re.compile(r"(?:^|\s)#.*")


def check_html_placeholders(path: Path, lines: list[str], fm_end: int) -> list[Finding]:
    out, head, depth = [], [], 0
    for i, line in enumerate(lines[:fm_end], start=1):  # YAML 值;註解與 header-includes 的 raw LaTeX 不算
        text, depth = _strip_tex_inline(_YAML_COMMENT.sub("", line), depth)
        head.append((i, text))
    in_math = False
    for i, line in head + list(iter_markdown_text(lines, fm_end)):
        if i > fm_end and line.count("$$") % 2:  # 跨行的 $$ … $$ 區塊
            in_math = not in_math
            continue
        if in_math:
            continue
        for m in _HTML_TAG.finditer(_NOT_HTML.sub("", line)):
            out.append(err(path, i, f"「{m.group()}」會被 Pandoc 當成 HTML 標籤,PDF 裡整段消失;"
                                    "佔位字請加標點,例如「<您的姓名，請替換>」"))
    return out


def check_anchors(path: Path, lines: list[str], fm_end: int) -> list[Finding]:
    out = []
    for i, line in iter_body(lines, fm_end):
        if re.match(r"^#{1,4}\s+\S", line) and "{#sec:" not in line:
            out.append(err(path, i, f"標題缺章節錨點 {{#sec:...}}:{line.strip()}"))
    return out


def check_citations(path: Path, fm: dict, lines: list[str], fm_end: int) -> list[Finding]:
    """[@key] 引用的 key 必須存在於 .bib,否則 biber 默默吞掉、PDF 出現粗體 ??。"""
    bib = resolve_bib(path, fm)
    if bib is None:
        return []  # 無 bib 檔則略過(可能是不需引用的文件)
    defined = parse_bib_keys(bib)
    out, used = [], set()
    for i, line in iter_markdown_text(lines, fm_end):
        line = re.sub(r"`[^`]*`", "", line)  # 去掉行內 code span，避免把 `foo@bar`、`.bbl` 等當成引用
        for m in re.finditer(r"(?<![A-Za-z0-9])@([A-Za-z0-9][\w:.#$%&+?<>~/-]*)", line):
            key = m.group(1)
            if key.split(":", 1)[0] in CROSSREF_PREFIXES:
                continue  # 交叉參照,非文獻引用
            used.add(key)
            if key not in defined:
                out.append(err(path, i, f"引用 [@{key}] 不存在於 {bib.name}"))
    # 未被引用的 bib 條目(warn)
    unused = sorted(defined - used)
    if unused and zotero_managed(fm):
        # .bib 由 Zotero collection 整包匯出,本來就比引用的多:併成一行,別淹沒真正的警告
        out.append(warn(bib, 0, f"Zotero collection 中 {len(unused)} 筆未引用"))
        return out
    for key in unused:
        out.append(warn(bib, 0, f"bib 條目 '{key}' 從未被引用(死引用)"))
    return out


def strip_yaml_comment(v: str) -> str:
    """去掉 YAML 行尾註解與引號。split_frontmatter 已 strip 過值,`key: # 註解` 會以 # 開頭。"""
    return re.sub(r"(?:^|\s)#.*$", "", v).strip().strip('"').strip("'")


def zotero_managed(fm: dict) -> bool:
    """frontmatter 有非空的 zotero-collection:,.bib 由 Zotero collection 整包匯出。"""
    return bool(strip_yaml_comment(fm.get("zotero-collection", "")))


def check_images(path: Path, lines: list[str], fm_end: int) -> list[Finding]:
    """Markdown ![](path) 與 LaTeX \\includegraphics{path} 的檔案必須存在。"""
    out = []
    base = path.parent
    pat_md = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
    pat_tex = re.compile(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}")
    for i, line in iter_body(lines, fm_end):
        for m in list(pat_md.finditer(line)) + list(pat_tex.finditer(line)):
            ref = m.group(1).strip().split()[0].strip('"')  # 去掉 markdown title 與引號
            if ref.startswith(("http://", "https://", "data:")):
                continue
            if not (base / ref).exists():
                out.append(err(path, i, f"圖片不存在:{ref}"))
    return out


def count_slides(lines: list[str], fm_end: int) -> int:
    """Marp 分頁:正文中行首 --- 的數量 + 1(首頁不需 ---)。"""
    count = 0
    for i, line in enumerate(lines, start=1):
        if i <= fm_end:
            continue
        if line.strip() == "---":
            count += 1
    return count + 1


# ============================================================
# bib 工具
# ============================================================

def resolve_bib(md_path: Path, fm: dict) -> Path | None:
    cands = []
    if fm.get("bibliography"):
        cands.append(md_path.parent / fm["bibliography"])
    cands.append(md_path.parent / "references.bib")
    for c in cands:
        if c.exists():
            return c
    return None


def parse_bib_keys(bib: Path) -> set[str]:
    text = bib.read_text(encoding="utf-8", errors="replace")
    return set(re.findall(r"@\w+\s*\{\s*([^,\s]+)", text))


# ============================================================
# 檔案分派
# ============================================================

def lint_md(path: Path) -> list[Finding]:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    fm, fm_end = split_frontmatter(lines)
    out = check_em_dash(path, lines, fm_end)
    if str(fm.get("marp", "")).lower() == "true":
        # 簡報
        if not fm.get("theme"):
            out.append(err(path, 1, "marp frontmatter 缺少 theme:"))
        pages = count_slides(lines, fm_end)
        if pages > MAX_SLIDE_PAGES:
            out.append(err(path, 1, f"簡報共 {pages} 頁,超過上限 {MAX_SLIDE_PAGES} 頁"))
    else:
        # 論文 / 報告
        out += check_anchors(path, lines, fm_end)
        out += check_citations(path, fm, lines, fm_end)
        out += check_images(path, lines, fm_end)
        out += check_html_placeholders(path, lines, fm_end)
    return out


def lint_skill(path: Path) -> list[Finding]:
    text = path.read_text(encoding="utf-8", errors="replace")
    out = []
    if not re.search(r"^name:", text, re.M):
        out.append(err(path, 1, "SKILL frontmatter 缺少 name:"))
    if not re.search(r"^description:", text, re.M):
        out.append(err(path, 1, "SKILL frontmatter 缺少 description:"))
    return out


def collect_ci_targets(repo: Path) -> tuple[list[Path], list[Path], list[Path]]:
    """CI 模式要掃的目標:SKILL、論文檔(examples + skeleton)、所有 marp 檔。"""
    skills = sorted(repo.glob("profiles/*/skill/SKILL.md"))
    papers = sorted(repo.glob("examples/*/paper.md")) + sorted(repo.glob("profiles/*/skeleton/paper.md"))
    marps = []
    skip_parts = {".git", "node_modules", ".venv", "venv"}
    for md in repo.rglob("*.md"):
        if skip_parts & set(md.parts):
            continue
        head = md.read_text(encoding="utf-8", errors="replace")[:400]
        if re.search(r"^marp:\s*true", head, re.M):
            marps.append(md)
    return skills, papers, sorted(set(marps))


# ============================================================
# 主程式
# ============================================================

def report(findings: list[Finding]) -> None:
    for f in sorted(findings, key=lambda x: (x.file, x.line)):
        tag = f"{C_RED}ERROR{C_NC}" if f.severity == "error" else f"{C_YEL}WARN {C_NC}"
        loc = f"{f.file}:{f.line}" if f.line else f.file
        print(f"  {tag} {loc}: {f.msg}", file=sys.stderr)


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    strict = "--strict" in argv
    ci = "--ci" in argv

    findings: list[Finding] = []

    if ci:
        repo = Path(__file__).resolve().parent.parent
        skills, papers, marps = collect_ci_targets(repo)
        for s in skills:
            findings += lint_skill(s)
        for p in papers + marps:
            findings += lint_md(p)
        if not strict:
            # CI 只把 error 當關卡;warn(死引用)留給互動式 build / 本機檢查顯示,不在 CI 製造噪音
            findings = [f for f in findings if f.severity == "error"]
    else:
        if not args:
            print("用法: lint.py <file.md> [...]  或  lint.py --ci", file=sys.stderr)
            return 1
        for a in args:
            p = Path(a)
            if not p.exists():
                print(f"  {C_RED}ERROR{C_NC} 找不到檔案:{a}", file=sys.stderr)
                return 1
            findings += lint_skill(p) if p.name == "SKILL.md" else lint_md(p)

    errors = [f for f in findings if f.severity == "error"]
    warns = [f for f in findings if f.severity == "warn"]

    if findings:
        report(findings)
        print(f"\n  {C_RED}{len(errors)} error{C_NC} / {C_YEL}{len(warns)} warn{C_NC}",
              file=sys.stderr)
    else:
        print(f"  {C_GRN}lint 通過,無問題{C_NC}", file=sys.stderr)

    if errors:
        return 1
    if warns and strict:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
