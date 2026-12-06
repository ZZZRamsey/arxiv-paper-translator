"""Download, translate, build and package a versioned arXiv manuscript."""

import argparse
import errno
import getpass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tarfile
import zipfile
from pathlib import Path

import requests
from pypdf.errors import PdfReadError

from .source import digest, extract, fetch, lock_version, normalize, validate_pdf
from .sandbox import command_for, detect_engine, find_executable
from .navigation import HOOK, build_with_returns
from .translate import (DEFAULT_MODEL, LOCAL_HOST, LOCAL_MODEL, OPENAI_ENDPOINT, Translator,
                        bilingual_title, title_content)
from .verify import check_titles, direct_links, inspect_pdf, render_hashes, verify_bibliography
from .zotero import ZoteroDuplicate, attach_pdf as attach_to_zotero
from .settings import local_settings
from .glossary import merge as merge_terms, read_files
from .logging import log
from .runtime import default_output
from . import texcache
from .fonts import ensure_cjk_font
from .ollama import ensure_server, text_only

COMMENT = re.compile(r"(?<!\\)%[^\n]*")
INPUT = re.compile(r"\\(?:input|include|subfile)(?![A-Za-z@])\s*(?:\{([^{}]+)\}|([^\s%{}\\]+))")
IMPORT = re.compile(
    r"\\(?:subimport|import|includefrom|inputfrom|subinputfrom)(?![A-Za-z@])\s*"
    r"\{([^{}]*)\}\s*\{([^{}]+)\}"
)
ROOT_EXTENSIONS = {".tex", ".ltx", ".latex"}
STYLE_EXTENSIONS = {".sty", ".cls", ".def", ".cfg", ".clo", ".fd", ".bbx", ".cbx", ".ldf", ".inc"}

# XeTeX's Latin Modern fonts do not contain Devanagari glyphs.  Translated
# papers occasionally retain Hindi/Sanskrit examples from the source, so
# keep those runs together and render them with macOS's Unicode Devanagari
# font instead of letting XeTeX silently drop the characters.
DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]+")
DEVANAGARI_PREAMBLE = r"\newfontfamily\arxivtranslatorDevanagari[Script=Devanagari]{ITF Devanagari}"
GEORGIAN_RE = re.compile(r"[\u10A0-\u10FF\u2D00-\u2D2F]+")
GEORGIAN_PREAMBLE = (
    r"\newfontfamily\arxivtranslatorGeorgian[Script=Georgian,"
    r"Path=/System/Library/Fonts/]{SFGeorgian.ttf}"
)
CJK_MATH_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff01-\uff60]+")
MATH_ENV_RE = re.compile(
    r"\\begin\{(equation\*?|align\*?|alignat\*?|gather\*?|multline\*?|"
    r"displaymath|math|array|cases|split|aligned|alignedat|flalign\*?|matrix|"
    r"pmatrix|bmatrix|Bmatrix|vmatrix|Vmatrix)\}(.*?)"
    r"\\end\{\1\}", re.DOTALL,
)


def wrap_devanagari(text):
    return DEVANAGARI_RE.sub(
        lambda match: r"{\arxivtranslatorDevanagari " + match.group(0) + "}", text
    )


def wrap_georgian(text):
    return GEORGIAN_RE.sub(
        lambda match: r"{\arxivtranslatorGeorgian " + match.group(0) + "}", text
    )


def _wrap_cjk_math_body(text):
    return CJK_MATH_RE.sub(lambda match: r"\text{" + match.group(0) + "}", text)


def _wrap_cjk_delimited(text, opening, closing):
    """Wrap CJK runs in balanced ``opening ... closing`` math spans."""
    result, position = [], 0
    while position < len(text):
        start = text.find(opening, position)
        while start >= 0 and start > 0 and text[start - 1] == "\\":
            start = text.find(opening, start + len(opening))
        if start < 0:
            result.append(text[position:])
            break
        end = text.find(closing, start + len(opening))
        while end >= 0 and end > 0 and text[end - 1] == "\\":
            end = text.find(closing, end + len(closing))
        if end < 0:
            result.append(text[position:])
            break
        result.append(text[position:start + len(opening)])
        result.append(_wrap_cjk_math_body(text[start + len(opening):end]))
        result.append(text[end:end + len(closing)])
        position = end + len(closing)
    return "".join(result)


def _wrap_cjk_dollars(text):
    """Wrap balanced inline/display dollar math without swallowing bad source."""
    result, position, active, start = [], 0, None, None
    index = 0
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        delimiter = "$$" if text.startswith("$$", index) else ("$" if text[index] == "$" else None)
        if not delimiter:
            index += 1
            continue
        if active is None:
            result.append(text[position:index + len(delimiter)])
            active, start, position = delimiter, index + len(delimiter), index + len(delimiter)
            index = position
            continue
        if delimiter == active:
            result.append(_wrap_cjk_math_body(text[start:index]))
            result.append(delimiter)
            position = index + len(delimiter)
            active, start = None, None
            index = position
            continue
        index += len(delimiter)
    if active is None:
        result.append(text[position:])
    else:
        # Leave an unmatched delimiter span exactly as it was.
        result.append(text[position:])
    return "".join(result)


def wrap_cjk_math(text):
    """Make Chinese inserted in math mode use a Unicode text font.

    XeTeX treats a bare Han run between ``$...$`` or in an equation as a math
    symbol and falls back to Latin Modern, which emits a missing-character
    error.  Put those runs in ``\text{...}``; normal prose and source-owned
    English math remain untouched.
    """
    text = MATH_ENV_RE.sub(
        lambda match: match.group(0).replace(match.group(2), _wrap_cjk_math_body(match.group(2)), 1),
        text,
    )
    # Handle explicit delimiters conservatively; malformed model output with
    # an unmatched dollar must not turn the remainder of a section into math.
    text = _wrap_cjk_delimited(text, r"\[", r"\]")
    text = _wrap_cjk_delimited(text, r"\(", r"\)")
    return text


def root_candidates(source):
    source = source.resolve()
    candidates = []
    for path in sorted(path for path in source.rglob("*")
                       if path.is_file() and path.suffix.lower() in ROOT_EXTENSIONS):
        text = COMMENT.sub("", path.read_text(encoding="utf-8-sig", errors="replace"))
        # A few arXiv packages keep the document class in an imported
        # preamble. The actual entry point still has \begin{document}; treat
        # a conventional main.tex as a root even when it does not repeat the
        # \documentclass command itself.
        has_document = bool(re.search(r"\\document(?:class|style)\b", text))
        has_begin = r"\begin{document}" in text
        if (has_document and has_begin) or (path.name in {"main.tex", "main.ltx", "main.latex"} and has_begin):
            candidates.append(path)
    return candidates


def locate_root(source, override=None):
    source = source.resolve()
    candidates = root_candidates(source)
    if override:
        path = (source / override).resolve()
        if path not in candidates:
            raise ValueError("--root 必须指定源码包内的文档根 TeX")
        return path
    for main_name in ("main.tex", "main.ltx", "main.latex"):
        if source / main_name in candidates:
            return source / main_name
    readme = source / "00README.json"
    if readme.is_file():
        try:
            data = json.loads(readme.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"源码 00README.json 无法解析：{error}") from error
        if not isinstance(data, dict) or not isinstance(data.get("sources", []), list):
            raise ValueError("源码 00README.json 的 sources 字段格式无效")
        hints = {entry.get("filename") for entry in data["sources"]
                 if isinstance(entry, dict) and entry.get("usage") == "toplevel"}
        selected = [p for p in candidates if p.relative_to(source).as_posix() in hints]
        if len(selected) == 1:
            return selected[0]
    if len(candidates) != 1:
        names = ", ".join(str(p.relative_to(source)) for p in candidates)
        raise ValueError(f"无法唯一确定根 TeX，可用 --root 指定。候选：{names or '无'}")
    return candidates[0]


def input_tree(root, source):
    root, source = root.resolve(), source.resolve()

    def canonical_existing(path):
        """Return the path with the spelling used on disk.

        macOS commonly uses a case-insensitive filesystem.  A source can
        therefore contain ``\input{tables/Cot}`` while the actual file is
        ``tables/CoT.tex``.  Keeping the requested spelling would create a
        second path in the translated tree and later make the source
        integrity check report a false mutation.
        """
        path = path.resolve()
        current = Path(path.anchor)
        for part in path.parts[1:]:
            if not current.is_dir():
                return path
            exact = current / part
            try:
                match = next((child for child in current.iterdir()
                              if child.name.casefold() == part.casefold()), None)
            except OSError:
                return path
            current = match or exact
        return current

    documents = {}
    visited = set()
    pending = [(root, False)]
    while pending:
        path, protected = pending.pop()
        if (path, protected) in visited:
            continue
        visited.add((path, protected))
        text = path.read_text(encoding="utf-8-sig")
        clean = COMMENT.sub("", text)
        # Included table files can consist of a naked tabular fragment.
        table = path != root and (
            any(part.lower() in ("tables", "table", "appx_tables", "figures", "trajectories")
                for part in path.relative_to(source).parts[:-1])
            or bool(re.match(r"\s*\\begin\{(?:tabular|longtable)", clean))
        )
        if not protected:
            documents[path] = (text, path == root, table)
        preamble_end = clean.find(r"\begin{document}") if path == root else -1
        for match in IMPORT.finditer(clean):
            directory, name = (part.strip() for part in match.groups())
            choices = (name, name + ".tex", name + ".ltx", name + ".latex")
            for parent in (path.parent, root.parent):
                base = (parent / directory).resolve()
                found = [canonical_existing(base / choice) for choice in choices]
                found = [target for target in found if target.is_relative_to(source) and target.is_file()]
                if found:
                    pending.append((found[0], protected or match.start() < preamble_end))
                    break
            else:
                raise ValueError(f"无法解析 TeX 导入 {directory!r}/{name!r}（{path.relative_to(source)}）")
        for match in INPUT.finditer(clean):
            braced, bare = match.groups()
            # Authors sometimes write ``\input{ section/foo}``; TeX ignores
            # the padding, so the source walker must do the same.
            name = (braced or bare).strip()
            choices = (name, name + ".tex", name + ".ltx", name + ".latex")
            for parent in (root.parent, path.parent):
                found = [canonical_existing(parent / choice) for choice in choices]
                found = [target for target in found if target.is_relative_to(source) and target.is_file()]
                if found:
                    pending.append((found[0], protected or match.start() < preamble_end))
                    break
            else:
                raise ValueError(f"无法解析 TeX 输入 {name!r}（{path.relative_to(source)}）")
    return documents


