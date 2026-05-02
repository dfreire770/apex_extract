#!/usr/bin/env python3
"""
apex_extract.py
Parses an Oracle APEX application export (.sql) and writes per-page
.sql / .js / .html / .css files for all embedded SQL, PL/SQL, JavaScript, HTML, and CSS.

Usage:
    python apex_extract.py <exported_app.sql> [output_dir]
"""

import re
import sys
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional


# ── String decoding ───────────────────────────────────────────────────────────

def read_quoted(s: str) -> str:
    """Read content of a single-quoted APEX literal; converts '' → '."""
    if not s or s[0] != "'":
        return ""
    i, buf = 1, []
    while i < len(s):
        if s[i] == "'":
            if i + 1 < len(s) and s[i + 1] == "'":
                buf.append("'")
                i += 2
            else:
                break
        else:
            buf.append(s[i])
            i += 1
    return "".join(buf)


def read_join(s: str) -> str:
    """Decode wwv_flow_string.join(wwv_flow_t_varchar2('l1','l2',...))."""
    pos = s.find("wwv_flow_t_varchar2(")
    if pos < 0:
        return ""
    i = pos + len("wwv_flow_t_varchar2(")
    lines: list = []

    while i < len(s):
        while i < len(s) and s[i] in " \t\n\r,":
            i += 1
        if i >= len(s) or s[i] == ")":
            break
        if s[i] != "'":
            i += 1
            continue

        lines.append(read_quoted(s[i:]))

        # Advance i past the closing quote of this token
        i += 1  # skip opening quote
        while i < len(s):
            if s[i] == "'":
                i += 1
                if i < len(s) and s[i] == "'":
                    i += 1          # escaped '' — keep going
                else:
                    break           # real closing quote consumed
            else:
                i += 1

    return "\n".join(lines)


def apex_value(s: str) -> str:
    """Decode an APEX parameter value (text after '=>'). Returns '' for non-text values."""
    s = s.lstrip()
    if not s or s.startswith("null"):
        return ""
    if s.startswith("wwv_flow_string.join"):
        return read_join(s)
    if s.startswith("'"):
        return read_quoted(s)
    return ""


# ── Call parsing ──────────────────────────────────────────────────────────────

def call_end(text: str, start: int) -> int:
    """Return the index just past the closing ')' of a balanced call at *start*."""
    depth, in_q, i = 0, False, start
    while i < len(text):
        c = text[i]
        if in_q:
            if c == "'" and i + 1 < len(text) and text[i + 1] == "'":
                i += 2
                continue
            if c == "'":
                in_q = False
        else:
            if c == "'":
                in_q = True
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return i + 1
        i += 1
    return len(text)


_CALL_RE = re.compile(
    r"(wwv_flow_imp_page|wwv_flow_imp_shared)\.(create_\w+)\s*\("
)


def iter_calls(text: str):
    """Yield (namespace, function_name, raw_call_text) for every APEX API call."""
    for m in _CALL_RE.finditer(text):
        paren_pos = m.end() - 1
        end = call_end(text, paren_pos)
        yield m.group(1), m.group(2), text[m.start():end]


def param(call: str, name: str) -> str:
    """Extract and decode a named parameter from a raw APEX API call string."""
    m = re.search(
        rf"(?:^|,)\s*{re.escape(name)}\s*=>\s*",
        call,
        re.MULTILINE,
    )
    return apex_value(call[m.end():]) if m else ""


_FP_RE = re.compile(r"f\?p=[^:]+:([^:]+):", re.IGNORECASE)


def parse_apex_target(url: str) -> "int | str":
    """Return int page number, 'BACK', 'SELF', or raw url string."""
    if not url:
        return ""
    if "history.back()" in url.lower():
        return "BACK"
    m = _FP_RE.search(url)
    if not m:
        return url
    seg = m.group(1).strip()
    if "APP_PAGE_ID" in seg.upper():
        return "SELF"
    try:
        return int(seg)
    except ValueError:
        return url


# ── Data model ────────────────────────────────────────────────────────────────

@dataclass
class Page:
    page_id: int
    name: str
    comment: str      = ""
    sql_parts: list   = field(default_factory=list)
    js_parts: list    = field(default_factory=list)
    html_parts: list  = field(default_factory=list)
    css_parts: list   = field(default_factory=list)

    @property
    def slug(self) -> str:
        safe = re.sub(r"[^a-z0-9]+", "_", self.name.lower()).strip("_")
        return f"page_{self.page_id:05d}_{safe}"