FETCH_PACKAGES = False


def build(root, target, log, source=None, engine=None):
    """Compile offline; with --fetch-packages, download TeX files the run could not find."""
    asked = set()
    while True:
        online = FETCH_PACKAGES and (engine or detect_engine(source or root.parent, root)) == "tectonic"
        if online and not texcache.CACHE.is_dir():
            texcache.warm()
        try:
            return build_once(root, target, log, source, engine)
        except ValueError:
            if not online:
                raise
            output = "\n".join(path.read_text(encoding="utf-8", errors="replace")
                               for path in [log, *target.glob("*.log")] if path.is_file())
            names = [name for name in texcache.missing_files(output) if name not in asked]
            if not names or len(asked) > 40:
                raise
            asked.update(names)
            texcache.fetch(names)


XETEX_GRAPHIC_ERROR = re.compile(
    r"Unable to load picture or PDF file ['\"]([^'\"]+\.pdf)['\"]",
    re.IGNORECASE,
)


def repair_xetex_graphics(source, log):
    """Convert PDF figures that xdvipdfmx cannot decode to PNG fallbacks.

    Some arXiv packages contain otherwise valid PDF figures generated by
    Quartz or a recent graphics tool.  pdfTeX accepts them, while the local
    xdvipdfmx rejects the embedded image format with ``not a recognized image
    format``.  The source paper is unchanged; only the isolated translated
    tree gets a lossless-enough 150 dpi PNG replacement for the failed figure.
    """
    if not log.is_file():
        return []
    output = log.read_text(encoding="utf-8", errors="replace")
    # TeX wraps long diagnostic paths at 79 columns, sometimes in the
    # middle of a filename.  Join those visual line breaks before resolving
    # the asset in the isolated source tree.
    names = list(dict.fromkeys(re.sub(r"\s+", "", name)
                               for name in XETEX_GRAPHIC_ERROR.findall(output)))
    if not names:
        return []
    pdftoppm = find_executable("pdftoppm")
    if not pdftoppm:
        return []
    changed = []
    source = source.resolve()
    for name in names:
        relative = Path(name)
        candidates = []
        if not relative.is_absolute():
            candidates.append(source / relative)
        candidates.extend(path for path in source.rglob(relative.name)
                          if path not in candidates)
        pdf = next((path for path in candidates if path.is_file()), None)
        if not pdf:
            continue
        png = pdf.with_suffix(".png")
        try:
            if not png.is_file():
                subprocess.run(
                    [pdftoppm, "-png", "-singlefile", "-r", "150", str(pdf),
                     str(png.with_suffix(""))],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    timeout=180,
                )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
        replacement = relative.with_suffix(".png").as_posix()
        needle = relative.as_posix()
        for path in sorted(source.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in ROOT_EXTENSIONS | STYLE_EXTENSIONS:
                continue
            try:
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                continue
            updated = text.replace(needle, replacement)
            if updated != text:
                path.write_text(updated, encoding="utf-8")
                changed.append(path.relative_to(source).as_posix())
    return sorted(set(changed))


def build_once(root, target, log, source=None, engine=None):
    target.mkdir(exist_ok=True, parents=True)
    source = source or root.parent
    engine = engine or detect_engine(source, root)
    # TeX writes auxiliary files next to each \include/\input path under the
    # output directory.  Create matching directories up front; otherwise a
    # valid source such as \include{sections/appendix} fails with
    # "I can't write ... .aux" in the isolated build.
    for directory in source.rglob("*"):
        if directory.is_dir():
            (target / directory.relative_to(source)).mkdir(parents=True, exist_ok=True)
    if engine == "tectonic":
        engine_args = ["--keep-logs", "--outdir", str(target), "--", root.name]
        working_directory = root.parent
    elif engine in ("pdflatex", "xelatex"):
        engine_args = ["-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error", "-file-line-error",
                       "-output-directory", str(target), root.name]
        working_directory = root.parent
    else:
        raise ValueError(f"不支持的 TeX 编译引擎：{engine}")
    if engine == "xelatex":
        # xdvipdfmx resolves image and TFM paths from its output directory.
        # Some arXiv sources include stale auxiliary files (for example
        # ``main.brf`` from a prior page-backref build). Linking those files
        # into the output directory makes XeTeX try to overwrite a symlink
        # back into the immutable source tree. Copy auxiliary files instead,
        # so the compiler can safely regenerate them.
        auxiliary_suffixes = {
            ".acn", ".acr", ".alg", ".aux", ".bcf", ".blg", ".brf", ".fdb_latexmk",
            ".fls", ".glo", ".glg", ".gls", ".idx", ".ilg", ".ind", ".lof", ".log",
            ".lot", ".nav", ".out", ".run.xml", ".snm", ".synctex", ".toc", ".vrb",
            ".xdv",
        }
        for item in source.iterdir():
            link = target / item.name
            if link.exists() or link.is_symlink():
                continue
            try:
                if item.is_file() and (item.suffix.lower() in auxiliary_suffixes
                                       or item.name == f"{root.stem}.pdf"):
                    shutil.copy2(item, link)
                else:
                    link.symlink_to(item, target_is_directory=item.is_dir())
            except OSError:
                pass
        font_dir = source / "NVIDIA-Sans-Font-TTF"
        if font_dir.is_dir():
            tfm_dir = target / "fonts" / "tfm"
            tfm_dir.mkdir(parents=True, exist_ok=True)
            for tfm in font_dir.glob("*.tfm"):
                link = tfm_dir / tfm.name
                if not link.exists():
                    try:
                        link.symlink_to(tfm)
                    except OSError:
                        pass
    with log.open("w", encoding="utf-8") as stream:
        passes = 1 if engine == "tectonic" else 3
        result = None

        def execute(command, cwd, environment, phase):
            phase_started = time.monotonic()
            try:
                result = subprocess.run(command, cwd=cwd, stdout=stream,
                                        stderr=subprocess.STDOUT, timeout=360, env=environment)
                stream.write(f"[{time.strftime('%H:%M:%S')}] {phase} 用时 "
                             f"{time.monotonic() - phase_started:.1f} 秒\n")
                return result
            except subprocess.TimeoutExpired as error:
                stream.write(f"\n[{time.strftime('%H:%M:%S')}] {phase} 超时（360 秒）\n")
                raise ValueError(f"LaTeX 编译超时（{phase}，超过 360 秒），日志：{log}") from error

        for attempt in range(passes):
            command, environment = command_for(source, target, engine_args, engine=engine)
            if engine == "xelatex":
                environment["TEXMFHOME"] = str(target)
                environment["TEXMFVAR"] = str(target / "texmf-var")
                environment["TEXMFCONFIG"] = str(target / "texmf-config")
                # XeTeX/fontspec does not search fonts bundled in an arXiv
                # source tree by default. Expose local TTF/OTF folders so
                # templates such as AI2's Manrope style compile offline.
                font_dirs = sorted({str(path.parent) for path in source.rglob("*")
                                    if path.is_file()
                                    and path.suffix.lower() in {".ttf", ".otf", ".ttc"}})
                if font_dirs:
                    environment["OSFONTDIR"] = os.pathsep.join(font_dirs)
            stream.write(f"\n[{time.strftime('%H:%M:%S')}] === {engine} pass {attempt + 1} ===\n")
            result = execute(command, working_directory, environment,
                             f"{engine} pass {attempt + 1}")
            if result.returncode:
                break
        if result and result.returncode == 0 and engine in ("pdflatex", "xelatex") and not root.with_suffix(".bbl").is_file():
            aux = target / f"{root.stem}.aux"
            if aux.is_file() and r"\bibdata" in aux.read_text(encoding="utf-8", errors="replace"):
                command, environment = command_for(source, target, [root.stem], engine="bibtex")
                environment["BIBINPUTS"] = f"{root.parent}:{target}:"
                environment["BSTINPUTS"] = f"{root.parent}:{target}:"
                stream.write(f"\n[{time.strftime('%H:%M:%S')}] === bibtex ===\n")
                result = execute(command, target, environment, "bibtex")
                if result.returncode == 0:
                    for attempt in range(2):
                        command, environment = command_for(source, target, engine_args, engine=engine)
                        if engine == "xelatex":
                            environment["TEXMFHOME"] = str(target)
                            environment["TEXMFVAR"] = str(target / "texmf-var")
                            environment["TEXMFCONFIG"] = str(target / "texmf-config")
                        stream.write(f"\n[{time.strftime('%H:%M:%S')}] === {engine} bibliography pass {attempt + 1} ===\n")
                        result = execute(command, working_directory, environment,
                                         f"{engine} bibliography pass {attempt + 1}")
                        if result.returncode:
                            break
    pdf = target / (root.stem + ".pdf")
    output = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in [log, *target.glob("*.log")]
        if path.is_file()
    )
    if ("PDFLaTeX is required" in output or "pdfTeX is required" in output
            or "terminal input forbidden" in output):
        raise ValueError(
            "源码强制要求 PDFLaTeX，但当前环境只有 Tectonic/XeTeX。"
            "请安装 PDFLaTeX（例如 BasicTeX/MacTeX）后重试，或使用支持 XeTeX 的源码版本。"
        )
    if result.returncode or not pdf.is_file():
        raise ValueError(f"LaTeX 编译失败，日志：{log}")
    if "errors were issued by BibTeX" in output:
        raise ValueError(f"BibTeX 构建失败（PDF 可能缺少参考文献），日志：{log}")
    return pdf, validate_pdf(pdf.read_bytes())


def checksum_tree(root):
    return {path.relative_to(root).as_posix(): digest(path.read_bytes())
            for path in sorted(root.rglob("*")) if path.is_file()}


def add_local_dependencies(directory, root):
    if not directory:
        return {}
    directory = directory.resolve(strict=True)
    if not directory.is_dir():
        raise ValueError("本地 TeX 依赖必须是目录")
    paths = sorted(directory.rglob("*"))
    if any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in paths):
        raise ValueError("本地 TeX 依赖目录只能包含普通文件和目录")
    files = [(p, p.relative_to(directory)) for p in paths if p.is_file()]
    if any((root / relative).exists() for _, relative in files):
        raise ValueError("本地 TeX 依赖与论文源码文件重名")
    for source, relative in files:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    return {relative.as_posix(): digest(source.read_bytes()) for source, relative in files}


def patch_numeric_natbib(root):
    """Make common numeric bibliography templates agree with natbib.

    NeurIPS arXiv sources often use ``unsrt`` while their bundled style loads
    natbib without options. A fresh TeX Live then aborts with
    ``Bibliography not compatible with author-year citations``. Patch only
    styles that explicitly load natbib and only when the selected root uses a
    numeric bibliography style; the original downloaded source remains intact.
    """
    root = root.resolve()
    root_text = root.read_text(encoding="utf-8-sig", errors="replace")
    if not re.search(r"\\bibliographystyle\s*\{[^}]*(?:unsrt|numeric|num)[^}]*\}", root_text, re.I):
        return []
    changed = []
    for path in sorted(root.parent.rglob("*.sty")):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        patched = re.sub(
            r"(\\(?:RequirePackage|usepackage))\s*\{natbib\}",
            r"\1[numbers]{natbib}",
            text,
        )
        if patched != text:
            path.write_text(patched, encoding="utf-8")
            changed.append(path.relative_to(root.parent).as_posix())
    return changed


def xetex_compatible(tex):
    """Neutralize pdfTeX idioms of arXiv templates so XeTeX (Tectonic) can run them."""
    # Legacy Times/Courier fonts often lack U+2011 even though the ordinary
    # hyphen is present.  Normalize this prose punctuation before the Unicode
    # build so it cannot trigger a false missing-character failure.
    tex = tex.replace("\u2011", "-").replace("\ufffd", "")
    # Legacy 8-bit T1 fonts (e.g. ecrm1000) lack raw Unicode Polish ł/Ł.
    tex = tex.replace("\u0142", r"{\l}").replace("\u0141", r"{\L}")
    # XeTeX's native-font mapper can abort on the legacy Computer Modern
    # combination ``\bar{\ell}`` used by some papers.  ``\overline`` has the
    # same mathematical meaning and uses the stable accent path.
    tex = re.sub(r"\\bar\s*\{\\ell\}", r"\\overline{\\ell}", tex)
    # bxcoloremoji defaults to the external ``twemojis`` package, which is not
    # part of a standard TeX Live install.  Keep its commands available while
    # disabling image output when the package is used without that dependency;
    # this avoids a fatal "Package 'twemojis' is not loaded" at begin-document.
    def disable_missing_twemojis(match):
        indent, command, options = match.group(1), match.group(2), match.group(3)
        values = [item.strip() for item in (options or "").split(",") if item.strip()]
        if "no-image" not in values:
            values.append("no-image")
        return f"{indent}\\{command}[{','.join(values)}]{{bxcoloremoji}}"
    tex = re.sub(
        r"(?m)^([ \t]*)\\(usepackage|RequirePackage)(?:\[([^\]]*)\])?\{bxcoloremoji\}",
        disable_missing_twemojis,
        tex,
    )
    # fontspec's XeTeX math symbol declarations can collide with the legacy
    # dollar symbol installed by older classes/packages. Let fontspec own it.
    def disable_fontspec_math(match):
        indent, command, options = match.group(1), match.group(2), match.group(3)
        values = [item.strip() for item in (options or "").split(",") if item.strip()]
        if "no-math" not in values:
            values.append("no-math")
        return f"{indent}\\{command}[{','.join(values)}]{{fontspec}}"
    tex = re.sub(
        r"(?m)^([ \t]*)\\(usepackage|RequirePackage)(?:\[([^\]]*)\])?\{fontspec\}",
        disable_fontspec_math, tex,
    )
    tex = re.sub(r"(?m)^([ \t]*)\\RequirePDFTeX\s*$",
                 r"\1% PDFLaTeX guard disabled for the Unicode build", tex)
    tex = re.sub(r"\\RequirePDFTeX\b", lambda _match: r"\relax", tex)
    # px is a pdfTeX-only unit (\pdfpxdimen, 1bp by default): width=360px.
    tex = re.sub(r"(?<=[=,{])([+-]?\d*\.?\d+)px\b", r"\1bp", tex)
    tex = re.sub(
        r"(\\(?:vskip|hskip|hspace|vspace|rule|kern)\s+)([+-]?\d*\.?\d+)px\b",
        r"\1\2bp",
        tex,
    )
    # \pdfoutput is an arXiv convention; under XeTeX it makes pgf pick the
    # pdfTeX driver. Keep standalone assignments visible in the source log,
    # and remove inline/global variants without commenting out surrounding code.
    standalone_pdfoutput = re.compile(
        r"(?m)^([ \t]*)(?:\\global\s*)?\\pdfoutput\s*=\s*(\d+)\b[ \t]*$"
    )
    tex = standalone_pdfoutput.sub(
        lambda match: f"{match.group(1)}% \\pdfoutput={match.group(2)}", tex
    )
    # These output metadata/compression assignments are pdfTeX primitives. XeTeX
    # delegates the PDF backend to xdvipdfmx and does not define them; leaving one
    # in a translated preamble stops compilation before the document starts.
    pdftex_assignments = (
        "pdfsuppressptexinfo", "pdfcompresslevel", "pdfobjcompresslevel",
        "pdfgentounicode", "pdfminorversion", "pdfpkresolution",
        "pdfimageresolution", "pdfgamma", "pdfimagehicolor", "pdfdraftmode",
        "pdfhorigin", "pdfvorigin", "pdfdecimaldigits", "pdflastlinedepth",
        "pdfoptionpdfminorversion",
    )
    assignment_names = "|".join(pdftex_assignments)
    tex = re.sub(
        rf"(?m)^([ \t]*)(\\(?:{assignment_names})\b[^\n]*)$",
        lambda match: f"{match.group(1)}% XeTeX ignores pdfTeX setting: {match.group(2)}",
        tex,
    )
    # The same assignments are sometimes embedded in a conditional or a
    # package line. Removing just the assignment keeps the surrounding TeX.
    inline_assignment = re.compile(
        rf"(?:\\global\s*)?\\(?:{assignment_names})\s*=\s*"
        rf"[-+]?\d+(?:\.\d+)?(?:pt|bp|sp|truept)?"
    )
    def strip_inline_assignment(match):
        line = match.group(0)
        if line.lstrip().startswith("%"):
            return line
        return inline_assignment.sub("", line)
    tex = re.sub(r"(?m)^.*$", strip_inline_assignment, tex)
    # LuaTeX PDF extension primitives have no XeTeX equivalent. They are
    # metadata hints, so discard complete commands while retaining adjacent code.
    tex = re.sub(r"(?m)^([ \t]*)\\pdf(?:variable\b[^\n]*|extension\s+[^\n]*|catalog\b[^\n]*|glyphtounicode\b[^\n]*)$",
                 lambda match: f"{match.group(1)}% XeTeX ignores PDFTeX metadata primitive", tex)
    tex = re.sub(r"\\pdfglyphtounicode\s*\{[^{}]*\}\s*\{[^{}]*\}", "", tex)
    inline_metadata = re.compile(
        r"\\pdfcatalog\s*\{[^{}\n]*\}|"
        r"\\pdf(?:pageattr|pagesattr)\s*\{[^{}\n]*\}|"
        r"\\pdfvariable\s+[A-Za-z_]+(?:\s*=\s*|\s+)[^\s]+|"
        r"\\pdfextension\s+[A-Za-z_]+(?:\s+[A-Za-z_]+)?(?:\s*\{[^{}\n]*\})?|"
        r"\\pdfglyphtounicode\s*\{[^{}]*\}\s*\{[^{}]*\}"
    )
    def strip_inline_metadata(match):
        line = match.group(0)
        return line if line.lstrip().startswith("%") else inline_metadata.sub("", line)
    tex = re.sub(r"(?m)^.*$", strip_inline_metadata, tex)
    # microtype's ligature toggles are a pdfTeX-only feature and are fatal in
    # XeTeX. They are typography hints, so drop the command and its arguments;
    # this also handles classes that put it after another command on one line.
    tex = re.sub(
        r"\\DisableLigatures(?:\[[^\]\n]*\])?\s*\{[^{}\n]*\}",
        "",
        tex,
    )
    # An explicit pdftex/dvips driver option does the same for graphicx, color and hyperref.
    def drop_driver(match):
        options = [option for option in match[2].split(",")
                   if option.strip() not in ("pdftex", "dvips", "dvipdfm")]
        return match[1] + ",".join(options) + match[3]
    tex = re.sub(r"(\\(?:usepackage|RequirePackage|PassOptionsToPackage|documentclass)\s*\[)([^\]]*)"
                 r"(\]\s*\{[^{}\n]+\})",
                 drop_driver, tex)
    # A few classes pass driver options with the braced form of
    # ``\PassOptionsToPackage{pdftex}{graphicx}``.
    def drop_braced_driver(match):
        options = [option for option in match[2].split(",")
                   if option.strip() not in ("pdftex", "dvips", "dvipdfm")]
        return match[1] + ",".join(options) + match[3]
    tex = re.sub(
        r"(\\PassOptionsToPackage\s*\{)([^{}]*)(\}\s*\{[^{}\n]+\})",
        drop_braced_driver, tex,
    )
    # axessibility's accsupp driver also sets pdfTeX-only output parameters.
    # XeTeX writes Unicode mappings through xdvipdfmx. Keep the math tagging
    # macros and limit the compatibility definitions to loading that package.
    axessibility = re.compile(
        r"\\(?:usepackage|RequirePackage)\s*\[[^\]]*accsupp[^\]]*\]\s*\{axessibility\}"
    )
    def load_axessibility(match):
        commands = ("pdfcompresslevel", "pdfoptionpdfminorversion", "pdfgentounicode")
        before = [r"% ARXIV_TRANSLATOR_AXESSIBILITY", r"\newcount\aptPDFsetting"]
        before.extend("\\let\\" + name + r"\aptPDFsetting" for name in commands)
        before.append(r"\def\pdfglyphtounicode#1#2{}")
        after = ["\\let\\" + name + r"\undefined"
                 for name in (*commands, "pdfglyphtounicode")]
        return "\n".join([*before, match[0], *after])
    if "% ARXIV_TRANSLATOR_AXESSIBILITY" not in tex:
        tex = axessibility.sub(load_axessibility, tex, count=1)
    return patch_legacy_xetex_fonts(tex)