# ── Output formatting ─────────────────────────────────────────────────────────

def sql_section(title: str, code: str, comment: str = "") -> str:
    bar = "─" * max(0, 64 - len(title) - 6)
    code = code.strip()
    if re.search(r'--.*;$', code):
        # Semicolon is commented out, move it before the comment
        code = re.sub(r'(.*)--(.*);$', r'\1; --\2', code)
    elif not code.endswith(';'):
        code += ';'
    cmt = f"-- {comment}\n" if comment else ""
    return f"-- ── {title} {bar}\n{cmt}{code}\n\n"


def js_section(label: str, code: str = "", comment: str = "") -> str:
    cmt = f"// {comment}\n" if comment else ""
    if code:
        return f"// {label}\n{cmt}{code.strip()}\n\n"
    return f"// {label}\n{cmt}\n"


def html_section(title: str, code: str, comment: str = "") -> str:
    bar = "─" * max(0, 64 - len(title) - 6)
    cmt = f"<!-- {comment} -->\n" if comment else ""
    return f"<!-- ── {title} {bar} -->\n{cmt}{code.strip()}\n\n"


def css_section(title: str, code: str, comment: str = "") -> str:
    bar = "─" * max(0, 64 - len(title) - 6)
    cmt = f"/* {comment} */\n" if comment else ""
    return f"/* ── {title} {bar} */\n{cmt}{code.strip()}\n\n"


def nav_section(title: str, lines: list, comment: str = "") -> str:
    bar = "─" * max(0, 64 - len(title) - 6)
    cmt = f"-- {comment}\n" if comment else ""
    body = "\n".join(f"-- {l}" for l in lines if l)
    return f"-- ── {title} {bar}\n{cmt}{body}\n\n"


def detect_type(code: str) -> str:
    """Heuristically detect if code is HTML, CSS, or SQL based on content."""
    code = code.strip()
    if code.startswith('<') or '</' in code:
        return 'html'
    if '{' in code and '}' in code and ';' in code:
        return 'css'
    return 'sql'


# ── Extractor ─────────────────────────────────────────────────────────────────

_CODE_VALIDATION_TYPES = frozenset({
    "FUNC_BODY_RETURNING_BOOLEAN",
    "PLSQL_EXPRESSION",
    "SQL_EXPRESSION",
    "EXISTS_SQL_QUERY",
    "NOT_EXISTS_SQL_QUERY",
})

_SKIP_PLUG_TYPES = frozenset({
    "NATIVE_BREADCRUMB",
    "NATIVE_LIST",
})

_SKIP_COL_TYPES = frozenset({
    "NATIVE_ROW_ACTION",
    "NATIVE_ROW_SELECTOR",
})