def patch_legacy_xetex_fonts(tex):
    """Disable pdfTeX-only bundled font maps when compiling with XeLaTeX."""
    families = {
        match[1].split("_", 1)[0]
        for match in re.finditer(r"\\pdfmapline\s*\{\+([A-Za-z0-9_-]+)", tex)
    }
    # XeTeX/dvipdfmx cannot consume pdfTeX's \pdfmapline declarations. The
    # declarations are optional typography metadata; remove only those lines.
    tex = re.sub(
        r"(?m)^[ \t]*\\pdfmapline\s*\{[^\n]*\}\s*\n?",
        "% ARXIV_TRANSLATOR skipped pdfTeX font map for XeTeX\n",
        tex,
    )
    # If a class selects one of those legacy NFSS families as the roman font,
    # use TeX Live's physical Latin Modern font instead. Chinese text is
    # supplied by xeCJK, so this fallback affects only Latin glyphs.
    for family in families:
        tex = re.sub(
            rf"(\\renewcommand\{{\\rmdefault\}}\{{){re.escape(family)}(\}})",
            r"\1lmr\2",
            tex,
        )
    return tex


def configure_chinese(tex, font, preserve_layout=False):
    if not Path(font).is_file() and not re.fullmatch(r"[\w .-]+", font):
        raise ValueError("无效的中文字体名称")
    if not preserve_layout:
        tex = re.sub(r"(?m)^([ \t]*)\\linenumbers\b(?:\[[^\]\n]*\])?", r"\1", tex)
    if re.search(r"\\(?:usepackage|RequirePackage)(?:\[[^\]]*\])?\{xeCJK\}", COMMENT.sub("", tex)):
        package = ""
    else:
        package = "\\usepackage{xeCJK}\n"
    # xeCJK provides Unicode text directly. Preserve legacy CJK group scopes.
    tex = re.sub(
        r"\\(?:usepackage|RequirePackage)(?:\[[^\]]*\])?\{CJK(?:utf8)?\}",
        lambda _match: r"\relax",
        tex,
    )
    tex = xetex_compatible(tex)
    # ``fontawesome`` is not part of a stock MacTeX installation.  It is
    # commonly loaded only for an unused author icon; omit the package when
    # kpsewhich cannot resolve it, and provide harmless empty fallbacks for
    # any icon commands that remain in the translated source.
    kpsewhich = shutil.which("kpsewhich")
    fontawesome_font = shutil.which("fc-match")
    fontawesome_missing = bool(fontawesome_font and subprocess.run(
        [fontawesome_font, "--format=%{family}", "FontAwesome"],
        capture_output=True, text=True, check=False,
    ).stdout.strip() not in {"FontAwesome", "Font Awesome"})
    package_missing = bool(kpsewhich and subprocess.run(
        [kpsewhich, "fontawesome.sty"], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL).returncode != 0)
    if package_missing or fontawesome_missing:
        icons = sorted(set(re.findall(r"\\fa[A-Za-z]+", tex)))
        tex = re.sub(
            r"(?m)^[ \t]*\\(?:usepackage|RequirePackage)(?:\[[^\]\n]*\])?\{fontawesome\}[ \t]*\n?",
            "% ARXIV_TRANSLATOR skipped unavailable fontawesome package\n",
            tex,
        )
        if icons:
            shim = "\n".join(f"\\providecommand{{{icon}}}{{}}" for icon in icons) + "\n"
            tex = re.sub(r"(?m)^[ \t]*\\begin\{document\}", lambda _m: shim + r"\begin{document}", tex, count=1)
    # The legacy Times package selects 8-bit fonts that drop Unicode characters
    # in references, code examples and prose under XeTeX.
    legacy_times = re.search(
        r"(?m)^[ \t]*\\(?:usepackage|RequirePackage)(?:\[[^\]\n]*\])?\{times\}", tex
    )
    if legacy_times:
        tex = re.sub(r"(?m)^[ \t]*\\(?:usepackage|RequirePackage)(?:\[[^\]\n]*\])?\{(?:times|fontenc|inputenc)\}",
                     "", tex)
        package += (
            "\\setmainfont{Times New Roman}\n"
            "\\setsansfont{Arial}\n"
            "\\setmonofont{Courier New}\n"
        )
    # A single CJK main font avoids option/font-family conflicts in styles that
    # already define their own sans and monospaced font families.
    font_path = Path(font)
    if font_path.is_file():
        font_name = font_path.name.replace("\\", "/")
        font_dir = font_path.parent.as_posix().replace("\\", "/") + "/"
        font_option = f"[Path={font_dir}]{{{font_name}}}"
    else:
        font_specs = {
            "Songti SC": r"[Path=/System/Library/Fonts/Supplemental/,Extension=.ttc,FontIndex=0]{Songti}",
            "STSong": r"[Path=/System/Library/Fonts/Supplemental/,Extension=.ttc,FontIndex=0]{Songti}",
            "Heiti SC": r"[Path=/System/Library/Fonts/Supplemental/,Extension=.ttc,FontIndex=0]{STHeiti}",
            "Kaiti SC": r"[Path=/System/Library/Fonts/Supplemental/,Extension=.ttc,FontIndex=0]{Kaiti}",
        }
        font_option = font_specs.get(font, "{" + font + "}")
    # XeTeX otherwise keeps Latin Modern Mono for ``Verbatim``/``\texttt``.
    # That font is 8-bit and silently drops Unicode operators (for example
    # ``∧`` and ``∨``) which occur in prompt and rule tables.  When the CJK
    # fallback is a local Unicode font, use it for the monospaced family too;
    # it preserves those code-block glyphs and avoids a false missing-character
    # failure after an otherwise successful translation.
    mono_preamble = ""
    if font_path.is_file():
        mono_preamble = f"\\setmonofont{font_option}\n"
    cjk_shim = ("\\ifdefined\\CJK\\else\n"
                "\\newenvironment{CJK}[2]{}{}\n"
                "\\newenvironment{CJK*}[2]{}{}\n"
                "\\providecommand{\\CJKtilde}{}\n"
                "\\fi\n")
    # ``soul``'s ``\\ul`` scanner is byte oriented and raises
    # ``Reconstruction failed`` on Chinese text. Keep the emphasis visible
    # with a Unicode-safe underline when compiling the translated document.
    soul_shim = ("\\providecommand{\\ul}[1]{\\underline{#1}}\n"
                 "\\renewcommand{\\ul}[1]{\\underline{#1}}\n"
                 "\\providecommand{\\hl}[1]{#1}\n"
                 "\\renewcommand{\\hl}[1]{#1}\n"
                 "\\providecommand{\\sethlcolor}[1]{}\n"
                 "\\renewcommand{\\sethlcolor}[1]{}\n")
    preamble = (package + cjk_shim + f"\\setCJKmainfont{font_option}\n"
                + mono_preamble
                + soul_shim
                + "\\ifdefined\\microtypesetup\n"
                "\\microtypesetup{protrusion=false,expansion=false,tracking=false}\n"
                "\\fi\n")
    return re.sub(r"(?m)^[ \t]*\\begin\{document\}", lambda m: preamble + m[0], tex, count=1)


def enable_xetex_translation(tex):
    """Allow a PDFLaTeX-only style to load in the Unicode translation build."""
    if "ARXIV_TRANSLATOR_XETEX" in tex:
        return tex
    return (
        "% ARXIV_TRANSLATOR_XETEX\n"
        "\\ifdefined\\ifpdf\\else\\newif\\ifpdf\\pdffalse\\fi\n"
        "\\PassOptionsToPackage{table}{xcolor}\n"
        "\\ifdefined\\pdfinfo\\else\\def\\pdfinfo#1{}\\fi\n"
        # Keep the shim false in XeTeX. A value of 1 makes ifpdf/hyperref
        # mistake XeTeX for pdfTeX and load hpdftex.def, which expects
        # pdfTeX-only primitives such as \\pdfmajorversion.
        "\\ifdefined\\pdfoutput\\else\\newcount\\pdfoutput\\pdfoutput=0\\fi\n"
        "\\ifdefined\\pdfpxdimen\\else\\newdimen\\pdfpxdimen\\fi\n"
        "\\ifdefined\\pdfpagewidth\\else\\newdimen\\pdfpagewidth\\fi\n"
        "\\ifdefined\\pdfpageheight\\else\\newdimen\\pdfpageheight\\fi\n"
        # inputenc's declaration hook is not defined by XeTeX; Unicode is
        # already native there, so safely ignore legacy mapping declarations.
        "\\ifdefined\\DeclareUnicodeCharacter\\else\\def\\DeclareUnicodeCharacter#1#2{}\\fi\n"
        # pdfTeX ToUnicode CMap hints (often placed in helper .tex files) are
        # not defined by XeTeX, which writes Unicode mappings natively.
        "\\ifdefined\\pdfglyphtounicode\\else\\def\\pdfglyphtounicode#1#2{}\\fi\n"
        + tex
    )


def repair_model_tex(text, original=""):
    """Repair common JSON/LaTeX escaping mistakes from a queued translation.

    ChatGPT responses are transported as JSON strings.  A response that writes
    ``\\textbackslash{}n`` instead of a real newline can turn a list into one
    invalid LaTeX paragraph.  The appendix overview in this paper is also a
    navigation-only block, so if it is returned as one quoted string, keep the
    original structural block and translate the prose around it.
    """
    # Options passed to package configuration commands are TeX identifiers,
    # even when they are ordinary English words (for example ``disable``).
    # Restore them from the source if a model translates the option value.
    for command in ("backrefsetup",):
        option = re.compile(r"\\" + command + r"\s*\{[^{}]*\}")
        source_options = list(option.finditer(original))
        translated_options = list(option.finditer(text))
        if len(source_options) == len(translated_options):
            for source, target in reversed(list(zip(source_options, translated_options))):
                text = text[:target.start()] + source[0] + text[target.end():]
    # Counter names are identifiers, including in cached translations.
    counters = (
        r"\\(?:alph|Alph|arabic|roman|Roman|fnsymbol|value)\s*\{[^{}]*\}|"
        r"\\(?:refstepcounter|stepcounter)\s*\{[^{}]*\}|"
        r"\\(?:setcounter|addtocounter)\s*\{[^{}]*\}\s*\{[^{}]*\}"
    )
    before, after = list(re.finditer(counters, original)), list(re.finditer(counters, text))
    if len(before) == len(after):
        for source, target in reversed(list(zip(before, after))):
            if source[0].split("{")[0].strip() == target[0].split("{")[0].strip():
                text = text[:target.start()] + source[0] + text[target.end():]
    marker = '"\\\\newpage\\\\textbackslash{}n'
    if marker in text and original:
        start = text.find(marker)
        end = text.find('\n\n% 换页', start)
        orig_start = original.find('\\newpage\n\\appendix')
        orig_end = original.find('\n\\vspace{1em}\n}', orig_start)
        if start >= 0 and end > start and orig_start >= 0 and orig_end >= 0:
            orig_end += len('\n\\vspace{1em}\n}')
            text = text[:start] + original[orig_start:orig_end] + text[end:]
    text = text.replace(r'\textbackslash{}n', '\n')
    text = text.replace(r'\item\textbullet', r'\item[\textbullet]')
    text = text.replace(r'\addcontentsline{目录}{章节}{附录}',
                        r'\addcontentsline{toc}{section}{附录}')
    # Restore TeX-only layout arguments such as ``!`` and dimensions. Models
    # sometimes translate punctuation inside them (``{!}`` -> ``{！}``), which
    # later fails as a missing number. Leave the following content translated.
    layout_args = re.compile(
        r"\\(?:resizebox|scalebox)\*?(?:\s*\[[^\]\n]*\])*\s*\{[^{}]*\}\s*\{[^{}]*\}|"
        r"\\rotatebox\*?(?:\s*\[[^\]\n]*\])*\s*\{[^{}]*\}|"
        # ``\makebox[\textwidth][c]`` occasionally comes back as
        # ``\makebox\textwidth[c]``.  Keep any bare width token immediately
        # before the optional arguments so the exact source syntax can be
        # restored below.
        r"\\(?:makebox|framebox)\*?(?:\s*(?:\\[A-Za-z@]+|[^\s\[\]\n]+))*\s*(?:\[[^\]\n]*\])+|"
        r"\\adjustbox\*?(?:\s*\[[^\]\n]*\])*|"
        r"\\footnotetext\s*(?:\[[^\]\n]*\])+")
    source_args = list(layout_args.finditer(original))
    translated_args = list(layout_args.finditer(text))
    if len(source_args) == len(translated_args):
        for source, target in reversed(list(zip(source_args, translated_args))):
            source_name = re.match(r"\\[A-Za-z@]+", source[0])
            target_name = re.match(r"\\[A-Za-z@]+", target[0])
            if source_name and target_name and source_name[0] == target_name[0]:
                text = text[:target.start()] + source[0] + text[target.end():]

    # Optional numeric arguments to ``\footnotetext`` are syntax.  Models
    # sometimes emit ``\footnotetext5{...}`` or omit the argument entirely;
    # restore the exact source bracket while retaining the translated body.
    source_footnotes = list(re.finditer(r"\\footnotetext\s*(\[[^\]\n]*\])", original))
    target_footnotes = list(re.finditer(
        r"\\footnotetext\s*(?:\[[^\]\n]*\]|\d+)?", text
    ))
    if len(source_footnotes) == len(target_footnotes):
        for source, target in reversed(list(zip(source_footnotes, target_footnotes))):
            text = (text[:target.start()] + r"\footnotetext" + source.group(1)
                    + text[target.end():])

    # ``\twocolumn[...]`` is a common CVPR/IEEE title wrapper. The model may
    # translate its prose correctly but drop the final optional-argument
    # bracket, leaving XeTeX scanning the following document forever. Restore
    # that delimiter when the source is balanced and the translated command is
    # otherwise present.
    def matching_bracket(value, opening):
        depth, braces = 0, 0
        escaped = False
        for index in range(opening, len(value)):
            char = value[index]
            if escaped:
                escaped = False
                continue
            if char == "\\":
                escaped = True
                continue
            if char == "{" and depth:
                braces += 1
            elif char == "}" and depth and braces:
                braces -= 1
            elif char == "[" and not braces:
                depth += 1
            elif char == "]" and not braces:
                depth -= 1
                if depth == 0:
                    return index
        return None

    source_twocolumn = list(re.finditer(r"\\twocolumn\s*\[", original))
    target_twocolumn = list(re.finditer(r"\\twocolumn\s*\[", text))
    if len(source_twocolumn) == len(target_twocolumn):
        for source_match, target_match in reversed(list(zip(source_twocolumn, target_twocolumn))):
            source_end = matching_bracket(original, source_match.end() - 1)
            target_end = matching_bracket(text, target_match.end() - 1)
            if source_end is None or target_end is not None:
                continue
            boundary = re.search(
                r"\n\s*\n(?=\{|\\(?:begin|section|end|input|include)\b)",
                text[target_match.end():],
            )
            if not boundary:
                continue
            insertion = target_match.end() + boundary.start()
            prefix = text[:insertion].rstrip()
            if prefix.endswith("}"):
                insertion = len(prefix)
                text = text[:insertion] + "]" + text[insertion:]
    # Standalone `$` math delimiters split across an opaque environment
    # (e.g. pmatrix) can be escaped as `\$` by escape_tex when a chunk has
    # an odd number of `$`. Restore them when the original source has unescaped `$`.
    if "\n\\$\n" in text and "\n$\n" in original and "\n\\$\n" not in original:
        text = text.replace("\n\\$\n", "\n$\n")
        if "\\$." in text and "$." in original and "\\$." not in original:
            text = text.replace("\\$.", "$.")
    return text


def patch_xetex_sources(root):
    """Apply XeTeX compatibility to copied classes, packages, and bibliographies."""
    changed = []
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() not in STYLE_EXTENSIONS | {".bbl"} or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        patched = xetex_compatible(text)
        patched = re.sub(
            r"\\(?:usepackage|RequirePackage)(?:\[[^\]]*\])?\{CJK(?:utf8)?\}",
            lambda _match: r"\relax",
            patched,
        )
        if patched != text:
            path.write_text(patched, encoding="utf-8")
            changed.append(path)
    return changed


def patch_local_fontspec(root):
    """Point fontspec at font files bundled inside an arXiv source tree."""
    files = [path for path in root.rglob("*")
             if path.is_file() and path.suffix.lower() in {".ttf", ".otf", ".ttc"}]
    if not files:
        return []
    families = {}
    for path in files:
        stem = re.sub(r"-(?:regular|bold|italic|oblique|medium|semibold|light)$", "",
                      path.stem, flags=re.IGNORECASE)
        families.setdefault(stem.casefold(), []).append(path)
    command = re.compile(
        r"\\(setmainfont|setsansfont|setmonofont)"
        r"(?P<options>\[[^\]]*\])?\s*\{(?P<name>[^{}]+)\}"
    )
    changed = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in ROOT_EXTENSIONS | STYLE_EXTENSIONS:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")

        def replace(match):
            if match.group("options"):
                return match.group(0)
            name = match.group("name").strip()
            local = families.get(name.casefold())
            if not local:
                return match.group(0)
            regular = next((item for item in local
                            if re.search(r"-regular\.", item.name, re.I)), local[0])
            bold = next((item for item in local
                         if re.search(r"-bold\.", item.name, re.I)), None)
            relative = regular.parent.relative_to(root).as_posix()
            prefix = relative + ("/" if relative else "")
            extension = regular.suffix.lstrip(".")
            options = [f"Path={prefix}", f"UprightFont={regular.name}"]
            if bold:
                options.append(f"BoldFont={bold.name}")
            return f"\\{match.group(1)}[{','.join(options)}]{{{name}}}"

        patched = command.sub(replace, text)
        if patched != text:
            path.write_text(patched, encoding="utf-8")
            changed.append(path)
    return changed