class Extractor:
    def __init__(self):
        self.pages: dict      = {}
        self.shared_lovs: list = []
        self.da_events: dict  = {}   # event_id → metadata dict
        self.buttons: dict    = {}   # button apex_id → button_name
        self.lov_names: dict  = {}   # LOV apex_id → LOV name
        self.nav_links: list  = []   # {"src_pid", "target", "label", "kind"}
        self._pid: int        = 0    # current page id while scanning
        self._plug_name: str  = ""   # current region name for column association

    def process(self, ns: str, fn: str, call: str) -> None:
        handler = getattr(self, f"_on_{fn}", None)
        if handler:
            handler(call)

    # ── Page ─────────────────────────────────────────────────────────────────

    def _on_create_page(self, call: str) -> None:
        m = re.search(r"p_id\s*=>\s*(\d+)", call)
        if not m:
            return
        pid  = int(m.group(1))
        name = param(call, "p_name") or f"Page {pid}"
        self._pid = pid
        if pid not in self.pages:
            self.pages[pid] = Page(pid, name)
        page = self.pages[pid]
        page.comment = param(call, "p_page_comment") or page.comment

        js_onload = param(call, "p_javascript_code_onload")
        if js_onload:
            page.js_parts.append(
                js_section("Page onload (p_javascript_code_onload)", js_onload)
            )
        css = param(call, "p_inline_css")
        if css:
            page.css_parts.append(
                css_section(f"Page {pid} — inline CSS", css)
            )

    # ── Shared LOVs ───────────────────────────────────────────────────────────

    def _on_create_list_of_values(self, call: str) -> None:
        lov_name = param(call, "p_lov_name")
        m = re.search(r"p_id\s*=>\s*wwv_flow_imp\.id\((\d+)\)", call)
        if m:
            self.lov_names[m.group(1)] = lov_name
        location = param(call, "p_location")
        src_type = param(call, "p_source_type")
        query    = param(call, "p_lov_query")
        tbl      = param(call, "p_query_table")
        ret_col  = param(call, "p_return_column_name")
        dsp_col  = param(call, "p_display_column_name")
        sort_col = param(call, "p_default_sort_column_name") or dsp_col

        if location == "STATIC":
            self.shared_lovs.append(
                f"-- LOV: {lov_name} (static — defined via create_static_lov_data)\n\n"
            )
        elif src_type == "TABLE" and tbl:
            q = (f"SELECT {ret_col} r, {dsp_col} d\n"
                 f"FROM   {tbl}\n"
                 f"ORDER BY {sort_col};")
            self.shared_lovs.append(sql_section(f"LOV: {lov_name}", q))
        elif query and not query.startswith("."):
            self.shared_lovs.append(sql_section(f"LOV: {lov_name}", query))

    # ── Regions ───────────────────────────────────────────────────────────────

    def _on_create_page_plug(self, call: str) -> None:
        page = self._page()
        if page is None:
            return
        region_name = param(call, "p_plug_name")
        self._plug_name = region_name
        src_type    = param(call, "p_plug_source_type") or ""
        query_type  = param(call, "p_query_type") or ""
        query_table = param(call, "p_query_table") or ""
        body_lang   = param(call, "p_function_body_language") or ""
        source      = param(call, "p_plug_source") or ""
        disp_cond   = param(call, "p_plug_display_when_condition") or ""
        disp_type   = param(call, "p_plug_display_condition_type") or ""
        plug_cmt    = param(call, "p_plug_comment") or ""

        if src_type in _SKIP_PLUG_TYPES:
            return
        if src_type.startswith("PLUGIN_"):
            cmt_line = f"\n-- {plug_cmt}" if plug_cmt else ""
            page.sql_parts.append(
                f"-- Region: {region_name} — plugin {src_type} (no SQL){cmt_line}\n\n"
            )
            return

        if source and body_lang.upper() == "PLSQL":
            page.sql_parts.append(
                sql_section(f"Region: {region_name} (dynamic PL/SQL)", source, plug_cmt)
            )
        elif source:
            typ = detect_type(source)
            if typ == 'html':
                page.html_parts.append(
                    html_section(f"Region: {region_name} ({src_type or 'static'})", source, plug_cmt)
                )
            elif typ == 'css':
                page.css_parts.append(
                    css_section(f"Region: {region_name} ({src_type or 'static'})", source, plug_cmt)
                )
            else:
                page.sql_parts.append(
                    sql_section(f"Region: {region_name} ({src_type or 'static'})", source, plug_cmt)
                )
        elif query_type == "TABLE" and query_table:
            cmt_line = f"\n-- {plug_cmt}" if plug_cmt else ""
            page.sql_parts.append(
                f"-- Region: {region_name} ({src_type}) — source table: {query_table}{cmt_line}\n\n"
            )

        if disp_cond and disp_type in ("EXISTS", "NOT_EXISTS", "PLSQL_EXPRESSION"):
            page.sql_parts.append(
                sql_section(
                    f"Region: {region_name} — display condition ({disp_type})",
                    disp_cond,
                )
            )

    def _on_create_report_region(self, call: str) -> None:
        page = self._page()
        if page is None:
            return
        name      = param(call, "p_name")
        source    = param(call, "p_source")
        disp_cond = param(call, "p_display_when_condition") or ""
        disp_type = param(call, "p_display_condition_type") or ""
        plug_cmt  = param(call, "p_plug_comment") or ""

        if source:
            page.sql_parts.append(sql_section(f"Region: {name} (SQL report)", source, plug_cmt))
        if disp_cond and disp_type in ("EXISTS", "NOT_EXISTS", "PLSQL_EXPRESSION"):
            page.sql_parts.append(
                sql_section(
                    f"Region: {name} — display condition ({disp_type})", disp_cond
                )
            )

    # ── Region columns ────────────────────────────────────────────────────────

    def _on_create_region_column(self, call: str) -> None:
        page = self._page()
        if page is None:
            return
        col_name  = param(call, "p_name")
        item_type = param(call, "p_item_type") or ""
        heading   = param(call, "p_heading") or col_name
        lov_type  = param(call, "p_lov_type") or ""
        lov_src   = param(call, "p_lov_source") or ""
        link_tgt  = param(call, "p_link_target") or ""
        link_txt  = param(call, "p_link_text") or ""
        col_cmt   = param(call, "p_column_comment") or ""

        if item_type in _SKIP_COL_TYPES:
            return

        region     = self._plug_name or "?"
        type_label = item_type.replace("NATIVE_", "").replace("_APEX", "").replace("_", " ").title()
        is_pk      = bool(re.search(r"p_is_primary_key\s*=>\s*true", call, re.IGNORECASE))
        is_req     = bool(re.search(r"p_is_required\s*=>\s*true", call, re.IGNORECASE))
        is_ro      = bool(re.search(r"p_is_query_only\s*=>\s*true", call, re.IGNORECASE))

        lines = [f"Name: {col_name}  |  Type: {type_label}"]

        flags = []
        if is_pk:
            flags.append("PK")
        if is_req:
            flags.append("required")
        if is_ro:
            flags.append("read-only")
        if flags:
            lines.append("Flags: " + ", ".join(flags))

        if lov_type == "SHARED":
            m = re.search(r"p_lov_id\s*=>\s*wwv_flow_imp\.id\((\d+)\)", call)
            if m:
                lines.append(f"LOV: {self.lov_names.get(m.group(1), f'LOV#{m.group(1)}')}")

        if link_tgt:
            lines.append(f"Link: {link_tgt}")
            if link_txt:
                lines.append(f"Link text: {link_txt}")
            if "f?p=" in link_tgt.lower():
                target = parse_apex_target(link_tgt)
                if target != "":
                    self.nav_links.append({"src_pid": self._pid, "target": target,
                                           "label": heading or col_name, "kind": "column link"})

        page.sql_parts.append(nav_section(f"Column: {heading} [{region}]", lines, col_cmt))

        if lov_src and not lov_src.startswith("."):
            page.sql_parts.append(sql_section(f"Column: {heading} [{region}] — LOV", lov_src))

    # ── Page items ────────────────────────────────────────────────────────────

    def _on_create_page_item(self, call: str) -> None:
        page = self._page()
        if page is None:
            return
        iname    = param(call, "p_name")
        src      = param(call, "p_source")
        src_type = param(call, "p_source_type") or ""
        src_lang = param(call, "p_source_language") or ""
        lov      = param(call, "p_lov")
        disp_w   = param(call, "p_display_when")
        disp_t   = param(call, "p_display_when_type") or ""
        item_cmt = param(call, "p_item_comment") or ""

        if src and src_type in ("QUERY", "FUNCTION_BODY"):
            lang = "PL/SQL" if "PLSQL" in src_lang.upper() else "SQL"
            page.sql_parts.append(
                sql_section(f"Item: {iname} — source ({lang})", src, item_cmt)
            )
        if lov and not lov.startswith("."):
            page.sql_parts.append(
                sql_section(f"Item: {iname} — inline LOV", lov, item_cmt if not src else "")
            )
        if disp_w and disp_t in ("EXPRESSION", "PLSQL", "EXISTS", "NOT_EXISTS"):
            page.sql_parts.append(
                sql_section(f"Item: {iname} — display condition", disp_w)
            )

    # ── Processes ─────────────────────────────────────────────────────────────

    def _on_create_page_process(self, call: str) -> None:
        page = self._page()
        if page is None:
            return
        pname    = param(call, "p_process_name")
        ptype    = param(call, "p_process_type") or ""
        ppoint   = param(call, "p_process_point") or ""
        code     = param(call, "p_process_sql_clob")
        proc_cmt = param(call, "p_process_comment") or ""
        if code and ptype == "NATIVE_PLSQL":
            page.sql_parts.append(
                sql_section(f"Process: {pname} ({ppoint})", code, proc_cmt)
            )

    # ── Validations ───────────────────────────────────────────────────────────

    def _on_create_page_validation(self, call: str) -> None:
        page = self._page()
        if page is None:
            return
        vname   = param(call, "p_validation_name")
        vtype   = param(call, "p_validation_type") or ""
        code    = param(call, "p_validation")
        error   = param(call, "p_error_message")
        val_cmt = param(call, "p_validation_comment") or ""
        if code and vtype in _CODE_VALIDATION_TYPES:
            body = code
            if error:
                body += f"\n-- Error: {error}"
            page.sql_parts.append(sql_section(f"Validation: {vname} ({vtype})", body, val_cmt))

    # ── Dynamic actions ───────────────────────────────────────────────────────

    def _on_create_page_da_event(self, call: str) -> None:
        m = re.search(r"p_id\s*=>\s*wwv_flow_imp\.id\((\d+)\)", call)
        if m:
            self.da_events[m.group(1)] = {
                "name":    param(call, "p_name"),
                "element": (param(call, "p_triggering_element")
                            or param(call, "p_triggering_element_type")),
                "event":   param(call, "p_bind_event_type"),
                "comment": param(call, "p_event_comment"),
            }

    def _on_create_page_da_action(self, call: str) -> None:
        page = self._page()
        if page is None:
            return
        action = param(call, "p_action") or ""
        result = param(call, "p_event_result") or "TRUE"
        m = re.search(r"p_event_id\s*=>\s*wwv_flow_imp\.id\((\d+)\)", call)
        ev     = self.da_events.get(m.group(1), {}) if m else {}
        ev_cmt = ev.get("comment", "") or ""

        label = (
            f"DA: {ev.get('name', 'DA')} | "
            f"element: {ev.get('element', '')} | "
            f"event: {ev.get('event', '')} | "
            f"when: {result}"
        )

        if action == "NATIVE_JAVASCRIPT_CODE":
            js_code = param(call, "p_attribute_01")
            if js_code:
                page.js_parts.append(js_section(label, js_code, ev_cmt))
        else:
            affected = param(call, "p_affected_elements_type") or ""
            suffix   = f" → {action}" + (f" ({affected})" if affected else "")
            cmt_line = f"\n// {ev_cmt}" if ev_cmt else ""
            page.js_parts.append(f"// {label}{suffix}{cmt_line}\n\n")

    # ── Buttons ───────────────────────────────────────────────────────────────

    def _on_create_page_button(self, call: str) -> None:
        page = self._page()
        if page is None:
            return
        m = re.search(r"p_id\s*=>\s*wwv_flow_imp\.id\((\d+)\)", call)
        btn_id    = m.group(1) if m else None
        btn_name  = param(call, "p_button_name")
        btn_label = param(call, "p_button_image_alt") or btn_name
        action    = param(call, "p_button_action") or ""
        url       = param(call, "p_button_redirect_url") or ""
        cond      = param(call, "p_button_condition") or ""
        cond_type = param(call, "p_button_condition_type") or ""
        btn_cmt   = param(call, "p_button_comment") or ""

        if btn_id and btn_name:
            self.buttons[btn_id] = btn_name

        if action in ("REDIRECT_PAGE", "REDIRECT_URL") and url:
            target = parse_apex_target(url)
            if target != "":
                self.nav_links.append({"src_pid": self._pid, "target": target,
                                       "label": btn_label, "kind": "button"})

        lines = [f"Action: {action}"]
        if url:
            lines.append(f"URL: {url}")
        if cond:
            lines.append(f"Condition: {cond} ({cond_type})")

        page.sql_parts.append(nav_section(f"Button: {btn_label}", lines, btn_cmt))

    # ── Branches ──────────────────────────────────────────────────────────────

    def _on_create_page_branch(self, call: str) -> None:
        page = self._page()
        if page is None:
            return
        branch_name = param(call, "p_branch_name") or ""
        action      = param(call, "p_branch_action") or ""
        point       = param(call, "p_branch_point") or ""
        seq_m       = re.search(r"p_branch_sequence\s*=>\s*(\d+)", call)
        seq         = seq_m.group(1) if seq_m else ""
        btn_m       = re.search(r"p_branch_when_button_id\s*=>\s*wwv_flow_imp\.id\((\d+)\)", call)
        btn_name    = self.buttons.get(btn_m.group(1), btn_m.group(1)) if btn_m else ""
        branch_cmt  = param(call, "p_branch_comment") or ""

        if action:
            target = parse_apex_target(action)
            label  = branch_name or f"Branch seq {seq}"
            if btn_name:
                label = f"{label} (via {btn_name})"
            if target != "":
                self.nav_links.append({"src_pid": self._pid, "target": target,
                                       "label": label, "kind": "branch"})

        title = f"Branch: {branch_name}" if branch_name else f"Branch (seq {seq})"

        lines = [f"Point: {point}" + (f"  Seq: {seq}" if seq else "")]
        if action:
            lines.append(f"URL: {action}")
        if btn_name:
            lines.append(f"When button: {btn_name}")

        page.sql_parts.append(nav_section(title, lines, branch_cmt))

    # ── Helper ────────────────────────────────────────────────────────────────

    def _page(self) -> Optional[Page]:
        return self.pages.get(self._pid)