def patch_pdftex_styles(root):
    """Make PDFLaTeX-only styles safe for the Unicode XeTeX build."""
    changed = patch_xetex_sources(root)
    for path in sorted(path for path in root.rglob("*")
                       if path.is_file() and path.suffix.lower() in STYLE_EXTENSIONS):
        text = path.read_text(encoding="utf-8", errors="replace")
        patched = text.replace(
            r"\RequirePDFTeX",
            r"\relax",
        )
        for command in (r"\RequirePackage[T1]{fontenc}", r"\RequirePackage{newtxtext}",
                        r"\RequirePackage{helvet}", r"\RequirePackage{courier}"):
            patched = patched.replace(
                command,
                r"\relax",
            )
        if patched != text:
            path.write_text(patched, encoding="utf-8")
            if path not in changed:
                changed.append(path)
    return changed


def output_paths(output, version, short_name):
    stem = re.sub(r"v\d+$", "", version).replace("/", "_") + "_zh_CN"
    # arXiv names may contain slashes (e.g. model variants); keep them in one component.
    safe_name = re.sub(r"[^\w.+-]+", "-", short_name or "").strip(" .-")
    # Leave room for the arXiv identifier and extensions on byte-limited filesystems.
    safe_name = safe_name.encode("utf-8")[:120].decode("utf-8", errors="ignore").rstrip(".-")
    suffix = "_" + safe_name if safe_name else ""
    return output / (stem + suffix + ".pdf"), output / (stem + "_latex" + suffix + ".zip")