# ── File I/O ──────────────────────────────────────────────────────────────────

def _write(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    print(f"  {path.name}")


def _write_nav_map(nav_links: list, pages: dict, out_dir: Path) -> None:
    from collections import defaultdict
    by_page = defaultdict(list)
    for edge in nav_links:
        by_page[edge["src_pid"]].append(edge)

    lines = ["# Navigation Map\n"]
    for pid in sorted(by_page):
        page  = pages.get(pid)
        title = f"{pid} — {page.name}" if page else str(pid)
        lines += [f"\n## Page {title}\n",
                  "| Label | Kind | Target |",
                  "|---|---|---|"]
        for edge in by_page[pid]:
            target = edge["target"]
            if target == "BACK":
                tgt_str = "*(browser back)*"
            elif target == "SELF":
                tgt_str = "*(self — resets page)*"
            elif isinstance(target, int):
                tgt_page = pages.get(target)
                if tgt_page:
                    suffix  = " *(self)*" if target == pid else ""
                    tgt_str = f"[{target} — {tgt_page.name}]({tgt_page.slug}.sql){suffix}"
                else:
                    tgt_str = f"{target} *(unknown page)*"
            else:
                tgt_str = f"*(unresolvable: {str(target)[:80]})*"
            lines.append(f"| {edge['label']} | {edge['kind']} | {tgt_str} |")

    _write(out_dir / "navigation_map.md", "\n".join(lines) + "\n")


def extract(src_path: Path, out_dir: Path) -> None:
    text = src_path.read_text(encoding="utf-8", errors="replace")
    out_dir.mkdir(parents=True, exist_ok=True)

    ex = Extractor()
    for ns, fn, call in iter_calls(text):
        ex.process(ns, fn, call)

    if ex.shared_lovs:
        _write(
            out_dir / "shared_lovs.sql",
            "-- ============================================================\n"
            "-- Shared LOVs\n"
            "-- ============================================================\n\n"
            + "".join(ex.shared_lovs),
        )

    sql_count = js_count = html_count = css_count = 0
    for page in sorted(ex.pages.values(), key=lambda p: p.page_id):
        cmt_line = f"-- {page.comment}\n" if page.comment else ""
        hdr_sql = (
            "-- ============================================================\n"
            f"-- Page {page.page_id}: {page.name}\n"
            f"{cmt_line}"
            "-- ============================================================\n\n"
        )
        hdr_js = hdr_sql.replace("--", "//")
        hdr_html = hdr_sql.replace("--", "<!--").replace("\n", " -->\n").replace("-- ============================================================\n", "<!-- ============================================================ -->\n")
        hdr_css = hdr_sql.replace("--", "/*").replace("\n", " */\n").replace("-- ============================================================\n", "/* ============================================================ */\n")

        if page.sql_parts:
            _write(out_dir / f"{page.slug}.sql", hdr_sql + "".join(page.sql_parts))
            sql_count += 1
        if page.js_parts:
            _write(out_dir / f"{page.slug}.js", hdr_js + "".join(page.js_parts))
            js_count += 1
        if page.html_parts:
            _write(out_dir / f"{page.slug}.html", hdr_html + "".join(page.html_parts))
            html_count += 1
        if page.css_parts:
            _write(out_dir / f"{page.slug}.css", hdr_css + "".join(page.css_parts))
            css_count += 1

    if ex.nav_links:
        _write_nav_map(ex.nav_links, ex.pages, out_dir)

    nav_count = 1 if ex.nav_links else 0
    total = sql_count + js_count + html_count + css_count + (1 if ex.shared_lovs else 0) + nav_count
    print(f"\nDone — {len(ex.pages)} pages → {sql_count} .sql, {js_count} .js, "
          f"{html_count} .html, {css_count} .css, "
          f"{1 if ex.shared_lovs else 0} shared_lovs.sql, {nav_count} navigation_map.md"
          f"  ({total} files) in {out_dir}/")


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python apex_extract.py <exported_app.sql> [output_dir]")
        #C:\Users\DFreire\AppData\Local\Programs\Python\Python312\python.exe c:/Users/DFreire/Desktop/Projects/Apex/scripts/apex_extract.py f200.sql f200
        sys.exit(1)

    src  = Path(sys.argv[1])
    dest = Path(sys.argv[2]) if len(sys.argv) > 2 else src.parent / "extracted"

    if not src.exists():
        print(f"File not found: {src}")
        sys.exit(1)

    extract(src, dest)