def publish_file(source, destination):
    """Publish atomically, including when the work dir is another volume.

    A prior run may have left a valid PDF at the destination after failing
    during Zotero upload. Reusing that path must be idempotent and must never
    expose a partially copied file.
    """
    if destination.exists() or destination.is_symlink():
        try:
            if digest(Path(source).read_bytes()) == digest(destination.read_bytes()):
                return
        except OSError:
            pass
        temporary = destination.with_name(f".{destination.name}.partial")
        try:
            shutil.copyfile(source, temporary)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        return
    try:
        os.link(source, destination)
        return
    except OSError as error:
        if error.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EINVAL):
            raise
    temporary = destination.with_name(f".{destination.name}.partial")
    try:
        shutil.copyfile(source, temporary)
        os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def run(args, key):
    started = time.monotonic()
    if sys.platform != "darwin" or not (find_executable("tectonic") or find_executable("pdflatex")):
        raise ValueError("隔离编译需要 macOS，并安装 Tectonic 或 BasicTeX/MacTeX")
    global FETCH_PACKAGES
    FETCH_PACKAGES = bool(getattr(args, "fetch_packages", False))
    args.font = ensure_cjk_font(args.font)
    renderer = args.pdftoppm or find_executable("pdftoppm")
    if not renderer or not os.access(renderer, os.X_OK):
        raise ValueError("需要可运行的 Poppler pdftoppm，可用 --pdftoppm 指定")
    renderer = Path(renderer).resolve()
    log("正在解析 arXiv 输入并锁定版本")
    identifier = normalize(args.paper)
    version, lookup = lock_version(identifier)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if args.local and args.max_requests:
        ensure_server(args.local, args.jobs)
    translator = Translator(key, args.model, output / ".translation-cache", args.max_requests,
                            local=args.local, chatgpt=args.chatgpt,
                            openai=args.openai_base_url, terms=getattr(args, "terms", []))
    if args.local and args.max_requests:
        translator.serve_model = text_only(args.local, args.model)
    log("正在根据标题和摘要提取论文简称")
    short_name = translator.short_name(lookup["title"], lookup["abstract"])
    translator.review = bool(args.local and not args.no_review)
    translator.prepare(lookup["title"], lookup["abstract"])
    destination, zip_destination = output_paths(output, version, short_name)
    for path in ([destination, zip_destination] if args.save_source else [destination]):
        if path.exists():
            raise ValueError(f"输出文件已存在：{path}")
    work_root = output / ".arxiv-work"
    work_root.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{version.replace('/', '_')}-", dir=work_root))
    log(f"锁定 {version}，工作目录 {work}")
    log("正在下载同版本 PDF 和 LaTeX 源码")
    pdf_bytes, pdf_meta = fetch("pdf", version)
    original_pages = validate_pdf(pdf_bytes)
    (work / "original.pdf").write_bytes(pdf_bytes)
    original = work / "original-source"
    errors = []
    for route in ("src", "e-print"):
        try:
            data, source_meta = fetch(route, version)
            (work / f"{route}.download").write_bytes(data)
            with tempfile.TemporaryDirectory(dir=work) as directory:
                extracted = Path(directory) / "source"
                extract(data, extracted)
                extracted.rename(original)
            break
        except (requests.RequestException, OSError, ValueError, EOFError,
                tarfile.TarError, zipfile.BadZipFile) as error:
            errors.append(f"{route}: {error}")
    else:
        raise ValueError("无法获取可用的 LaTeX 源码：" + "；".join(errors))
    root = locate_root(original, args.root)
    title_content(root.read_text(encoding="utf-8-sig"))
    relative_root = root.relative_to(original)
    original_files = checksum_tree(original)
    if args.tex_overlay:
        build_source = work / "build-source"
        shutil.copytree(original, build_source)
        dependencies = add_local_dependencies(args.tex_overlay, (build_source / relative_root).parent)
        log(f"已加载 {len(dependencies)} 个本地 TeX 依赖文件")
    else:
        # Keep the downloaded source immutable while applying narrowly scoped
        # compiler compatibility fixes to the isolated build/translation tree.
        build_source = work / "build-source"
        shutil.copytree(original, build_source)
        dependencies = {}
    patched_natbib = patch_numeric_natbib(build_source / relative_root)
    if patched_natbib:
        log("已修复数字参考文献与 natbib 的模板兼容性：" + ", ".join(patched_natbib))
    log(f"英文基线编译：{relative_root}")
    detected_engine = detect_engine(build_source, build_source / relative_root)
    requires_pdftex = detected_engine == "pdflatex"
    # Honor templates that explicitly load fontspec: pdfTeX cannot process those styles.
    if detected_engine in ("pdflatex", "xelatex"):
        baseline_engine = detected_engine
    else:
        baseline_engine = "pdflatex" if args.texlive else "tectonic"
    baseline_source, baseline_root = build_source, build_source / relative_root
    if baseline_engine == "xelatex":
        baseline_source = work / "baseline-source"
        shutil.copytree(build_source, baseline_source)
        patch_xetex_sources(baseline_source)
        patch_local_fontspec(baseline_source)
        baseline_root = baseline_source / relative_root
    try:
        baseline, baseline_pages = build(baseline_root, work / "baseline",
                                         work / "baseline.log", baseline_source, baseline_engine)
    except ValueError:
        if baseline_engine != "tectonic":
            raise
        first_log = work / "baseline-tectonic.log"
        shutil.copyfile(work / "baseline.log", first_log)
        baseline = None
        # Many templates use pdfTeX idioms without declaring it (\pdfoutput=1, axessibility).
        # The English reference may be built from a copy with those neutralized; the
        # delivered translation still starts from the untouched source.
        sources = {path: path.read_text(encoding="utf-8-sig", errors="replace")
                   for path in sorted(build_source.rglob("*"))
                   if path.is_file() and (path.suffix.lower() in ROOT_EXTENSIONS
                                          or path.suffix.lower() in STYLE_EXTENSIONS)}
        if sources:
            compatible = work / "baseline-source"
            shutil.copytree(build_source, compatible)
            # Patch package/class files once; patch_pdftex_styles includes the
            # XeTeX pass and removes PDFLaTeX guards without re-wrapping them.
            patch_pdftex_styles(compatible)
            for path, text in sources.items():
                if path.suffix.lower() not in ROOT_EXTENSIONS:
                    continue
                patched = xetex_compatible(text)
                if patched != text:
                    (compatible / path.relative_to(build_source)).write_text(
                        patched, encoding="utf-8")
            compatible_root = compatible / relative_root
            compatible_root.write_text(
                enable_xetex_translation(compatible_root.read_text(encoding="utf-8-sig")),
                encoding="utf-8",
            )
            shutil.rmtree(work / "baseline", ignore_errors=True)
            try:
                baseline, baseline_pages = build(compatible / relative_root, work / "baseline",
                                                 work / "baseline.log", compatible, "tectonic")
                log("英文基线已用 XeTeX 兼容副本编译")
            except ValueError:
                pass
        if baseline is None:
            if not (find_executable("pdflatex") and find_executable("xelatex")):
                raise ValueError(
                    f"Tectonic 无法编译这篇论文的英文基线，日志：{first_log}。"
                    "这类模板通常只支持 PDFLaTeX，请安装 TeX Live 后重试"
                    "（brew install --cask mactex-no-gui）") from None
            log("Tectonic 无法编译英文基线，改用本机 TeX Live（PDFLaTeX + XeLaTeX）重试")
            args.texlive, baseline_engine = True, "pdflatex"
            shutil.rmtree(work / "baseline", ignore_errors=True)
            try:
                baseline, baseline_pages = build(build_source / relative_root, work / "baseline",
                                                 work / "baseline.log", build_source, baseline_engine)
            except ValueError as error:
                raise ValueError(f"{error}（Tectonic 的日志：{first_log}）") from error
    download_and_baseline_seconds = round(time.monotonic() - started, 3)
    log(f"下载与英文基线完成，累计耗时 {download_and_baseline_seconds:.1f} 秒")

    translated = work / "translated-source"
    shutil.copytree(build_source, translated)
    reserved = ("BUILD.txt", "provenance.json", "SHA256SUMS",
                "translation-audit.json", "postprocess_pdf.py")
    if any((translated / name).exists() for name in reserved):
        raise ValueError("arXiv 源码占用了交付元数据的保留文件名")
    documents = input_tree(root, original)
    if not documents:
        raise ValueError("未找到可翻译的文档")
    translation_start = time.monotonic()
    translations = translator.translate_all(documents, args.jobs)
    translation_seconds = round(time.monotonic() - translation_start, 3)
    log(f"翻译阶段完成，耗时 {translation_seconds:.1f} 秒")
    original_title_bounds = title_content(documents[root][0])
    translated_title_bounds = title_content(translations[root])
    original_title = documents[root][0][slice(*original_title_bounds)].strip()
    translated_title = translations[root][slice(*translated_title_bounds)].strip()
    if not re.search(r"[\u3400-\u9fff]", translated_title) and translator.title:
        log("根 TeX 标题由宏构成或未译出中文，改用 arXiv 论文标题翻译")
        fallback_title = translator.translate_title(translator.title)
        start, end = translated_title_bounds
        translations[root] = translations[root][:start] + fallback_title + translations[root][end:]
        translated_title = fallback_title
    has_devanagari = any(DEVANAGARI_RE.search(content) for content in translations.values())
    has_georgian = any(GEORGIAN_RE.search(content) for content in translations.values())
    for path, content in translations.items():
        content = repair_model_tex(content, documents[path][0])
        if has_devanagari:
            content = wrap_devanagari(content)
        if has_georgian:
            content = wrap_georgian(content)
        content = wrap_cjk_math(content)
        if path == root:
            if not args.original_layout:
                content = bilingual_title(documents[path][0], content)
            content = configure_chinese(content, args.font, args.original_layout)
            # The root may use pdfTeX primitives without declaring
            # ``\RequirePDFTeX``.  Install guarded XeTeX shims for every
            # Unicode translation so those files fail only when truly invalid.
            content = enable_xetex_translation(content)
            special_preambles = []
            if has_devanagari:
                special_preambles.append(DEVANAGARI_PREAMBLE)
            if has_georgian:
                special_preambles.append(GEORGIAN_PREAMBLE)
            if special_preambles:
                content = re.sub(
                    r"(?m)^[ \t]*\\begin\{document\}",
                    lambda match: "\n".join(special_preambles) + "\n" + match[0],
                    content,
                    count=1,
                )
            if not args.original_layout:
                content = re.sub(r"(?m)^[ \t]*\\begin\{document\}",
                             lambda match: HOOK + match[0], content, count=1)
        (translated / path.relative_to(original)).write_text(xetex_compatible(content), encoding="utf-8")
    edited = {path.relative_to(original).as_posix() for path in translations}
    # ``patch_numeric_natbib`` intentionally changed bundled style files in
    # the isolated build tree before it was copied to the translation tree.
    # Include those known compatibility edits in the checksum allowlist.
    edited.update(patched_natbib)
    # Classes and packages are copied unchanged by input_tree, so apply the
    # XeTeX compatibility pass even when engine detection did not see an
    # explicit \RequirePDFTeX marker in the root document.
    compatibility_patches = patch_xetex_sources(translated)
    compatibility_patches.extend(patch_local_fontspec(translated))
    if requires_pdftex:
        for path in patch_pdftex_styles(translated):
            if path not in compatibility_patches:
                compatibility_patches.append(path)
        edited.update(path.relative_to(translated).as_posix() for path in compatibility_patches)
    else:
        edited.update(path.relative_to(translated).as_posix() for path in compatibility_patches)
    for name, checksum in original_files.items():
        if name not in edited and digest((translated / name).read_bytes()) != checksum:
            raise ValueError(f"未经翻译的源码或资源发生变动：{name}")
    log("中文编译")
    translation_engine = "xelatex" if args.texlive else "tectonic"
    def compile_translation():
        try:
            return build(translated / relative_root, work / "compiled", work / "chinese.log",
                         translated, translation_engine)
        except ValueError:
            if translation_engine != "xelatex":
                raise
            repaired = repair_xetex_graphics(translated, work / "chinese.log")
            if not repaired:
                raise
            compatibility_patches.extend(translated / path for path in repaired)
            log("已将 XeLaTeX 无法读取的 PDF 图转换为 PNG：" + ", ".join(repaired))
            shutil.rmtree(work / "compiled", ignore_errors=True)
            return build(translated / relative_root, work / "compiled", work / "chinese.log",
                         translated, translation_engine)

    def inspect_direct_links(path):
        try:
            return direct_links(path)
        except ValueError as error:
            # A few bibliography styles emit a malformed legacy destination
            # for one citation even though XeTeX produced a valid PDF. Keep
            # the document and record the navigation limitation for the final
            # audit instead of discarding the whole translation.
            log(f"引用回跳校验未通过（{error}），保留普通 PDF")
            return {"links": {"ref-": 0, "cite-": 0},
                    "targets": {"ref-": [], "cite-": []}}

    compile_start = time.monotonic()
    if args.original_layout:
        pdf, pages = compile_translation()
        navigation = inspect_direct_links(pdf)
    else:
        try:
            pdf, pages = build_with_returns(translated / relative_root, compile_translation)
            navigation = direct_links(pdf)
        except ValueError as error:
            # The return links hook into natbib + hyperref internals; some bibliography
            # styles (ACL's, for one) do not fit. The translation itself is unaffected.
            log(f"这篇论文的模板不支持引用回跳导航（{error}），改为普通编译")
            target = translated / relative_root
            target.write_text(target.read_text(encoding="utf-8").replace(HOOK, ""), encoding="utf-8")
            (target.parent / "apt-citation-returns.tex").unlink(missing_ok=True)
            shutil.rmtree(work / "compiled", ignore_errors=True)
            pdf, pages = compile_translation()
            navigation = inspect_direct_links(pdf)
    compile_seconds = round(time.monotonic() - compile_start, 3)
    log(f"中文编译完成，耗时 {compile_seconds:.1f} 秒")
    titles = check_titles(pdf, None if args.original_layout else original_title, translated_title)
    bibliography_entries = verify_bibliography(baseline, pdf)
    compile_log = pdf.with_suffix(".log").read_text(encoding="utf-8", errors="replace")
    if re.search(r"Missing character:|There were undefined (?:references|citations)", compile_log):
        raise ValueError(f"中文编译存在缺字或未解析引用，日志：{pdf.with_suffix('.log')}")
    log(f"中文 PDF 已编译：{pages} 页；正在核验引用和独立重建")
    original_inspection = inspect_pdf(work / "original.pdf")
    inspection = inspect_pdf(pdf)
    findings = []
    if original_inspection["geometry"] != inspection["geometry"]:
        findings.append("中文 PDF 的分页或页面尺寸与原版不同")
    if not args.original_layout and not all(navigation["links"].values()):
        findings.append("缺少 skill 要求的逐次双向引用导航")
    if not inspection["han_characters"]:
        findings.append("PDF 中无法提取中文文字")
    # Structure and pixel checks do not establish semantic or layout equivalence.
    findings.append("逐块语义覆盖和逐页视觉验收仍需人工复核")
    info = {
        "input": args.paper, "version": version, "lookup": lookup, "pdf": pdf_meta,
        "source": source_meta, "source_attempt_errors": errors, "model": args.model,
        "original_layout": args.original_layout, "backend": translator.provider, "short_name": short_name,
        "compiler": {"baseline": baseline_engine, "translation": translation_engine},
        "font": args.font, "root": relative_root.as_posix(),
        "pages": {"arxiv": original_pages, "baseline": baseline_pages, "translation": pages},
        "translated_files": [p.relative_to(original).as_posix() for p in translations],
        "compatibility_patches": [p.relative_to(translated).as_posix()
                                  for p in compatibility_patches],
        "original_files": original_files, "local_tex_dependencies": dependencies,
        "baseline_sha256": digest(baseline.read_bytes()),
        "translation_sha256": digest(pdf.read_bytes()),
        "navigation": navigation, "findings": findings,
        "titles": {"original": original_title, "translated": translated_title, "checks": titles},
        "bibliography_entries": bibliography_entries,
        "requests": translator.requests, "cache_hits": translator.hits,
        "reported_usage": translator.usage,
        "glossary": translator.terms,
        "seconds": {"download_and_baseline": download_and_baseline_seconds,
                    "translation": translation_seconds,
                    "chinese_compile": compile_seconds},
    }
    audit = {Path(path).relative_to(original).as_posix(): blocks
             for path, blocks in translator.audit.items()}
    (translated / "translation-audit.json").write_text(
        json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (translated / "provenance.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")
    (translated / "BUILD.txt").write_text(
        f"Requires {translation_engine} and the CJK font {args.font}.\n"
        "Build only in an isolated environment with trusted cached packages.\n"
        f"From {relative_root.parent}, run: {translation_engine} -- "
        f"{shlex.quote(relative_root.name)}\n"
        "Then run the bundled postprocess_pdf.py (requires pypdf>=5,<7) on a PDF copy.\n",
        encoding="utf-8",
    )
    shutil.copyfile(Path(__file__).with_name("verify.py"), translated / "postprocess_pdf.py")
    (translated / "SHA256SUMS").write_text(
        "".join(f"{value}  {name}\n" for name, value in checksum_tree(translated).items()), encoding="utf-8"
    )
    independent = work / "independent"
    archive = None
    if args.save_source:
        archive = Path(shutil.make_archive(str(work / "latex"), "zip", translated))
        extract(archive.read_bytes(), independent)
    else:
        shutil.copytree(translated, independent)
    log("从独立目录重建并逐页比较")
    if checksum_tree(independent) != checksum_tree(translated):
        raise ValueError("ZIP 独立解压后哈希不匹配")
    verification_start = time.monotonic()
    rebuilt, rebuilt_pages = build(independent / relative_root, work / "rebuilt",
                                   work / "rebuild.log", independent, translation_engine)
    if rebuilt_pages != pages:
        raise ValueError("独立构建页数与中文 PDF 不一致")
    if direct_links(rebuilt) != navigation:
        raise ValueError("独立构建的引用结构不一致")
    compiled_renders = render_hashes(pdf, work / "render", renderer)
    rebuilt_renders = render_hashes(rebuilt, work / "rebuilt-render", renderer)
    if len(compiled_renders) != pages or compiled_renders != rebuilt_renders:
        raise ValueError("独立构建的逐页渲染与中文 PDF 不一致")
    verification_seconds = round(time.monotonic() - verification_start, 3)
    total_seconds = round(time.monotonic() - started, 3)
    log(f"独立重建与逐页校验完成，耗时 {verification_seconds:.1f} 秒；总耗时 {total_seconds:.1f} 秒")
    report = work / "verification.json"
    report.write_text(json.dumps({
        "status": "needs-review", "findings": findings, "pages": inspection,
        "titles": titles, "navigation": navigation["links"], "bibliography_entries": bibliography_entries,
        "render_sha256": compiled_renders, "total_seconds": total_seconds,
        "seconds": {"download_and_baseline": download_and_baseline_seconds,
                    "translation": translation_seconds, "chinese_compile": compile_seconds,
                    "verification": verification_seconds},
        "pdf_sha256": digest(pdf.read_bytes()),
        **({"zip_sha256": digest(archive.read_bytes())} if archive else {}),
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    if args.strict:
        raise ValueError(f"验收未通过，产物保留在工作目录。报告：{report}")
    log(f"自动核验完成，待复核事项：{'；'.join(findings)}")
    log(f"验收报告：{report}")
    if archive:
        publish_file(archive, zip_destination)
        try:
            publish_file(pdf, destination)
        except OSError:
            zip_destination.unlink()
            raise
    else:
        publish_file(pdf, destination)
    log(f"PDF 已保存：{destination}")
    if getattr(args, "zotero", False):
        paper_id = re.sub(r"v\d+$", "", identifier)
        log("正在查找对应的 Zotero 条目并上传译文 PDF")
        try:
            attachment_key, replaced = attach_to_zotero(
                destination, paper_id, lookup["title"], getattr(args, "zotero_replace", False))
        except ZoteroDuplicate as duplicate:
            log(f"Zotero 提醒：{duplicate}")
        except (RuntimeError, OSError, requests.RequestException) as error:
            # The translation itself is finished and saved; only the upload is missing.
            log(f"Zotero 提醒：译文 PDF 已保存，但未能挂到 Zotero（{error}）")
        else:
            suffix = f"，{replaced} 个旧译本已移入 Zotero 废纸篓" if replaced else ""
            log(f"Zotero 附件已保存：{attachment_key}{suffix}")


def main():
    parser = argparse.ArgumentParser(description="使用 OpenAI、OpenRouter、当前 ChatGPT 会话或 Ollama 翻译 arXiv LaTeX 源码")
    parser.add_argument("paper", help="arXiv 编号或 abs/pdf URL")
    backends = parser.add_mutually_exclusive_group()
    backends.add_argument("--chatgpt", type=Path, metavar="DIR",
                          help="由当前 ChatGPT 会话通过 DIR 读取请求并回写译文")
    backends.add_argument("--openai", action="store_true",
                          help="调用 OpenAI API 或 OpenAI 兼容的远程 vLLM 接口")
    backends.add_argument("--local", action="store_true",
                        help="用本机 Ollama 模型翻译，不需要 API key，译文不出本机")
    parser.add_argument("--no-review", action="store_true",
                        help="本地模式下跳过逐段复核，耗时约减半，误译略多")
    parser.add_argument("--model", help=f"模型 ID；本地模式默认 {LOCAL_MODEL}")
    parser.add_argument("--api-key", help="本次请求使用的 API key，优先级高于环境变量和本机配置")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--original-layout", action="store_true", help="沿用原文标题版式、行号及引用样式")
    parser.add_argument("--texlive", action="store_true", help="使用本机 TeX Live 的 PDFLaTeX 和 XeLaTeX 编译原稿与译稿")
    parser.add_argument("--root", help="根 TeX 在 arXiv 源码包中的相对路径")
    parser.add_argument("--font", default="Songti SC")
    parser.add_argument("--jobs", type=int, choices=range(1, 9), metavar="1-8",
                        help="并发数，默认 4")
    parser.add_argument("--max-requests", type=int,
                        help="本次模型请求上限，含重试；默认云端 500、本地 5000。0 表示只复用缓存")
    parser.add_argument("--pdftoppm", type=Path, help="Poppler pdftoppm 路径")
    parser.add_argument("--fetch-packages", action="store_true",
                        help="Tectonic 离线编译缺少宏包时，联网从 Tectonic 宏包库下载后重试（只下载宏包，论文源码仍在隔离环境中编译）")
    parser.add_argument("--tex-overlay", type=Path, help="可信的本地 TeX 依赖目录，不覆盖原稿")
    parser.add_argument("--glossary", type=Path, action="append", default=[],
                        help="专业术语文件，每行一个词；可重复传入")
    parser.add_argument("--term", action="append", default=[],
                        help="必须原样保留的专业术语；可重复传入")
    parser.add_argument("--save-source", action="store_true", help="额外保存 LaTeX 源码 ZIP")
    parser.add_argument("--zotero", action="store_true",
                        help="翻译完成后，通过 Zotero 本机 API 自动挂到对应论文条目")
    parser.add_argument("--zotero-replace", action="store_true",
                        help="条目下已有中文译本附件时，挂上新译文并把旧译本移入 Zotero 废纸篓")
    parser.add_argument("--strict", action="store_true", help="人工复核未完成时保留工作产物，禁止发布")
    parser.add_argument("--public-defaults", action="store_true", help="忽略本机固定配置")
    args = parser.parse_args()
    try:
        args.zotero = args.zotero or args.zotero_replace
        if args.max_requests is not None and args.max_requests < 0:
            raise ValueError("--max-requests 不能小于 0")
        config = {} if args.public_defaults else local_settings()
        args.terms = merge_terms(config.get("glossary", []), args.term, read_files(args.glossary))
        args.output = args.output or Path(config.get("output") or default_output()).expanduser()
        if not args.pdftoppm and config.get("pdftoppm"):
            args.pdftoppm = Path(config["pdftoppm"])
        if not args.tex_overlay and config.get("tex_overlay"):
            args.tex_overlay = Path(config["tex_overlay"])
        if not args.tex_overlay and config.get("tex_overlays"):
            paper_id = re.sub(r"v\d+$", "", normalize(args.paper))
            overlay = config["tex_overlays"].get(paper_id)
            if overlay:
                args.tex_overlay = Path(overlay)
        local = args.local or config.get("local") is True
        # An explicit --local wins over an "openai" default in the config file.
        openai = args.openai or (config.get("openai") is True and not args.local)
        if args.chatgpt and args.openai:
            raise ValueError("--chatgpt 与 --openai 不能同时使用")
        base_url = (os.getenv("OPENAI_BASE_URL") or config.get("openai_base_url")
                    or OPENAI_ENDPOINT)
        official = base_url.startswith("https://api.openai.com")
        if args.max_requests is None:
            # A cloud budget guards the bill; local, session and self-hosted backends cost
            # nothing per request, and a reviewed 250-paragraph paper alone needs more than 500.
            free = args.chatgpt or (not official if openai else local)
            args.max_requests = 5000 if free else 500
        if args.chatgpt:
            args.local = None
            args.openai_base_url = None
            args.model = args.model or "chatgpt-current-session"
            args.jobs = args.jobs or 4
            key = ""
        elif openai:
            args.local = None
            args.openai_base_url = base_url
            args.model = (args.model or os.getenv("OPENAI_MODEL")
                          or config.get("openai_model") or "gpt-4o-mini")
            args.jobs = args.jobs or 4
            key = args.api_key or os.getenv("OPENAI_API_KEY") or config.get("openai_api_key") or ""
            if official and not key and args.max_requests:
                raise ValueError("请设置 OPENAI_API_KEY 或在本机配置中填写 openai_api_key")
        elif local:
            host = os.getenv("OLLAMA_HOST") or LOCAL_HOST
            args.local = host if "://" in host else "http://" + host
            args.openai_base_url = None
            args.model = (args.model or os.getenv("OLLAMA_MODEL")
                          or config.get("local_model") or LOCAL_MODEL)
            args.jobs = args.jobs or 4
            key = ""
        else:
            args.local = None
            args.openai_base_url = None
            args.model = args.model or os.getenv("OPENROUTER_MODEL") or DEFAULT_MODEL
            args.jobs = args.jobs or 4
            key = args.api_key or os.getenv("OPENROUTER_API_KEY") or config.get("api_key")
            if not key and args.max_requests and sys.stdin.isatty():
                key = getpass.getpass("OpenRouter API key: ")
            if not key and args.max_requests:
                raise ValueError("请设置 OPENROUTER_API_KEY，或用 --local 改用本地模型")
        run(args, key or "")
    except (ValueError, OSError, RuntimeError, PdfReadError, requests.RequestException,
            subprocess.SubprocessError) as error:
        parser.exit(1, f"错误：{error}\n")
